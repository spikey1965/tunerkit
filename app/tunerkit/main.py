"""Tunerkit web app: management UI, outputs for media servers, stream proxy, refresh scheduler."""
import asyncio
import collections
import html
import json
import logging
import math
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from starlette.concurrency import iterate_in_threadpool
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import audio, auth, catalog, catchup, discovery, config, db, downloads, guides, help as helptext, lineups, mediaservers, notify, suggestions, outputs, recorder, transcode, tvguide, vod, xtream_out
from .parsers import xtream
from .proxy import NoStream, manager
from .redact import redact

log = logging.getLogger("tunerkit")


class _CutReads(logging.Filter):
    """A film read Tunerkit cuts on purpose (the Plex share handing its connection to a newer read, or a reader that
    went quiet) ends before the Content-Length it promised. The server then logs a full traceback for each one,
    hundreds a day. They're expected, so they're counted and the scheduler logs one line an hour instead."""
    count = 0

    def filter(self, record):
        e = record.exc_info[1] if record.exc_info else None
        while e is not None:
            if type(e).__name__ == "LocalProtocolError" and "Too little data for declared Content-Length" in str(e):
                _CutReads.count += 1
                return False
            e = e.__cause__ or e.__context__
        return True


logging.getLogger("uvicorn.error").addFilter(_CutReads())


class _HideAppPasswords(logging.Filter):
    """Xtream apps put the app password in the address (/live/<user>/<password>/12.ts, ?password=...).
    Mask it in every log line and traceback, in case a log is pasted into a bug report."""
    PATH = re.compile(r"(/(?:live|movie|series|timeshift)/[^/\s]+/)[^/\s]+(/)")
    QUERY = re.compile(r"(?i)(\bpassword=)[^&\s'\"]+")

    def mask(self, text):
        return self.QUERY.sub(r"\1***", self.PATH.sub(r"\1***\2", text))

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = self.mask(msg)
        if clean != msg:
            record.msg, record.args = clean, None
        if record.exc_info and not record.exc_text:
            record.exc_text = self.mask(logging.Formatter().formatException(record.exc_info))
        elif record.exc_text:
            record.exc_text = self.mask(record.exc_text)
        return True


def _mask_all_logs():
    """Logger filters don't reach child loggers (tunerkit.proxy...), so put the mask on every handler too."""
    f = _HideAppPasswords()
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "tunerkit"):
        lg = logging.getLogger(name)
        lg.addFilter(f)
        for h in lg.handlers:
            if not any(isinstance(x, _HideAppPasswords) for x in h.filters):
                h.addFilter(f)
    if logging.lastResort is not None and not any(isinstance(x, _HideAppPasswords) for x in logging.lastResort.filters):
        logging.lastResort.addFilter(f)


_mask_all_logs()
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals["version"] = config.VERSION
templates.env.globals["tip"] = helptext.tip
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
templates.env.globals["expiry"] = lambda info: catalog.expiry(info)
templates.env.globals["clock_now"] = lambda: int(time.time())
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
        queued.discard((kind, item_id))      # asked again while it runs: it runs again afterwards
        running["job"] = (kind, item_id)
        if kind == "vodlib" and _plex_state["sig"] is None and vod.share_on():
            try:
                _plex_state["sig"] = await asyncio.to_thread(vod.share_signature)   # what Plex has seen so far
            except Exception:
                pass
        try:
            fn = {"source": catalog.refresh_source, "epg": catalog.refresh_epg,
                  "automap": lambda _: f"{_automap()} channels matched to guide",
                  "vodlib": lambda _: vod.sync_library()}[kind]
            msg = await asyncio.to_thread(fn, item_id)
            job_log.appendleft((time.time(), kind, item_id, True, msg))
            if kind in ("source", "epg"):
                await asyncio.to_thread(notify.forget, f"{kind}-{item_id}")    # works again: the next failure alerts
            if kind == "source" and vod.library_on():
                enqueue("vodlib", 0)          # films or episodes may have come or gone
            if kind == "vodlib":
                await _plex_after_change()
            if kind in ("source", "epg", "automap"):
                asyncio.create_task(warm_guides())    # servers then get the new guide straight away
        except Exception as e:
            job_log.appendleft((time.time(), kind, item_id, False, redact(str(e))[:300]))
            if kind in ("source", "epg"):
                await asyncio.to_thread(_alert_refresh_failed, kind, item_id, redact(str(e))[:300])
        finally:
            running.pop("job", None)


_plex_state = {"sig": None, "task": None, "last": ""}
PLEX_SCAN_DELAY = 45      # rclone keeps a folder listing for 30 s


async def _plex_after_change():
    """When files came or went in the share, ask Plex to rescan (after rclone has seen the change)."""
    if not vod.share_on() or not all(vod.plex_settings()[:2]):
        return
    sig = await asyncio.to_thread(vod.share_signature)
    if _plex_state["sig"] is None:        # first look after a start: remember it, Plex already scans at its own start
        _plex_state["sig"] = sig
        return
    if sig == _plex_state["sig"]:
        return
    _plex_state["sig"] = sig

    async def later():
        await asyncio.sleep(PLEX_SCAN_DELAY)
        try:
            msg = await asyncio.to_thread(vod.plex_scan)
            job_log.appendleft((time.time(), "plexscan", 0, True, msg))
        except Exception as e:
            msg = "Plex rescan failed: " + redact(str(e) or type(e).__name__)[:200]
            job_log.appendleft((time.time(), "plexscan", 0, False, msg))
        _plex_state["last"] = msg
    if _plex_state["task"] and not _plex_state["task"].done():
        _plex_state["task"].cancel()      # one scan after the last change is enough
    _plex_state["task"] = asyncio.create_task(later())


def _automap():
    with db.conn() as c:
        return catalog.automap(c, fuzzy=True)


def _alert_refresh_failed(kind, item_id, err):
    table, what = ("sources", "source") if kind == "source" else ("epg_sources", "guide")
    with db.conn() as c:
        r = c.execute(f"SELECT name FROM {table} WHERE id=?", (item_id,)).fetchone()
    if r:
        notify.send(f"{kind}-{item_id}", kind, f"{r['name']} isn't refreshing",
                    f"The {what} \"{r['name']}\" failed to refresh: {err}. Tunerkit retries every hour.")


_cut_logged = [0.0]


async def scheduler():
    await asyncio.sleep(5)
    while True:
        try:
            for kind, item_id in await asyncio.to_thread(catalog.due_jobs):
                enqueue(kind, item_id)
            await warm_guides()
            await asyncio.to_thread(notify.check_periodic)
            if _CutReads.count and time.time() - _cut_logged[0] > 3600:
                log.info("%d film reads were cut short on purpose (Plex share or idle player) in the last hour", _CutReads.count)
                _CutReads.count, _cut_logged[0] = 0, time.time()
            made = await asyncio.to_thread(db.backup)   # once a day
            if made:
                log.info("database backed up to %s", made)
        except Exception:
            log.exception("scheduler")
        await asyncio.sleep(300)


@asynccontextmanager
async def lifespan(app):
    _mask_all_logs()                     # uvicorn sets its handlers up after import
    db.init()
    db.load_config()
    await manager.start()
    tasks = [asyncio.create_task(worker()), asyncio.create_task(scheduler()), asyncio.create_task(recorder.loop()),
             asyncio.create_task(downloads.loop())]
    disc = await discovery.start()
    yield
    if disc:
        disc.close()
    for t in tasks:
        t.cancel()
    await recorder.stop_all()
    await manager.stop()


app = FastAPI(title="Tunerkit", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

OPEN = ("/o/", "/s/", "/hdhr/", "/static/", "/l/", "/v/", "/vfs/")
OPEN_EXACT = ("/login", "/setup", "/health", "/sw.js", "/manifest.webmanifest", "/streaming/timeshift.php", "/player_api.php", "/get.php", "/xmltv.php", "/panel_api.php")
XTREAM_STREAM = re.compile(r"^/((live/[^/]+/[^/]+|timeshift/[^/]+/[^/]+/\d+/[^/]+)/\d+(\.ts)?"
                           r"|(movie|series)/[^/]+/[^/]+/\d+\.[A-Za-z0-9]{1,5})$")   # Xtream apps: app password in the path


# Viewer accounts: everything is refused except these (deny by default, so a new admin page is safe without changes).
VIEWER_GET = (re.compile(r"^/guide(/show|/search)?$"), re.compile(r"^/watch(/\d+(/audio|/live\.mp4)?)?$"),
              re.compile(r"^/catchup/\d+(/\d+\.mp4)?$"),
              re.compile(r"^/recordings$"), re.compile(r"^/account$"))
VIEWER_POST = (re.compile(r"^/guide/fav$"), re.compile(r"^/recordings/add$"), re.compile(r"^/catchup/\d+/\d+/save$"), re.compile(r"^/recordings/\d+/(cancel|delete)$"),
               re.compile(r"^/recordings/rules/\d+/delete$"), re.compile(r"^/logout$"),
               re.compile(r"^/account/(password|app-password)$"))
VIEWER_VOD = (re.compile(r"^/(films|series)(/\d+)?$"), re.compile(r"^/vod/play/[a-z]+/\d+$"),
              re.compile(r"^/vod/stream/[a-z]+/\d+$"))


def viewer_allowed(method, path, acct):
    rules = VIEWER_POST if method == "POST" else VIEWER_GET + (VIEWER_VOD if acct.get("vod") else ())
    if method not in ("GET", "HEAD", "POST"):
        return False
    return any(r.match(path) for r in rules)


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if request.method == "POST" and not path.startswith("/hdhr/"):
        origin = request.headers.get("origin")
        if origin and origin != "null" and urlparse(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("Cross-site request refused", status_code=403)
    request.state.user = None
    request.state.account = None
    if config.AUTH and not path.startswith(OPEN) and path not in OPEN_EXACT and not XTREAM_STREAM.match(path):
        if not await asyncio.to_thread(auth.has_user):
            return RedirectResponse("/setup", status_code=303)
        acct = await asyncio.to_thread(auth.session_user, request.cookies.get(auth.COOKIE))
        if not acct:
            if path.startswith("/api/"):
                return JSONResponse({"error": "login needed"}, status_code=401)
            return RedirectResponse("/login?next=" + quote(path), status_code=303)
        request.state.user = acct["username"]
        request.state.account = acct
        if acct["role"] != "admin" and not viewer_allowed(request.method, path, acct):
            if request.method == "GET" and path == "/":
                return RedirectResponse("/guide", status_code=303)
            if path.startswith("/api/"):
                return JSONResponse({"error": "not allowed"}, status_code=403)
            return PlainTextResponse("Your account can't open this page. Ask an admin.", status_code=403)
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


def _vod_menu():
    if not vod.enabled():
        return ()
    with db.conn() as c:
        return tuple(k for k in ("film", "series") if c.execute("SELECT 1 FROM vod_titles WHERE kind=? LIMIT 1", (k,)).fetchone())


def page(request, name, **ctx):
    acct = getattr(request.state, "account", None)
    ctx.update(account=acct, is_admin=not acct or acct["role"] == "admin")
    ctx.update(request=request, user=request.state.user, auth_on=config.AUTH, flash=request.query_params.get("msg"),
               watching=sum(1 for s in manager.info() if s["viewers"]) + len(vod.usage.info()), vod_menu=_vod_menu())
    if request.state.user or not config.AUTH:
        path = request.url.path
        ctx.setdefault("page_tips", suggestions.for_page(path) if path != "/" and ctx["is_admin"] else [])
        ctx.setdefault("page_intro", helptext.intro(path) if db.get_setting("intros", "on") != "off" else "")
    return templates.TemplateResponse(request, name, ctx)


def back(url, msg=None):
    suggestions.forget()                     # something changed: work the tips out again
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


# ---------------------------------------------------------------- home screen app (PWA)
# The service worker must be served from / so it covers the whole site; it stores only the offline page.

@app.get("/sw.js")
def service_worker():
    return FileResponse(HERE / "static" / "pwa" / "sw.js", media_type="text/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
def web_manifest():
    return FileResponse(HERE / "static" / "pwa" / "manifest.webmanifest", media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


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
    try:                                            # sign straight in and carry on with Quick setup
        token = auth.check(username.strip(), password, auth.client_ip(request))
    except ValueError:
        return back("/login", "Account created. Sign in.")
    resp = back("/start")
    resp.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                    secure=request.url.scheme == "https")
    return resp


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


# ---------------------------------------------------------------- quick setup (first run, or again from Settings)

START_STEPS = ["IPTV", "TV guide", "Channels", "Media server", "Channel numbers"]
SERVER_KINDS = [("plex", "Plex"), ("jellyfin", "Jellyfin"), ("emby", "Emby"), ("generic", "Other (Channels DVR, VLC, TiviMate...)")]


def _start_state(c):
    src = c.execute("SELECT * FROM sources ORDER BY id DESC LIMIT 1").fetchone()
    loading = bool(src) and (("source", src["id"]) in queued or running.get("job") == ("source", src["id"])
                             or (not src["last_refresh"] and not src["last_error"]))
    return src, loading


@app.get("/start", response_class=HTMLResponse)
def start_page(request: Request, step: int = 1, country: str = "", postcode: str = ""):
    step = max(1, min(step, len(START_STEPS)))
    ctx = {"step": step, "steps": START_STEPS, "base": base_url(request)}
    with db.conn() as c:
        src, loading = _start_state(c)
        ctx.update(src=src, loading=loading)
        if src:
            ctx["n_channels"] = c.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
        if step == 2:
            ctx["guides"] = c.execute("SELECT * FROM epg_sources ORDER BY id").fetchall()
            ctx.update(guide_list=guides.GUIDES, guide_action="/start/guide")
            ctx["epg_busy"] = any(k == "epg" for k, _ in queued) or (running.get("job") or ("",))[0] == "epg"
        if step == 3:
            ctx["groups"] = c.execute("""SELECT coalesce(group_title,'') AS g, COUNT(*) AS n, SUM(enabled) AS on_n,
                                                SUM(epg_xml_id IS NOT NULL) AS guide_n
                                         FROM channels GROUP BY 1 ORDER BY 1 COLLATE NOCASE""").fetchall()
            ctx["on_total"] = sum(g["on_n"] or 0 for g in ctx["groups"])
        if step == 4:
            ctx["profiles"] = c.execute("SELECT * FROM profiles ORDER BY id").fetchall()
            ctx["kinds"] = SERVER_KINDS
            ctx["plex_url"], tok, _ = vod.plex_settings()
            ctx["plex_token_set"] = bool(tok)
        if step == 5:
            ctx["profiles"] = c.execute("SELECT * FROM profiles ORDER BY id").fetchall()
            ctx["plex_ready"] = bool(vod.plex_settings()[1])
            ctx["saved"] = c.execute("SELECT * FROM lineups ORDER BY title").fetchall()
    if step == 5 and ctx["plex_ready"]:
        if not country:
            country, pc = lineups.plex_dvr_area()
            postcode = postcode or pc
        ctx["found"], ctx["err"] = [], ""
        if postcode.strip() or "country" in request.query_params:   # "Find line-ups" pressed; no postcode = the country's example
            try:
                ctx["found"] = lineups.find(country or "gbr", postcode)
                if not ctx["found"]:
                    ctx["err"] = "Plex has no line-ups for that country and postcode."
            except Exception as e:                  # noqa: BLE001
                ctx["err"] = str(e) if isinstance(e, ValueError) else f"Couldn't reach Plex ({type(e).__name__})."
            ctx["used_example"] = "" if postcode.strip() else lineups.example_postcode(country or "gbr")
    ctx.update(country=country or "gbr", postcode=postcode,
               countries=lineups.country_choices() if step == 5 else [])
    return page(request, "start.html", **ctx)


@app.post("/start/source")
def start_source(kind: str = Form(...), url: str = Form(""), server: str = Form(""), username: str = Form(""),
                 password: str = Form(""), max_streams: str = Form("1")):
    if kind == "xtream":
        url = server
        if not (url.strip() and username.strip() and password):
            return back("/start?step=1", "Fill in the server address, username and password.")
    elif kind == "m3u":
        if not url.strip():
            return back("/start?step=1", "Paste your M3U link.")
    else:
        raise HTTPException(400, "bad kind")
    if not url.strip().lower().startswith(("http://", "https://", "/")):   # "provider.tv:8080" -> http://provider.tv:8080
        url = "http://" + url.strip()
    with db.conn() as c:
        sid = c.execute("""INSERT INTO sources(name, kind, url, username, password, max_streams, refresh_hours)
                           VALUES(?,?,?,?,?,?,24)""",
                        ("IPTV" if kind == "m3u" else "Xtream", kind, url.strip(), username.strip(), password,
                         _int(max_streams, 1, 0, 50))).lastrowid
        eid = None
        if kind == "xtream":
            eid = c.execute("INSERT INTO epg_sources(name, url, refresh_hours) VALUES(?,?,24)",
                            ("Xtream guide", xtream.guide_url(url.strip(), username.strip(), password))).lastrowid
    enqueue("source", sid)
    if eid:
        enqueue("epg", eid)
        enqueue("automap", 0)
    return back("/start?step=2", "Loading your channels in the background." +
                (" Your provider's TV guide was added too." if eid else ""))


@app.post("/start/guide")
def start_guide(url: str = Form("")):
    if not url.strip():
        return back("/start?step=2", "Paste the guide (XMLTV) link, or press Skip.")
    with db.conn() as c:
        if c.execute("SELECT 1 FROM epg_sources WHERE url=?", (url.strip(),)).fetchone():
            return back("/start?step=2", "That guide is already added.")
        eid = c.execute("INSERT INTO epg_sources(name, url, refresh_hours) VALUES(?,?,24)",
                        (guides.name_for(url.strip()), url.strip())).lastrowid
    enqueue("epg", eid)
    enqueue("automap", 0)
    return back("/start?step=2", "Guide added. Loading it in the background.")


@app.post("/start/groups")
async def start_groups(request: Request):
    form = await request.form()
    groups = [str(g) for g in form.getlist("g")]
    if not groups:
        return back("/start?step=3", "Tick at least one group, or press Skip.")
    with db.conn() as c:
        n = 0
        for g in groups:
            n += c.execute("UPDATE channels SET enabled=1 WHERE coalesce(group_title,'')=? AND enabled=0", (g,)).rowcount
    enqueue("automap", 0)
    return back("/start?step=4", f"Switched on {n} channels.")


@app.post("/start/server")
def start_server(kind: str = Form(...), name: str = Form(""), plex_url: str = Form(""), plex_token: str = Form("")):
    if kind not in dict(SERVER_KINDS):
        kind = "generic"
    with db.conn() as c:
        pid = c.execute("INSERT INTO profiles(name, kind, token, device_id, audio_aac) VALUES(?,?,?,?,?)",
                        (name.strip() or dict(SERVER_KINDS)[kind].split(" (")[0], kind, secrets.token_urlsafe(18),
                         discovery.make_device_id(secrets.token_bytes(4)), 1 if kind == "plex" else 0)).lastrowid
    if plex_url.strip():
        u = plex_url.strip().rstrip("/")
        db.set_setting("plex_url", u if u.lower().startswith(("http://", "https://")) else "http://" + u)
    if plex_token.strip():
        db.set_setting("plex_token", plex_token.strip())
    return back(f"/start?step=4&made={pid}", "Server added. Its setup steps are below.")


@app.post("/start/lineup")
async def start_lineup(request: Request):
    form = await request.form()
    k = str(form.get("pick", "0"))
    uri, title, country = str(form.get(f"uri_{k}", "")), str(form.get(f"title_{k}", "")), str(form.get("country", ""))
    pid = _int(form.get("pid"), 0)
    if not uri:
        return back("/start?step=5", "Pick a line-up.")
    return await asyncio.to_thread(_start_lineup_load, uri, title, country, pid)


def _start_lineup_load(uri, title, country, pid):
    try:
        lid = lineups.load(uri, title, country)
    except Exception as e:                          # noqa: BLE001
        return back("/start?step=5", str(e) if isinstance(e, ValueError) else f"Couldn't fetch the line-up ({type(e).__name__}).")
    return back(f"/channels/lineups?lineup={lid}&scope={quote(f'p:{pid}' if pid else 'all')}",
                f"Saved {title}. Check the list, then press Renumber ticked channels at the bottom.")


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
    ("Transcoding", "MAX_TRANSCODES", "Transcodes at once",
     "Servers set to 1080p, 720p or 480p have their channels re-encoded. Each channel at each quality counts once, "
     "however many watch it. Re-encoding on the CPU is heavy: start with 1 or 2. 0 switches transcoding off.", ""),
    ("Transcoding", "ENCODER", "Encoder",
     "What does the re-encoding. A graphics chip needs passing in to the container (see the README).", ""),
    ("Recordings", "REC_BEFORE", "Start recordings early", "Recordings start this long before the guide's start time.", "seconds"),
    ("Recordings", "REC_AFTER", "Keep recording after the end",
     "Recordings run this long past the guide's end time, for programmes that overrun.", "seconds"),
]


def _encoder_note(k):
    if k == "cpu":
        return ""
    if k not in transcode.found():
        return " (not in this ffmpeg)"
    if k == config.ENCODER:                       # only the chosen one is tried (it takes a second or two)
        ok, why = transcode.works(k)
        return " (working)" if ok else f" (not working here, using the CPU: {why})"
    return ""


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, err: str = "", bad: str = "", new_app=None):
    if not isinstance(new_app, dict):
        new_app = None                         # only set when this page is drawn straight from a POST, never from the URL
    with db.conn() as c:
        profiles = c.execute("SELECT id, name FROM profiles ORDER BY id").fetchall()
        saved = {r["key"][4:]: r["value"] for r in c.execute("SELECT key, value FROM settings WHERE key LIKE 'cfg.%'")}
        merge = catalog.db_setting(c, "auto_merge", "1") == "1"
        vod_on = vod.enabled(c)
        vod_counts = dict(c.execute("SELECT kind, COUNT(*) FROM vod_titles GROUP BY kind").fetchall())
        vod_lib = c.execute("SELECT COUNT(*) FROM vod_titles WHERE in_library=1").fetchone()[0]
    rows = [dict(section=sec, name=n, label=lab, help=h, unit=u, value=config.show(n),
                 default=config.show(n, config.ENV_DEFAULTS[n]), changed=n in saved,
                 choices=[(k, transcode.ENCODER_NAMES[k] + _encoder_note(k)) for k in transcode.ENCODERS]
                 if n == "ENCODER" else None) for sec, n, lab, h, u in SETTING_INFO]
    bdir = config.DATA / "backups"
    backups = sorted(bdir.glob("tunerkit-*.db"), reverse=True) if bdir.is_dir() else []
    backups = [dict(name=b.name, size=b.stat().st_size, when=int(b.stat().st_mtime)) for b in backups]
    fixed = [("Login", "On" if config.AUTH else "Off (TK_AUTH=off)"),
             ("Port", str(config.PORT)),
             ("Data folder", str(config.DATA)),
             ("Recordings folder", str(config.RECORDINGS) if config.RECORDINGS else "Off (set TK_RECORDINGS to switch recording on)"),
             ("Films and series library", str(config.VOD_LIBRARY) if config.VOD_LIBRARY
              else "Off (set TK_VOD_LIBRARY to a folder Jellyfin or Emby can read)"),
             *([("Network discovery (experimental)", "On (UDP 65001)")] if config.DISCOVERY else []),
             ("ffmpeg", config.FFMPEG),
             ("Version", config.VERSION)]
    sections = []
    for r in rows:
        if not sections or sections[-1][0] != r["section"]:
            sections.append((r["section"], []))
        sections[-1][1].append(r)
    return page(request, "settings.html", rows=rows, sections=sections, merge=merge, vod_on=vod_on, vod_counts=vod_counts,
                vod_lib=vod_lib, vod_library=bool(config.VOD_LIBRARY), vod_share=vod.share_on(),
                plex_url=vod.plex_settings()[0], plex_token_set=bool(vod.plex_settings()[1]), plex_path=vod.plex_settings()[2],
                plex_last=_plex_state["last"],
                share_url=f"{base_url(request)}/vfs/{vod.token()}/" if vod.share_on() else "", backups=backups, fixed=fixed, bad=bad,
                username=getattr(request.state, "user", None), alerts=notify.settings(),
                accounts=auth.users() if config.AUTH else [], profiles=profiles, new_app=new_app)


# ---------------------------------------------------------------- accounts (admins manage; everyone has /account)

def _profile_or_none(v):
    try:
        pid = int(v)
    except (TypeError, ValueError):
        return None
    with db.conn() as c:
        return pid if c.execute("SELECT 1 FROM profiles WHERE id=?", (pid,)).fetchone() else None


@app.post("/settings/users/add")
def users_add(username: str = Form(...), password: str = Form(...), role: str = Form("viewer"), profile_id: str = Form(""),
              vod_ok: str = Form("", alias="vod")):
    pid = _profile_or_none(profile_id)
    if role == "viewer" and not pid:
        return back("/settings#accounts", "Pick the server whose line-up this viewer gets (add a server first).")
    try:
        auth.add_user(username.strip(), password, role, pid, bool(vod_ok))
    except ValueError as e:
        return back("/settings#accounts", str(e))
    return back("/settings#accounts", f"Account {username.strip()} added.")


@app.post("/settings/users/edit")
def users_edit(username: str = Form(...), role: str = Form(...), profile_id: str = Form(""), vod_ok: str = Form("", alias="vod")):
    pid = _profile_or_none(profile_id)
    if role == "viewer" and not pid:
        return back("/settings#accounts", "A viewer needs a line-up: pick a server.")
    try:
        auth.update_user(username, role, pid, bool(vod_ok))
    except ValueError as e:
        return back("/settings#accounts", str(e))
    return back("/settings#accounts", f"Saved {username}.")


@app.post("/settings/users/password")
def users_password(request: Request, username: str = Form(...), password: str = Form(...)):
    if len(password) < 10:
        return back("/settings#accounts", "Use 10 or more characters.")
    if not auth.user(username):
        raise HTTPException(404, "no such account")
    auth.set_password(username, password)
    if username == _user(request):
        r = back("/login", "Password changed. Sign in with the new one.")
        r.delete_cookie(auth.COOKIE)
        return r
    return back("/settings#accounts", f"New password set for {username}. They've been signed out.")


@app.post("/settings/users/app-password")
def users_app_password(request: Request, username: str = Form(...)):
    try:
        pw = auth.new_app_password(username)
    except ValueError:
        raise HTTPException(404, "no such account")
    return settings_page(request, new_app={"username": username, "password": pw})


@app.post("/settings/users/delete")
def users_delete(request: Request, username: str = Form(...)):
    if username == _user(request):
        return back("/settings#accounts", "You can't delete the account you're signed in with.")
    try:
        auth.delete_user(username)
    except ValueError as e:
        return back("/settings#accounts", str(e))
    return back("/settings#accounts", f"Account {username} deleted.")


def _account_page(request, new_app=None):
    acct = getattr(request.state, "account", None)
    lineup = None
    if acct and acct["profile_id"]:
        with db.conn() as c:
            r = c.execute("SELECT name FROM profiles WHERE id=?", (acct["profile_id"],)).fetchone()
            lineup = r["name"] if r else None
    me = auth.user(_user(request)) if acct else None
    with db.conn() as c:
        vod_app = bool(acct) and _xt_vod_ok(c, acct)
    return page(request, "account.html", acct=acct, me=me, lineup=lineup, server=base_url(request), new_app=new_app,
                vod_app=vod_app)


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
    if not config.AUTH:
        return back("/settings", "Login is switched off (TK_AUTH=off), so there are no accounts.")
    return _account_page(request)


@app.post("/account/password")
def account_password(request: Request, current: str = Form(...), new: str = Form(...), again: str = Form(...)):
    return _change_password(request, current, new, again, "/account")


@app.post("/account/app-password")
def account_app_password(request: Request, clear: str = Form("")):
    user = _user(request)
    if not user:
        return back("/login")
    if clear:
        auth.clear_app_password(user)
        return back("/account", "App password removed: Xtream apps can't sign in with this account now.")
    return _account_page(request, new_app=auth.new_app_password(user))


@app.post("/settings/alerts")
def settings_alerts(kind: str = Form("off"), url: str = Form(""), token: str = Form(""), clear_token: str = Form("")):
    kind = kind if kind in notify.KINDS else "off"
    url = url.strip()[:500]
    if kind != "off" and not url.lower().startswith(("http://", "https://")):
        return back("/settings#alerts", "Not saved: the address must start with http:// or https://.")
    db.set_setting("notify_kind", kind)
    db.set_setting("notify_url", url)
    if clear_token:
        db.set_setting("notify_token", "")
    elif token.strip():
        db.set_setting("notify_token", token.strip()[:300])
    return back("/settings#alerts", "Alerts switched off." if kind == "off" else "Saved. Press Send a test alert to check it.")


@app.post("/settings/alerts/test")
def settings_alerts_test():
    try:
        notify.deliver("Tunerkit test", "Alerts from Tunerkit work.", priority=3)
    except Exception as e:
        msg = str(e)[:200] if isinstance(e, (ValueError, RuntimeError)) else f"couldn't reach it ({type(e).__name__})"
        return back("/settings#alerts", "Test alert not sent: " + msg)
    return back("/settings#alerts", "Test alert sent. Check your phone.")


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
        vod_was = vod.enabled(c)
        c.execute("INSERT INTO settings(key,value) VALUES('vod',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  ("1" if form.get("vod") else "0",))
        refresh = [r[0] for r in c.execute("SELECT id FROM sources WHERE enabled=1 AND kind!='manual'")] \
            if not vod_was and form.get("vod") else []
        share_was = vod.share_on()
        for k in ("plex_url", "plex_share_path"):
            if k in form:
                c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (k, str(form.get(k) or "").strip()))
        if str(form.get("plex_token") or "").strip():          # blank keeps the saved token
            c.execute("INSERT INTO settings(key,value) VALUES('plex_token',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (str(form["plex_token"]).strip(),))
        c.execute("INSERT INTO settings(key,value) VALUES('vod_share',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  ("1" if form.get("vod_share") else "0",))
    if form.get("vod_share") and not share_was:
        enqueue("vodlib", 0)                       # find the file sizes the share needs
    for sid in refresh:                             # switched back on: fetch the films and series again
        enqueue("source", sid)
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
    return _change_password(request, current, new, again, "/account")


def _change_password(request, current, new, again, back_to):
    if not config.AUTH:
        return back(back_to, "Login is switched off, so there's no password to change.")
    user = getattr(request.state, "user", None)
    if not user:
        return back("/login")
    try:
        auth.check(user, current, auth.client_ip(request))
    except ValueError as e:
        return back(back_to, str(e).replace("username or ", ""))
    if len(new) < 10:
        return back(back_to, "Use 10 or more characters for the new password.")
    if new != again:
        return back(back_to, "The two new passwords don't match.")
    auth.set_password(user, new)          # signs every browser out, this one too
    r = back("/login", "Password changed. Sign in with the new one.")
    r.delete_cookie(auth.COOKIE)
    return r


@app.post("/settings/plex-test")
def settings_plex_test():
    try:
        libs = vod.plex_libraries()
    except Exception as e:
        return back("/settings#vod", "Plex: " + redact(str(e) or type(e).__name__)[:200])
    if not libs:
        return back("/settings#vod", f"Plex answered, but none of its libraries uses a folder in {vod.plex_settings()[2]} yet.")
    return back("/settings#vod", "Plex answered. Libraries using the share: " + ", ".join(t for _, t, _ in libs)
                + ". They're rescanned automatically when you add or remove titles.")


@app.post("/settings/plex-scan")
def settings_plex_scan():
    try:
        return back("/settings#vod", vod.plex_scan() + ".")
    except Exception as e:
        return back("/settings#vod", "Plex: " + redact(str(e) or type(e).__name__)[:200])


@app.post("/settings/plex-forget")
def settings_plex_forget():
    db.set_setting("plex_token", "")
    return back("/settings#vod", "Plex token removed.")


@app.post("/sessions/share-stop")
async def share_stop(source_id: int = Form(...), item: str = Form(...)):
    cur = _share.get(source_id)
    if cur and cur["key"] == item:
        await cur["cut"]()
        return back("/", "Stopped that Plex share read. If Plex is still playing it, it reconnects by itself.")
    return back("/", "That read had already finished.")


@app.post("/settings/vod-library")
def settings_vod_library():
    if not vod.library_on():
        return back("/settings#vod", "Switch on the Plex share, or set TK_VOD_LIBRARY in your compose file, first.")
    enqueue("vodlib", 0)
    return back("/settings#vod", "Writing the library in the background. The Dashboard's job list shows when it's done.")


@app.post("/tips/hide")
def tips_hide(tip: str = Form(""), next: str = Form("/")):
    if tip == "intros":
        db.set_setting("intros", "off")
    elif tip:
        suggestions.hide(tip[:60])
    return back(_safe_next(next))


@app.post("/tips/show-all")
def tips_show_all():
    suggestions.show_all()
    return back("/settings#help", "Tips and page intros are back on.")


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
    return page(request, "dashboard.html", dash_tips=suggestions.current(), stats=stats, nostreams=nostreams, failing=failing, sources=sources,
                epgs=epgs, profiles=profiles, sessions=manager.info() + vod.usage.info(), job_log=list(job_log),
                running=running.get("job"), queued=len(queued), base=base_url(request))


@app.get("/api/sessions")
def api_sessions():
    return {"sessions": manager.info() + vod.usage.info(), "running": running.get("job"), "queued": len(queued)}


# ---------------------------------------------------------------- sources

@app.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request):
    with db.conn() as c:
        rows = c.execute("SELECT * FROM sources ORDER BY name").fetchall()
        merge = catalog.db_setting(c, "auto_merge", "1") == "1"
        cu = {r["source_id"]: (r["n"], r["d"]) for r in c.execute(
            "SELECT source_id, COUNT(*) AS n, MAX(catchup_days) AS d FROM streams WHERE catchup!='' GROUP BY source_id")}
    in_use = {r["id"]: manager.in_use(r["id"]) for r in rows}
    return page(request, "sources.html", sources=rows, merge=merge, in_use=in_use, queued=queued, cu=cu)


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
                max_streams: str = Form("0"), refresh_hours: str = Form("24"), enabled: str = Form(""),
                keep_groups: str = Form(""), skip_groups: str = Form(""), drop_ok: str = Form("")):
    keep = ", ".join(p.strip() for p in keep_groups[:catalog.FILTER_MAX].split(",") if p.strip())
    skip = ", ".join(p.strip() for p in skip_groups[:catalog.FILTER_MAX].split(",") if p.strip())
    with db.conn() as c:
        src = c.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        if not src:
            raise HTTPException(404)
        changed = (keep, skip) != (src["keep_groups"], src["skip_groups"])
        if changed and not drop_ok:
            lose = catalog.filter_losses(c, sid, keep, skip)
            if lose:
                names = ", ".join(lose[:5]) + (f" and {len(lose) - 5} more" if len(lose) > 5 else "")
                return back("/sources", f"Not saved: with that group filter {len(lose)} switched-on channel"
                            f"{'s' if len(lose) > 1 else ''} would lose all their streams ({names}). Tick "
                            f"\"Save anyway\" next to the filter if that's what you want.")
        c.execute("""UPDATE sources SET name=?, url=?, username=?, password=?, max_streams=?, refresh_hours=?, enabled=?,
                     keep_groups=?, skip_groups=? WHERE id=?""",
                  (name.strip() or src["name"], url.strip() or src["url"], username.strip() or src["username"],
                   password or src["password"], _int(max_streams), _int(refresh_hours, 24, 0, 720),
                   1 if enabled else 0, keep, skip, sid))
    if changed and src["kind"] != "manual":
        enqueue("source", sid)
        return back("/sources", "Saved. The source is refreshing with the new group filter.")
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
    return page(request, "epg.html", epgs=rows, queued=queued, guide_list=guides.GUIDES, guide_action="/epg/add-free")


@app.post("/epg/add")
def epg_add(name: str = Form(...), url: str = Form(...), refresh_hours: str = Form("24")):
    if not url.strip():
        return back("/epg", "Enter the guide URL or file.")
    with db.conn() as c:
        eid = c.execute("INSERT INTO epg_sources(name, url, refresh_hours) VALUES(?,?,?)",
                        (name.strip() or "Guide", url.strip(), _int(refresh_hours, 24, 0, 720))).lastrowid
    enqueue("epg", eid)
    return back("/epg", "Guide added. Loading it in the background.")


@app.post("/epg/add-free")
def epg_add_free(url: str = Form(...)):
    if url not in guides.KNOWN:
        raise HTTPException(400, "unknown guide")
    with db.conn() as c:
        if c.execute("SELECT 1 FROM epg_sources WHERE url=?", (url,)).fetchone():
            return back("/epg", "That guide is already added.")
        eid = c.execute("INSERT INTO epg_sources(name, url, refresh_hours) VALUES(?,?,24)", (guides.name_for(url), url)).lastrowid
    enqueue("epg", eid)
    enqueue("automap", 0)
    return back("/epg", "Guide added. Loading it in the background, then matching it to your channels.")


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
    elif state == "failing":                 # every stream failed in the last day and hasn't played since
        where.append("""ch.enabled=1 AND EXISTS (SELECT 1 FROM channel_streams x WHERE x.channel_id=ch.id)
                        AND NOT EXISTS (SELECT 1 FROM channel_streams x JOIN streams s ON s.id=x.stream_id WHERE x.channel_id=ch.id
                            AND (s.last_fail IS NULL OR s.last_fail < ? OR coalesce(s.last_ok, 0) > s.last_fail))""")
        args.append(int(time.time()) - suggestions.FAILING_HOURS * 3600)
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


REORDER_MAX = 1500


@app.get("/channels/reorder", response_class=HTMLResponse)
def channels_reorder_page(request: Request, group: str | None = None, all_groups: int = 0):
    """Drag switched-on channels into order; saving renumbers them."""
    with db.conn() as c:
        groups = c.execute("""SELECT coalesce(group_title, '') AS group_title, SUM(enabled) AS on_n FROM channels
                              GROUP BY coalesce(group_title, '') HAVING on_n>0 ORDER BY 1 COLLATE NOCASE""").fetchall()
        where, args = ["ch.enabled=1"], []
        if len(groups) <= 1:
            all_groups = 1
        if not all_groups:
            if group is None or group not in {g["group_title"] for g in groups}:
                group = groups[0]["group_title"]
            where.append("coalesce(ch.group_title, '')=?")
            args.append(group)
        rows = c.execute(f"""SELECT ch.id, ch.name, ch.number, ch.logo, ch.group_title FROM channels ch
                             WHERE {" AND ".join(where)}
                             ORDER BY ch.number IS NULL, ch.number, ch.name COLLATE NOCASE LIMIT ?""",
                         args + [REORDER_MAX + 1]).fetchall()
        favs = tvguide.favourite_ids(c, _user(request))
    return page(request, "reorder.html", rows=rows[:REORDER_MAX], too_many=len(rows) > REORDER_MAX, groups=groups,
                group=group or "", all_groups=all_groups, favs=favs)


@app.post("/channels/reorder")
def channels_reorder_save(order: str = Form(...), mode: str = Form("keep"), start: str = Form(""),
                          group: str = Form(""), all_groups: int = Form(0)):
    ids = [int(i) for i in order.split(",") if i.strip().isdigit()]
    dest = "/channels/reorder?" + ("all_groups=1" if all_groups else f"group={quote(group)}")
    if not ids or len(ids) != len(set(ids)):
        return back(dest, "Nothing to save.")
    with db.conn() as c:
        found = {r["id"]: r["number"] for r in c.execute(
            f"SELECT id, number FROM channels WHERE id IN ({','.join('?' * len(ids))})", ids)}
        ids = [i for i in ids if i in found]
        if mode == "start":
            try:
                first = float(start)
            except ValueError:
                return back(dest, "Type the number to start from.")
            if first < 0 or first > 1_000_000:
                return back(dest, "Pick a start number between 0 and 1,000,000.")
            new = [first + n for n in range(len(ids))]
        else:                                   # the same numbers, handed out in the new order
            have = sorted(n for n in found.values() if n is not None)
            top = max([n for n in (r[0] for r in c.execute("SELECT number FROM channels WHERE number IS NOT NULL"))] or [0])
            extra = [math.floor(top) + 1 + n for n in range(len(ids) - len(have))]
            new = have + extra
        for cid, num in zip(ids, new):
            c.execute("UPDATE channels SET number=? WHERE id=?", (num, cid))
        clash = c.execute(f"""SELECT COUNT(*) FROM channels WHERE enabled=1 AND number IN ({','.join('?' * len(new))})
                              AND id NOT IN ({','.join('?' * len(ids))})""", list(new) + ids).fetchone()[0] if ids else 0
    msg = f"Saved the order of {len(ids)} channels."
    if clash:
        msg += (f" {clash} other switched-on channel{'s have' if clash != 1 else ' has'} the same number as one of these"
                f" ({_fmt_num(min(new))}–{_fmt_num(max(new))}); change one of them on the Channels page.")
    return back(dest, msg)


def _fmt_num(n):
    return str(int(n)) if float(n).is_integer() else str(n)


# ---------------------------------------------------------------- line-ups (Sky Q, Virgin, Freeview...) from Plex

def _lineup_scopes(c):
    out = [(f"p:{p['id']}", f"Server: {p['name']}") for p in c.execute("SELECT id, name FROM profiles ORDER BY name")]
    out += [(f"g:{g[0]}", f"Group: {g[0] or '(no group)'}") for g in c.execute(
        "SELECT coalesce(group_title,''), SUM(enabled) FROM channels GROUP BY 1 HAVING SUM(enabled)>0 ORDER BY 1 COLLATE NOCASE")]
    return out + [("all", "All switched-on channels")]


@app.get("/channels/lineups", response_class=HTMLResponse)
def lineups_page(request: Request, lineup: int = 0, scope: str = "", country: str = "", postcode: str = "", find: int = 0):
    found, err, used_example = [], "", ""
    if find:
        try:
            found = lineups.find(country or "gbr", postcode)
            used_example = "" if postcode.strip() else lineups.example_postcode(country or "gbr")
            if not found:
                err = "Plex has no line-ups for that country and postcode."
        except Exception as e:                      # noqa: BLE001 - shown to the user
            err = str(e) if isinstance(e, ValueError) else f"Couldn't reach Plex ({type(e).__name__})."
    elif not country:
        country, pc = lineups.plex_dvr_area() if vod.plex_settings()[1] else ("", "")
        postcode = postcode or pc
    with db.conn() as c:
        saved = c.execute("""SELECT l.*, (SELECT COUNT(*) FROM lineup_channels x WHERE x.lineup_id=l.id AND x.radio=0) AS n
                             FROM lineups l ORDER BY title""").fetchall()
        scopes = _lineup_scopes(c)
        scope = scope or scopes[0][0]
        rows, missing, cur = [], [], None
        if lineup:
            cur = c.execute("SELECT * FROM lineups WHERE id=?", (lineup,)).fetchone()
        if cur:
            rows, missing = lineups.plan(cur["id"], lineups.scope_channels(c, scope))
        undo = bool(db.get_setting("lineup_undo"))
    matched = [r for r in rows if r["new"] is not None]
    top = max([r["new"] for r in matched] or [0])
    rest_from = int(top // 1000 + 1) * 1000 + 1 if matched else 1
    return page(request, "lineups.html", countries=lineups.country_choices(), saved=saved, found=found, err=err, country=country or "gbr", postcode=postcode,
                scopes=scopes, scope=scope, cur=cur, rows=rows, missing=missing, matched=len(matched),
                rest_from=rest_from, undo=undo, plex_ready=bool(vod.plex_settings()[1]), used_example=used_example)


@app.post("/channels/lineups/get")
def lineups_get(uri: str = Form(...), title: str = Form(...), country: str = Form("")):
    try:
        lid = lineups.load(uri, title, country)
    except Exception as e:                          # noqa: BLE001
        return back("/channels/lineups", str(e) if isinstance(e, ValueError) else f"Couldn't fetch the line-up ({type(e).__name__}).")
    return back(f"/channels/lineups?lineup={lid}", f"Saved {title}. Pick which channels to match, then check the list.")


@app.post("/channels/lineups/{lid}/delete")
def lineups_delete(lid: int):
    with db.conn() as c:
        c.execute("DELETE FROM lineup_channels WHERE lineup_id=?", (lid,))
        c.execute("DELETE FROM lineups WHERE id=?", (lid,))
    return back("/channels/lineups", "Line-up removed. Your channel numbers are unchanged.")


@app.post("/channels/lineups/{lid}/refresh")
def lineups_refresh(lid: int, scope: str = Form("")):
    with db.conn() as c:
        row = c.execute("SELECT * FROM lineups WHERE id=?", (lid,)).fetchone()
    if not row:
        return back("/channels/lineups", "That line-up has gone.")
    try:
        lineups.load(row["uri"], row["title"], row["country"])
    except Exception as e:                          # noqa: BLE001
        return back(f"/channels/lineups?lineup={lid}", str(e) if isinstance(e, ValueError) else f"Couldn't reach Plex ({type(e).__name__}).")
    return back(f"/channels/lineups?lineup={lid}&scope={quote(scope)}", "Updated from Plex.")


@app.post("/channels/lineups/{lid}/apply")
async def lineups_apply(lid: int, request: Request):
    form = await request.form()
    scope = str(form.get("scope", ""))
    dest = f"/channels/lineups?lineup={lid}&scope={quote(scope)}"
    with db.conn() as c:
        chans = {ch["id"]: ch for ch in lineups.scope_channels(c, scope)}
    new = {}
    for cid in chans:
        if form.get(f"use_{cid}"):
            try:
                n = float(str(form.get(f"n_{cid}", "")).strip())
            except ValueError:
                continue
            if 0 <= n <= 1_000_000:
                new[cid] = n
    if form.get("rest") == "move":
        try:
            nxt = float(str(form.get("rest_from", "")).strip())
        except ValueError:
            return back(dest, "Type the number to start the other channels from.")
        for cid, ch in chans.items():               # already in their current order
            if cid not in new:
                new[cid] = nxt
                nxt += 1
    if not new:
        return back(dest, "Nothing ticked, nothing changed.")
    db.set_setting("lineup_undo", json.dumps({str(cid): chans[cid]["number"] for cid in new}))
    with db.conn() as c:
        for cid, n in new.items():
            c.execute("UPDATE channels SET number=? WHERE id=?", (n, cid))
        nums = list(new.values())
        clash = c.execute(f"""SELECT COUNT(*) FROM channels WHERE enabled=1 AND number IN ({','.join('?' * len(nums))})
                              AND id NOT IN ({','.join('?' * len(new))})""", nums + list(new)).fetchone()[0]
    msg = f"Renumbered {len(new)} channels."
    if clash:
        msg += (f" {clash} other switched-on channel{'s' if clash != 1 else ''} now share{'' if clash != 1 else 's'} a number with one of these."
                " That's fine if they're on a different server; otherwise the server gives the later one a spare number."
                " To avoid it, choose \"Number the other channels from\" and save again.")
    return back(dest, msg + " Undo is at the top of the page.")


@app.post("/channels/lineups/undo")
def lineups_undo(back_to: str = Form("/channels/lineups")):
    old = json.loads(db.get_setting("lineup_undo") or "{}")
    with db.conn() as c:
        for cid, n in old.items():
            c.execute("UPDATE channels SET number=? WHERE id=?", (n, int(cid)))
    db.set_setting("lineup_undo", "")
    return back(_safe_next(back_to if back_to.startswith("/channels/lineups") else "/channels/lineups"),
                f"Put back the old numbers of {len(old)} channels.")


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


# ---------------------------------------------------------------- films and series (video on demand)

VOD_MIME = {"mp4": "video/mp4", "m4v": "video/mp4", "mkv": "video/x-matroska", "webm": "video/webm", "avi": "video/x-msvideo",
            "mov": "video/quicktime", "wmv": "video/x-ms-wmv", "mpg": "video/mpeg", "mpeg": "video/mpeg", "ts": "video/mp2t"}
VOD_KINDS = {"films": "film", "series": "series"}
BROWSER_OK = ("mp4", "m4v", "webm")


def _vod_list(kind, q="", cat="", sort="name", page_no=1, per=48):
    # providers often list the same film several times (different releases): show each title once
    where = ["t.kind=?", "t.id IN (SELECT min(id) FROM vod_titles WHERE kind=? GROUP BY lower(name), coalesce(year, 0))"]
    args = [kind, kind]
    if q.strip():
        where.append("t.name LIKE ?"); args.append(f"%{q.strip()}%")
    if cat:
        where.append("t.category=?"); args.append(cat)
    order = {"added": "t.added DESC NULLS LAST, t.year DESC NULLS LAST, t.name COLLATE NOCASE", "rating": "t.rating DESC NULLS LAST, t.name COLLATE NOCASE",
             "year": "t.year DESC NULLS LAST, t.name COLLATE NOCASE"}.get(sort, "t.name COLLATE NOCASE, t.year")
    w = " AND ".join(where)
    with db.conn() as c:
        total = c.execute(f"SELECT COUNT(*) FROM vod_titles t WHERE {w}", args).fetchone()[0]
        copies = dict(c.execute("""SELECT min(id), COUNT(*) FROM vod_titles WHERE kind=? GROUP BY lower(name), coalesce(year, 0)
                                   HAVING COUNT(*) > 1""", (kind,)).fetchall())
        pages = max(1, (total + per - 1) // per)
        page_no = max(1, min(page_no, pages))
        rows = c.execute(f"""SELECT t.id, t.name, t.year, t.poster, t.rating, t.category, t.in_library, s.name AS source_name
                             FROM vod_titles t JOIN sources s ON s.id=t.source_id WHERE {w}
                             ORDER BY {order} LIMIT ? OFFSET ?""", args + [per, (page_no - 1) * per]).fetchall()
        cats = c.execute("""SELECT category, COUNT(*) n FROM vod_titles WHERE kind=? GROUP BY category
                            ORDER BY category COLLATE NOCASE""", (kind,)).fetchall()
        in_lib = c.execute("SELECT COUNT(*) FROM vod_titles WHERE kind=? AND in_library=1", (kind,)).fetchone()[0]
        cat_total = c.execute("""SELECT COUNT(*) FROM vod_titles t WHERE t.kind=? AND t.category=? AND t.id IN
                                 (SELECT min(id) FROM vod_titles WHERE kind=? GROUP BY lower(name), coalesce(year, 0))""",
                              (kind, cat, kind)).fetchone()[0] if cat else 0
    return dict(rows=rows, total=total, pages=pages, page_no=page_no, cats=cats, in_lib=in_lib, copies=copies, cat_total=cat_total)


@app.get("/films", response_class=HTMLResponse)
@app.get("/series", response_class=HTMLResponse)
def vod_list_page(request: Request, q: str = "", cat: str = "", sort: str = "name", page_no: int = 1):
    section = request.url.path.strip("/")
    kind = VOD_KINDS[section]
    if not vod.enabled():
        return back("/settings#vod", "Films and series are switched off.")
    data = _vod_list(kind, q, cat, sort, page_no)
    return page(request, "vod_list.html", section=section, kind=kind, q=q, cat=cat, sort=sort,
                library=vod.library_on(), **data)


def _title(c, tid, kind=None):
    t = c.execute("""SELECT t.*, s.name AS source_name, s.enabled AS source_enabled FROM vod_titles t JOIN sources s ON s.id=t.source_id
                     WHERE t.id=?""", (tid,)).fetchone()
    if t is None or (kind and t["kind"] != kind):
        raise HTTPException(404)
    return t


@app.get("/films/{tid}", response_class=HTMLResponse)
async def film_page(request: Request, tid: int):
    with db.conn() as c:
        _title(c, tid, "film")
    await asyncio.to_thread(vod.film_details, tid)
    with db.conn() as c:
        t = _title(c, tid, "film")
        others = c.execute("""SELECT t.id, t.container, t.category, s.name AS source_name FROM vod_titles t
                              JOIN sources s ON s.id=t.source_id WHERE t.kind='film' AND lower(t.name)=lower(?)
                              AND coalesce(t.year, 0)=coalesce(?, 0) AND t.id!=? ORDER BY t.id""", (t["name"], t["year"], tid)).fetchall()
    with db.conn() as c:
        dl = c.execute("SELECT status, bytes, total FROM vod_downloads WHERE kind='f' AND item_id=?", (tid,)).fetchone()
    return page(request, "vod_title.html", t=t, others=others, dl=dl, dls={}, dl_on=downloads.enabled(), episodes=[], seasons=[], library=vod.library_on(),
                browser_ok=(t["container"] or "mp4").lower() in BROWSER_OK, vlc=_vlc_link(request, "f", t["id"], t["container"]))


@app.get("/series/{tid}", response_class=HTMLResponse)
async def series_page(request: Request, tid: int, season: int | None = None, refresh: int = 0):
    with db.conn() as c:
        _title(c, tid, "series")
    eps = await asyncio.to_thread(vod.episodes, tid, bool(refresh))
    with db.conn() as c:
        t = _title(c, tid, "series")
    seasons = sorted({e["season"] for e in eps})
    if season not in seasons:
        season = seasons[0] if seasons else None
    shown = [e for e in eps if e["season"] == season]
    with db.conn() as c:
        dls = {r["item_id"]: r["status"] for r in c.execute(
            "SELECT d.item_id, d.status FROM vod_downloads d WHERE d.kind='e' AND d.title_id=?", (tid,))}
    return page(request, "vod_title.html", t=t, others=[], dl=None, dls=dls, dl_on=downloads.enabled(), episodes=shown, seasons=seasons, season=season, episode_count=len(eps),
                library=vod.library_on(), browser_ok=True, vlc="")


@app.get("/vod/play/{kind}/{item_id}", response_class=HTMLResponse)
def vod_play_page(request: Request, kind: str, item_id: int):
    with db.conn() as c:
        if kind == "f":
            t = _title(c, item_id, "film")
            item = dict(title=t["name"] + (f" ({t['year']})" if t["year"] else ""), back=f"/films/{t['id']}", container=t["container"],
                        plot=t["plot"], next_url="")
        elif kind == "e":
            e = c.execute("SELECT * FROM vod_episodes WHERE id=?", (item_id,)).fetchone()
            if e is None:
                raise HTTPException(404)
            t = _title(c, e["title_id"], "series")
            nxt = c.execute("""SELECT id FROM vod_episodes WHERE title_id=? AND (season>? OR (season=? AND episode>?))
                               ORDER BY season, episode LIMIT 1""", (t["id"], e["season"], e["season"], e["episode"])).fetchone()
            label = f"S{e['season']:02d}E{e['episode']:02d}" if e["episode"] else ""
            item = dict(title=f"{t['name']} {label}".strip() + (f": {e['name']}" if e["name"] and e["name"] != t["name"] else ""),
                        back=f"/series/{t['id']}?season={e['season']}", container=e["container"], plot=e["plot"] or t["plot"],
                        next_url=f"/vod/play/e/{nxt['id']}" if nxt else "")
        else:
            raise HTTPException(404)
    item["poster"] = t["poster"]
    return page(request, "vod_play.html", item=item, src=f"/vod/stream/{kind}/{item_id}",
                browser_ok=(item["container"] or "mp4").lower() in BROWSER_OK, vlc=_vlc_link(request, kind, item_id, item["container"]))


def _vlc_link(request, kind, item_id, container):
    return f"{base_url(request)}/v/{vod.token()}/{kind}/{item_id}.{container or 'mp4'}"


@app.post("/vod/{tid}/library")
def vod_library_toggle(tid: int, on: str = Form(""), back_to: str = Form("")):
    if not vod.library_on():
        return back(f"/films/{tid}", "Switch on the Plex share on the Settings page, or set TK_VOD_LIBRARY, to use the library.")
    with db.conn() as c:
        t = _title(c, tid)
        c.execute("UPDATE vod_titles SET in_library=? WHERE id=?", (1 if on else 0, tid))
    vod.forget_tree()
    enqueue("vodlib", 0)
    dest = back_to if back_to.startswith("/") and not back_to.startswith("//") else f"/{'films' if t['kind'] == 'film' else 'series'}/{tid}"
    return back(dest, ("Added to" if on else "Removed from") + " the library. It's updated in the background.")


@app.post("/vod/library-category")
def vod_library_category(kind: str = Form(...), cat: str = Form(...), on: str = Form("")):
    if kind not in ("film", "series") or not vod.library_on():
        raise HTTPException(400)
    with db.conn() as c:
        if on:                                    # one copy of each title, like the Films and Series pages
            n = c.execute("""UPDATE vod_titles SET in_library=1 WHERE kind=? AND category=? AND in_library!=1 AND id IN
                             (SELECT min(id) FROM vod_titles WHERE kind=? GROUP BY lower(name), coalesce(year, 0))""",
                          (kind, cat, kind)).rowcount
        else:
            n = c.execute("UPDATE vod_titles SET in_library=0 WHERE kind=? AND category=? AND in_library!=0",
                          (kind, cat)).rowcount
    vod.forget_tree()
    enqueue("vodlib", 0)
    section = "films" if kind == "film" else "series"
    return back(f"/{section}?cat={quote(cat)}", f"{'Added' if on else 'Removed'} {n} {'films' if kind == 'film' else 'series'}"
                + (" to" if on else " from") + " the library. It's updated in the background.")


def _vod_item(kind, item_id):
    with db.conn() as c:
        if kind == "f":
            r = c.execute("""SELECT t.url, t.headers, t.container, t.name AS label, t.source_id, s.max_streams, s.enabled AS source_enabled,
                                    s.name AS source_name FROM vod_titles t JOIN sources s ON s.id=t.source_id WHERE t.id=? AND t.kind='film'""", (item_id,)).fetchone()
        elif kind == "e":
            r = c.execute("""SELECT e.url, e.headers, e.container, t.name || ' S' || printf('%02d', e.season) || 'E' || printf('%02d', e.episode)
                                    AS label, t.source_id, s.max_streams, s.enabled AS source_enabled, s.name AS source_name
                             FROM vod_episodes e JOIN vod_titles t ON t.id=e.title_id JOIN sources s ON s.id=t.source_id
                             WHERE e.id=?""", (item_id,)).fetchone()
        else:
            r = None
    if r is None or not r["url"]:
        raise HTTPException(404)
    return r


SHARE_SLOT_WAIT = 20      # seconds a Plex share read of another file waits for the share's one connection
SHARE_QUIET = 3           # a share read with no data for this long gives up the connection to a newer one
_share = {}               # source id -> {"key", "cut", "last"}: the Plex share's one read on that source


async def _share_slot(sid, key):
    """The Plex share uses at most one of a source's connections, so live TV and recordings keep the rest.
    A read of another file takes it over when the current one has gone quiet; otherwise it waits a little."""
    deadline = time.time() + SHARE_SLOT_WAIT
    while True:
        cur = _share.get(sid)
        if cur is None:
            return True
        if cur["key"] == key or time.time() - cur["last"][0] > SHARE_QUIET:
            await cur["cut"]()
            continue
        if time.time() > deadline:
            return False
        await asyncio.sleep(0.25)


async def _vod_proxy(request: Request, kind: str, item_id: int, viewer: str, idle_close: float = 0, mtime: str = ""):
    """idle_close is set for the Plex share: its reads are cut after that long without data, and it holds at most
    one of the source's connections (see _share_slot)."""
    import json as _json
    r = _vod_item(kind, item_id)
    if not r["source_enabled"]:
        return PlainTextResponse("This source is switched off.", status_code=503)
    sid, key = r["source_id"], f"{kind}{item_id}"
    share = bool(idle_close)
    if share and not await _share_slot(sid, key):
        return PlainTextResponse("The Plex share is busy with another film.", status_code=503)
    if (r["max_streams"] and not vod.usage.has(sid, key) and manager.in_use(sid) >= r["max_streams"]
            and not (await downloads.give_way(sid) and manager.in_use(sid) < r["max_streams"])):
        return PlainTextResponse(f"All {r['max_streams']} of this source's connections are in use. Stop something else first.",
                                 status_code=503)
    hdrs = {"User-Agent": config.USER_AGENT}
    extra = _json.loads(r["headers"]) if r["headers"] else {}
    if extra.get("user_agent"):
        hdrs["User-Agent"] = extra["user_agent"]
    if extra.get("referrer"):
        hdrs["Referer"] = extra["referrer"]
    if request.headers.get("range"):
        hdrs["Range"] = request.headers["range"]
    vod.usage.open(sid, key, r["label"], r["source_name"], viewer)
    closed = False
    holder = {}
    last = [time.time()]
    me = {}

    async def cleanup():
        nonlocal closed
        if _share.get(sid) is me:
            _share.pop(sid, None)
        if not closed:
            closed = True
            vod.usage.close(sid, key)

    async def cut():
        if _share.get(sid) is me:
            _share.pop(sid, None)
        if "up" in holder:
            await holder["up"].aclose()
        await cleanup()
    if share:
        me.update(key=key, cut=cut, last=last)
        if _share.get(sid) is not None:              # someone else took it while we waited for a connection
            await cleanup()
            return PlainTextResponse("The Plex share is busy with another film.", status_code=503)
        _share[sid] = me
    try:
        req = manager.client.build_request("GET", r["url"], headers=hdrs,
                                           timeout=httpx.Timeout(connect=15, read=60, write=10, pool=10))
        up = holder["up"] = await manager.client.send(req, stream=True)
        if share and _share.get(sid) is not me:      # taken over while connecting
            await up.aclose()
            await cleanup()
            return PlainTextResponse("Replaced by a newer read.", status_code=503)
    except Exception as e:
        await cleanup()
        log.warning("film/episode %s%s: %s", kind, item_id, redact(str(e) or type(e).__name__)[:200])
        return PlainTextResponse("The source didn't answer.", status_code=502)
    if up.status_code not in (200, 206):
        await up.aclose()
        await cleanup()
        if up.status_code == 416:
            return Response(status_code=416, headers={k: up.headers[k] for k in ("content-range",) if k in up.headers})
        return PlainTextResponse(f"The source refused this file (HTTP {up.status_code}).", status_code=502)
    out = {k: up.headers[k] for k in ("content-length", "content-range", "accept-ranges", "last-modified", "etag") if k in up.headers}
    out.setdefault("accept-ranges", "bytes")
    if mtime:                             # the share: same date as its listing, or rclone thinks the file changed
        out["last-modified"] = mtime
        out.pop("etag", None)
    ctype = up.headers.get("content-type", "")
    if not ctype.startswith("video/"):
        ctype = VOD_MIME.get((r["container"] or "mp4").lower(), "application/octet-stream")
    if request.method == "HEAD":
        await up.aclose()
        await cleanup()
        return Response(status_code=up.status_code, headers=out, media_type=ctype)

    async def watchdog():                 # a reader that stops asking for data mustn't hold the connection
        while not closed:
            await asyncio.sleep(min(2, idle_close))
            if time.time() - last[0] > idle_close:
                await cut()
                return
    dog = asyncio.create_task(watchdog()) if share else None

    async def body():
        try:
            async for chunk in up.aiter_bytes(1 << 16):
                vod.usage.sent(sid, key, len(chunk))
                yield chunk
                last[0] = time.time()
        except (httpx.StreamClosed, httpx.ReadError, RuntimeError):
            pass
        finally:
            if dog:
                dog.cancel()
            await up.aclose()
            await cleanup()
    async def finish():                   # also when the player left mid-stream or before the body started
        if dog:
            dog.cancel()
        await up.aclose()
        await cleanup()
    return _EndStream(body(), status_code=up.status_code, headers=out, media_type=ctype, on_end=finish)


@app.api_route("/vod/stream/{kind}/{item_id}", methods=["GET", "HEAD"])
async def vod_stream(request: Request, kind: str, item_id: int):
    return await _vod_proxy(request, kind, item_id, getattr(request.state, "user", None) or "browser")


@app.api_route("/v/{tok}/{kind}/{name}", methods=["GET", "HEAD"])
async def vod_stream_token(request: Request, tok: str, kind: str, name: str):
    import hmac
    if not hmac.compare_digest(tok, vod.token()):
        raise HTTPException(404)
    try:
        item_id = int(name.split(".", 1)[0])
    except ValueError:
        raise HTTPException(404) from None
    return await _vod_proxy(request, kind, item_id, auth.client_ip(request))


@app.api_route("/vfs/{tok}/{path:path}", methods=["GET", "HEAD"])
async def vod_share(request: Request, tok: str, path: str = ""):
    """The library as folders of files, for rclone to serve to Plex. Only files whose size is known are listed."""
    import hmac
    from email.utils import formatdate
    if not hmac.compare_digest(tok, vod.token()) or not vod.share_on() or not vod.enabled():
        raise HTTPException(404)
    tree = await asyncio.to_thread(vod.share_tree)
    p = path.strip("/")
    if p in tree:
        if request.method == "HEAD":
            return Response(media_type="text/html")
        items = sorted(tree[p].items(), key=lambda kv: (kv[1] is not None, kv[0].lower()))
        lines = [f'<a href="{quote(n)}/">{html.escape(n)}/</a>' if v is None else f'<a href="{quote(n)}">{html.escape(n)}</a>'
                 for n, v in items]
        return HTMLResponse("<!DOCTYPE html><html><body><pre>\n" + "\n".join(lines) + "\n</pre></body></html>")
    parent, _, name = p.rpartition("/")
    f = tree.get(parent, {}).get(name)
    if not f:
        raise HTTPException(404)
    kind, item_id, size, added = f
    if request.method == "HEAD":
        return Response(headers={"content-length": str(size), "accept-ranges": "bytes",
                                 "last-modified": formatdate(added or 0, usegmt=True)},
                        media_type=VOD_MIME.get(name.rsplit(".", 1)[-1].lower(), "application/octet-stream"))
    return await _vod_proxy(request, kind, item_id, "Plex share", idle_close=10, mtime=formatdate(added or 0, usegmt=True))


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
                         discovery.make_device_id(secrets.token_bytes(4)), 1 if kind == "plex" else 0)).lastrowid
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
    try:
        device_ok = discovery.valid_device_id(int(p["device_id"], 16))
    except (TypeError, ValueError):
        device_ok = False
    return page(request, "profile.html", p=p, chans=chans, groups=groups, chosen=chosen, hidden=hidden,
                device_ok=device_ok, discovery_on=config.DISCOVERY,
                base=base_url(request), languages=audio.LANGUAGES)


@app.post("/profiles/{pid}")
async def profile_save(request: Request, pid: int):
    form = await request.form()
    with db.conn() as c:
        p = _profile(c, pid)
        kind = form.get("kind") if form.get("kind") in ("generic", "jellyfin", "emby", "plex") else p["kind"]
        c.execute("""UPDATE profiles SET name=?, kind=?, numbering=?, start_number=?, tuner_count=?, dummy_epg=?, all_groups=?,
                     audio_aac=?, audio_lang=?, in_guide=?, transcode=? WHERE id=?""",
                  ((form.get("name") or "").strip() or p["name"], kind,
                   "sequential" if form.get("numbering") == "sequential" else "channel",
                   _int(form.get("start_number"), 1, 1, 10**6), _int(form.get("tuner_count"), 2, 1, 32),
                   1 if form.get("dummy_epg") else 0, 1 if form.get("all_groups") else 0,
                   1 if form.get("audio_aac") else 0, form.get("audio_lang") if form.get("audio_lang") in audio.NAMES else "",
                   1 if form.get("in_guide") else 0,
                   form.get("transcode") if form.get("transcode") in transcode.PRESETS else "", pid))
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
        p = _profile(c, pid)
        old = ",".join(([p["token"]] + [t for t in p["old_tokens"].split(",") if t])[:5])
        c.execute("UPDATE profiles SET token=?, old_tokens=? WHERE id=?", (secrets.token_urlsafe(18), old, pid))
    if p["kind"] in ("jellyfin", "emby"):
        return back(f"/profiles/{pid}#connect", "New address made. The old one stops working: press Set it up below "
                    f"to change it in {p['kind'].capitalize()}, or change it there yourself.")
    return back(f"/profiles/{pid}", "New address made. The old one stops working: update it in your media server.")


@app.post("/profiles/{pid}/device-id")
def profile_device_id(pid: int):
    with db.conn() as c:
        _profile(c, pid)
        c.execute("UPDATE profiles SET device_id=? WHERE id=?", (discovery.make_device_id(secrets.token_bytes(4)), pid))
    return back(f"/profiles/{pid}", "New device ID made. Plex and Jellyfin will see this as a new tuner: add it again there "
                "and remove the old one.")


@app.post("/profiles/{pid}/connect")
def profile_connect(request: Request, pid: int, server: str = Form(""), key: str = Form(""), tk_base: str = Form(""),
                    next: str = Form("")):
    nxt = _safe_next(next or f"/profiles/{pid}#connect")
    with db.conn() as c:
        p = _profile(c, pid)
    base = mediaservers._clean(tk_base) or base_url(request)
    m3u, epg = f"{base}/o/{p['token']}/playlist.m3u", f"{base}/o/{p['token']}/epg.xml"
    try:
        done = mediaservers.connect(p["kind"], server, key, m3u, epg, p["token"], [t for t in p["old_tokens"].split(",") if t],
                                    name=f"Tunerkit ({p['name']})", tuners=p["tuner_count"])
    except mediaservers.SetupError as e:
        return back(nxt, str(e))
    with db.conn() as c:
        c.execute("UPDATE profiles SET media_server=? WHERE id=?", (mediaservers._clean(server), pid))
    return back(nxt, f"{p['kind'].capitalize()} is set up: {', '.join(done)}. Its channels and guide appear in a minute or two "
                     f"(Live TV in {p['kind'].capitalize()}). You can delete the API key there now.")


@app.post("/profiles/{pid}/delete")
def profile_delete(pid: int):
    with db.conn() as c:
        c.execute("DELETE FROM profiles WHERE id=?", (pid,))
    return back("/profiles", "Profile deleted.")


# ---------------------------------------------------------------- guide preview

# ---------------------------------------------------------------- TV guide, favourites, search, recordings

def _user(request):
    return request.state.user or ""


def _viewer(request):
    """The signed-in viewer account, or None for an admin (or when login is switched off)."""
    a = getattr(request.state, "account", None)
    return a if a and a["role"] != "admin" else None


def _viewer_profile(c, acct):
    return c.execute("SELECT * FROM profiles WHERE id=?", (acct["profile_id"],)).fetchone() if acct["profile_id"] else None


def _scope(c, request):
    """Channel ids a viewer may see (their line-up), or None when everything is allowed."""
    v = _viewer(request)
    if not v:
        return None
    p = _viewer_profile(c, v)
    return {ch["id"] for ch in outputs.channels_for(c, p)} if p else set()


def _in_scope(c, request, cid):
    sc = _scope(c, request)
    if sc is not None and cid not in sc:
        raise HTTPException(404, "no such channel")


def _own_or_admin(request, owner):
    v = _viewer(request)
    if v and owner != v["username"]:
        raise HTTPException(404, "not found")


def _back_to(v, default="/guide"):
    return _safe_next(v) if v else default


@app.get("/guide", response_class=HTMLResponse)
def guide_page(request: Request, tab: str = "", t: int = 0, g: str = ""):
    now = int(time.time())
    start, end = tvguide.window(t, now)
    user = _user(request)
    with db.conn() as c:
        v = _viewer(request)
        if v:                                    # a viewer sees their own line-up only
            vp = _viewer_profile(c, v)
            tabs = [{"id": vp["id"], "name": vp["name"], "count": len(outputs.channels_for(c, vp)), "profile": vp}] if vp else []
        else:
            tabs = tvguide.lineups(c)
        sc = _scope(c, request)
        favs = tvguide.favourite_ids(c, user)
        groups = []
        if tab == "fav":
            chans, cur = [ch for ch in tvguide.favourite_channels(c, user) if sc is None or ch["id"] in sc], "fav"
        else:
            sel = next((x for x in tabs if str(x["id"]) == tab), tabs[0] if tabs else None)
            chans, cur = (outputs.channels_for(c, sel["profile"]) if sel else []), (str(sel["id"]) if sel else "")
        groups = tvguide.groups(chans) if cur != "fav" else []
        g = g if g in groups else ""
        if g:
            chans = [ch for ch in chans if (ch["group_title"] or "") == g]
        rows = tvguide.grid(c, chans, start, end)
        cu = catchup.days_by_channel(c, {ch["id"] for ch, _ in rows}) if start < now else {}
        booked = {(r[0], r[1]) for r in c.execute(
            "SELECT channel_id, start FROM recordings WHERE status IN ('scheduled','recording') AND stop>?", (start,))}
    marks = [(start + i * tvguide.SLOT, i * 100 / (tvguide.HOURS * 2)) for i in range(tvguide.HOURS * 2)]
    now_pos = (now - start) * 100 / (end - start) if start <= now < end else None
    return page(request, "guide.html", tabs=tabs, cur=cur, groups=groups, g=g, rows=rows, favs=favs, booked=booked, cu=cu, start=start,
                end=end, now=now, now_pos=now_pos, marks=marks, step=2 * 3600, slot=tvguide.SLOT,
                here=str(request.url.path) + ("?" + request.url.query if request.url.query else ""))


@app.post("/guide/fav")
def guide_fav(request: Request, channel_id: int = Form(...), back_to: str = Form("")):
    with db.conn() as c:
        if not c.execute("SELECT 1 FROM channels WHERE id=?", (channel_id,)).fetchone():
            raise HTTPException(404, "no such channel")
        _in_scope(c, request, channel_id)
        tvguide.toggle_favourite(c, _user(request), channel_id)
    return RedirectResponse(_back_to(back_to), status_code=303)


@app.get("/guide/show", response_class=HTMLResponse)
def guide_show(request: Request, c: int = 0, s: int = 0):
    cid = c
    now = int(time.time())
    with db.conn() as conn:
        _in_scope(conn, request, cid)
        ch, p = tvguide.programme(conn, cid, s)
        if not ch or not p:
            raise HTTPException(404, "that programme is no longer in the guide")
        booked = conn.execute("SELECT id, status FROM recordings WHERE channel_id=? AND start=?", (cid, s)).fetchone()
        rule = conn.execute("SELECT id FROM record_rules WHERE channel_id=? AND title=?", (cid, p["title"])).fetchone()
        later = conn.execute("""SELECT start, stop, sub_title, episode FROM programmes WHERE source_id=? AND xml_id=?
                                AND title=? AND start>? ORDER BY start LIMIT 8""",
                             (ch["epg_source_id"], ch["epg_xml_id"], p["title"], p["start"])).fetchall()
        fav = cid in tvguide.favourite_ids(conn, _user(request))
        cu_ok = catchup.available(catchup.days_by_channel(conn, {cid}).get(cid, 0), p["start"], now)
    return page(request, "show.html", ch=ch, prog=p, now=now, booked=booked, rule=rule, later=later, fav=fav,
                rec_on=recorder.enabled(), catchup_ok=cu_ok)


@app.get("/guide/search", response_class=HTMLResponse)
def guide_search(request: Request, q: str = ""):
    rows = []
    if len(q.strip()) >= 2:
        with db.conn() as c:
            rows = tvguide.search(c, q)
            sc = _scope(c, request)
            if sc is not None:
                rows = [r for r in rows if r["channel_id"] in sc]
    return page(request, "search.html", q=q, rows=rows, now=int(time.time()))


@app.post("/recordings/add")
def recording_add(request: Request, channel_id: int = Form(...), start: int = Form(...), series: str = Form(""),
                  back_to: str = Form("")):
    if not recorder.enabled():
        return back(_back_to(back_to), "Recording is switched off: no recordings folder is set up (TK_RECORDINGS).")
    owner = _user(request) or None
    with db.conn() as c:
        _in_scope(c, request, channel_id)
        ch, p = tvguide.programme(c, channel_id, start)
        if not ch or not p:
            raise HTTPException(404, "that programme is no longer in the guide")
        if p["stop"] <= int(time.time()):
            return back(_back_to(back_to), "That programme has already finished.")
        if series:
            _, n = tvguide.add_rule(c, ch, p["title"], owner)
            booked = tvguide.schedule(c, ch, p, owner=owner)
            msg = f"Recording every '{p['title']}' on {ch['name']}: {n + (1 if booked else 0)} booked so far."
        else:
            msg = "Booked." if tvguide.schedule(c, ch, p, owner=owner) else "That one is already booked."
        if p["start"] - config.REC_BEFORE <= int(time.time()):
            recorder.poke()                          # already on: start now, not at the next tick
        clash = tvguide.clashes(c)
        mine = [v for rid, v in clash.items()
                if c.execute("SELECT 1 FROM recordings WHERE id=? AND channel_id=? AND (start=? OR rule_id IS NOT NULL)",
                             (rid, channel_id, start)).fetchone()]
        if mine:
            src, limit, need = mine[0]
            msg += (f" Warning: at that time {need} recordings need {src}, which allows {limit} at once."
                    f" One will fail unless you cancel one (see Recordings).")
    return back(_back_to(back_to), msg)


@app.get("/stats", response_class=HTMLResponse)
def stats_page(request: Request, days: int = 7):
    from .proxy import WATCH_KEEP_DAYS
    days = days if days in (1, 7, 30, 90) else 7
    now = int(time.time())
    since = now - days * 86400 if days > 1 else int(time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1)))
    with db.conn() as c:
        q = "FROM watch_log WHERE stop>?"
        t = c.execute(f"SELECT COALESCE(SUM(stop - max(start, ?)), 0) AS secs, COALESCE(SUM(bytes), 0) AS b, "
                      f"COUNT(DISTINCT channel_name) AS n {q}", (since, since)).fetchone()
        tot = {"hours": t["secs"] / 3600, "gb": t["b"] / 1e9, "channels": t["n"]}
        top = [dict(r) for r in c.execute(
            f"""SELECT channel_name, SUM(stop - max(start, ?)) / 3600.0 AS hours, SUM(bytes) / 1e9 AS gb {q}
                GROUP BY channel_name ORDER BY hours DESC LIMIT 15""", (since, since))]
        who = collections.Counter()
        for r in c.execute(f"SELECT viewers, stop - max(start, ?) AS secs {q}", (since, since)):
            for v in filter(None, (x.strip() for x in r["viewers"].split(","))):
                who[v] += r["secs"] / 3600
        per_day = [dict(r) for r in c.execute(
            f"""SELECT date(start, 'unixepoch', 'localtime') AS day, SUM(bytes) / 1e9 AS gb {q}
                GROUP BY day ORDER BY day DESC LIMIT 31""", (since,))]
        failing = [dict(r) for r in c.execute(
            """SELECT ch.id AS channel_id, ch.name AS channel, s.name AS stream, src.name AS source, s.fails, s.last_fail, s.last_ok
               FROM streams s JOIN channel_streams cs ON cs.stream_id=s.id JOIN channels ch ON ch.id=cs.channel_id
               JOIN sources src ON src.id=s.source_id
               WHERE ch.enabled=1 AND s.fails>0 AND s.last_fail>=? ORDER BY s.fails DESC, s.last_fail DESC LIMIT 25""", (since,))]
        rc = dict(c.execute("""SELECT SUM(status='done') AS done, SUM(status='failed') AS failed FROM recordings
                               WHERE stop>=? AND stop<=?""", (since, now)).fetchone())
    return page(request, "stats.html", days=days, tot=tot, top=top, who=who.most_common(10), per_day=per_day,
                max_day=max([d["gb"] or 0 for d in per_day] + [1e-9]), failing=failing,
                max_top=max([r["hours"] or 0 for r in top] + [1e-9]), max_who=max(list(who.values()) + [1e-9]),
                recs={"done": rc["done"] or 0, "failed": rc["failed"] or 0}, keep=WATCH_KEEP_DAYS)


@app.get("/recordings", response_class=HTMLResponse)
def recordings_page(request: Request):
    v = _viewer(request)
    mine, args = ("owner=?", (v["username"],)) if v else ("1=1", ())
    with db.conn() as c:
        recs = c.execute(f"""SELECT * FROM recordings WHERE {mine} ORDER BY CASE status WHEN 'recording' THEN 0 WHEN 'scheduled' THEN 1
                            ELSE 2 END, CASE WHEN status IN ('recording','scheduled') THEN start ELSE -start END
                            LIMIT 500""", args).fetchall()
        rules = c.execute(f"""SELECT r.*, ch.name AS channel_name FROM record_rules r JOIN channels ch ON ch.id=r.channel_id
                              WHERE {mine.replace('owner', 'r.owner')} ORDER BY r.title""", args).fetchall()
        dls = [] if v else _download_rows(c)
        clash = tvguide.clashes(c)
    return page(request, "recordings.html", recs=recs, rules=rules, now=int(time.time()), rec_on=recorder.enabled(),
                folder=str(config.RECORDINGS or ""), dls=dls, clash=clash)


def _download_rows(c, where="1=1", args=()):
    return c.execute(f"""SELECT d.*, tt.name AS title, tt.year, tt.kind AS title_kind, e.season, e.episode, e.name AS episode_name
                         FROM vod_downloads d LEFT JOIN vod_titles tt ON tt.id=d.title_id
                         LEFT JOIN vod_episodes e ON d.kind='e' AND e.id=d.item_id WHERE {where}
                         ORDER BY CASE d.status WHEN 'downloading' THEN 0 WHEN 'paused' THEN 1 WHEN 'queued' THEN 2
                                  WHEN 'failed' THEN 3 ELSE 4 END, d.id LIMIT 1000""", args).fetchall()


def _dl_back(back_to, fallback):
    return back_to if back_to.startswith("/") and not back_to.startswith("//") else fallback


@app.post("/vod/{tid}/download")
def vod_download(tid: int, season: str = Form(""), episode: int = Form(0), back_to: str = Form("")):
    if not downloads.enabled():
        return back(_dl_back(back_to, "/recordings"), "Downloads need a recordings folder: set TK_RECORDINGS in your compose file.")
    with db.conn() as c:
        t = _title(c, tid)
    if t["kind"] == "film":
        n = downloads.add("f", [tid])
        what = "film"
    else:
        eps = vod.episodes(tid)
        if episode:
            ids = [e["id"] for e in eps if e["id"] == episode]
        elif season != "":
            ids = [e["id"] for e in eps if str(e["season"]) == season]
        else:
            ids = [e["id"] for e in eps]
        n = downloads.add("e", ids)
        what = "episode" if len(ids) == 1 else f"{n} episodes"
    dest = _dl_back(back_to, f"/{'films' if t['kind'] == 'film' else 'series'}/{tid}")
    if not n:
        return back(dest, "Already downloaded or in the queue.")
    return back(dest, f"Download queued ({what}). It runs in the background; see Recordings for progress.")


@app.post("/downloads/{dl_id}/cancel")
def download_cancel(dl_id: int):
    downloads.cancel(dl_id)
    return back("/recordings#downloads", "Done.")


@app.post("/downloads/{dl_id}/retry")
def download_retry(dl_id: int):
    with db.conn() as c:
        d = c.execute("SELECT kind, item_id FROM vod_downloads WHERE id=?", (dl_id,)).fetchone()
    if d:
        downloads.add(d["kind"], [d["item_id"]])
    return back("/recordings#downloads", "Queued again.")


@app.post("/downloads/clear")
def downloads_clear():
    with db.conn() as c:
        n = c.execute("DELETE FROM vod_downloads WHERE status IN ('done','cancelled','failed')").rowcount
    return back("/recordings#downloads", f"Cleared {n} from the list. Downloaded files stay where they are.")


@app.post("/recordings/{rid}/cancel")
def recording_cancel(request: Request, rid: int):
    with db.conn() as c:
        r = c.execute("SELECT owner FROM recordings WHERE id=?", (rid,)).fetchone()
        _own_or_admin(request, r["owner"] if r else None)
        if not recorder.cancel(c, rid):
            raise HTTPException(404, "no such recording")
    return back("/recordings", "Stopped.")


@app.post("/recordings/{rid}/delete")
def recording_delete(request: Request, rid: int, delete_file: str = Form("")):
    with db.conn() as c:
        r = c.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone()
        if not r:
            raise HTTPException(404, "no such recording")
        _own_or_admin(request, r["owner"])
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
def rule_delete(request: Request, rule_id: int):
    with db.conn() as c:
        r = c.execute("SELECT owner FROM record_rules WHERE id=?", (rule_id,)).fetchone()
        _own_or_admin(request, r["owner"] if r else None)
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


EPG_WAIT = 20             # seconds a guide request waits for a fresh cached file before taking the old one
_epg_builds = {}          # profile id -> task building its cached guide


def _epg_build(pid, base):
    """Start (or join) a background build of a profile's cached guide."""
    t = _epg_builds.get(pid)
    if t is None or t.done():
        async def run():
            try:
                secs = await asyncio.to_thread(outputs.build_cache, pid, base)
                log.info("guide file for profile %s built in %.1fs", pid, secs)
            except Exception as e:
                log.warning("guide file for profile %s: %s", pid, redact(str(e) or type(e).__name__)[:200])
                raise
        t = _epg_builds[pid] = asyncio.create_task(run())
    return t


async def _epg_file(pid, base):
    """Path of an up-to-date cached guide, or an older one if the rebuild is slow; None means build it live."""
    state = await asyncio.to_thread(outputs.cache_state, pid, base)
    gz = outputs.cache_paths(pid)[0]
    if state == "fresh":
        return gz
    t = _epg_build(pid, base)
    try:
        await asyncio.wait_for(asyncio.shield(t), EPG_WAIT)
        return gz
    except asyncio.TimeoutError:
        return gz if state == "stale" else None
    except Exception:
        return None


async def warm_guides():
    """Rebuild cached guides that went out of date (only profiles a server has already asked for)."""
    import json as _json
    d = config.DATA / "cache"
    if not d.is_dir():
        return
    for meta in d.glob("epg-*.json"):
        try:
            pid, base = int(meta.stem[4:]), _json.loads(meta.read_text())["base"]
        except (ValueError, KeyError, OSError):
            continue
        with db.conn() as c:
            gone = c.execute("SELECT 1 FROM profiles WHERE id=?", (pid,)).fetchone() is None
        if gone:
            outputs.drop_cache(pid)
            continue
        if await asyncio.to_thread(outputs.cache_state, pid, base) == "stale":
            try:
                await _epg_build(pid, base)
            except Exception:
                pass


@app.get("/o/{token}/epg.xml")
async def out_epg(request: Request, token: str):
    p = await asyncio.to_thread(_token_profile, token)
    base = base_url(request)
    f = await _epg_file(p["id"], base)
    if f is not None:
        return StreamingResponse(iterate_in_threadpool(outputs.gunzip_file(f)), media_type="application/xml")
    return StreamingResponse(outputs.xmltv(p["id"], base=base), media_type="application/xml")


@app.get("/o/{token}/epg.xml.gz")
async def out_epg_gz(request: Request, token: str):
    p = await asyncio.to_thread(_token_profile, token)
    base = base_url(request)
    f = await _epg_file(p["id"], base)
    if f is not None:
        return StreamingResponse(iterate_in_threadpool(outputs.read_file(f)), media_type="application/gzip")
    return StreamingResponse(outputs.gzip_chunks(outputs.xmltv(p["id"], base=base)), media_type="application/gzip")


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


def _variant(p):
    """(variant, language) a server gets: its transcode quality, else AAC audio if ticked, else the stream as it is."""
    v = p["transcode"] if p["transcode"] in transcode.PRESETS else ("aac" if p["audio_aac"] else "")
    return v, (p["audio_lang"] if v else "")


@app.get("/s/{token}/{cid:int}.ts")
@app.get("/s/{token}/{cid:int}")
async def out_stream(request: Request, token: str, cid: int):
    p = await asyncio.to_thread(_visible, token, cid)
    if not p:
        raise HTTPException(404, "unknown channel")
    label = f"{p['name']} · {auth.client_ip(request) or 'viewer'}"
    try:
        s, q = await manager.join(cid, label, *_variant(p))
    except NoStream as e:
        return PlainTextResponse(f"Channel unavailable: {e}", status_code=503)
    return StreamingResponse(manager.feed(s, q), media_type="video/mp2t",
                             headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- Xtream Codes output (TiviMate, IPTV Smarters...)

def _xt_account(request, user, password):
    """The account for an Xtream sign-in plus its line-up, or (None, None). With login switched off (TK_AUTH=off)
    any name works and gets the first server's line-up."""
    if not config.AUTH:
        acct = {"username": user or "tunerkit", "role": "admin", "profile_id": None, "vod": 1}
    else:
        try:
            acct = auth.check_app(user or "", password or "", auth.client_ip(request))
        except ValueError:
            return None, None
    with db.conn() as c:
        p = xtream_out.profile_for(c, acct)
        return (acct, dict(p)) if p else (None, None)


def _host_port(request):
    """Server details for Xtream apps, from the same address the stream links use (TK_BASE_URL if set)."""
    from urllib.parse import urlsplit
    u = urlsplit(base_url(request))
    return u.hostname or "", str(u.port or (443 if u.scheme == "https" else 80)), u.scheme or "http"


@app.api_route("/player_api.php", methods=["GET", "POST"])
async def xt_player_api(request: Request):
    q = dict(request.query_params)
    if request.method == "POST":
        q.update({k: v for k, v in (await request.form()).items() if isinstance(v, str)})
    acct, p = await asyncio.to_thread(_xt_account, request, q.get("username"), q.get("password"))
    if not acct:
        return JSONResponse(xtream_out.denied())
    action, base = q.get("action", ""), base_url(request)

    def work():
        with db.conn() as c:
            chans = outputs.channels_for(c, p)
            if action == "get_live_categories":
                return xtream_out.categories(chans)
            if action == "get_live_streams":
                return xtream_out.streams(chans, base, q.get("category_id") or None,
                                          catchup.days_by_channel(c, {x["id"] for x in chans}))
            if action in ("get_short_epg", "get_simple_data_table"):
                sid = int(q["stream_id"]) if q.get("stream_id", "").isdigit() else 0
                ch = next((x for x in chans if x["id"] == sid), None)
                if not ch:
                    return {"epg_listings": []}
                limit = (int(q["limit"]) if q.get("limit", "").isdigit() else 4) if action == "get_short_epg" else None
                return xtream_out.epg(c, ch, min(limit, 50) if limit else None,
                                      days=catchup.days_by_channel(c, {sid}).get(sid, 0))
            if action in _XT_VOD_ACTIONS:
                return _xt_vod(c, acct, action, q)
            host, port, scheme = _host_port(request)
            active = sum(1 for s in manager.info() for v in s.get("viewers", []) if str(v).startswith(acct["username"] + " ·"))
            return xtream_out.info(acct, q.get("password", ""), host, port, scheme, p["tuner_count"] or 1, active)
    return JSONResponse(await asyncio.to_thread(work))


_XT_VOD_ACTIONS = ("get_vod_categories", "get_vod_streams", "get_vod_info",
                   "get_series_categories", "get_series", "get_series_info")


def _xt_vod_ok(c, acct):
    """Films and series go to admins and to viewers allowed them, while films and series are switched on."""
    return vod.enabled(c) and (acct.get("role") == "admin" or bool(acct.get("vod")))


def _xt_vod_rows(c, kind):
    """Each title once (providers list some several times), from switched-on sources, by category then name."""
    return c.execute("""SELECT t.* FROM vod_titles t JOIN sources s ON s.id=t.source_id
                        WHERE t.kind=? AND s.enabled=1 AND t.id IN
                          (SELECT min(id) FROM vod_titles WHERE kind=? GROUP BY lower(name), coalesce(year, 0))
                        ORDER BY t.category COLLATE NOCASE, t.name COLLATE NOCASE""", (kind, kind)).fetchall()


def _xt_vod(c, acct, action, q):
    empty = {} if action.endswith("_info") else []
    if not _xt_vod_ok(c, acct):
        return empty
    kind = "series" if "series" in action else "film"
    cat = q.get("category_id") or None
    if action in ("get_vod_categories", "get_series_categories"):
        names = [r[0] for r in c.execute("""SELECT DISTINCT t.category FROM vod_titles t JOIN sources s ON s.id=t.source_id
                                            WHERE t.kind=? AND s.enabled=1 ORDER BY t.category COLLATE NOCASE""", (kind,))]
        return xtream_out.vod_categories(names)
    if action == "get_vod_streams":
        return xtream_out.vod_streams(_xt_vod_rows(c, "film"), cat)
    if action == "get_series":
        return xtream_out.series_list(_xt_vod_rows(c, "series"), cat)
    key = "vod_id" if action == "get_vod_info" else "series_id"
    tid = int(q[key]) if q.get(key, "").isdigit() else 0
    t = c.execute("""SELECT t.* FROM vod_titles t JOIN sources s ON s.id=t.source_id
                     WHERE t.id=? AND t.kind=? AND s.enabled=1""", (tid, kind)).fetchone()
    if t is None:
        return empty
    if kind == "film":
        if not t["details_at"]:
            vod.film_details(tid)                       # plot, year and length from the provider, once
            t = c.execute("SELECT * FROM vod_titles WHERE id=?", (tid,)).fetchone()
        return xtream_out.vod_info(t)
    return xtream_out.series_info(t, vod.episodes(tid))


@app.get("/movie/{username}/{password}/{item}")
@app.get("/series/{username}/{password}/{item}")
async def xt_vod_stream(request: Request, username: str, password: str, item: str):
    """A film (/movie/) or an episode (/series/) for an Xtream app, through the same proxy as the browser player."""
    acct, p = await asyncio.to_thread(_xt_account, request, username, password)
    if not acct:
        return PlainTextResponse("Wrong username or app password", status_code=401)
    with db.conn() as c:
        ok = _xt_vod_ok(c, acct)
    num = item.split(".", 1)[0]
    if not ok or not num.isdigit():
        raise HTTPException(404)
    kind = "f" if request.url.path.startswith("/movie/") else "e"
    return await _vod_proxy(request, kind, int(num), f"{acct['username']} · {auth.client_ip(request) or 'app'}")


@app.get("/panel_api.php")
async def xt_panel_api(request: Request):
    return await xt_player_api(request)


@app.get("/get.php")
async def xt_get(request: Request, username: str = "", password: str = ""):
    acct, p = await asyncio.to_thread(_xt_account, request, username, password)
    if not acct:
        return PlainTextResponse("Wrong username or app password", status_code=401)

    def work():
        with db.conn() as c:
            chans = outputs.channels_for(c, p)
            return xtream_out.m3u(chans, base_url(request), acct["username"], password,
                                  catchup.days_by_channel(c, {x["id"] for x in chans}))
    return PlainTextResponse(await asyncio.to_thread(work), media_type="audio/x-mpegurl",
                             headers={"Content-Disposition": 'attachment; filename="tunerkit.m3u"'})


@app.get("/xmltv.php")
async def xt_xmltv(request: Request, username: str = "", password: str = ""):
    acct, p = await asyncio.to_thread(_xt_account, request, username, password)
    if not acct:
        return PlainTextResponse("Wrong username or app password", status_code=401)
    base = base_url(request)
    f = await _epg_file(p["id"], base)
    if f is not None:
        return StreamingResponse(iterate_in_threadpool(outputs.gunzip_file(f)), media_type="application/xml")
    return StreamingResponse(outputs.xmltv(p["id"], base=base), media_type="application/xml")


@app.get("/live/{username}/{password}/{cid:int}.ts")
@app.get("/live/{username}/{password}/{cid:int}")
async def xt_live(request: Request, username: str, password: str, cid: int):
    acct, p = await asyncio.to_thread(_xt_account, request, username, password)
    if not acct:
        return PlainTextResponse("Wrong username or app password", status_code=401)
    if not await asyncio.to_thread(_visible, p["token"], cid):
        raise HTTPException(404, "unknown channel")
    label = f"{acct['username']} · {auth.client_ip(request) or 'app'}"
    try:
        s, q = await manager.join(cid, label, *_variant(p))
    except NoStream as e:
        return PlainTextResponse(f"Channel unavailable: {e}", status_code=503)
    return StreamingResponse(manager.feed(s, q), media_type="video/mp2t", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- catch-up (past shows from the provider's archive)

def _cu_show(c, cid, start):
    """The guide entry for a past show on this channel (stop, title), or None."""
    ch = c.execute("SELECT epg_source_id, epg_xml_id, name FROM channels WHERE id=?", (cid,)).fetchone()
    if not ch or not ch["epg_xml_id"]:
        return None
    return c.execute("SELECT * FROM programmes WHERE source_id=? AND xml_id=? AND start=?",
                     (ch["epg_source_id"], ch["epg_xml_id"], start)).fetchone()


def _cu_target(cid, start, stop, now):
    """(stream row, provider address) for this piece of the past, or (None, '')."""
    with db.conn() as c:
        st = catchup.stream_for(c, cid, start, now)
    if not st:
        return None, ""
    tz = ""
    try:
        tz = (json.loads(st["source_info"]) or {}).get("timezone", "") if st["source_info"] else ""
    except ValueError:
        pass
    return st, catchup.url_for(st, start, stop, now, tz)


class _EndStream(StreamingResponse):
    """A stream whose clean-up always runs: when it ends, when the player goes away mid-stream (Starlette then skips
    background tasks), and when the player left before it started."""

    def __init__(self, *a, on_end=None, **kw):
        super().__init__(*a, **kw)
        self._on_end = on_end

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._on_end:
                await self._on_end()


async def _cu_open(st, url, key, title, viewer):
    """Take a connection of the stream's source and open the provider's archive address.
    Returns (upstream response or None for HLS, close function) or a PlainTextResponse to send instead."""
    sid = st["source_id"]
    if (st["max_streams"] and manager.in_use(sid) >= st["max_streams"]
            and not (await downloads.give_way(sid) and manager.in_use(sid) < st["max_streams"])):
        return PlainTextResponse(f"All {st['max_streams']} of this source's connections are in use. Stop something else first.",
                                 status_code=503)
    vod.usage.open(sid, key, title, st["source_name"], viewer)
    closed = []

    async def close(up=None):
        if not closed:                                  # first, and without waiting: this can run while cancelled
            closed.append(1)
            vod.usage.close(sid, key)
        if up is not None:
            try:
                await up.aclose()
            except BaseException:
                pass
    if url.split("?", 1)[0].lower().endswith(".m3u8"):
        return None, close                              # ffmpeg reads HLS itself
    hdrs = {"User-Agent": config.USER_AGENT}
    extra = json.loads(st["headers"]) if st["headers"] else {}
    if extra.get("user_agent"):
        hdrs["User-Agent"] = extra["user_agent"]
    if extra.get("referrer"):
        hdrs["Referer"] = extra["referrer"]
    try:
        req = manager.client.build_request("GET", url, headers=hdrs, timeout=httpx.Timeout(connect=15, read=60, write=10, pool=10))
        up = await manager.client.send(req, stream=True, follow_redirects=True)
    except Exception as e:
        await close()
        log.warning("catch-up %s: %s", key, redact(str(e) or type(e).__name__)[:200])
        return PlainTextResponse("The provider didn't answer.", status_code=502)
    if up.status_code != 200:
        await close(up)
        return PlainTextResponse(f"The provider has no recording of this (HTTP {up.status_code}). It may be older than "
                                 "its catch-up keeps, or not archived on this channel.", status_code=502)
    return up, close


async def _ffmpeg_out(args_in, out_args, up, close, sid, key):
    """Run ffmpeg on the archive (piped in from `up`, or read by ffmpeg itself).
    Returns (body, stop): stop() ends everything and frees the connection. It is safe to call more than once, and
    must also run when the player leaves before the body was ever read (browsers often open a video twice)."""
    try:
        proc = await asyncio.create_subprocess_exec(*args_in, *out_args, stdin=asyncio.subprocess.PIPE if up else asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except (FileNotFoundError, PermissionError):
        await close(up)
        raise NoStream("ffmpeg is not installed")

    async def pump():
        try:
            async for chunk in up.aiter_bytes(1 << 16):
                vod.usage.sent(sid, key, len(chunk))
                proc.stdin.write(chunk)
                await proc.stdin.drain()
        except Exception:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
    feeder = asyncio.create_task(pump()) if up else None
    done = []

    async def stop():
        if done:
            return
        done.append(1)
        if feeder:
            feeder.cancel()
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await close(up)
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except BaseException:
            pass

    async def body():
        try:
            while True:
                chunk = await proc.stdout.read(1 << 16)
                if not chunk:
                    break
                if not up:
                    vod.usage.sent(sid, key, len(chunk))
                yield chunk
        finally:
            await stop()
    return body(), stop


def _cu_in(url, st, up):
    """ffmpeg input arguments: the piped archive, or the HLS address."""
    if up is not None:
        return [config.FFMPEG, "-hide_banner", "-nostats", "-loglevel", "error", "-fflags", "+genpts+discardcorrupt",
                "-f", "mpegts", "-i", "pipe:0"]
    extra = json.loads(st["headers"]) if st["headers"] else {}
    args = [config.FFMPEG, "-hide_banner", "-nostats", "-loglevel", "error", "-nostdin",
            "-user_agent", extra.get("user_agent") or config.USER_AGENT]
    if extra.get("referrer"):
        args += ["-headers", f"Referer: {extra['referrer']}\r\n"]
    return args + ["-extension_picky", "0", "-i", url]


@app.get("/catchup/{cid:int}", response_class=HTMLResponse)
def catchup_page(request: Request, cid: int, s: int = 0, o: int = 0):
    now = int(time.time())
    with db.conn() as c:
        _in_scope(c, request, cid)
        ch = _channel(c, cid)
        p = _cu_show(c, cid, s)
        days = catchup.days_by_channel(c, {cid}).get(cid, 0)
    if not p:
        raise HTTPException(404, "that show is no longer in the guide")
    if not catchup.available(days, p["start"], now):
        return back(f"/guide/show?c={cid}&s={s}", "This show can't be played again: it's outside the channel's catch-up.")
    length = max(1, (min(p["stop"], now) - p["start"]) // 60)
    o = max(0, min(o, length - 1))
    return page(request, "catchup.html", ch=ch, prog=p, now=now, o=o, length=length, live=p["stop"] > now, rec_on=recorder.enabled(),
                src=f"/catchup/{cid}/{p['start']}.mp4?o={o}")


@app.post("/catchup/{cid:int}/{start:int}/save")
def catchup_save(request: Request, cid: int, start: int):
    """Save a past show from the provider's archive into Recordings, like a recording made at the time."""
    here = f"/catchup/{cid}?s={start}"
    if not recorder.enabled():
        return back(here, "Saving is switched off: no recordings folder is set up (TK_RECORDINGS).")
    now = int(time.time())
    with db.conn() as c:
        _in_scope(c, request, cid)
        ch = _channel(c, cid)
        p = _cu_show(c, cid, start)
        days = catchup.days_by_channel(c, {cid}).get(cid, 0)
        if not p:
            raise HTTPException(404, "that show is no longer in the guide")
        if not catchup.available(days, p["start"], now):
            return back(here, "This show is outside the channel's catch-up, so it can't be saved.")
        if p["stop"] > now:
            return back(here, "This show is still on. Save it once it has finished, or record it from the TV Guide.")
        old = c.execute("SELECT id, status FROM recordings WHERE channel_id=? AND start=?", (cid, p["start"])).fetchone()
        if old and old["status"] in ("scheduled", "recording", "done"):
            return back("/recordings", "That show is already in Recordings.")
        if old:
            c.execute("DELETE FROM recordings WHERE id=?", (old["id"],))      # a failed or cancelled try: start again
        c.execute("""INSERT INTO recordings(channel_id, channel_name, title, sub_title, episode, descr, start, stop, created,
                                            owner, catchup) VALUES(?,?,?,?,?,?,?,?,?,?,1)""",
                  (cid, ch["name"], p["title"] or ch["name"], p["sub_title"] or "", p["episode"] or "", p["descr"] or "",
                   p["start"], p["stop"], now, _user(request) or None))
    recorder.poke()
    return back("/recordings", f"Saving '{p['title']}' from catch-up. It uses one of your provider's connections "
                               "until it's done, which is often quicker than the show's length.")


@app.get("/catchup/{cid:int}/{start:int}.mp4")
async def catchup_stream(request: Request, cid: int, start: int, o: int = 0):
    now = int(time.time())

    def look():
        with db.conn() as c:
            sc = _scope(c, request)
            if sc is not None and cid not in sc:
                return None
            return _cu_show(c, cid, start)
    p = await asyncio.to_thread(look)
    if not p:
        raise HTTPException(404, "no such show")
    begin = p["start"] + max(0, o) * 60
    st, url = await asyncio.to_thread(_cu_target, cid, p["start"], p["stop"], now)
    if not url:
        return PlainTextResponse("This channel has no catch-up for that time.", status_code=404)
    if begin != p["start"]:
        url = catchup.url_for(st, begin, p["stop"], now, (json.loads(st["source_info"] or "{}") or {}).get("timezone", ""))
    viewer = getattr(request.state, "user", None) or "browser " + (auth.client_ip(request) or "")
    key = f"cu{cid}-{begin}-{secrets.token_hex(3)}"
    r = await _cu_open(st, url, key, f"{p['title']} (catch-up)", viewer.strip())
    if isinstance(r, Response):
        return r
    up, close = r
    out = ["-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
           "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000", "pipe:1"]
    try:
        body, stop = await _ffmpeg_out(_cu_in(url, st, up), out, up, close, st["source_id"], key)
    except NoStream as e:
        return PlainTextResponse(f"Catch-up unavailable: {e}", status_code=503)
    return _EndStream(body, media_type="video/mp4", headers={"Cache-Control": "no-store"}, on_end=stop)


async def _xt_timeshift(request, username, password, cid, start_s, minutes):
    acct, p = await asyncio.to_thread(_xt_account, request, username, password)
    if not acct:
        return PlainTextResponse("Wrong username or app password", status_code=401)
    if not await asyncio.to_thread(_visible, p["token"], cid):
        raise HTTPException(404, "unknown channel")
    try:
        start = catchup.parse_xc_start(start_s)
    except ValueError:
        return PlainTextResponse("Bad start time", status_code=400)
    now = int(time.time())
    stop = start + max(1, min(int(minutes or 60), 24 * 60)) * 60
    st, url = await asyncio.to_thread(_cu_target, cid, start, stop - catchup.END_PAD, now)
    if not url:
        return PlainTextResponse("This channel has no catch-up for that time.", status_code=404)
    key = f"cu{cid}-{start}-{secrets.token_hex(3)}"
    r = await _cu_open(st, url, key, "catch-up", f"{acct['username']} · {auth.client_ip(request) or 'app'}")
    if isinstance(r, Response):
        return r
    up, close = r
    if up is not None:                                   # MPEG-TS from the provider: pass it on as it is

        async def body():
            try:
                async for chunk in up.aiter_bytes(1 << 16):
                    vod.usage.sent(st["source_id"], key, len(chunk))
                    yield chunk
            except (httpx.StreamClosed, httpx.ReadError, RuntimeError):
                pass
            finally:
                await close(up)
        return _EndStream(body(), media_type="video/mp2t", headers={"Cache-Control": "no-store"}, on_end=lambda: close(up))
    try:
        body, stop = await _ffmpeg_out(_cu_in(url, st, None), ["-map", "0:v?", "-map", "0:a?", "-c", "copy", "-f", "mpegts", "pipe:1"],
                                       None, close, st["source_id"], key)
    except NoStream as e:
        return PlainTextResponse(f"Catch-up unavailable: {e}", status_code=503)
    return _EndStream(body, media_type="video/mp2t", headers={"Cache-Control": "no-store"}, on_end=stop)


@app.get("/timeshift/{username}/{password}/{minutes:int}/{start}/{cid:int}.ts")
@app.get("/timeshift/{username}/{password}/{minutes:int}/{start}/{cid:int}")
async def xt_timeshift(request: Request, username: str, password: str, minutes: int, start: str, cid: int):
    return await _xt_timeshift(request, username, password, cid, start, minutes)


@app.get("/streaming/timeshift.php")
async def xt_timeshift_php(request: Request, username: str = "", password: str = "", stream: int = 0, start: str = "",
                           duration: int = 60):
    return await _xt_timeshift(request, username, password, stream, start, duration)


# ---------------------------------------------------------------- browser player

def _watch_list(c, request=None):
    """Channels to flick through: the TV Guide's channels (all switched-on ones if no output is on the guide);
    for a viewer, their own line-up."""
    sc = _scope(c, request) if request is not None else None
    if sc is not None:
        p = _viewer_profile(c, _viewer(request))
        return [{"id": r["id"], "name": r["name"], "number": r["number"], "logo": r["logo"]}
                for r in outputs.channels_for(c, p)] if p else []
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
        chans = _watch_list(c, request)
    if not chans:
        if _viewer(request):
            return back("/guide", "There are no channels in your line-up yet. Ask an admin.")
        return back("/channels", "Switch on a channel with a stream to watch it.")
    return RedirectResponse(f"/watch/{chans[0]['id']}", status_code=303)


@app.get("/watch/{cid:int}", response_class=HTMLResponse)
def watch_page(request: Request, cid: int):
    now = int(time.time())
    with db.conn() as c:
        _in_scope(c, request, cid)
        ch = _channel(c, cid)
        chans = _watch_list(c, request)
        ids = [r["id"] for r in chans]
        i = ids.index(cid) if cid in ids else -1
        prev_id = ids[i - 1] if ids and i > 0 else (ids[-1] if ids else None)
        next_id = ids[(i + 1) % len(ids)] if ids else None
        shows = c.execute("""SELECT title, start, stop FROM programmes WHERE source_id=? AND xml_id=? AND stop>?
                             ORDER BY start LIMIT 2""", (ch["epg_source_id"], ch["epg_xml_id"], now)).fetchall() \
            if ch["epg_xml_id"] else []
        cu_days = catchup.days_by_channel(c, {cid}).get(cid, 0)
    return page(request, "watch.html", ch=ch, chans=chans, prev_id=prev_id, next_id=next_id, shows=shows, now=now,
                cu_days=cu_days)


@app.get("/watch/{cid:int}/audio")
def watch_audio(request: Request, cid: int):
    with db.conn() as c:
        _in_scope(c, request, cid)
    s = manager.sessions.get(manager._key(cid))
    tracks = s.tracks if s else []
    return {"tracks": [{"i": i, "code": t.removesuffix("-ad"), "label": audio.label(t, i)} for i, t in enumerate(tracks)]}


@app.get("/watch/{cid:int}/live.mp4")
async def watch_stream(request: Request, cid: int, a: int = -1, lang: str = ""):
    def ok():
        with db.conn() as c:
            sc = _scope(c, request)
            return (sc is None or cid in sc) and c.execute("SELECT 1 FROM channels WHERE id=?", (cid,)).fetchone() is not None
    if not await asyncio.to_thread(ok):
        raise HTTPException(404, "no such channel")
    label = "browser " + (auth.client_ip(request) or "")
    try:
        s, q = await manager.join(cid, label.strip())
        body = await manager.browser_mp4(s, q, track=a if a >= 0 else None, lang=audio.code(lang))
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
