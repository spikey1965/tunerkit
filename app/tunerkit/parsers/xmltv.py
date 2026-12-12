"""Streaming XMLTV parser. Uses defusedxml (guide files come from third parties)."""
import gzip
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from defusedxml.ElementTree import iterparse

_TIME = re.compile(r"^(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?\s*([+-]\d{2}:?\d{2}|Z|[A-Za-z_/]+)?")


def parse_time(value, default_tz="UTC"):
    """XMLTV time ('20261212180000 +0100') -> UTC epoch seconds, or None."""
    if not value:
        return None
    m = _TIME.match(value.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, tz = m.groups()
    dt = datetime(int(y), int(mo or 1), int(d or 1), int(h or 0), int(mi or 0), int(s or 0))
    if tz in (None, ""):
        tzinfo = ZoneInfo(default_tz)
    elif tz == "Z":
        tzinfo = timezone.utc
    elif tz[0] in "+-":
        t = tz.replace(":", "")
        off = timedelta(hours=int(t[1:3]), minutes=int(t[3:5]))
        tzinfo = timezone(off if t[0] == "+" else -off)
    else:
        try:
            tzinfo = ZoneInfo(tz)
        except Exception:
            tzinfo = timezone.utc
    return int(dt.replace(tzinfo=tzinfo).timestamp())


def _episode(el):
    """Prefer an on-screen number; otherwise turn xmltv_ns '0.4.0/1' into 'S01E05'."""
    onscreen = None
    ns = None
    for e in el.findall("episode-num"):
        system = (e.get("system") or "").lower()
        text = (e.text or "").strip()
        if system == "onscreen" and text:
            onscreen = text
        elif system == "xmltv_ns" and text:
            ns = text
    if onscreen:
        return onscreen
    if ns:
        parts = (ns.split(".") + ["", ""])[:3]
        try:
            season = parts[0].split("/")[0].strip()
            ep = parts[1].split("/")[0].strip()
            out = ""
            if season:
                out += f"S{int(season) + 1:02d}"
            if ep:
                out += f"E{int(ep) + 1:02d}"
            return out
        except ValueError:
            return ""
    return ""


def _text(el, tag):
    c = el.find(tag)
    return (c.text or "").strip() if c is not None and c.text else ""


def open_maybe_gzip(path):
    with open(path, "rb") as f:
        magic = f.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else open(path, "rb")


def parse(fileobj, default_tz="UTC", window=None):
    """Yield ('channel', dict) and ('programme', dict). window=(start, end) epochs drops programmes outside it."""
    root = None
    for event, el in iterparse(fileobj, events=("start", "end")):
        if event == "start":
            if root is None:
                root = el
            continue
        if el.tag == "channel":
            names = [(d.text or "").strip() for d in el.findall("display-name") if d.text]
            icon = el.find("icon")
            yield "channel", {
                "xml_id": (el.get("id") or "").strip(),
                "names": [n for n in names if n],
                "icon": icon.get("src", "") if icon is not None else "",
            }
            root.clear()
        elif el.tag == "programme":
            start = parse_time(el.get("start"), default_tz)
            stop = parse_time(el.get("stop"), default_tz)
            ch = (el.get("channel") or "").strip()
            if start is not None and ch:
                if stop is None or stop <= start:
                    stop = start + 1800
                if window is None or (stop > window[0] and start < window[1]):
                    icon = el.find("icon")
                    cats = [(c.text or "").strip() for c in el.findall("category") if c.text]
                    yield "programme", {
                        "xml_id": ch,
                        "start": start,
                        "stop": stop,
                        "title": _text(el, "title"),
                        "sub_title": _text(el, "sub-title"),
                        "descr": _text(el, "desc"),
                        "category": ", ".join(dict.fromkeys(cats)),
                        "episode": _episode(el),
                        "icon": icon.get("src", "") if icon is not None else "",
                    }
            root.clear()
