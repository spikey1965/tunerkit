"""Downloading films and episodes into the recordings folder, one at a time, giving way to live TV.

A download holds one of its source's connections. When a viewer (or a recording) needs that connection and none is
free, the download stops at once (status 'paused') and carries on from where it stopped once a connection is free again.
"""
import asyncio
import json
import logging
import shutil
import time
from pathlib import Path

import httpx

from . import config, db, vod
from .redact import redact

log = logging.getLogger("tunerkit.downloads")

CHUNK = 1 << 20
RESUME_AFTER = 30          # seconds to wait after giving way before trying again
SPARE_SPACE = 5 * 1024 ** 3

_yield = {}                # source_id -> time a viewer asked for the connection
_current = {"id": None, "source_id": None}
_wake = None


def enabled():
    return config.RECORDINGS is not None


def wake():
    if _wake:
        _wake.set()


def using(source_id):
    return _current["id"] is not None and _current["source_id"] == source_id


async def give_way(source_id, wait=8.0):
    """Called when a viewer needs a connection and none is free: stop a download on that source.
    Returns True once its connection has been given back."""
    if not using(source_id):
        return False
    _yield[source_id] = time.time()
    t0 = time.time()
    while using(source_id) and time.time() - t0 < wait:
        await asyncio.sleep(0.1)
    return not using(source_id)


# ---------------------------------------------------------------- queue

def _rel_path(c, kind, item_id):
    """Plex-style path inside the recordings folder, and the title id."""
    if kind == "f":
        t = c.execute("SELECT * FROM vod_titles WHERE id=? AND kind='film'", (item_id,)).fetchone()
        if t is None:
            raise LookupError
        folder = vod._title_folder(t)
        return f"Films/{folder}/{folder}.{t['container'] or 'mp4'}", t["id"]
    e = c.execute("SELECT * FROM vod_episodes WHERE id=?", (item_id,)).fetchone()
    if e is None:
        raise LookupError
    t = c.execute("SELECT * FROM vod_titles WHERE id=?", (e["title_id"],)).fetchone()
    show = vod._title_folder(t)
    se = f"S{e['season']:02d}E{e['episode']:02d}" if e["episode"] else vod._safe(e["name"] or e["ext_id"])
    return f"Series/{show}/Season {e['season']:02d}/{vod._safe(t['name'])} {se}.{e['container'] or 'mp4'}", t["id"]


def add(kind, ids):
    """Queue films ('f') or episodes ('e'). Returns how many were newly queued (or re-queued after failing)."""
    n = 0
    now = int(time.time())
    with db.conn() as c:
        for item_id in ids:
            try:
                rel, tid = _rel_path(c, kind, item_id)
            except LookupError:
                continue
            row = c.execute("SELECT status FROM vod_downloads WHERE kind=? AND item_id=?", (kind, item_id)).fetchone()
            if row and row["status"] in ("queued", "downloading", "paused", "done"):
                continue
            c.execute("""INSERT INTO vod_downloads(kind, item_id, title_id, path, status, created, updated) VALUES(?,?,?,?,'queued',?,?)
                         ON CONFLICT(kind, item_id) DO UPDATE SET status='queued', error=NULL, path=excluded.path, updated=excluded.updated""",
                      (kind, item_id, tid, rel, now, now))
            n += 1
    wake()
    return n


def cancel(dl_id):
    with db.conn() as c:
        d = c.execute("SELECT * FROM vod_downloads WHERE id=?", (dl_id,)).fetchone()
        if d is None:
            return
        if d["status"] == "done":
            c.execute("DELETE FROM vod_downloads WHERE id=?", (dl_id,))          # forget it; the file stays
            return
        c.execute("UPDATE vod_downloads SET status='cancelled', updated=? WHERE id=?", (int(time.time()), dl_id))
    if _current["id"] == dl_id:
        _current["cancel"] = True
    else:
        _part(d["path"]).unlink(missing_ok=True)


def _part(rel):
    p = config.RECORDINGS / rel
    return p.with_name(p.name + ".part")


# ---------------------------------------------------------------- the worker

def _next():
    """The oldest queued or paused download whose source has a free connection."""
    from .proxy import manager
    with db.conn() as c:
        rows = c.execute("""SELECT d.*, s.id AS source_id, s.max_streams, s.enabled AS source_enabled,
                                   coalesce(t.url, e.url) AS url, coalesce(t.headers, e.headers) AS headers,
                                   coalesce(t.name, tt.name) AS title
                            FROM vod_downloads d
                            LEFT JOIN vod_titles t ON d.kind='f' AND t.id=d.item_id
                            LEFT JOIN vod_episodes e ON d.kind='e' AND e.id=d.item_id
                            LEFT JOIN vod_titles tt ON tt.id=d.title_id
                            JOIN sources s ON s.id=tt.source_id
                            WHERE d.status IN ('queued','paused') ORDER BY d.status='paused' DESC, d.id""").fetchall()
    now = time.time()
    for r in rows:
        if not r["url"]:
            _finish(r["id"], "failed", "It's no longer on the source.")
            continue
        if not r["source_enabled"] or now - _yield.get(r["source_id"], 0) < RESUME_AFTER:
            continue
        if r["max_streams"] and manager.in_use(r["source_id"]) >= r["max_streams"]:
            continue
        return r
    return None


def _finish(dl_id, status, error=None, **extra):
    sets = ", ".join(f"{k}=?" for k in extra)
    with db.conn() as c:
        c.execute(f"UPDATE vod_downloads SET status=?, error=?, updated=?{', ' + sets if sets else ''} WHERE id=?",
                  (status, error, int(time.time()), *extra.values(), dl_id))


async def _download(d):
    from .proxy import manager
    final = config.RECORDINGS / d["path"]
    part = _part(d["path"])
    if final.exists():
        _finish(d["id"], "done", bytes=final.stat().st_size, total=final.stat().st_size)
        return
    part.parent.mkdir(parents=True, exist_ok=True)
    have = part.stat().st_size if part.exists() else 0
    hdrs = {"User-Agent": config.USER_AGENT}
    extra = json.loads(d["headers"]) if d["headers"] else {}
    if extra.get("user_agent"):
        hdrs["User-Agent"] = extra["user_agent"]
    if extra.get("referrer"):
        hdrs["Referer"] = extra["referrer"]
    if have:
        hdrs["Range"] = f"bytes={have}-"
    sid, key = d["source_id"], f"dl{d['id']}"
    _current.update(id=d["id"], source_id=sid, cancel=False)
    _yield.pop(sid, None)
    vod.usage.open(sid, key, d["title"], "", "download")
    status, error = "paused", None
    try:
        with db.conn() as c:
            c.execute("UPDATE vod_downloads SET status='downloading', error=NULL, updated=? WHERE id=?", (int(time.time()), d["id"]))
        req = manager.client.build_request("GET", d["url"], headers=hdrs, timeout=httpx.Timeout(connect=20, read=60, write=10, pool=10))
        up = await manager.client.send(req, stream=True)
        try:
            if up.status_code == 416 and have:              # already complete
                total = have
            elif up.status_code not in (200, 206):
                raise RuntimeError(f"the source answered HTTP {up.status_code}")
            else:
                if up.status_code == 200 and have:          # no resume support: start again
                    have = 0
                total = have + int(up.headers.get("content-length") or 0) or None
                free = shutil.disk_usage(part.parent).free
                if total and total - have + SPARE_SPACE > free:
                    raise RuntimeError(f"not enough space: needs {(total - have) / 1e9:.1f} GB, "
                                       f"{free / 1e9:.1f} GB free")
                with db.conn() as c:
                    c.execute("UPDATE vod_downloads SET total=?, bytes=? WHERE id=?", (total, have, d["id"]))
                last_save = time.time()
                with open(part, "ab" if have else "wb") as f:
                    async for chunk in up.aiter_bytes(CHUNK):
                        if _current.get("cancel"):
                            status = "cancelled"
                            break
                        if sid in _yield:
                            status, error = "paused", "Paused for live TV; carries on when a connection is free."
                            break
                        await asyncio.to_thread(f.write, chunk)
                        have += len(chunk)
                        vod.usage.sent(sid, key, len(chunk))
                        if time.time() - last_save > 2:
                            last_save = time.time()
                            with db.conn() as c:
                                c.execute("UPDATE vod_downloads SET bytes=?, updated=? WHERE id=?", (have, int(time.time()), d["id"]))
                    else:
                        status = "done"
                if status == "done" and total and have < total:
                    status, error = "paused", "The source stopped early; carries on from here."
                    _yield[sid] = time.time()               # wait a little before trying again
            if status == "done":
                part.replace(final)
                total = final.stat().st_size
                have = total
        finally:
            await up.aclose()
    except asyncio.CancelledError:
        status, error = "paused", "Tunerkit restarted; carries on from here."
        raise
    except Exception as e:
        status, error = "failed", redact(str(e) or type(e).__name__)[:300]
        log.warning("download %s failed: %s", d["id"], error)
    finally:
        vod.usage.close(sid, key)
        _current.update(id=None, source_id=None, cancel=False)
        if status == "cancelled":
            part.unlink(missing_ok=True)
        else:
            _finish(d["id"], status, error, bytes=have)
    if status == "done":
        log.info("downloaded %s", d["path"])


async def loop():
    global _wake
    _wake = asyncio.Event()
    with db.conn() as c:     # anything cut off by a restart carries on
        c.execute("UPDATE vod_downloads SET status='paused' WHERE status='downloading'")
    while True:
        try:
            d = await asyncio.to_thread(_next) if enabled() else None
            if d:
                await _download(d)
                continue
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("download loop: %s", redact(str(e) or type(e).__name__))
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), timeout=15)
        except asyncio.TimeoutError:
            pass
