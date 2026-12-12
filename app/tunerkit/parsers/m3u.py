"""Streaming M3U / M3U8 playlist parser (reads line by line, so 50k-entry playlists are fine)."""
import re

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
    for raw in lines:
        line = raw.strip().lstrip("﻿")
        if not line:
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
            }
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
            yield entry
            info, group, opts = None, "", {}


def with_ext_ids(entries):
    """Give each entry a stable id that survives credential/URL changes: name|group|tvg-id (+#n for repeats)."""
    seen = {}
    for e in entries:
        base = f"{e['name']}|{e['group']}|{e['tvg_id']}"
        n = seen.get(base, 0)
        seen[base] = n + 1
        e["ext_id"] = base if n == 0 else f"{base}#{n}"
        yield e
