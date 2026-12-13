"""Runs scheduled recordings: joins the shared channel stream like any viewer and appends it to a .ts file.
Shows saved from catch-up (catchup=1) are fetched from the provider's archive instead, as fast as it sends them."""
import asyncio
import json
import logging
import os
import time

from . import config, db, tvguide
from .proxy import NoStream, manager
from .redact import redact

log = logging.getLogger("tunerkit.recorder")
RETRY = 30
STALL_IO = 60         # seconds: ffmpeg gives up on a provider that sends nothing
STALL_KILL = 180      # seconds: a catch-up save whose file stops growing is ended
running = {}          # recording id -> task
_loop = None          # the event loop the recorder runs in, and its wake-up signal
_wake = None


def enabled():
    return config.RECORDINGS is not None


def _db(fn, *a, **kw):
    with db.conn() as c:
        return fn(c, *a, **kw)


def _set(c, rid, **kw):
    c.execute(f"UPDATE recordings SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), rid))


def _due(c, now):
    # anything that ended while we were down is missed; anything mid-way is picked up again
    c.execute("""UPDATE recordings SET status='failed', error='Tunerkit was not running at the time'
                 WHERE status IN ('scheduled','recording') AND catchup=0 AND stop+?<?""", (config.REC_AFTER, now))
    return [dict(r) for r in c.execute("""SELECT * FROM recordings WHERE status IN ('scheduled','recording')
                                          AND start-?<=? ORDER BY start""", (config.REC_BEFORE, now))]


def poke():
    """Look for due recordings now instead of at the next tick (after a booking or a catch-up save).
    Safe to call from any thread."""
    if _loop is not None and _wake is not None:
        try:
            _loop.call_soon_threadsafe(_wake.set)
        except RuntimeError:            # the loop has closed
            pass


async def loop():
    global _loop, _wake
    _loop, _wake = asyncio.get_running_loop(), asyncio.Event()
    await asyncio.sleep(3)
    last_rules = 0
    while True:
        try:
            now = int(time.time())
            if now - last_rules > 600:          # pick up newly listed episodes for series rules
                last_rules = now
                n = await asyncio.to_thread(_db, tvguide.apply_rules)
                if n:
                    log.info("series rules booked %d new recordings", n)
            if enabled():
                for rec in await asyncio.to_thread(_db, _due, now):
                    if rec["id"] not in running:
                        running[rec["id"]] = asyncio.create_task(record(rec))
        except Exception:
            log.exception("recorder")
        try:
            await asyncio.wait_for(_wake.wait(), 10)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


def _alert_failed(rec, why):
    from . import notify
    when = time.strftime("%a %d %b %H:%M", time.localtime(rec["start"]))
    notify.send(f"rec-{rec['id']}", "recording", f"Recording failed: {rec['title']}",
                f"{rec['title']} on {rec['channel_name']} ({when}) wasn't recorded: {why}")


async def stop_all():
    for t in list(running.values()):
        t.cancel()


async def record(rec):
    if rec.get("catchup"):
        return await save_catchup(rec)
    rid = rec["id"]
    rel = rec["path"] or tvguide.rec_path(rec)
    path = config.RECORDINGS / rel
    end = rec["stop"] + config.REC_AFTER
    written = rec["bytes"] or 0
    err = ""
    try:
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(_db, _set, rid, status="recording", path=rel, error="")
        log.info("recording %s on %s -> %s", rec["title"], rec["channel_name"], rel)
        fd = await asyncio.to_thread(os.open, path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o664)
        try:
            while time.time() < end:
                if not rec["channel_id"]:
                    err = "the channel was deleted"
                    break
                try:
                    s, q = await manager.join(rec["channel_id"], "recording")
                except NoStream as e:
                    err = redact(str(e))
                    await asyncio.to_thread(_db, _set, rid, error=f"waiting for a stream: {err}"[:300])
                    await asyncio.sleep(min(RETRY, max(1, end - time.time())))
                    continue
                try:
                    while True:
                        left = end - time.time()
                        if left <= 0:
                            break
                        try:
                            chunk = await asyncio.wait_for(q.get(), timeout=left)
                        except asyncio.TimeoutError:
                            break
                        if chunk is None:          # stream ended or we fell behind: join again
                            break
                        await asyncio.to_thread(os.write, fd, chunk)
                        written += len(chunk)
                finally:
                    manager.leave(s, q)
                await asyncio.to_thread(_db, _set, rid, bytes=written)
        finally:
            os.close(fd)
        status = "done" if written > 0 else "failed"
        await asyncio.to_thread(_db, _set, rid, status=status, bytes=written,
                                error="" if written else (err or "no data received"))
        log.info("recording %s finished: %s, %.1f MB", rec["title"], status, written / 1e6)
        if status == "failed":
            await asyncio.to_thread(_alert_failed, rec, err or "no data received")
    except asyncio.CancelledError:
        await asyncio.to_thread(_db, _set, rid, bytes=written)   # stays 'recording': resumed after a restart
        raise
    except Exception as e:
        log.exception("recording %s", rid)
        await asyncio.to_thread(_db, _set, rid, status="failed", bytes=written, error=redact(str(e))[:300])
        await asyncio.to_thread(_alert_failed, rec, redact(str(e))[:200])
    finally:
        running.pop(rid, None)


async def save_catchup(rec):
    """Fetch a past show from the provider's archive into the recordings folder. Uses one of the source's
    connections while it runs, waits for one when they're all in use, and starts again after a restart."""
    from . import catchup, downloads, vod
    rid = rec["id"]
    rel = rec["path"] or tvguide.rec_path(rec)
    path = config.RECORDINGS / rel
    key = f"cs{rid}"
    err = ""
    proc = None
    opened = None
    try:
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(_db, _set, rid, status="recording", path=rel, error="")
        while True:
            now = int(time.time())
            st, url = await asyncio.to_thread(_db, catchup.target, rec["channel_id"] or 0, rec["start"], rec["stop"], now)
            if not url:
                err = "the show is no longer in the channel's catch-up"
                break
            sid = st["source_id"]
            if (st["max_streams"] and manager.in_use(sid) >= st["max_streams"]
                    and not (await downloads.give_way(sid) and manager.in_use(sid) < st["max_streams"])):
                await asyncio.to_thread(_db, _set, rid, error="waiting for a free connection")
                await asyncio.sleep(RETRY)
                continue
            break
        if not err:
            vod.usage.open(sid, key, f"{rec['title']} (saving from catch-up)", st["source_name"], "recording")
            opened = sid
            extra = json.loads(st["headers"]) if st["headers"] else {}
            args = [config.FFMPEG, "-hide_banner", "-nostats", "-loglevel", "error", "-nostdin", "-y",
                    "-user_agent", extra.get("user_agent") or config.USER_AGENT]
            if extra.get("referrer"):
                args += ["-headers", f"Referer: {extra['referrer']}\r\n"]
            if url.split("?", 1)[0].lower().endswith(".m3u8"):
                args += ["-extension_picky", "0"]            # HLS archives often name their parts oddly
            if url.lower().startswith(("http:", "https:")):
                args += ["-rw_timeout", str(STALL_IO * 1_000_000)]   # give up when the provider sends nothing
            args += ["-i", url, "-map", "0:v:0?", "-map", "0:a?", "-c", "copy",
                     "-t", str(rec["stop"] - rec["start"] + 60), "-f", "mpegts", str(path)]
            log.info("saving %s from catch-up -> %s", rec["title"], rel)
            proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            seen, grew, stalled = 0, time.monotonic(), False
            while True:
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                    break
                except asyncio.TimeoutError:
                    pass
                size = path.stat().st_size if path.exists() else 0
                if size > seen:
                    grew = time.monotonic()
                elif time.monotonic() - grew > STALL_KILL:     # the provider stopped sending: don't wait forever
                    stalled = True
                    proc.kill()
                    await proc.wait()
                    break
                vod.usage.sent(sid, key, max(0, size - seen))
                seen = size
                await asyncio.to_thread(_db, _set, rid, bytes=size)
            tail = (await proc.stderr.read()).decode(errors="replace").strip().splitlines()
            if proc.returncode and tail and not stalled:
                err = redact(tail[-1])[:200]
        written = path.stat().st_size if path.exists() else 0
        ok = written > 100_000 and not (proc and proc.returncode and written < 1_000_000)
        short = ok and proc is not None and (stalled or proc.returncode != 0)
        note = ("The provider stopped sending part way through, so the file may be short. Remove it and save again "
                "to retry." if short else "")
        await asyncio.to_thread(_db, _set, rid, status="done" if ok else "failed", bytes=written,
                                error=note if ok else (err or ("the provider stopped sending" if stalled
                                                               else "the provider sent nothing")))
        log.info("catch-up save %s: %s, %.1f MB", rec["title"], "done" if ok else "failed", written / 1e6)
        if not ok:
            await asyncio.to_thread(_alert_failed, rec, err or "the provider sent nothing")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("catch-up save %s", rid)
        await asyncio.to_thread(_db, _set, rid, status="failed", error=redact(str(e))[:300])
    finally:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        if opened is not None:
            from . import vod
            vod.usage.close(opened, key)
        running.pop(rid, None)


def cancel(c, rid):
    r = c.execute("SELECT status FROM recordings WHERE id=?", (rid,)).fetchone()
    if not r:
        return False
    t = running.get(rid)
    if t:
        t.cancel()
    if r["status"] in ("scheduled", "recording"):
        _set(c, rid, status="cancelled" if r["status"] == "scheduled" else "done")
    return True
