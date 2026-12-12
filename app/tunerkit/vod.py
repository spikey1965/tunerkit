"""Films and series (video on demand): storing them, fetching episodes, and the .strm library for Jellyfin and Emby."""
import json
import logging
import re
import secrets
import time
from pathlib import Path

from . import config, db
from .parsers import m3u, xtream

log = logging.getLogger("tunerkit.vod")

EPISODES_MAX_AGE = 24 * 3600


def enabled(c=None):
    if c is None:
        return db.get_setting("vod", "1") == "1"
    r = c.execute("SELECT value FROM settings WHERE key='vod'").fetchone()
    return (r["value"] if r else "1") == "1"


def share_on():
    """The Plex share: the library offered as folders of films (for rclone to serve to Plex)."""
    return db.get_setting("vod_share", "0") == "1"


def library_on():
    return bool(config.VOD_LIBRARY) or share_on()


def token():
    """Secret part of the addresses written into .strm files (Jellyfin and Emby fetch them without a login)."""
    t = db.get_setting("vod_token")
    if not t:
        t = secrets.token_urlsafe(18)
        db.set_setting("vod_token", t)
    return t


# ---------------------------------------------------------------- storing what a source offers

def store(c, source_id, films, series, episodes_by_series=None):
    """Upsert a source's films and series and drop the ones it no longer has. Returns (films, series) counts.
    episodes_by_series: {series ext_id: [episode dicts]} for sources that list episodes up front (playlists)."""
    now = time.time_ns()
    have = dict(c.execute("SELECT kind, COUNT(*) FROM vod_titles WHERE source_id=? GROUP BY kind", (source_id,)).fetchall())
    keep = [k for k, items in (("film", films), ("series", series))
            if have.get(k, 0) >= 20 and len(items) < have[k] // 2]       # an empty or half-size reply is a provider hiccup
    if keep:
        log.warning("source %s sent far fewer %s than before; keeping the old list", source_id, " and ".join(keep))
    first_seen = int(time.time())          # most panels send no "added" date: remember when Tunerkit first saw it
    for kind, items in (("film", films), ("series", series)):
        if kind in keep:
            continue
        rows = [(source_id, kind, i["ext_id"], i["name"], i.get("year"), i.get("category") or "", i.get("poster") or "",
                 i.get("plot") or "", i.get("genre") or "", i.get("rating"), i.get("url") or "", i.get("container") or "",
                 json.dumps(i["headers"]) if i.get("headers") else "", i.get("added") or first_seen, now) for i in items]
        c.executemany(
            """INSERT INTO vod_titles(source_id, kind, ext_id, name, year, category, poster, plot, genre, rating, url, container,
                                      headers, added, seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source_id, kind, ext_id) DO UPDATE SET name=excluded.name, year=coalesce(excluded.year, year),
                 category=excluded.category, poster=CASE WHEN excluded.poster!='' THEN excluded.poster ELSE poster END,
                 plot=CASE WHEN excluded.plot!='' THEN excluded.plot ELSE plot END, genre=excluded.genre,
                 rating=coalesce(excluded.rating, rating), url=excluded.url, container=excluded.container,
                 headers=excluded.headers, added=coalesce(added, excluded.added), seen=excluded.seen""", rows)
    for kind in ("film", "series"):
        if kind not in keep:
            c.execute("DELETE FROM vod_titles WHERE source_id=? AND kind=? AND seen<?", (source_id, kind, now))
    if episodes_by_series is not None:
        ids = {r["ext_id"]: r["id"] for r in c.execute("SELECT ext_id, id FROM vod_titles WHERE source_id=? AND kind='series'",
                                                        (source_id,))}
        for ext, eps in episodes_by_series.items():
            if ext in ids:
                _store_episodes(c, ids[ext], eps)
    return len(films), len(series)


def _store_episodes(c, title_id, eps):
    now = time.time_ns()
    c.executemany(
        """INSERT INTO vod_episodes(title_id, ext_id, season, episode, name, plot, duration, url, container, headers, seen)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(title_id, ext_id) DO UPDATE SET season=excluded.season, episode=excluded.episode, name=excluded.name,
             plot=excluded.plot, duration=excluded.duration, url=excluded.url, container=excluded.container,
             headers=excluded.headers, seen=excluded.seen""",
        [(title_id, e["ext_id"], e.get("season") or 0, e.get("episode") or 0, e.get("name") or "", e.get("plot") or "",
          str(e.get("duration") or ""), e["url"], e.get("container") or "", json.dumps(e["headers"]) if e.get("headers") else "",
          now) for e in eps])
    c.execute("DELETE FROM vod_episodes WHERE title_id=? AND seen<?", (title_id, now))
    c.execute("UPDATE vod_titles SET details_at=? WHERE id=?", (int(time.time()), title_id))


def split_playlist(entries):
    """Split playlist entries into (live entries, films, series, episodes_by_series)."""
    live, films, shows, eps = [], [], {}, {}
    for e in entries:
        if not m3u.is_vod(e["url"]):
            live.append(e)
            continue
        ext = e["url"].split("?", 1)[0].rsplit(".", 1)[-1].lower()
        ext = ext if len(ext) <= 4 and ext.isalnum() else "mp4"
        kind = m3u.vod_entry(e)
        if kind[0] == "film":
            films.append({"ext_id": e["ext_id"], "name": kind[1] or e["name"], "year": kind[2], "category": e["group"],
                          "poster": e["logo"], "url": e["url"], "container": ext, "headers": e.get("headers")})
        else:
            show = kind[1]
            key = f"{show.lower()}|{e['group']}"
            if key not in shows:
                shows[key] = {"ext_id": key, "name": show, "category": e["group"], "poster": e["logo"]}
                eps[key] = []
            eps[key].append({"ext_id": e["ext_id"], "season": kind[2], "episode": kind[3], "name": kind[4],
                             "url": e["url"], "container": ext, "headers": e.get("headers")})
    return live, films, list(shows.values()), eps


def refresh_xtream(c, src, client):
    """Films and series for an Xtream source. Returns a short summary, or '' when VOD is switched off."""
    if not enabled(c):
        return ""
    films, series = xtream.vod(client, src["url"], src["username"], src["password"])
    f, s = store(c, src["id"], films, series)
    return f"{f} films, {s} series"


# ---------------------------------------------------------------- details fetched when a title is opened

def _client():
    from .catalog import _client as cl
    return cl()


def episodes(title_id, force=False):
    """A series' episodes, fetched from an Xtream source when missing or older than a day."""
    with db.conn() as c:
        t = c.execute("""SELECT t.*, s.kind AS source_kind, s.url AS source_url, s.username, s.password FROM vod_titles t
                         JOIN sources s ON s.id=t.source_id WHERE t.id=?""", (title_id,)).fetchone()
    if t is None:
        return []
    if t["source_kind"] == "xtream" and (force or not t["details_at"] or time.time() - t["details_at"] > EPISODES_MAX_AGE):
        try:
            with _client() as cl:
                eps = xtream.series_episodes(cl, t["source_url"], t["username"], t["password"], t["ext_id"])
            with db.conn() as c:
                _store_episodes(c, title_id, eps)
        except Exception as e:
            log.warning("episodes for series %s: %s", title_id, type(e).__name__)
    with db.conn() as c:
        return c.execute("SELECT * FROM vod_episodes WHERE title_id=? ORDER BY season, episode, name", (title_id,)).fetchall()


def film_details(title_id):
    """Fill in a film's plot, year and length from an Xtream source, once."""
    with db.conn() as c:
        t = c.execute("""SELECT t.*, s.kind AS source_kind, s.url AS source_url, s.username, s.password FROM vod_titles t
                         JOIN sources s ON s.id=t.source_id WHERE t.id=?""", (title_id,)).fetchone()
    if t is None or t["details_at"] or t["source_kind"] != "xtream":
        return
    info = {}
    try:
        with _client() as cl:
            info = xtream.film_info(cl, t["source_url"], t["username"], t["password"], t["ext_id"])
    except Exception as e:
        log.warning("details for film %s: %s", title_id, type(e).__name__)
    with db.conn() as c:
        c.execute("""UPDATE vod_titles SET plot=CASE WHEN ?!='' THEN ? ELSE plot END, year=coalesce(?, year),
                     duration=?, genre=CASE WHEN ?!='' THEN ? ELSE genre END, rating=coalesce(?, rating), details_at=? WHERE id=?""",
                  (info.get("plot") or "", info.get("plot") or "", info.get("year"), str(info.get("duration") or ""),
                   info.get("genre") or "", info.get("genre") or "", info.get("rating"), int(time.time()), title_id))


# ---------------------------------------------------------------- .strm library for Jellyfin and Emby

_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def _safe(name):
    s = _BAD.sub(" ", name or "").strip(" .")
    return " ".join(s.split())[:120] or "Untitled"


def _title_folder(t):
    return _safe(f"{t['name']} ({t['year']})" if t["year"] else t["name"])


def library_entries(c):
    """Everything marked for the library: [(path without extension, 'f' or 'e', id, extension, size, added)]."""
    out, used = [], set()
    for t in c.execute("SELECT * FROM vod_titles WHERE in_library=1 ORDER BY id").fetchall():
        folder = _title_folder(t)
        top = "Films" if t["kind"] == "film" else "Series"
        if (top, folder.lower()) in used:
            folder = f"{folder} [{t['id']}]"
        used.add((top, folder.lower()))
        if t["kind"] == "film":
            out.append((f"Films/{folder}/{folder}", "f", t["id"], t["container"] or "mp4", t["size"], t["added"]))
            continue
        seen = set()
        for e in c.execute("SELECT * FROM vod_episodes WHERE title_id=? ORDER BY season, episode, id", (t["id"],)):
            se = f"S{e['season']:02d}E{e['episode']:02d}" if e["episode"] else _safe(e["name"] or e["ext_id"])
            rel = f"Series/{folder}/Season {e['season']:02d}/{_safe(t['name'])} {se}"
            if rel.lower() in seen:
                rel = f"{rel} [{e['id']}]"
            seen.add(rel.lower())
            out.append((rel, "e", e["id"], e["container"] or "mp4", e["size"], t["added"]))
    return out


def library_plan(c, base):
    """{relative path: .strm contents} for everything marked for the library."""
    tok = token()
    return {f"{rel}.strm": f"{base}/v/{tok}/{kind}/{item_id}.{ext}\n" for rel, kind, item_id, ext, _, _ in library_entries(c)}


# ---------------------------------------------------------------- the Plex share (folders that rclone serves)

_tree = {"at": 0, "dirs": None}
TREE_AGE = 30


def share_tree():
    """{folder path: {name: None for a folder, or (kind, id, size, added)}} of library files whose size is known."""
    if _tree["dirs"] is not None and time.time() - _tree["at"] < TREE_AGE:
        return _tree["dirs"]
    dirs = {"": {}}
    with db.conn() as c:
        entries = library_entries(c)
    for rel, kind, item_id, ext, size, added in entries:
        if not size:
            continue                       # rclone needs every file's size; it's filled in the background
        parts = rel.split("/")
        for i in range(1, len(parts)):
            parent, name = "/".join(parts[:i - 1]), parts[i - 1]
            dirs.setdefault(parent, {})[name] = None
            dirs.setdefault("/".join(parts[:i]), {})
        dirs["/".join(parts[:-1])][f"{parts[-1]}.{ext}"] = (kind, item_id, size, added)
    _tree.update(at=time.time(), dirs=dirs)
    return dirs


def forget_tree():
    _tree["dirs"] = None


def share_signature():
    """Changes whenever a file appears in or leaves the share."""
    import hashlib
    h = hashlib.sha1(usedforsecurity=False)   # only spots changes
    for d, items in sorted(share_tree().items()):
        for n, v in sorted(items.items()):
            if v is not None:
                h.update(f"{d}/{n}\n".encode())
    return h.hexdigest()


# ---------------------------------------------------------------- telling Plex to look again

PLEX_PATH_DEFAULT = "/data/tunerkit-vod"


def plex_settings():
    return (db.get_setting("plex_url", "").rstrip("/"), db.get_setting("plex_token", ""),
            db.get_setting("plex_share_path", PLEX_PATH_DEFAULT).rstrip("/"))


def plex_libraries(client=None):
    """The Plex libraries whose folders are inside the share: [(key, title, [paths])]."""
    import xml.etree.ElementTree as ET
    url, tok, path = plex_settings()
    if not url or not tok:
        raise ValueError("Set Plex's address and token first.")
    own = client is None
    client = client or _client()
    try:
        r = client.get(f"{url}/library/sections", headers={"X-Plex-Token": tok, "Accept": "application/xml"}, timeout=10)
        if r.status_code == 401:
            raise ValueError("Plex refused the token.")
        r.raise_for_status()
        out = []
        for d in ET.fromstring(r.text).findall("Directory"):
            locs = [loc.get("path", "") for loc in d.findall("Location")]
            if any(p == path or p.startswith(path + "/") for p in locs):
                out.append((d.get("key"), d.get("title"), locs))
        return out
    finally:
        if own:
            client.close()


def plex_scan():
    """Ask Plex to rescan its share libraries. Returns a summary."""
    url, tok, _ = plex_settings()
    with _client() as client:
        libs = plex_libraries(client)
        if not libs:
            return "no Plex library uses the share's folders yet"
        for key, _, _ in libs:
            client.get(f"{url}/library/sections/{key}/refresh", headers={"X-Plex-Token": tok}, timeout=10).raise_for_status()
    return "Plex is rescanning " + ", ".join(t for _, t, _ in libs)


def fill_sizes(wait=120):
    """Ask the source for the size of each library file that has none yet (one small request each, one at a time,
    only while a connection is free). Returns how many were found."""
    from .proxy import manager
    with db.conn() as c:
        todo = [(kind, item_id) for _, kind, item_id, _, size, _ in library_entries(c) if not size]
    found = 0
    with _client() as client:
        for kind, item_id in todo:
            with db.conn() as c:
                if kind == "f":
                    r = c.execute("""SELECT t.url, t.headers, s.id AS sid, s.max_streams FROM vod_titles t
                                     JOIN sources s ON s.id=t.source_id WHERE t.id=?""", (item_id,)).fetchone()
                else:
                    r = c.execute("""SELECT e.url, e.headers, s.id AS sid, s.max_streams FROM vod_episodes e
                                     JOIN vod_titles t ON t.id=e.title_id JOIN sources s ON s.id=t.source_id
                                     WHERE e.id=?""", (item_id,)).fetchone()
            if r is None or not r["url"]:
                continue
            t0 = time.time()
            while r["max_streams"] and manager.in_use(r["sid"]) >= r["max_streams"]:
                if time.time() - t0 > wait:
                    return found
                time.sleep(2)
            hdrs = {"User-Agent": config.USER_AGENT, "Range": "bytes=0-0"}
            extra = json.loads(r["headers"]) if r["headers"] else {}
            if extra.get("user_agent"):
                hdrs["User-Agent"] = extra["user_agent"]
            key = f"sz{kind}{item_id}"
            usage.open(r["sid"], key, "checking file size", "", "Plex share")
            size = None
            try:
                with client.stream("GET", r["url"], headers=hdrs) as resp:
                    cr = resp.headers.get("content-range", "")
                    if resp.status_code == 206 and "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                        size = int(cr.rsplit("/", 1)[1])
                    elif resp.status_code == 200 and (resp.headers.get("content-length") or "").isdigit():
                        size = int(resp.headers["content-length"])
            except Exception as e:
                log.info("size of %s%s: %s", kind, item_id, type(e).__name__)
            finally:
                usage.close(r["sid"], key)
            if size:
                with db.conn() as c:
                    c.execute(f"UPDATE {'vod_titles' if kind == 'f' else 'vod_episodes'} SET size=? WHERE id=?", (size, item_id))
                found += 1
            time.sleep(0.3)
    if found:
        forget_tree()
    return found


def sync_library():
    """Write the .strm files for titles marked for the library and remove the ones no longer wanted.
    Only touches .strm files under <library>/Films and <library>/Series. Returns a summary."""
    lib = config.VOD_LIBRARY
    if not library_on():
        return "no library folder set"
    if not enabled():
        return "films and series are switched off; library left as it is"
    if lib and not config.BASE_URL:
        raise ValueError("Set Tunerkit's address on the Settings page first: Jellyfin and Emby need it to play the films.")
    # fetch missing episode lists first (one request per series, outside any transaction)
    with db.conn() as c:
        todo = [r["id"] for r in c.execute("""SELECT t.id FROM vod_titles t JOIN sources s ON s.id=t.source_id
                                              WHERE t.in_library=1 AND t.kind='series' AND s.kind='xtream'
                                              AND (t.details_at IS NULL OR t.details_at<?)""", (int(time.time()) - EPISODES_MAX_AGE,))]
    for tid in todo:
        episodes(tid)
        time.sleep(0.5)
    forget_tree()
    share = ""
    if share_on():
        share = f"; Plex share: {fill_sizes()} file sizes found"
    if not lib:
        return "library updated" + share
    with db.conn() as c:
        want = library_plan(c, config.BASE_URL)
    lib = Path(lib)
    written = removed = 0
    for rel, text in want.items():
        f = lib / rel
        if not f.is_file() or f.read_text(errors="replace") != text:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
            written += 1
    for top in ("Films", "Series"):
        d = lib / top
        if not d.is_dir():
            continue
        for f in d.rglob("*.strm"):
            if str(f.relative_to(lib)) not in want:
                f.unlink()
                removed += 1
        for sub in sorted((p for p in d.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            try:
                sub.rmdir()                # only succeeds when empty
            except OSError:
                pass
    return f"{len(want)} files in the library ({written} written, {removed} removed){share}"


# ---------------------------------------------------------------- connections in use (they count toward a source's limit)

class Usage:
    """Films and episodes being played, per source. One playback counts once, however many range requests it makes.
    An item with no data sent for IDLE seconds counts as finished even if its clean-up never ran (a dropped tab)."""
    IDLE = 90

    def __init__(self):
        self.active = {}             # (source_id, item key) -> {"open", "title", "source", "viewer", "started", "last", "bytes"}

    def _live(self):
        now = time.time()
        for k in [k for k, v in self.active.items() if now - v["last"] > self.IDLE]:
            self.active.pop(k, None)
        return self.active

    def count(self, source_id):
        return sum(1 for (sid, _), v in self._live().items() if sid == source_id)

    def has(self, source_id, key):
        return (source_id, key) in self._live()

    def open(self, source_id, key, title="", source="", viewer=""):
        now = time.time()
        v = self.active.setdefault((source_id, key), {"open": 0, "title": title, "source": source, "viewer": viewer,
                                                       "started": now, "last": now, "bytes": 0})
        v["open"] += 1
        v["last"] = now

    def sent(self, source_id, key, n):
        v = self.active.get((source_id, key))
        if v:
            v["bytes"] += n
            v["last"] = time.time()

    def close(self, source_id, key):
        v = self.active.get((source_id, key))
        if v:
            v["open"] -= 1
            if v["open"] <= 0:
                self.active.pop((source_id, key), None)

    def info(self):
        """Same shape as the live-channel sessions, for the Dashboard and /api/sessions."""
        now = time.time()
        return [{"channel": v["title"], "source": v["source"],
                 "stream": "download" if key.startswith("dl") else "film" if key.startswith("f") else "episode",
                 "mode": "download" if key.startswith("dl") else "Plex share" if v["viewer"] == "Plex share" else "on demand", "viewers": [v["viewer"]] if v["viewer"] else [], "seconds": int(now - v["started"]),
                 "mbytes": round(v["bytes"] / 1e6, 1), "kbps": int(v["bytes"] * 8 / 1000 / max(1, now - v["started"])),
                 "source_id": sid, "item": key, "streams": v["open"]}
                for (sid, key), v in self._live().items()]


usage = Usage()
