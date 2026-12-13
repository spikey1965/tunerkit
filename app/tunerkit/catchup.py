"""Catch-up: past shows from providers that keep an archive of their channels.

Tunerkit stores nothing itself. A stream says how its provider plays the past (``streams.catchup``):
  xc         Xtream Codes timeshift:  /timeshift/<user>/<pass>/<minutes>/<YYYY-MM-DD:HH-MM>/<id>.ts
  default    the playlist's catchup-source is the whole address, with {utc}, {duration}... filled in
  append     catchup-source is added to the end of the stream address
  shift      ?utc=<start>&lutc=<now> is added to the stream address
  flussonic  Flussonic servers: index-<start>-<duration>.m3u8, or timeshift_abs-<start>.ts
and for how many days (``streams.catchup_days``). A channel can be played from the past when one of its streams has
catch-up and the show started inside that many days."""
import math
import re
import time
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:                       # pragma: no cover
    ZoneInfo = None

MODES = ("xc", "default", "append", "shift", "flussonic")
MAX_DAYS = 14                             # past listings kept at most this long, whatever a provider claims
END_PAD = 5 * 60                          # shows often overrun: ask for a few minutes more

_LIVE = re.compile(r"^(?P<base>https?://[^?#]+?)/(?:live/)?(?P<user>[^/?#]+)/(?P<pw>[^/?#]+)/(?P<sid>\d+)(?:\.(?:ts|m3u8))?(?:[?#].*)?$")


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- reading it from sources

def from_xtream(s):
    """(mode, source, days) for one entry of an Xtream get_live_streams list."""
    days = _int(s.get("tv_archive_duration"))
    if str(s.get("tv_archive") or "0") in ("1", "true", "True") and days > 0:
        return "xc", "", min(days, MAX_DAYS)
    return "", "", 0


def from_m3u(attrs, url, defaults=None):
    """(mode, source, days) from an #EXTINF line's attributes (the #EXTM3U line's are the defaults)."""
    a = dict(defaults or {})
    a.update({k: v for k, v in attrs.items() if v != ""})
    mode = (a.get("catchup") or a.get("catchup-type") or "").strip().lower()
    src = (a.get("catchup-source") or "").strip()
    days = _int(a.get("catchup-days") or a.get("timeshift") or a.get("tvg-rec"))
    if mode in ("fs", "flussonic-hls", "flussonic-ts"):
        mode = "flussonic"
    if not mode and days and _LIVE.match(url or "") and "/live/" in url:
        mode = "xc"                      # an Xtream playlist that only says how many days
    if mode == "default" and not src:
        mode = "shift"
    if mode not in MODES or (mode in ("default", "append") and not src):
        return "", "", 0
    return mode, src, min(days or 1, MAX_DAYS)


# ---------------------------------------------------------------- building the address

def _fmt(t, spec):
    """{utc:Y-m-d H:M:S} style: letters are strftime fields of the UTC time."""
    d = datetime.fromtimestamp(t, timezone.utc)
    return "".join(d.strftime("%" + ch) if ch in "YmdHMSy" else ch for ch in spec)


def fill(template, start, stop, now):
    dur = max(60, stop - start)

    def one(m):
        name, _, arg = m.group(1).partition(":")
        name = name.lower()
        if name in ("utc", "start", "timestamp_start"):
            return _fmt(start, arg) if arg else str(start)
        if name in ("utcend", "end", "stop"):
            return _fmt(stop, arg) if arg else str(stop)
        if name in ("lutc", "now", "timestamp"):
            return _fmt(now, arg) if arg else str(now)
        if name == "duration":
            return str(dur // max(1, _int(arg) or 1))
        if name == "offset":
            return str(max(0, now - start) // max(1, _int(arg) or 1))
        if name in ("y", "m", "d", "h", "s") or m.group(1) == "M":
            return _fmt(start, m.group(1))
        return m.group(0)
    return re.sub(r"\$?\{([A-Za-z_]+(?::[^}]*)?)\}", one, template)


def _local(t, tz):
    z = None
    if tz and ZoneInfo:
        try:
            z = ZoneInfo(tz)
        except Exception:
            z = None
    return datetime.fromtimestamp(t, z or timezone.utc).strftime("%Y-%m-%d:%H-%M")


def url_for(stream, start, stop, now=None, tz=""):
    """The provider's address for the show from `start` to `stop` on this stream, or '' if it has no catch-up."""
    now = int(now or time.time())
    mode, url, src = stream["catchup"], stream["url"], stream["catchup_src"] or ""
    if mode == "xc":
        m = _LIVE.match(url)
        if not m:
            return ""
        minutes = math.ceil((stop - start + END_PAD) / 60)
        return f"{m['base']}/timeshift/{m['user']}/{m['pw']}/{minutes}/{_local(start, tz)}/{m['sid']}.ts"
    stop = stop + END_PAD
    if mode == "default":
        return fill(src, start, stop, now)
    if mode == "append":
        return url + fill(src, start, stop, now)
    if mode == "shift":
        return url + ("&" if "?" in url else "?") + f"utc={start}&lutc={now}"
    if mode == "flussonic":
        base, q = (url.split("?", 1) + [""])[:2]
        q = ("?" + q) if q else ""
        head, _, last = base.rpartition("/")
        if last.endswith(".m3u8"):
            name = last[:-5]
            return f"{head}/{name}-{start}-{stop - start}.m3u8{q}"
        return f"{head}/timeshift_abs-{start}.ts{q}"
    return ""


# ---------------------------------------------------------------- channels

def days_by_channel(c, ids=None):
    """{channel id: days of catch-up} for channels with at least one stream that has it."""
    q = """SELECT cs.channel_id, MAX(s.catchup_days) AS d FROM channel_streams cs JOIN streams s ON s.id=cs.stream_id
           JOIN sources src ON src.id=s.source_id WHERE s.catchup!='' AND s.catchup_days>0 AND src.enabled=1
           GROUP BY cs.channel_id"""
    out = {r["channel_id"]: min(r["d"], MAX_DAYS) for r in c.execute(q)}
    return {k: v for k, v in out.items() if k in ids} if ids is not None else out


def stream_for(c, channel_id, start, now=None):
    """The best stream to play this channel's past from (its own order), with the source's details; None if none
    keeps that far back."""
    now = int(now or time.time())
    return c.execute(
        """SELECT s.*, src.name AS source_name, src.max_streams, src.info AS source_info FROM channel_streams cs
           JOIN streams s ON s.id=cs.stream_id JOIN sources src ON src.id=s.source_id
           WHERE cs.channel_id=? AND src.enabled=1 AND s.catchup!='' AND s.catchup_days>0 AND ?>=?-MIN(s.catchup_days, ?)*86400
           ORDER BY cs.priority LIMIT 1""", (channel_id, start, now, MAX_DAYS)).fetchone()


def target(c, channel_id, start, stop, now=None):
    """(stream row, provider address) for a past show on this channel, or (None, '')."""
    import json
    now = int(now or time.time())
    st = stream_for(c, channel_id, start, now)
    if not st:
        return None, ""
    try:
        tz = (json.loads(st["source_info"]) or {}).get("timezone", "") if st["source_info"] else ""
    except ValueError:
        tz = ""
    return st, url_for(st, start, stop, now, tz)


def available(days, start, now=None):
    """Can a show that started at `start` be played again (it has started, and is inside the archive)?"""
    now = int(now or time.time())
    return bool(days) and start < now and start >= now - days * 86400


def keep_past_days(c):
    """How many days of past listings each guide should keep: the longest catch-up on a switched-on channel."""
    r = c.execute("""SELECT MAX(s.catchup_days) FROM channels ch JOIN channel_streams cs ON cs.channel_id=ch.id
                     JOIN streams s ON s.id=cs.stream_id JOIN sources src ON src.id=s.source_id
                     WHERE ch.enabled=1 AND src.enabled=1 AND s.catchup!=''""").fetchone()
    return min(r[0] or 0, MAX_DAYS)


def parse_xc_start(s):
    """'2026-12-13:20-00' (or with seconds, or a unix time) as Tunerkit's Xtream apps send it: UTC."""
    s = (s or "").strip()
    if s.isdigit():
        return int(s)
    for f in ("%Y-%m-%d:%H-%M", "%Y-%m-%d:%H-%M-%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime.strptime(s, f).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    raise ValueError("bad start time")
