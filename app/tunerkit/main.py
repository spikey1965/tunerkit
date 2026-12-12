"""Tunerkit web app: management UI, outputs for media servers, stream proxy, refresh scheduler."""
import asyncio
import collections
import logging
import math
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, catalog, config, db, outputs, recorder, tvguide
from .parsers import xtream
from .proxy import NoStream, manager
from .redact import redact

log = logging.getLogger("tunerkit")
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals["version"] = config.VERSION
templates.env.filters["num"] = outputs.fmt_number


def _ago(ts):
    if not ts:
        return "never"
    d = int(time.time() - ts)
    if d < 90:
        return f"{d}s ago"
    if d < 5400:
        return f"{d // 60} min ago"
    if d < 172800:
        return f"{d // 3600} h ago"
    return f"{d // 86400} days ago"


def _clock(ts):
    return time.strftime("%H:%M", time.localtime(ts)) if ts else ""


templates.env.filters["ago"] = _ago
templates.env.filters["clock"] = _clock
templates.env.filters["day"] = lambda ts: time.strftime("%a %d %b", time.localtime(ts)) if ts else ""

# ---------------------------------------------------------------- background refresh queue

jobs = asyncio.Queue()
queued = set()
running = {}
job_log = collections.deque(maxlen=30)


def enqueue(kind, item_id):
    if (kind, item_id) not in queued:
        queued.add((kind, item_id))
        jobs.put_nowait((kind, item_id))


async def worker():
    while True:
        kind, item_id = await jobs.get()
        running["job"] = (kind, item_id)
        try:
            fn = {"source": catalog.refresh_source, "epg": catalog.refresh_epg,
                  "automap": lambda _: f"{_automap()} channels matched to guide"}[kind]
            msg = await asyncio.to_thread(fn, item_id)
            job_log.appendleft((time.time(), kind, item_id, True, msg))
        except Exception as e:
            job_log.appendleft((time.time(), kind, item_id, False, redact(str(e))[:300]))
        finally:
            running.pop("job", None)
            queued.discard((kind, item_id))


def _automap():
    with db.conn() as c:
        return catalog.automap(c, fuzzy=True)


async def scheduler():
    await asyncio.sleep(5)
    while True:
        try:
            for kind, item_id in await asyncio.to_thread(catalog.due_jobs):
                enqueue(kind, item_id)
            made = await asyncio.to_thread(db.backup)   # once a day
            if made:
                log.info("database backed up to %s", made)
        except Exception:
            log.exception("scheduler")
        await asyncio.sleep(300)


@asynccontextmanager
async def lifespan(app):
    db.init()
    db.load_config()
    await manager.start()
    tasks = [asyncio.create_task(worker()), asyncio.create_task(scheduler()), asyncio.create_task(recorder.loop())]
    yield
    for t in tasks:
        t.cancel()
    await recorder.stop_all()
    await manager.stop()


app = FastAPI(title="Tunerkit", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

OPEN = ("/o/", "/s/", "/hdhr/", "/static/", "/l/")
OPEN_EXACT = ("/login", "/setup", "/health")


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if request.method == "POST" and not path.startswith("/hdhr/"):
        origin = request.headers.get("origin")
        if origin and origin != "null" and urlparse(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("Cross-site request refused", status_code=403)
    request.state.user = None
    if config.AUTH and not path.startswith(OPEN) and path not in OPEN_EXACT:
        if not await asyncio.to_thread(auth.has_user):
            return RedirectResponse("/setup", status_code=303)
        user = await asyncio.to_thread(auth.session_user, request.cookies.get(auth.COOKIE))
        if not user:
            if path.startswith("/api/"):
                return JSONResponse({"error": "login needed"}, status_code=401)
            return RedirectResponse("/login?next=" + quote(path), status_code=303)
        request.state.user = user
    resp = await call_next(request)
    if not path.startswith(("/s/",)):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if resp.headers.get("content-type", "").startswith("text/html"):
            resp.headers.setdefault("X-Frame-Options", "DENY")
            resp.headers.setdefault("Content-Security-Policy",
                                    "default-src 'self'; img-src * data:; style-src 'self' 'unsafe-inline'; "
                                    "script-src 'self'; frame-ancestors 'none'; form-action 'self'")
    return resp


def base_url(request: Request):
    if config.BASE_URL:
        return config.BASE_URL
    return f"{request.url.scheme}://{request.headers.get('host') or request.url.netloc}"


def page(request, name, **ctx):
    ctx.update(request=request, user=request.state.user, auth_on=config.AUTH, flash=request.query_params.get("msg"),
               watching=sum(1 for s in manager.info() if s["viewers"]))
    return templates.TemplateResponse(request, name, ctx)


def back(url, msg=None):
    if msg:
        url, hash_, frag = url.partition("#")
        url += ("&" if "?" in url else "?") + "msg=" + quote(msg) + hash_ + frag
    return RedirectResponse(url, status_code=303)


def _safe_next(n):
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"


# ---------------------------------------------------------------- login

@app.get("/health")
def health():
    return {"ok": True, "version": config.VERSION}


@app.get("/setup", response_class=HTMLResponse)
def setup_form(request: Request):
    if not config.AUTH or auth.has_user():
        return back("/login")
    return page(request, "setup.html", error=None)


@app.post("/setup")
def setup_save(request: Request, username: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    if not config.AUTH or auth.has_user():
        return back("/login")
    err = None
    if len(username.strip()) < 3:
        err = "Pick a username of 3 or more characters."
    elif len(password) < 10:
        err = "Use a password of 10 or more characters."
    elif password != password2:
        err = "The two passwords don't match."
    if err:
        return page(request, "setup.html", error=err)
    auth.set_password(username.strip(), password)
    return back("/login", "Account created. Sign in.")


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/"):
    if not config.AUTH:
        return back("/")
    if not auth.has_user():
        return back("/setup")
    return page(request, "login.html", error=None, next=_safe_next(next))


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
    try:
        token = auth.check(username.strip(), password, auth.client_ip(request))
    except ValueError as e:
        return page(request, "login.html", error=str(e), next=_safe_next(next))
    r = back(_safe_next(next))
    r.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                 secure=request.url.scheme == "https")
    return r


# ---------------------------------------------------------------- settings

SETTING_INFO = [
    # (section, name, label, help, unit)
    ("Addresses", "BASE_URL", "Tunerkit's address for other servers",
     "The address Plex, Jellyfin and players use to reach Tunerkit, like http://192.168.1.10:8795. Leave empty to use "
     "whatever address each request came in on (fine unless a reverse proxy changes it).", ""),
    ("Addresses", "TRUSTED_PROXIES", "Trusted reverse proxies",
     "IP addresses or ranges of reverse proxies in front of Tunerkit, comma separated (like 172.16.0.0/12). Only these "
     "may tell Tunerkit the visitor's real address. Leave empty if you don't use one.", ""),
    ("Streams", "FIRST_BYTE_TIMEOUT", "Wait for a stream to start",
     "How long to wait for a stream's first data before trying the channel's next stream.", "seconds"),
    ("Streams", "LINGER", "Keep a channel open after the last viewer leaves",
     "Makes flicking back to a channel quicker. Some providers count an open stream as a connection in use.", "seconds"),
    ("Streams", "USER_AGENT", "User agent",
     "How Tunerkit names itself to providers. Some providers only accept certain players.", ""),
    ("TV guide", "EPG_DAYS", "Days of guide to keep and send", "How far ahead the guide goes, 1 to 14 days.", "days"),
    ("TV guide", "EPG_DEFAULT_TZ", "Time zone for guide data without one",
     "Used only for guide files whose times have no time zone. Like Europe/London, America/Toronto or UTC.", ""),
    ("Recordings", "REC_BEFORE", "Start recordings early", "Recordings start this long before the guide's start time.", "seconds"),
    ("Recordings", "REC_AFTER", "Keep recording after the end",
     "Recordings run this long past the guide's end time, for programmes that overrun.", "seconds"),
]


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, err: str = "", bad: str = ""):
    with db.conn() as c:
        saved = {r["key"][4:]: r["value"] for r in c.execute("SELECT key, value FROM settings WHERE key LIKE 'cfg.%'")}
        merge = catalog.db_setting(c, "auto_merge", "1") == "1"
    rows = [dict(section=sec, name=n, label=lab, help=h, unit=u, value=config.show(n),
                 default=config.show(n, config.ENV_DEFAULTS[n]), changed=n in saved) for sec, n, lab, h, u in SETTING_INFO]
    bdir = config.DATA / "backups"
    backups = sorted(bdir.glob("tunerkit-*.db"), reverse=True) if bdir.is_dir() else []
    backups = [dict(name=b.name, size=b.stat().st_size, when=int(b.stat().st_mtime)) for b in backups]
    fixed = [("Login", "On" if config.AUTH else "Off (TK_AUTH=off)"),
             ("Port", str(config.PORT)),
             ("Data folder", str(config.DATA)),
             ("Recordings folder", str(config.RECORDINGS) if config.RECORDINGS else "Off (set TK_RECORDINGS to switch recording on)"),
             ("ffmpeg", config.FFMPEG),
             ("Version", config.VERSION)]
    sections = []
    for r in rows:
        if not sections or sections[-1][0] != r["section"]:
            sections.append((r["section"], []))
        sections[-1][1].append(r)
    return page(request, "settings.html", rows=rows, sections=sections, merge=merge, backups=backups, fixed=fixed, bad=bad,
                username=getattr(request.state, "user", None))


@app.post("/settings")
async def settings_save(request: Request):
    form = await request.form()
    errors, changed = [], 0
    with db.conn() as c:
        for _sec, name, label, _h, _u in SETTING_INFO:
            if name not in form:
                continue
            raw = str(form[name])
            try:
                value = config.parse(name, raw)
            except ValueError as e:
                errors.append((name, f"{label}: {e}"))
                continue
            if config.show(name, value) == config.show(name):
                continue
            if config.show(name, value) == config.show(name, config.ENV_DEFAULTS[name]):
                c.execute("DELETE FROM settings WHERE key=?", (f"cfg.{name}",))
            else:
                c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (f"cfg.{name}", raw.strip()))
            changed += 1
        c.execute("INSERT INTO settings(key,value) VALUES('auto_merge',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  ("1" if form.get("merge") else "0",))
    db.load_config()
    if errors:
        return back(f"/settings?bad={errors[0][0]}", errors[0][1] + (f" ({len(errors) - 1} more to fix)" if len(errors) > 1 else ""))
    return back("/settings", f"Saved {changed} change{'s' if changed != 1 else ''}. They apply straight away." if changed else "Saved.")


@app.post("/settings/reset")
def settings_reset(name: str = Form(...)):
    if name not in config.EDITABLE:
        raise HTTPException(400)
    with db.conn() as c:
        c.execute("DELETE FROM settings WHERE key=?", (f"cfg.{name}",))
    db.load_config()
    return back(f"/settings#s-{name}", "Back to the starting value.")


@app.post("/settings/password")
def settings_password(request: Request, current: str = Form(...), new: str = Form(...), again: str = Form(...)):
    if not config.AUTH:
        return back("/settings#account", "Login is switched off, so there's no password to change.")
    user = getattr(request.state, "user", None)
    if not user:
        return back("/login")
    try:
        auth.check(user, current, auth.client_ip(request))
    except ValueError as e:
        return back("/settings#account", str(e).replace("username or ", ""))
    if len(new) < 10:
        return back("/settings#account", "Use 10 or more characters for the new password.")
    if new != again:
        return back("/settings#account", "The two new passwords don't match.")
    auth.set_password(user, new)          # signs every browser out, this one too
    r = back("/login", "Password changed. Sign in with the new one.")
    r.delete_cookie(auth.COOKIE)
    return r


@app.post("/settings/backup")
async def settings_backup():
    made = await asyncio.to_thread(db.backup, 7, True)
    return back("/settings#backups", f"Backed up to {made.name}." if made else "Backup failed.")


@app.get("/settings/backup/{name}")
def settings_backup_download(name: str):
    import re as _re
    if not _re.fullmatch(r"tunerkit-\d{8}\.db", name):
        raise HTTPException(404)
    f = config.DATA / "backups" / name
    if not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, media_type="application/octet-stream", filename=name)


@app.post("/logout")
def logout(request: Request):
    auth.logout(request.cookies.get(auth.COOKIE))
    r = back("/login")
    r.delete_cookie(auth.COOKIE)
    return r


# ---------------------------------------------------------------- dashboard

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with db.conn() as c:
        stats = {
            "sources": c.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
            "streams": c.execute("SELECT COUNT(*) FROM streams").fetchone()[0],
            "channels": c.execute("SELECT COUNT(*) FROM channels").fetchone()[0],
            "enabled": c.execute("SELECT COUNT(*) FROM channels WHERE enabled=1").fetchone()[0],
            "noguide": c.execute("SELECT COUNT(*) FROM channels WHERE enabled=1 AND epg_xml_id IS NULL").fetchone()[0],
            "epg": c.execute("SELECT COUNT(*) FROM epg_sources").fetchone()[0],
        }
        nostreams = c.execute("""SELECT id, name, number FROM channels ch WHERE enabled=1 AND NOT EXISTS
                                 (SELECT 1 FROM channel_streams cs WHERE cs.channel_id=ch.id) ORDER BY name LIMIT 50""").fetchall()
        failing = c.execute("""SELECT s.name, s.fails, s.last_fail, src.name AS source FROM streams s JOIN sources src ON src.id=s.source_id
                               WHERE s.fails>0 ORDER BY s.last_fail DESC LIMIT 15""").fetchall()
        sources = c.execute("SELECT * FROM sources ORDER BY name").fetchall()
        epgs = c.execute("SELECT * FROM epg_sources ORDER BY name").fetchall()
        profiles = c.execute("SELECT * FROM profiles ORDER BY name").fetchall()
    return page(request, "dashboard.html", stats=stats, nostreams=nostreams, failing=failing, sources=sources,
                epgs=epgs, profiles=profiles, sessions=manager.info(), job_log=list(job_log),
                running=running.get("job"), queued=len(queued), base=base_url(request))


@app.get("/api/sessions")
def api_sessions():
    return {"sessions": manager.info(), "running": running.get("job"), "queued": len(queued)}


# ---------------------------------------------------------------- sources

@app.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request):
    with db.conn() as c:
        rows = c.execute("SELECT * FROM sources ORDER BY name").fetchall()
        merge = catalog.db_setting(c, "auto_merge", "1") == "1"
    in_use = {r["id"]: manager.in_use(r["id"]) for r in rows}
    return page(request, "sources.html", sources=rows, merge=merge, in_use=in_use, queued=queued)


def _int(v, default=0, lo=0, hi=100000):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


@app.post("/sources/add")
def source_add(name: str = Form(...), kind: str = Form(...), url: str = Form(""), username: str = Form(""),
               password: str = Form(""), max_streams: str = Form("0"), refresh_hours: str = Form("24"),
               add_guide: str = Form("")):
    if kind not in ("m3u", "xtream"):
        raise HTTPException(400, "bad kind")
    if not url.strip():
        return back("/sources", "Enter a playlist URL/file or an Xtream server address.")
    if kind == "xtream" and not (username and password):
        return back("/sources", "Xtream needs a username and password.")
    with db.conn() as c:
        sid = c.execute("""INSERT INTO sources(name, kind, url, username, password, max_streams, refresh_hours)
                           VALUES(?,?,?,?,?,?,?)""",
                        (name.strip() or "Source", kind, url.strip(), username.strip(), password,
                         _int(max_streams), _int(refresh_hours, 24, 0, 720))).lastrowid
        eid = None
        if kind == "xtream" and add_guide:
            eid = c.execute("INSERT INTO epg_sources(name, url, refresh_hours) VALUES(?,?,?)",
                            (f"{name.strip() or 'Source'} guide", xtream.guide_url(url, username.strip(), password),
                             _int(refresh_hours, 24, 0, 720))).lastrowid
    enqueue("source", sid)
    if eid:
        enqueue("epg", eid)
    return back("/sources", "Source added. Loading its channels in the background.")


@app.post("/sources/{sid}/edit")
def source_edit(sid: int, name: str = Form(...), url: str = Form(""), username: str = Form(""), password: str = Form(""),
                max_streams: str = Form("0"), refresh_hours: str = Form("24"), enabled: str = Form("")):
    with db.conn() as c:
        src = c.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        if not src:
            raise HTTPException(404)
        c.execute("""UPDATE sources SET name=?, url=?, username=?, password=?, max_streams=?, refresh_hours=?, enabled=?
                     WHERE id=?""",
                  (name.strip() or src["name"], url.strip() or src["url"], username.strip() or src["username"],
                   password or src["password"], _int(max_streams), _int(refresh_hours, 24, 0, 720),
                   1 if enabled else 0, sid))
    return back("/sources", "Saved.")


@app.post("/sources/{sid}/refresh")
def source_refresh(sid: int):
    enqueue("source", sid)
    return back("/sources", "Refresh queued.")


@app.post("/sources/{sid}/delete")
def source_delete(sid: int):
    with db.conn() as c:
        c.execute("DELETE FROM sources WHERE id=?", (sid,))
        c.execute("DELETE FROM channels WHERE enabled=0 AND NOT EXISTS (SELECT 1 FROM channel_streams cs WHERE cs.channel_id=channels.id)")
    return back("/sources", "Source deleted. Switched-on channels that used it are kept (with no streams) so you can re-link them.")


@app.post("/sources/merge")
def source_merge(merge: str = Form("")):
    db.set_setting("auto_merge", "1" if merge else "0")
    return back("/sources", "Saved.")


@app.post("/streams/manual")
def stream_manual(name: str = Form(...), url: str = Form(...), group: str = Form("")):
    if not url.strip():
        return back("/sources", "Enter the stream URL.")
    cid = catalog.add_manual_stream(name.strip() or url.strip(), url.strip(), group.strip())
    return back(f"/channels/{cid}", "Stream added as a channel and switched on.")


# ---------------------------------------------------------------- guide sources

@app.get("/epg", response_class=HTMLResponse)
def epg_page(request: Request):
    with db.conn() as c:
        rows = c.execute("SELECT * FROM epg_sources ORDER BY name").fetchall()
    return page(request, "epg.html", epgs=rows, queued=queued)


@app.post("/epg/add")
def epg_add(name: str = Form(...), url: str = Form(...), refresh_hours: str = Form("24")):
    if not url.strip():
        return back("/epg", "Enter the guide URL or file.")
    with db.conn() as c:
        eid = c.execute("INSERT INTO epg_sources(name, url, refresh_hours) VALUES(?,?,?)",
                        (name.strip() or "Guide", url.strip(), _int(refresh_hours, 24, 0, 720))).lastrowid
    enqueue("epg", eid)
    return back("/epg", "Guide added. Loading it in the background.")


@app.post("/epg/{eid}/edit")
def epg_edit(eid: int, name: str = Form(...), url: str = Form(""), refresh_hours: str = Form("24"), enabled: str = Form("")):
    with db.conn() as c:
        e = c.execute("SELECT * FROM epg_sources WHERE id=?", (eid,)).fetchone()
        if not e:
            raise HTTPException(404)
        c.execute("UPDATE epg_sources SET name=?, url=?, refresh_hours=?, enabled=? WHERE id=?",
                  (name.strip() or e["name"], url.strip() or e["url"], _int(refresh_hours, 24, 0, 720), 1 if enabled else 0, eid))
    return back("/epg", "Saved.")


@app.post("/epg/{eid}/refresh")
def epg_refresh(eid: int):
    enqueue("epg", eid)
    return back("/epg", "Refresh queued.")


@app.post("/epg/{eid}/delete")
def epg_delete(eid: int):
    with db.conn() as c:
        c.execute("UPDATE channels SET epg_source_id=NULL, epg_xml_id=NULL, epg_manual=0 WHERE epg_source_id=?", (eid,))
        c.execute("DELETE FROM epg_sources WHERE id=?", (eid,))
    enqueue("automap", 0)
    return back("/epg", "Guide deleted.")


@app.post("/epg/automap")
def epg_automap():
    enqueue("automap", 0)
    return back("/epg", "Matching channels to the guide in the background.")


# ---------------------------------------------------------------- channels

PAGE_SIZE = 100


@app.get("/channels", response_class=HTMLResponse)
def channels_page(request: Request, q: str = "", group: str = "", state: str = "all", page_no: int = 1):
    where, args = [], []
    if q.strip():
        where.append("ch.name LIKE ?")
        args.append(f"%{q.strip()}%")
    if group:
        where.append("ch.group_title=?")
        args.append(group)
    if state == "on":
        where.append("ch.enabled=1")
    elif state == "off":
        where.append("ch.enabled=0")
    elif state == "noguide":
        where.append("ch.enabled=1 AND ch.epg_xml_id IS NULL")
    elif state == "nostreams":
        where.append("NOT EXISTS (SELECT 1 FROM channel_streams x WHERE x.channel_id=ch.id)")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    with db.conn() as c:
        total = c.execute(f"SELECT COUNT(*) FROM channels ch {w}", args).fetchone()[0]
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page_no = max(1, min(page_no, pages))
        rows = c.execute(f"""SELECT ch.*, (SELECT COUNT(*) FROM channel_streams x WHERE x.channel_id=ch.id) AS nstreams,
                                    e.display_name AS guide_name
                             FROM channels ch LEFT JOIN epg_channels e ON e.source_id=ch.epg_source_id AND e.xml_id=ch.epg_xml_id
                             {w} ORDER BY ch.enabled DESC, ch.number IS NULL, ch.number, ch.name COLLATE NOCASE
                             LIMIT ? OFFSET ?""", args + [PAGE_SIZE, (page_no - 1) * PAGE_SIZE]).fetchall()
        groups = c.execute("""SELECT group_title, COUNT(*) AS n, SUM(enabled) AS on_n FROM channels
                              GROUP BY group_title ORDER BY on_n=0, group_title COLLATE NOCASE""").fetchall()
    return page(request, "channels.html", rows=rows, groups=groups, q=q, group=group, state=state,
                page_no=page_no, pages=pages, total=total)


def _back_to_list(request: Request, msg):
    ref = request.headers.get("referer") or "/channels"
    p = urlparse(ref)
    url = p.path + ("?" + "&".join(x for x in p.query.split("&") if x and not x.startswith("msg=")) if p.query else "")
    return back(_safe_next(url if url.startswith("/channels") else "/channels"), msg)


@app.post("/channels/bulk")
async def channels_bulk(request: Request):
    form = await request.form()
    ids = [int(i) for i in form.getlist("ids") if str(i).isdigit()]
    action = form.get("action")
    if not ids:
        return _back_to_list(request, "Tick some channels first.")
    marks = ",".join("?" * len(ids))
    with db.conn() as c:
        if action in ("enable", "disable"):
            c.execute(f"UPDATE channels SET enabled=? WHERE id IN ({marks})", [1 if action == "enable" else 0] + ids)
        elif action == "delete":
            c.execute(f"DELETE FROM channels WHERE id IN ({marks})", ids)
        else:
            raise HTTPException(400, "bad action")
    if action == "enable":
        enqueue("automap", 0)
    return _back_to_list(request, f"{len(ids)} channels updated.")


@app.post("/channels/group")
def channels_group(request: Request, group: str = Form(...), action: str = Form(...), start: str = Form("")):
    with db.conn() as c:
        if action in ("enable", "disable"):
            n = c.execute("UPDATE channels SET enabled=? WHERE group_title=?", (1 if action == "enable" else 0, group)).rowcount
            msg = f"{n} channels in '{group}' switched {'on' if action == 'enable' else 'off'}."
        elif action == "number":
            first = _int(start, 0, 0, 10**7)
            if not first:
                return _back_to_list(request, "Enter the first number.")
            rows = c.execute("SELECT id FROM channels WHERE group_title=? AND enabled=1 ORDER BY number IS NULL, number, name COLLATE NOCASE",
                             (group,)).fetchall()
            c.executemany("UPDATE channels SET number=? WHERE id=?", [(first + i, r["id"]) for i, r in enumerate(rows)])
            msg = f"Numbered {len(rows)} switched-on channels from {first}."
        else:
            raise HTTPException(400, "bad action")
    if action == "enable":
        enqueue("automap", 0)
    return _back_to_list(request, msg)


def _channel(c, cid):
    ch = c.execute("""SELECT ch.*, e.display_name AS guide_name, es.name AS guide_source FROM channels ch
                      LEFT JOIN epg_channels e ON e.source_id=ch.epg_source_id AND e.xml_id=ch.epg_xml_id
                      LEFT JOIN epg_sources es ON es.id=ch.epg_source_id WHERE ch.id=?""", (cid,)).fetchone()
    if not ch:
        raise HTTPException(404, "no such channel")
    return ch


@app.get("/channels/{cid}", response_class=HTMLResponse)
def channel_page(request: Request, cid: int, sq: str = "", eq: str = ""):
    now = int(time.time())
    with db.conn() as c:
        ch = _channel(c, cid)
        streams = c.execute("""SELECT s.*, cs.priority, src.name AS source_name FROM channel_streams cs
                               JOIN streams s ON s.id=cs.stream_id JOIN sources src ON src.id=s.source_id
                               WHERE cs.channel_id=? ORDER BY cs.priority, s.id""", (cid,)).fetchall()
        stream_hits = c.execute("""SELECT s.id, s.name, s.group_title, src.name AS source_name FROM streams s
                                   JOIN sources src ON src.id=s.source_id WHERE s.name LIKE ?
                                   AND s.id NOT IN (SELECT stream_id FROM channel_streams WHERE channel_id=?)
                                   ORDER BY s.name LIMIT 30""", (f"%{sq.strip()}%", cid)).fetchall() if sq.strip() else []
        guide_hits = c.execute("""SELECT e.source_id, e.xml_id, e.display_name, es.name AS source_name FROM epg_channels e
                                  JOIN epg_sources es ON es.id=e.source_id WHERE e.display_name LIKE ? OR e.xml_id LIKE ?
                                  ORDER BY e.display_name LIMIT 30""", (f"%{eq.strip()}%", f"%{eq.strip()}%")).fetchall() if eq.strip() else []
        upcoming = c.execute("""SELECT * FROM programmes WHERE source_id=? AND xml_id=? AND stop>? ORDER BY start LIMIT 6""",
                             (ch["epg_source_id"], ch["epg_xml_id"], now)).fetchall() if ch["epg_xml_id"] else []
        groups = [r[0] for r in c.execute("SELECT DISTINCT group_title FROM channels ORDER BY group_title COLLATE NOCASE LIMIT 2000")]
        guide_icon = _guide_icon(c, ch)
    return page(request, "channel.html", ch=ch, streams=streams, stream_hits=stream_hits, guide_hits=guide_hits,
                upcoming=upcoming, sq=sq, eq=eq, groups=groups, now=now, guide_icon=guide_icon)


@app.post("/channels/{cid}")
def channel_save(cid: int, name: str = Form(...), number: str = Form(""), group_title: str = Form(""),
                 enabled: str = Form(""), remux: str = Form("")):
    try:
        num = float(number) if number.strip() else None
        if num is not None and (num <= 0 or not math.isfinite(num)):
            raise ValueError
    except ValueError:
        return back(f"/channels/{cid}", "The channel number must be a positive number like 101 or 5.1.")
    with db.conn() as c:
        old = _channel(c, cid)
        new_name = name.strip() or "Channel"
        c.execute("UPDATE channels SET name=?, number=?, group_title=?, enabled=?, remux=?, name_manual=? WHERE id=?",
                  (new_name, num, group_title.strip(), 1 if enabled else 0, 1 if remux else 0,
                   1 if (old["name_manual"] or new_name != old["name"]) else 0, cid))
    if enabled:
        enqueue("automap", 0)
    return back(f"/channels/{cid}", "Saved.")


# ---------------------------------------------------------------- tidy names

_TIDY_TAGS = None


def _tidy(name):
    """Name without a country prefix or quality tags, keeping UHD/4K (they tell channels apart): 'UK: BBC One FHD' -> 'BBC One'."""
    global _TIDY_TAGS
    import re
    from . import matching
    if _TIDY_TAGS is None:
        _TIDY_TAGS = re.compile(r"(?<![a-z0-9])(?:fhd|hd|sd|hevc|h\.?26[45]|1080[pi]?|720p?|576[pi]?|50 ?fps|60 ?fps|raw|backup|vip|hq|lq)(?![a-z0-9])", re.I)
    t = matching._PREFIX.sub("", name or "")
    t = _TIDY_TAGS.sub(" ", t)
    t = re.sub(r"\(\s*\)|\[\s*\]", " ", t)
    t = " ".join(t.split()).strip(" |:-")
    return t or (name or "").strip()


def _unshout(name):
    """'NORTH SPORT 7' -> 'North Sport 7': long all-capital words get a capital first letter; short ones (BBC, ITV, UK) stay."""
    letters = [ch for ch in name if ch.isalpha()]
    if not letters or not all(ch.isupper() for ch in letters):
        return name
    words = {"SKY", "ONE", "TWO", "NEW", "THE", "AND", "OF", "BIG", "RED", "GOLD", "XTRA", "PLUS", "MAX", "WEST", "EAST",
             "NORTH", "SOUTH", "LIVE", "NEWS", "TRUE", "FOOD", "HOME", "KIDS", "FILM", "GOOD", "GEM", "DAVE",
             "TALK", "ALBA", "LIGA", "CLUB", "WORLD", "GOLF", "MOVIES", "PLAY", "ZONE", "TIME", "LIFE", "STAR", "BLUE"}
    def fix(w):
        core = re.sub(r"[^A-Za-z]", "", w)
        if (len(core) <= 4 or any(ch.isdigit() for ch in w)) and core not in words:
            return w                      # BBC, ITV1, CBS, HBO, UK, TV: abbreviations and brands stay in capitals
        return w[:1] + w[1:].lower()
    return " ".join(fix(w) for w in name.split())


def _looks_untidy(name):
    letters = [ch for ch in name if ch.isalpha()]
    shouting = len(letters) > 5 and all(ch.isupper() for ch in letters) and " " in name.strip()
    return _tidy(name) != name or shouting or "|" in name or ":" in name


def _name_suggestions(c, view=""):
    """Switched-on channels whose name could be tidier: [(row, [(suggestion, why), ...])].
    view '' = names that look untidy; 'guide' = every channel whose guide calls it something else; 'all' = also names already chosen."""
    rows = c.execute(f"""SELECT ch.id, ch.name, ch.number, ch.group_title, ch.logo, ch.name_manual, e.display_name AS guide_name
                         FROM channels ch LEFT JOIN epg_channels e ON e.source_id=ch.epg_source_id AND e.xml_id=ch.epg_xml_id
                         WHERE ch.enabled=1 {'' if view == 'all' else 'AND ch.name_manual=0'}
                         ORDER BY ch.number IS NULL, ch.number, ch.name COLLATE NOCASE""").fetchall()
    taken = {r["name"].lower() for r in rows}
    taken |= {r[0].lower() for r in c.execute("SELECT name FROM channels WHERE enabled=1")}
    out = []
    for r in rows:
        untidy = _looks_untidy(r["name"])
        if view != "guide" and not untidy:
            continue
        sug = []
        cands = [(_tidy(r["name"]), "tags removed"), (_unshout(_tidy(r["name"])), "capitals fixed")] if view != "guide" else []
        if r["guide_name"]:
            g = _tidy(r["guide_name"])
            digits = re.findall(r"\d+", _tidy(r["name"]))
            if all(d in re.findall(r"\d+", g) for d in digits) and "." not in g:   # don't lose "7" in North Sport 7
                cands.append((g, "the guide's name"))
        for cand, why in cands:
            cand = (cand or "").strip()
            if (cand and cand != r["name"] and (cand.lower() == r["name"].lower() or cand.lower() not in taken)
                    and cand not in [x for x, _ in sug] and not cand.isdigit()):
                sug.append((cand, why))
        if sug:
            out.append((r, sug))
    return out


@app.get("/names", response_class=HTMLResponse)
def names_page(request: Request, show: str = ""):
    show = show if show in ("guide", "all") else ""
    with db.conn() as c:
        rows = _name_suggestions(c, show)
        kept = c.execute("SELECT COUNT(*) FROM channels WHERE enabled=1 AND name_manual=1").fetchone()[0]
    return page(request, "names.html", rows=rows, show=show, kept=kept)


@app.post("/names")
async def names_apply(request: Request):
    form = await request.form()
    renamed = kept = 0
    with db.conn() as c:
        for k, v in form.multi_items():
            if not k.startswith("n_"):
                continue
            try:
                cid = int(k[2:])
            except ValueError:
                continue
            v = str(v).strip()
            if v == "__keep__":
                kept += c.execute("UPDATE channels SET name_manual=1 WHERE id=?", (cid,)).rowcount
            elif v and v != "__skip__":
                renamed += c.execute("UPDATE channels SET name=?, name_manual=1 WHERE id=?", (v[:200], cid)).rowcount
    msg = f"Renamed {renamed} channel{'s' if renamed != 1 else ''}." + (f" Kept {kept} name{'s' if kept != 1 else ''} as they are." if kept else "")
    return back("/names", msg)


# ---------------------------------------------------------------- logos

LOGO_TYPES = {b"\x89PNG\r\n\x1a\n": "png", b"\xff\xd8\xff": "jpg", b"GIF87a": "gif", b"GIF89a": "gif"}
LOGO_MAX = 2 * 1024 * 1024
LOGO_MIME = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def _logo_kind(head: bytes):
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    for magic, kind in LOGO_TYPES.items():
        if head.startswith(magic):
            return kind
    return None


def _drop_uploaded(logo):
    """Delete a logo file Tunerkit stored itself (/l/<file>) once nothing uses it."""
    if not (logo or "").startswith("/l/"):
        return
    with db.conn() as c:
        if c.execute("SELECT 1 FROM channels WHERE logo=?", (logo,)).fetchone():
            return
    f = (config.DATA / "logos") / logo[3:]
    if f.parent == (config.DATA / "logos"):
        f.unlink(missing_ok=True)


def _guide_icon(c, ch):
    if not ch["epg_xml_id"]:
        return ""
    r = c.execute("SELECT icon FROM epg_channels WHERE source_id=? AND xml_id=?", (ch["epg_source_id"], ch["epg_xml_id"])).fetchone()
    return (r["icon"] or "") if r else ""


@app.get("/l/{name}")
def logo_file(name: str):
    import re as _re
    if not _re.fullmatch(r"[A-Za-z0-9_-]{1,64}\.(png|jpg|gif|webp)", name):
        raise HTTPException(404)
    f = (config.DATA / "logos") / name
    if not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, media_type=LOGO_MIME[name.rsplit(".", 1)[1]],
                        headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})


@app.get("/logos", response_class=HTMLResponse)
def logos_page(request: Request, show: str = "missing", q: str = "", group: str = "", page_no: int = 1):
    per = 60
    where, args = ["ch.enabled=1"], []
    if show == "missing":
        where.append("coalesce(ch.logo,'')=''")
    if q.strip():
        where.append("ch.name LIKE ?"); args.append(f"%{q.strip()}%")
    if group:
        where.append("ch.group_title=?"); args.append(group)
    w = " AND ".join(where)
    with db.conn() as c:
        total = c.execute(f"SELECT COUNT(*) FROM channels ch WHERE {w}", args).fetchone()[0]
        page_no = max(1, min(page_no, (total + per - 1) // per or 1))
        rows = c.execute(f"""SELECT ch.id, ch.name, ch.number, ch.logo, ch.group_title, e.icon AS guide_icon FROM channels ch
                             LEFT JOIN epg_channels e ON e.source_id=ch.epg_source_id AND e.xml_id=ch.epg_xml_id
                             WHERE {w} ORDER BY ch.number IS NULL, ch.number, ch.name COLLATE NOCASE LIMIT ? OFFSET ?""",
                         args + [per, (page_no - 1) * per]).fetchall()
        on = c.execute("SELECT COUNT(*) FROM channels WHERE enabled=1").fetchone()[0]
        missing = c.execute("SELECT COUNT(*) FROM channels WHERE enabled=1 AND coalesce(logo,'')=''").fetchone()[0]
        local = c.execute("SELECT COUNT(*) FROM channels WHERE enabled=1 AND logo LIKE '/l/%'").fetchone()[0]
        groups = [r[0] for r in c.execute("""SELECT DISTINCT group_title FROM channels WHERE enabled=1
                                             ORDER BY group_title COLLATE NOCASE""")]
    return page(request, "logos.html", rows=rows, total=total, page_no=page_no, pages=(total + per - 1) // per,
                show=show, q=q, group=group, groups=groups, on=on, missing=missing, local=local)


@app.post("/channels/{cid}/logo")
async def channel_logo(request: Request, cid: int, action: str = Form(...), url: str = Form(""),
                       file: UploadFile | None = File(None), back_to: str = Form("")):
    dest = back_to if back_to.startswith("/") and not back_to.startswith("//") else f"/channels/{cid}#logo"
    with db.conn() as c:
        ch = _channel(c, cid)
        old = ch["logo"] or ""
        if action == "upload":
            if not file or not file.filename:
                return back(dest, "Choose an image file first.")
            data = await file.read(LOGO_MAX + 1)
            if len(data) > LOGO_MAX:
                return back(dest, "That image is over 2 MB. Use a smaller one.")
            kind = _logo_kind(data[:16])
            if not kind:
                return back(dest, "Use a PNG, JPG, GIF or WebP image.")
            (config.DATA / "logos").mkdir(parents=True, exist_ok=True)
            name = f"{cid}-{secrets.token_hex(6)}.{kind}"
            ((config.DATA / "logos") / name).write_bytes(data)
            new, msg = f"/l/{name}", "Logo uploaded."
        elif action == "url":
            u = url.strip()
            if not u.lower().startswith(("http://", "https://")):
                return back(dest, "Paste a link that starts with http:// or https://.")
            new, msg = u, "Logo saved."
        elif action == "guide":
            new = _guide_icon(c, ch)
            if not new:
                return back(dest, "The guide has no icon for this channel.")
            msg = "Using the guide's icon."
        elif action == "clear":
            new, msg = "", "Logo removed."
        else:
            raise HTTPException(400)
        c.execute("UPDATE channels SET logo=? WHERE id=?", (new, cid))
    if old != new:
        _drop_uploaded(old)
    return back(dest, msg)


@app.post("/channels/{cid}/streams")
def channel_streams(cid: int, action: str = Form(...), stream_id: int = Form(...)):
    with db.conn() as c:
        ch = _channel(c, cid)
        order = [r["stream_id"] for r in c.execute(
            "SELECT stream_id FROM channel_streams WHERE channel_id=? ORDER BY priority, stream_id", (cid,))]
        msg = "Saved."
        if action == "add":
            if stream_id not in order:
                order.append(stream_id)
        elif action == "remove":
            order = [s for s in order if s != stream_id]
        elif action in ("up", "down") and stream_id in order:
            i = order.index(stream_id)
            j = i - 1 if action == "up" else i + 1
            if 0 <= j < len(order):
                order[i], order[j] = order[j], order[i]
        elif action == "split" and stream_id in order:
            s = c.execute("SELECT * FROM streams WHERE id=?", (stream_id,)).fetchone()
            order = [x for x in order if x != stream_id]
            from . import matching
            new = c.execute("""INSERT INTO channels(name, match_key, group_title, logo, tvg_id, enabled, created)
                               VALUES(?,?,?,?,?,?,?)""",
                            (matching.clean_name(s["name"]) + " (split)", matching.key(s["name"]) + " split", s["group_title"],
                             s["logo"], s["tvg_id"], ch["enabled"], int(time.time()))).lastrowid
            c.execute("DELETE FROM channel_streams WHERE channel_id=? AND stream_id=?", (cid, stream_id))
            c.execute("INSERT INTO channel_streams(channel_id, stream_id, priority) VALUES(?,?,0)", (new, stream_id))
            msg = f"Stream moved to its own channel (#{new})."
        else:
            raise HTTPException(400, "bad action")
        c.execute("DELETE FROM channel_streams WHERE channel_id=?", (cid,))
        c.executemany("INSERT INTO channel_streams(channel_id, stream_id, priority) VALUES(?,?,?)",
                      [(cid, s, i) for i, s in enumerate(order)])
    return back(f"/channels/{cid}", msg)


@app.post("/channels/{cid}/guide")
def channel_guide(cid: int, action: str = Form(...), source_id: int = Form(0), xml_id: str = Form("")):
    with db.conn() as c:
        _channel(c, cid)
        if action == "set":
            if not c.execute("SELECT 1 FROM epg_channels WHERE source_id=? AND xml_id=?", (source_id, xml_id)).fetchone():
                raise HTTPException(400, "no such guide channel")
            c.execute("UPDATE channels SET epg_source_id=?, epg_xml_id=?, epg_manual=1 WHERE id=?", (source_id, xml_id, cid))
        elif action == "none":
            c.execute("UPDATE channels SET epg_source_id=NULL, epg_xml_id=NULL, epg_manual=1 WHERE id=?", (cid,))
        elif action == "auto":
            c.execute("UPDATE channels SET epg_source_id=NULL, epg_xml_id=NULL, epg_manual=0 WHERE id=?", (cid,))
            catalog.automap(c)
        else:
            raise HTTPException(400, "bad action")
    return back(f"/channels/{cid}", "Guide updated.")


@app.post("/channels/{cid}/delete")
def channel_delete(cid: int):
    with db.conn() as c:
        c.execute("DELETE FROM channels WHERE id=?", (cid,))
    return back("/channels", "Channel deleted. Its streams come back as a new channel only if the source drops and re-adds them.")


# ---------------------------------------------------------------- profiles

@app.get("/profiles", response_class=HTMLResponse)
def profiles_page(request: Request):
    with db.conn() as c:
        rows = c.execute("SELECT * FROM profiles ORDER BY name").fetchall()
        counts = {r["id"]: len(outputs.channels_for(c, r)) for r in rows}
    return page(request, "profiles.html", profiles=rows, counts=counts, base=base_url(request))


@app.post("/profiles/add")
def profile_add(name: str = Form(...), kind: str = Form("generic")):
    if kind not in ("generic", "jellyfin", "emby", "plex"):
        kind = "generic"
    with db.conn() as c:
        pid = c.execute("INSERT INTO profiles(name, kind, token, device_id, audio_aac) VALUES(?,?,?,?,?)",
                        (name.strip() or kind.title(), kind, secrets.token_urlsafe(18),
                         secrets.token_hex(4).upper(), 1 if kind == "plex" else 0)).lastrowid
    return back(f"/profiles/{pid}", "Profile created.")


def _profile(c, pid):
    p = c.execute("SELECT * FROM profiles WHERE id=?", (pid,)).fetchone()
    if not p:
        raise HTTPException(404, "no such profile")
    return p


@app.get("/profiles/{pid}", response_class=HTMLResponse)
def profile_page(request: Request, pid: int):
    with db.conn() as c:
        p = _profile(c, pid)
        chans = outputs.channels_for(c, p)
        chosen = {r[0] for r in c.execute("SELECT group_title FROM profile_groups WHERE profile_id=?", (pid,))}
        groups = c.execute("""SELECT group_title, COUNT(*) AS n FROM channels WHERE enabled=1
                              GROUP BY group_title ORDER BY group_title COLLATE NOCASE""").fetchall()
        hidden = c.execute("""SELECT ch.id, ch.name FROM profile_hidden h JOIN channels ch ON ch.id=h.channel_id
                              WHERE h.profile_id=? ORDER BY ch.name""", (pid,)).fetchall()
    return page(request, "profile.html", p=p, chans=chans, groups=groups, chosen=chosen, hidden=hidden,
                base=base_url(request))


@app.post("/profiles/{pid}")
async def profile_save(request: Request, pid: int):
    form = await request.form()
    with db.conn() as c:
        p = _profile(c, pid)
        kind = form.get("kind") if form.get("kind") in ("generic", "jellyfin", "emby", "plex") else p["kind"]
        c.execute("""UPDATE profiles SET name=?, kind=?, numbering=?, start_number=?, tuner_count=?, dummy_epg=?, all_groups=?,
                     audio_aac=?, in_guide=? WHERE id=?""",
                  ((form.get("name") or "").strip() or p["name"], kind,
                   "sequential" if form.get("numbering") == "sequential" else "channel",
                   _int(form.get("start_number"), 1, 1, 10**6), _int(form.get("tuner_count"), 2, 1, 32),
                   1 if form.get("dummy_epg") else 0, 1 if form.get("all_groups") else 0,
                   1 if form.get("audio_aac") else 0, 1 if form.get("in_guide") else 0, pid))
        if form.get("groups_sent"):
            c.execute("DELETE FROM profile_groups WHERE profile_id=?", (pid,))
            c.executemany("INSERT OR IGNORE INTO profile_groups(profile_id, group_title) VALUES(?,?)",
                          [(pid, g) for g in form.getlist("groups")])
    return back(f"/profiles/{pid}", "Saved.")


@app.post("/profiles/{pid}/hide")
def profile_hide(pid: int, channel_id: int = Form(...), hide: str = Form("1")):
    with db.conn() as c:
        _profile(c, pid)
        if hide == "1":
            c.execute("INSERT OR IGNORE INTO profile_hidden(profile_id, channel_id) VALUES(?,?)", (pid, channel_id))
        else:
            c.execute("DELETE FROM profile_hidden WHERE profile_id=? AND channel_id=?", (pid, channel_id))
    return back(f"/profiles/{pid}", "Saved.")


@app.post("/profiles/{pid}/token")
def profile_token(pid: int):
    with db.conn() as c:
        _profile(c, pid)
        c.execute("UPDATE profiles SET token=? WHERE id=?", (secrets.token_urlsafe(18), pid))
    return back(f"/profiles/{pid}", "New address made. The old one stops working: update it in your media server.")


@app.post("/profiles/{pid}/delete")
def profile_delete(pid: int):
    with db.conn() as c:
        c.execute("DELETE FROM profiles WHERE id=?", (pid,))
    return back("/profiles", "Profile deleted.")


# ---------------------------------------------------------------- guide preview

# ---------------------------------------------------------------- TV guide, favourites, search, recordings

def _user(request):
    return request.state.user or ""


def _back_to(v, default="/guide"):
    return _safe_next(v) if v else default


@app.get("/guide", response_class=HTMLResponse)
def guide_page(request: Request, tab: str = "", t: int = 0, g: str = ""):
    now = int(time.time())
    start, end = tvguide.window(t, now)
    user = _user(request)
    with db.conn() as c:
        tabs = tvguide.lineups(c)
        favs = tvguide.favourite_ids(c, user)
        groups = []
        if tab == "fav":
            chans, cur = tvguide.favourite_channels(c, user), "fav"
        else:
            sel = next((x for x in tabs if str(x["id"]) == tab), tabs[0] if tabs else None)
            chans, cur = (outputs.channels_for(c, sel["profile"]) if sel else []), (str(sel["id"]) if sel else "")
        groups = tvguide.groups(chans) if cur != "fav" else []
        g = g if g in groups else ""
        if g:
            chans = [ch for ch in chans if (ch["group_title"] or "") == g]
        rows = tvguide.grid(c, chans, start, end)
        booked = {(r[0], r[1]) for r in c.execute(
            "SELECT channel_id, start FROM recordings WHERE status IN ('scheduled','recording') AND stop>?", (start,))}
    marks = [(start + i * tvguide.SLOT, i * 100 / (tvguide.HOURS * 2)) for i in range(tvguide.HOURS * 2)]
    now_pos = (now - start) * 100 / (end - start) if start <= now < end else None
    return page(request, "guide.html", tabs=tabs, cur=cur, groups=groups, g=g, rows=rows, favs=favs, booked=booked, start=start,
                end=end, now=now, now_pos=now_pos, marks=marks, step=2 * 3600, slot=tvguide.SLOT,
                here=str(request.url.path) + ("?" + request.url.query if request.url.query else ""))


@app.post("/guide/fav")
def guide_fav(request: Request, channel_id: int = Form(...), back_to: str = Form("")):
    with db.conn() as c:
        if not c.execute("SELECT 1 FROM channels WHERE id=?", (channel_id,)).fetchone():
            raise HTTPException(404, "no such channel")
        tvguide.toggle_favourite(c, _user(request), channel_id)
    return RedirectResponse(_back_to(back_to), status_code=303)


@app.get("/guide/show", response_class=HTMLResponse)
def guide_show(request: Request, c: int = 0, s: int = 0):
    cid = c
    now = int(time.time())
    with db.conn() as conn:
        ch, p = tvguide.programme(conn, cid, s)
        if not ch or not p:
            raise HTTPException(404, "that programme is no longer in the guide")
        booked = conn.execute("SELECT id, status FROM recordings WHERE channel_id=? AND start=?", (cid, s)).fetchone()
        rule = conn.execute("SELECT id FROM record_rules WHERE channel_id=? AND title=?", (cid, p["title"])).fetchone()
        later = conn.execute("""SELECT start, stop, sub_title, episode FROM programmes WHERE source_id=? AND xml_id=?
                                AND title=? AND start>? ORDER BY start LIMIT 8""",
                             (ch["epg_source_id"], ch["epg_xml_id"], p["title"], p["start"])).fetchall()
        fav = cid in tvguide.favourite_ids(conn, _user(request))
    return page(request, "show.html", ch=ch, prog=p, now=now, booked=booked, rule=rule, later=later, fav=fav,
                rec_on=recorder.enabled())


@app.get("/guide/search", response_class=HTMLResponse)
def guide_search(request: Request, q: str = ""):
    rows = []
    if len(q.strip()) >= 2:
        with db.conn() as c:
            rows = tvguide.search(c, q)
    return page(request, "search.html", q=q, rows=rows, now=int(time.time()))


@app.post("/recordings/add")
def recording_add(channel_id: int = Form(...), start: int = Form(...), series: str = Form(""), back_to: str = Form("")):
    if not recorder.enabled():
        return back(_back_to(back_to), "Recording is switched off: no recordings folder is set up (TK_RECORDINGS).")
    with db.conn() as c:
        ch, p = tvguide.programme(c, channel_id, start)
        if not ch or not p:
            raise HTTPException(404, "that programme is no longer in the guide")
        if p["stop"] <= int(time.time()):
            return back(_back_to(back_to), "That programme has already finished.")
        if series:
            _, n = tvguide.add_rule(c, ch, p["title"])
            booked = tvguide.schedule(c, ch, p)
            msg = f"Recording every '{p['title']}' on {ch['name']}: {n + (1 if booked else 0)} booked so far."
        else:
            msg = "Booked." if tvguide.schedule(c, ch, p) else "That one is already booked."
    return back(_back_to(back_to), msg)


@app.get("/recordings", response_class=HTMLResponse)
def recordings_page(request: Request):
    with db.conn() as c:
        recs = c.execute("""SELECT * FROM recordings ORDER BY CASE status WHEN 'recording' THEN 0 WHEN 'scheduled' THEN 1
                            ELSE 2 END, CASE WHEN status IN ('recording','scheduled') THEN start ELSE -start END
                            LIMIT 500""").fetchall()
        rules = c.execute("""SELECT r.*, ch.name AS channel_name FROM record_rules r JOIN channels ch ON ch.id=r.channel_id
                             ORDER BY r.title""").fetchall()
    return page(request, "recordings.html", recs=recs, rules=rules, now=int(time.time()), rec_on=recorder.enabled(),
                folder=str(config.RECORDINGS or ""))


@app.post("/recordings/{rid}/cancel")
def recording_cancel(rid: int):
    with db.conn() as c:
        if not recorder.cancel(c, rid):
            raise HTTPException(404, "no such recording")
    return back("/recordings", "Stopped.")


@app.post("/recordings/{rid}/delete")
def recording_delete(rid: int, delete_file: str = Form("")):
    with db.conn() as c:
        r = c.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone()
        if not r:
            raise HTTPException(404, "no such recording")
        recorder.cancel(c, rid)
        c.execute("DELETE FROM recordings WHERE id=?", (rid,))
    msg = "Removed from the list."
    if delete_file and r["path"] and config.RECORDINGS:
        f = (config.RECORDINGS / r["path"]).resolve()
        if config.RECORDINGS.resolve() in f.parents and f.is_file():
            f.unlink()
            msg = "Recording and file deleted."
    return back("/recordings", msg)


@app.post("/recordings/rules/{rule_id}/delete")
def rule_delete(rule_id: int):
    with db.conn() as c:
        c.execute("DELETE FROM recordings WHERE rule_id=? AND status='scheduled'", (rule_id,))
        c.execute("DELETE FROM record_rules WHERE id=?", (rule_id,))
    return back("/recordings", "Series recording removed (recordings already made are kept).")


# ---------------------------------------------------------------- outputs (token in the URL, no login)

def _token_profile(token):
    with db.conn() as c:
        p = outputs.profile_by_token(c, token)
    if not p:
        raise HTTPException(404, "unknown address")
    return p


@app.get("/o/{token}/playlist.m3u")
@app.get("/o/{token}/playlist.m3u8")
def out_m3u(request: Request, token: str):
    p = _token_profile(token)
    with db.conn() as c:
        chans = outputs.channels_for(c, p)
    return Response(outputs.m3u(p, chans, base_url(request)), media_type="audio/x-mpegurl")


@app.get("/o/{token}/epg.xml")
def out_epg(request: Request, token: str):
    p = _token_profile(token)
    return StreamingResponse(outputs.xmltv(p["id"], base=base_url(request)), media_type="application/xml")


@app.get("/o/{token}/epg.xml.gz")
def out_epg_gz(request: Request, token: str):
    p = _token_profile(token)
    return StreamingResponse(outputs.gzip_chunks(outputs.xmltv(p["id"], base=base_url(request))), media_type="application/gzip")


def _visible(token, cid):
    """The profile if it may play this channel, else None."""
    with db.conn() as c:
        p = outputs.profile_by_token(c, token)
        if not p:
            return None
        q = """SELECT 1 FROM channels ch WHERE ch.id=:c AND ch.enabled=1
               AND ch.id NOT IN (SELECT channel_id FROM profile_hidden WHERE profile_id=:p)"""
        if not p["all_groups"]:
            q += " AND ch.group_title IN (SELECT group_title FROM profile_groups WHERE profile_id=:p)"
        return p if c.execute(q, {"c": cid, "p": p["id"]}).fetchone() else None


@app.get("/s/{token}/{cid:int}.ts")
@app.get("/s/{token}/{cid:int}")
async def out_stream(request: Request, token: str, cid: int):
    p = await asyncio.to_thread(_visible, token, cid)
    if not p:
        raise HTTPException(404, "unknown channel")
    label = auth.client_ip(request) or "viewer"
    try:
        s, q = await manager.join(cid, label, audio_aac=bool(p["audio_aac"]))
    except NoStream as e:
        return PlainTextResponse(f"Channel unavailable: {e}", status_code=503)
    return StreamingResponse(manager.feed(s, q), media_type="video/mp2t",
                             headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- browser player

def _watch_list(c):
    """Channels to flick through: the TV Guide's channels (all switched-on ones if no output is on the guide)."""
    rows = c.execute("""SELECT ch.id, ch.name, ch.number, ch.logo FROM channels ch WHERE ch.enabled=1
                        AND EXISTS (SELECT 1 FROM channel_streams cs WHERE cs.channel_id=ch.id)
                        ORDER BY ch.number IS NULL, ch.number, ch.name COLLATE NOCASE""").fetchall()
    shown = tvguide.guide_ids(c)
    return [r for r in rows if r["id"] in shown] or rows


@app.get("/watch", response_class=HTMLResponse)
def watch_first(request: Request, to: int = 0):
    if to:
        return RedirectResponse(f"/watch/{to}", status_code=303)
    with db.conn() as c:
        chans = _watch_list(c)
    if not chans:
        return back("/channels", "Switch on a channel with a stream to watch it.")
    return RedirectResponse(f"/watch/{chans[0]['id']}", status_code=303)


@app.get("/watch/{cid:int}", response_class=HTMLResponse)
def watch_page(request: Request, cid: int):
    now = int(time.time())
    with db.conn() as c:
        ch = _channel(c, cid)
        chans = _watch_list(c)
        ids = [r["id"] for r in chans]
        i = ids.index(cid) if cid in ids else -1
        prev_id = ids[i - 1] if ids and i > 0 else (ids[-1] if ids else None)
        next_id = ids[(i + 1) % len(ids)] if ids else None
        shows = c.execute("""SELECT title, start, stop FROM programmes WHERE source_id=? AND xml_id=? AND stop>?
                             ORDER BY start LIMIT 2""", (ch["epg_source_id"], ch["epg_xml_id"], now)).fetchall() \
            if ch["epg_xml_id"] else []
    return page(request, "watch.html", ch=ch, chans=chans, prev_id=prev_id, next_id=next_id, shows=shows, now=now)


@app.get("/watch/{cid:int}/live.mp4")
async def watch_stream(request: Request, cid: int):
    def ok():
        with db.conn() as c:
            return c.execute("SELECT 1 FROM channels WHERE id=?", (cid,)).fetchone() is not None
    if not await asyncio.to_thread(ok):
        raise HTTPException(404, "no such channel")
    label = "browser " + (auth.client_ip(request) or "")
    try:
        s, q = await manager.join(cid, label.strip(), audio_aac=True)
        body = await manager.browser_mp4(s, q)
    except NoStream as e:
        return PlainTextResponse(f"Channel unavailable: {e}", status_code=503)
    return StreamingResponse(body, media_type="video/mp4", headers={"Cache-Control": "no-store"})


@app.get("/hdhr/{token}/")
@app.get("/hdhr/{token}/discover.json")
def hdhr_discover(request: Request, token: str):
    return outputs.discover(_token_profile(token), base_url(request))


@app.get("/hdhr/{token}/lineup.json")
def hdhr_lineup(request: Request, token: str):
    p = _token_profile(token)
    with db.conn() as c:
        chans = outputs.channels_for(c, p)
    return outputs.lineup(p, chans, base_url(request))


@app.get("/hdhr/{token}/lineup_status.json")
def hdhr_status(token: str):
    _token_profile(token)
    return outputs.LINEUP_STATUS


@app.get("/hdhr/{token}/device.xml")
def hdhr_device(request: Request, token: str):
    return Response(outputs.device_xml(_token_profile(token), base_url(request)), media_type="application/xml")


@app.post("/hdhr/{token}/lineup.post")
def hdhr_lineup_post(token: str):
    _token_profile(token)
    return Response(status_code=200)
