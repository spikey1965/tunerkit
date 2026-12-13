"""What each media server reads: M3U playlist, XMLTV guide, and HDHomeRun-style tuner endpoints for Plex."""
import re
import time
import zlib
from datetime import datetime, timezone
from xml.sax.saxutils import escape, quoteattr

from . import config, db


def fmt_number(n):
    if n is None:
        return ""
    return str(int(n)) if float(n).is_integer() else f"{n:g}"


def guide_id(ch):
    return f"tk{ch['id']}"


def profile_by_token(c, token):
    return c.execute("SELECT * FROM profiles WHERE token=?", (token,)).fetchone()


def channels_for(c, profile):
    """Switched-on channels this profile can see, with a unique 'guide_number' each, in guide order."""
    q = """SELECT ch.* FROM channels ch
           WHERE ch.enabled=1
             AND EXISTS (SELECT 1 FROM channel_streams cs WHERE cs.channel_id=ch.id)
             AND ch.id NOT IN (SELECT channel_id FROM profile_hidden WHERE profile_id=:p)"""
    if not profile["all_groups"]:
        q += " AND ch.group_title IN (SELECT group_title FROM profile_groups WHERE profile_id=:p)"
    q += " ORDER BY ch.number IS NULL, ch.number, ch.group_title, ch.name COLLATE NOCASE, ch.id"
    rows = [dict(r) for r in c.execute(q, {"p": profile["id"]})]
    start = max(1, profile["start_number"] or 1)
    if profile["numbering"] == "sequential":
        for i, r in enumerate(rows):
            r["guide_number"] = str(start + i)
        return rows
    used = set()
    for r in rows:
        if r["number"] is not None:
            n = fmt_number(r["number"])
            if n in used:   # two channels share a number: the later one gets a free number below
                r["number"] = None
            else:
                used.add(n)
                r["guide_number"] = n
    nxt = max([start - 1] + [int(float(n)) for n in used]) + 1
    for r in rows:
        if "guide_number" not in r:
            while str(nxt) in used:
                nxt += 1
            r["guide_number"] = str(nxt)
            used.add(str(nxt))
            nxt += 1
    return rows


def stream_url(base, profile, ch):
    return f"{base}/s/{profile['token']}/{ch['id']}.ts"


def logo_url(logo, base):
    """Uploaded logos are stored as /l/<file>; servers and players need the full address."""
    return f"{base}{logo}" if logo and logo.startswith("/l/") else (logo or "")


def _attr(v):
    return (v or "").replace('"', "'").replace("\n", " ").replace("\r", " ")


def m3u(profile, chans, base):
    epg = f"{base}/o/{profile['token']}/epg.xml"
    out = [f'#EXTM3U url-tvg="{epg}" x-tvg-url="{epg}"']
    for ch in chans:
        out.append(
            f'#EXTINF:-1 tvg-id="{guide_id(ch)}" tvg-name="{_attr(ch["name"])}" tvg-logo="{_attr(logo_url(ch["logo"], base))}" '
            f'tvg-chno="{ch["guide_number"]}" channel-number="{ch["guide_number"]}" '
            f'group-title="{_attr(ch["group_title"])}",{ch["name"].replace(chr(10), " ")}')
        out.append(stream_url(base, profile, ch))
    return "\n".join(out) + "\n"


def _t(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def xmltv(profile_id, now=None, base=""):
    """Generator of XMLTV text chunks for a profile (opens its own DB connection: it runs while streaming)."""
    now = int(now or time.time())
    since = now - 6 * 3600
    until = now + config.EPG_DAYS * 86400
    with db.conn() as c:
        profile = c.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
        chans = channels_for(c, profile)
        yield ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n'
               f'<tv generator-info-name="Tunerkit {config.VERSION}">\n')
        for ch in chans:
            icon = f'<icon src={quoteattr(logo_url(ch["logo"], base))}/>' if ch["logo"] else ""
            yield (f'<channel id="{guide_id(ch)}"><display-name>{escape(ch["name"])}</display-name>'
                   f'<display-name>{ch["guide_number"]}</display-name>{icon}</channel>\n')
        for ch in chans:
            n = 0
            if ch["epg_source_id"] and ch["epg_xml_id"]:
                parts = []
                for p in c.execute("""SELECT * FROM programmes WHERE source_id=? AND xml_id=? AND stop>? AND start<?
                                      ORDER BY start""", (ch["epg_source_id"], ch["epg_xml_id"], since, until)):
                    n += 1
                    x = [f'<programme start="{_t(p["start"])}" stop="{_t(p["stop"])}" channel="{guide_id(ch)}">',
                         f'<title>{escape(p["title"] or ch["name"])}</title>']
                    if p["sub_title"]:
                        x.append(f"<sub-title>{escape(p['sub_title'])}</sub-title>")
                    if p["descr"]:
                        x.append(f"<desc>{escape(p['descr'])}</desc>")
                    for cat in filter(None, (s.strip() for s in p["category"].split(","))):
                        x.append(f"<category>{escape(cat)}</category>")
                    if p["icon"]:
                        x.append(f"<icon src={quoteattr(p['icon'])}/>")
                    if p["episode"]:
                        x.append(f'<episode-num system="onscreen">{escape(p["episode"])}</episode-num>')
                    x.append("</programme>\n")
                    parts.append("".join(x))
                    if len(parts) >= 200:
                        yield "".join(parts)
                        parts = []
                if parts:
                    yield "".join(parts)
            if n == 0 and profile["dummy_epg"]:
                # Plex hides channels with no listings: give them plain 2-hour blocks named after the channel
                block = 7200
                t = since - since % block
                parts = []
                title = live_title(c, ch) or ch["name"]
                while t < until:
                    parts.append(f'<programme start="{_t(t)}" stop="{_t(t + block)}" channel="{guide_id(ch)}">'
                                 f'<title>{escape(title)}</title></programme>\n')
                    t += block
                yield "".join(parts)
        yield "</tv>\n"


def _plain(name):
    """Channel name without country/quality tags, for 'is this just the channel name?' checks."""
    s = (name or "").lower().replace("+", " plus ")
    s = re.sub(r"^([a-z]{2,3}\s*[:|]|[a-z]{2}\b)\s*", "", s)   # "UK:", "UK |", "UK "
    s = re.sub(r"\b(hevc|h265|fhd|uhd|hd|sd|4k|50 ?fps|raw|backup)\b", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def live_title(c, ch):
    """For event channels with no guide: the event in the top stream's name, which the provider renames as
    events change ("Events 05: Riverside vs. Hilltop (12.11 12:30PM ET)" -> "Riverside vs. Hilltop (12.11 12:30PM ET)").
    None when the stream name says nothing beyond the channel's own name."""
    r = c.execute("""SELECT s.name FROM channel_streams cs JOIN streams s ON s.id=cs.stream_id
                     WHERE cs.channel_id=? ORDER BY cs.priority LIMIT 1""", (ch["id"],)).fetchone()
    if not r or not r[0]:
        return None
    name, own = r[0].strip(), (ch["name"] or "").strip()
    if name.lower() == own.lower() or _plain(name) == _plain(own):
        return None   # just the channel's own name, maybe with a country or quality tag: not an event
    toks = re.sub(r"\(.*?\)", " ", own).split()
    pat = r"\s+".join(("0*" + str(int(t))) if t.isdigit() else re.escape(t) for t in toks)
    m = re.match(r"(?i)\s*\(?\s*" + pat + r"(?!\w)\s*\)?", name) if toks else None
    if m:
        name = name[m.end():]
    elif ":" in name:
        head, rest = name.split(":", 1)
        if own and head.strip().lower().startswith(own.lower()):
            name = rest
    name = re.sub(r"\s*start:\s*\S+ \S+ \S+ \S+\s*stop:\s*\S+ \S+ \S+ \S+\s*$", "", name)  # "start:2026 12 07 02:55:00 stop:..."
    name = name.strip(" :|-\u2013")
    name = re.sub(r"\s*\(2098 12 31 [\d:]+\)$", "", name).strip(" :|-\u2013")   # "(2098 12 31 ...)" = an empty slot
    if re.fullmatch(r"(?i)(\d+\.\s*)?(no (scheduled )?event|offline)", name):
        return None
    return name if name and name.lower() != own.lower() else None


def gzip_chunks(chunks):
    z = zlib.compressobj(6, zlib.DEFLATED, 31)
    for chunk in chunks:
        data = z.compress(chunk.encode("utf-8"))
        if data:
            yield data
    yield z.flush()


# ---------------------------------------------------------------- HDHomeRun emulation (Plex)

def hdhr_base(base, profile):
    return f"{base}/hdhr/{profile['token']}"


def discover(profile, base):
    b = hdhr_base(base, profile)
    return {
        "FriendlyName": f"Tunerkit {profile['name']}",
        "Manufacturer": "Tunerkit",
        "ModelNumber": "HDTC-2US",          # a model Plex knows; unknown models misbehave in Plex Web
        "FirmwareName": "hdhomerun3_atsc",
        "FirmwareVersion": "20200101",
        "DeviceID": profile["device_id"],
        "DeviceAuth": "tunerkit",
        "TunerCount": int(profile["tuner_count"] or 2),
        "BaseURL": b,
        "LineupURL": f"{b}/lineup.json",
    }


def lineup(profile, chans, base):
    return [{"GuideNumber": ch["guide_number"], "GuideName": ch["name"], "URL": stream_url(base, profile, ch)}
            for ch in chans]


LINEUP_STATUS = {"ScanInProgress": 0, "ScanPossible": 1, "Source": "Cable", "SourceList": ["Cable"]}


def device_xml(profile, base):
    b = hdhr_base(base, profile)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <URLBase>{escape(b)}</URLBase>
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>
    <friendlyName>{escape("Tunerkit " + profile["name"])}</friendlyName>
    <manufacturer>Tunerkit</manufacturer>
    <modelName>HDTC-2US</modelName>
    <modelNumber>HDTC-2US</modelNumber>
    <serialNumber>{profile["device_id"]}</serialNumber>
    <UDN>uuid:tunerkit-{profile["device_id"]}</UDN>
  </device>
</root>
"""


# ---------------------------------------------------------------- guide file cache
# Building epg.xml for thousands of channels takes seconds; Plex and Jellyfin can give up waiting. The gzip file is
# built once (after refreshes, or when out of date) and then served straight from disk.

CACHE_MAX_AGE = 3 * 3600     # the guide window slides with the clock: rebuild at least this often


def _cache_dir():
    return config.DATA / "cache"


def cache_paths(profile_id):
    d = _cache_dir()
    return d / f"epg-{int(profile_id)}.xml.gz", d / f"epg-{int(profile_id)}.json"


def cache_state(profile_id, base):
    """'fresh', 'stale' (a file exists but something changed) or None (no usable file)."""
    import json
    gz, meta = cache_paths(profile_id)
    try:
        m = json.loads(meta.read_text())
    except (OSError, ValueError):
        return None
    if not gz.is_file() or m.get("base") != base or m.get("days") != config.EPG_DAYS:
        return None
    with db.conn() as c:
        gen = db.out_gen(c)
    if m.get("gen") == gen and time.time() - m.get("built", 0) < CACHE_MAX_AGE:
        return "fresh"
    return "stale"


def build_cache(profile_id, base):
    """Write the profile's gzip guide to the cache (temp file + rename, so readers never see half a file)."""
    import json
    import os
    d = _cache_dir()
    d.mkdir(parents=True, exist_ok=True)
    gz, meta = cache_paths(profile_id)
    with db.conn() as c:
        gen = db.out_gen(c)        # read before building: a change during the build leaves it marked stale
    t0 = time.time()
    tmp = gz.with_suffix(f".tmp{os.getpid()}")
    try:
        with open(tmp, "wb") as f:
            for chunk in gzip_chunks(xmltv(profile_id, base=base)):
                f.write(chunk)
        os.replace(tmp, gz)
    finally:
        tmp.unlink(missing_ok=True)
    meta.write_text(json.dumps({"gen": gen, "built": int(t0), "base": base, "days": config.EPG_DAYS,
                                "seconds": round(time.time() - t0, 1)}))
    return time.time() - t0


def drop_cache(profile_id):
    for p in cache_paths(profile_id):
        p.unlink(missing_ok=True)


def read_file(path):
    """Chunks of a cached file. Opened once, so a rebuild replacing it mid-read doesn't mix two versions."""
    with open(path, "rb") as f:
        while True:
            data = f.read(1 << 16)
            if not data:
                return
            yield data


def gunzip_file(path):
    """Plain XML chunks from a cached gzip file."""
    z = zlib.decompressobj(31)
    for data in read_file(path):
        out = z.decompress(data)
        if out:
            yield out
    tail = z.flush()
    if tail:
        yield tail
