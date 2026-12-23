"""Streaming M3U / M3U8 playlist parser (reads line by line, so 50k-entry playlists are fine)."""
import re
from urllib.parse import urlsplit

from .. import catchup

_ATTR = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')


def _split_extinf(line):
    """'#EXTINF:-1 a="x, y" b="z",Title' -> ('#EXTINF:-1 a="x, y" b="z"', 'Title')."""
    last_quote = line.rfind('"')
    comma = line.find(",", last_quote + 1 if last_quote >= 0 else 0)
    if comma < 0:
        return line, ""
    return line[:comma], line[comma + 1:].strip()


def parse(lines):
    """Yield one dict per playable entry: name, group, tvg_id, tvg_name, logo, chno, url, headers."""
    info = None
    group = ""
    opts = {}
    head_attrs = {}                       # #EXTM3U catchup="..." catchup-days="..." apply to every entry
    for raw in lines:
        line = raw.strip().lstrip("﻿")
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            head_attrs = {k.lower(): v.strip() for k, v in _ATTR.findall(line)}
            continue
        if line.startswith("#EXTINF"):
            head, title = _split_extinf(line)
            attrs = {k.lower(): v.strip() for k, v in _ATTR.findall(head)}
            info = {
                "name": title or attrs.get("tvg-name", ""),
                "group": attrs.get("group-title", ""),
                "tvg_id": attrs.get("tvg-id", ""),
                "tvg_name": attrs.get("tvg-name", ""),
                "logo": attrs.get("tvg-logo", ""),
                "chno": attrs.get("tvg-chno") or attrs.get("channel-number", ""),
                "_attrs": attrs,
            }
            # an HDHomeRun writes the number in front of the name ("101 BBC ONE HD"), so no guide matched it. "4 Music" keeps its 4.
            if info["tvg_name"] and info["name"] == f"{attrs.get('channel-number', '')} {info['tvg_name']}":
                info["listed"], info["name"] = info["name"], info["tvg_name"]
            group = ""
            opts = {}
        elif line.startswith("#EXTGRP:"):
            group = line[8:].strip()
        elif line.startswith("#EXTVLCOPT:"):
            k, _, v = line[11:].partition("=")
            k = k.strip().lower()
            if k == "http-user-agent":
                opts["user_agent"] = v.strip()
            elif k == "http-referrer":
                opts["referrer"] = v.strip()
        elif line.startswith("#"):
            continue
        else:
            entry = info or {"name": line, "group": "", "tvg_id": "", "tvg_name": "", "logo": "", "chno": ""}
            if not entry["group"] and group:
                entry["group"] = group
            if not entry["name"]:
                entry["name"] = line
            entry["url"] = line
            entry["headers"] = dict(opts)
            entry["catchup"], entry["catchup_src"], entry["catchup_days"] = catchup.from_m3u(
                entry.pop("_attrs", {}), line, head_attrs)
            yield entry
            info, group, opts = None, "", {}


_HDHR_LOCAL = re.compile(r"^(https?://)hdhr-[0-9a-f]{8}\.local(?=[:/])", re.I)


def reachable(entries, source_url):
    """An HDHomeRun asked by a .local name answers with streams on a second one (hdhr-1234abcd.local) that a container often
    can't look up: use the address that just worked."""
    host = urlsplit(source_url).hostname if "://" in (source_url or "") else None
    if host:
        host = f"[{host}]" if ":" in host else host
        for e in entries:
            e["url"] = _HDHR_LOCAL.sub(lambda m: m.group(1) + host, e["url"])
    return entries


def with_ext_ids(entries):
    """Give each entry a stable id that survives credential/URL changes: name|group|tvg-id (+#n for repeats)."""
    seen = {}
    for e in entries:
        base = f"{e.get('listed') or e['name']}|{e['group']}|{e['tvg_id']}"
        n = seen.get(base, 0)
        seen[base] = n + 1
        e["ext_id"] = base if n == 0 else f"{base}#{n}"
        yield e


# ---------------------------------------------------------------- films and series in playlists

_VOD_EXT = (".mp4", ".mkv", ".avi", ".m4v", ".mov", ".wmv", ".webm", ".mpg", ".mpeg")
_EPISODE = re.compile(r"^(?P<show>.*?)[\s._\-|:]*\bS(?P<s>\d{1,2})\s*[._\- ]?\s*E(?P<e>\d{1,3})\b(?P<rest>.*)$", re.I)


def is_vod(url):
    """A film or episode rather than a live channel: Xtream-style /movie/ or /series/ paths, or a video file."""
    path = url.split("?", 1)[0].split("#", 1)[0].lower()
    return "/movie/" in path or "/series/" in path or path.endswith(_VOD_EXT)


_PAREN_YEAR = re.compile(r"^(?P<t>.*?)[\s._-]*[(\[](?P<y>(?:19|20)\d\d)[)\]]")
_JUNK = re.compile(r"[\s._-](?:2160p|1080p|720p|576p|480p|4k|uhd|hevc|x26[45]|h\.?26[45]|web-?dl|web-?rip|webrip|blu-?ray|brrip|bdrip|"
                   r"hdtv|dvdrip|hdrip|remux|10bit|hdr10?|dv|proper|repack|amzn|nf|dsnp|atvp|hmax|ddp?5[ .]1|aac|multi)(?![a-z0-9])", re.I)
_END_YEAR = re.compile(r"^(?P<t>.*\D)[\s._(-]+(?P<y>(?:19|20)\d\d)[)]?$")


def clean_title(name):
    """Release-style names to (title, year): 'Bokusa (1977) 1080p BluRay-WORLD' -> ('Bokusa', 1977),
    'Stand.Up.2025.1080p.HEVC.x265-MeGusta' -> ('Stand Up', 2025). Titles that are only a year (1917) stay as they are."""
    raw = " ".join((name or "").split())
    m = _PAREN_YEAR.match(raw)
    if m and m.group("t").strip(" .-_"):
        return m.group("t").strip(" .-_"), int(m.group("y"))
    j = _JUNK.search(raw)
    t = raw[:j.start()] if j and j.start() > 0 else raw
    if " " not in t and t.count(".") >= 2:
        t = t.replace(".", " ")
    t = t.strip(" .-_")
    m = _END_YEAR.match(t)
    if m and re.search(r"[A-Za-z]", m.group("t")):
        return m.group("t").strip(" .-_("), int(m.group("y"))
    return t or raw, None


def vod_entry(e):
    """Classify a playlist entry already known to be VOD: ('episode', show, season, episode, title) or ('film', name, year)."""
    name = " ".join((e.get("name") or "").split())
    m = _EPISODE.match(name)
    if m and m.group("show").strip(" -|:."):
        return ("episode", clean_title(m.group("show").strip(" -|:."))[0], int(m.group("s")), int(m.group("e")),
                m.group("rest").strip(" -|:."))
    if "/series/" in e.get("url", "").lower():
        return ("episode", name, 0, 0, "")
    title, year = clean_title(name)
    return ("film", title, year)
