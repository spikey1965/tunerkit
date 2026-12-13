"""Alerts to your phone: Gotify, ntfy or any webhook. Each kind of alert is sent at most once per cool-down, so a
source that keeps failing (it's retried every hour) doesn't flood you."""
import json
import logging
import time

import httpx

from . import config, db

log = logging.getLogger("tunerkit.notify")
KINDS = ("off", "gotify", "ntfy", "webhook")
COOLDOWN = {"source": 12 * 3600, "epg": 24 * 3600, "recording": 0, "expiry": 0, "disk": 24 * 3600, "test": 0}
DISK_LOW_GB = 10
transport = None          # tests swap in an httpx.MockTransport


def settings():
    return {"kind": db.get_setting("notify_kind", "off") or "off", "url": db.get_setting("notify_url", "") or "",
            "token": db.get_setting("notify_token", "") or ""}


def on():
    s = settings()
    return s["kind"] != "off" and bool(s["url"])


def _sent():
    try:
        return json.loads(db.get_setting("notify_sent", "{}") or "{}")
    except ValueError:
        return {}


def due(key, group):
    """True if an alert with this key hasn't been sent within its group's cool-down (0 = only ever once)."""
    last = _sent().get(key)
    if last is None:
        return True
    cool = COOLDOWN.get(group, 3600)
    return bool(cool) and time.time() - last > cool


def _mark(key):
    sent = _sent()
    sent[key] = int(time.time())
    cutoff = time.time() - 30 * 86400
    db.set_setting("notify_sent", json.dumps({k: v for k, v in sent.items() if v > cutoff}))


def forget(key):
    sent = _sent()
    if sent.pop(key, None) is not None:
        db.set_setting("notify_sent", json.dumps(sent))


def deliver(title, message, cfg=None, priority=5):
    """Send now (blocking). Raises on failure; the error text never contains the URL or token."""
    s = cfg or settings()
    kind, url, token = s["kind"], s["url"].strip(), s["token"].strip()
    if kind == "off" or not url:
        raise ValueError("alerts are switched off")
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("the address must start with http:// or https://")
    with httpx.Client(transport=transport, timeout=15, follow_redirects=False,
                      headers={"User-Agent": config.USER_AGENT}) as cl:
        if kind == "gotify":
            r = cl.post(url.rstrip("/") + "/message", headers={"X-Gotify-Key": token},
                        json={"title": title, "message": message, "priority": priority})
        elif kind == "ntfy":
            h = {"Title": title.encode("ascii", "replace").decode(), "Tags": "tv"}
            if token:
                h["Authorization"] = f"Bearer {token}"
            r = cl.post(url, content=message.encode(), headers=h)
        else:
            h = {"Authorization": f"Bearer {token}"} if token else {}
            r = cl.post(url, json={"title": title, "message": message, "source": "tunerkit"}, headers=h)
    if r.status_code >= 300:
        raise RuntimeError(f"the alert service answered HTTP {r.status_code}")


def send(key, group, title, message):
    """Send unless alerts are off or this one was sent recently. Never raises."""
    try:
        if not on() or not due(key, group):
            return False
        deliver(title, message)
        _mark(key)
        log.info("alert sent: %s", title)
        return True
    except Exception as e:
        log.warning("alert '%s' not sent: %s", title, str(e)[:200] if isinstance(e, (ValueError, RuntimeError)) else type(e).__name__)
        return False


def check_periodic():
    """Things nobody is looking at: accounts about to run out, the recordings disk filling up."""
    import shutil
    from . import catalog
    if not on():
        return
    now = time.time()
    with db.conn() as c:
        srcs = c.execute("SELECT id, name, info, last_refresh FROM sources WHERE enabled=1 AND info IS NOT NULL").fetchall()
    for s in srcs:
        at = catalog.expiry(s["info"])
        if not at:
            continue
        when = time.strftime("%a %d %b %H:%M", time.localtime(at))
        if at <= now and not catalog.expired(s["info"], s["last_refresh"], now):
            continue
        if at <= now:
            send(f"expired-{s['id']}-{at}", "expiry", f"{s['name']} has expired",
                 f"Your {s['name']} account ran out on {when}. Its channels won't play until you renew it.")
        elif at - now <= 3 * 86400:
            send(f"expiring-{s['id']}-{at}", "expiry", f"{s['name']} runs out soon",
                 f"Your {s['name']} account runs out on {when}. Renew it to keep its channels.")
    if config.RECORDINGS is not None:
        try:
            free = shutil.disk_usage(config.RECORDINGS).free / 1e9
        except OSError:
            return
        if free < DISK_LOW_GB:
            send("disk", "disk", "Recordings disk nearly full",
                 f"Only {free:.1f} GB free in the recordings folder. Recordings and downloads will fail when it's full.")
