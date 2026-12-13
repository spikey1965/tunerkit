"""Runs scheduled recordings: joins the shared channel stream like any viewer and appends it to a .ts file."""
import asyncio
import logging
import os
import time

from . import config, db, tvguide
from .proxy import NoStream, manager
from .redact import redact

log = logging.getLogger("tunerkit.recorder")
RETRY = 30
running = {}          # recording id -> task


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
                 WHERE status IN ('scheduled','recording') AND stop+?<?""", (config.REC_AFTER, now))
    return [dict(r) for r in c.execute("""SELECT * FROM recordings WHERE status IN ('scheduled','recording')
                                          AND start-?<=? ORDER BY start""", (config.REC_BEFORE, now))]


async def loop():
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
        await asyncio.sleep(10)


def _alert_failed(rec, why):
    from . import notify
    when = time.strftime("%a %d %b %H:%M", time.localtime(rec["start"]))
    notify.send(f"rec-{rec['id']}", "recording", f"Recording failed: {rec['title']}",
                f"{rec['title']} on {rec['channel_name']} ({when}) wasn't recorded: {why}")


async def stop_all():
    for t in list(running.values()):
        t.cancel()


async def record(rec):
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
