"""Source and guide refreshes, channel de-duplication and automatic guide matching."""
import io
import json
import logging
import os
import tempfile
import time
from pathlib import Path

import httpx

from . import catchup, config, db, matching, vod
from .redact import redact
from .parsers import m3u, xmltv, xtream

log = logging.getLogger("tunerkit.catalog")

# tests swap this for an httpx.MockTransport
http_transport = None


def _client():
    return httpx.Client(transport=http_transport, follow_redirects=True,
                        timeout=httpx.Timeout(120, connect=20),
                        headers={"User-Agent": config.USER_AGENT})


def fetch(url):
    """Download url into a temp file under DATA/tmp, or return a local path as-is. Returns (path, is_temp)."""
    if not url.lower().startswith(("http://", "https://")):
        p = Path(url)
        if not p.is_file():
            raise FileNotFoundError(f"file not found: {url}")
        return p, False
    tmpdir = config.DATA / "tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=tmpdir, suffix=".dl")
    try:
        with os.fdopen(fd, "wb") as f, _client() as cl, cl.stream("GET", url) as r:
            r.raise_for_status()
            for chunk in r.iter_bytes(1 << 16):
                f.write(chunk)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name), True


def _number(chno):
    try:
        n = float(chno)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- sources

def refresh_source(source_id):
    """Re-read one source. Returns a short summary; errors are stored on the source and re-raised."""
    with db.conn() as c:
        src = c.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
    if src is None:
        raise ValueError("no such source")
    if src["kind"] == "manual":
        return "manual sources have nothing to refresh"
    t0 = time.time()
    try:
        info = None
        vod_msg = ""
        if src["kind"] == "m3u":
            path, tmp = fetch(src["url"])
            try:
                with xmltv.open_maybe_gzip(path) as raw:
                    text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace")
                    entries = list(m3u.with_ext_ids(m3u.parse(text)))
                m3u.reachable(entries, src["url"])
            finally:
                if tmp:
                    path.unlink(missing_ok=True)
            entries, films, series, eps = vod.split_playlist(entries)
            if films or series:
                with db.conn() as c:
                    if vod.enabled(c):
                        f, s = vod.store(c, source_id, films, series, eps)
                        vod_msg = f"{f} films, {s} series"
                    else:
                        vod.store(c, source_id, [], [], {})
        elif src["kind"] == "xtream":
            with _client() as cl:
                info, entries = xtream.live(cl, src["url"], src["username"], src["password"])
                try:
                    with db.conn() as c:
                        vod_msg = vod.refresh_xtream(c, src, cl)
                except Exception as e:      # films and series are extra: a failure there mustn't stop live TV
                    vod_msg = "films and series failed: " + redact(str(e) or type(e).__name__)[:120]
        else:
            raise ValueError(f"unknown source kind {src['kind']}")
        ok = group_filter(src["keep_groups"], src["skip_groups"])
        skipped = 0
        if ok is not None:
            before = len(entries)
            entries = [e for e in entries if ok(e.get("group"))]
            skipped = before - len(entries)
            if before and not entries:
                raise ValueError(f"the group filter left none of the {before} channels: check Keep / Skip groups")
        if not entries and not vod_msg:
            raise ValueError("the source returned no channels")
        with db.conn() as c:
            added, removed = store_streams(c, source_id, entries, use_numbers=src["kind"] == "m3u")
            extra = {}
            max_streams = src["max_streams"]
            if info:
                ui = info.get("user_info") or {}
                extra = {k: ui.get(k) for k in ("status", "exp_date", "max_connections", "active_cons")}
                extra["timezone"] = str((info.get("server_info") or {}).get("timezone") or "")   # for catch-up times
                if not max_streams and str(ui.get("max_connections") or "").isdigit():
                    max_streams = int(ui["max_connections"])
            c.execute("UPDATE sources SET last_refresh=?, last_error=NULL, stream_count=?, info=?, max_streams=? WHERE id=?",
                      (int(time.time()), len(entries), json.dumps(extra) if extra else None, max_streams, source_id))
        with db.conn() as c:   # own transaction: the slow part (fuzzy matching) runs before its first write
            mapped = automap(c)
        cu = sum(1 for e in entries if e.get("catchup"))
        msg = (f"{len(entries)} streams ({added} new, {removed} gone)" + (f", {skipped} left out by the group filter" if skipped else "")
               + (f", {cu} with catch-up" if cu else "")
               + f", {mapped} channels matched to guide"
               + (f", {vod_msg}" if vod_msg else "") + f", {time.time() - t0:.1f}s")
        log.info("source %s: %s", src["name"], msg)
        return msg
    except Exception as e:
        msg = redact(f"{type(e).__name__}: {e}" if not str(e) else str(e))[:500]
        with db.conn() as c:
            c.execute("UPDATE sources SET last_error=?, last_refresh=? WHERE id=?", (msg, int(time.time()), source_id))
        log.warning("source %s failed: %s", src["name"], msg)
        raise RuntimeError(msg) from None


def expiry(info):
    """When an Xtream account runs out (epoch seconds), from the account details saved at the last refresh, or None."""
    try:
        v = (json.loads(info) if isinstance(info, str) else (info or {})).get("exp_date")
        return int(v) if v and int(v) > 0 else None
    except (TypeError, ValueError, AttributeError):
        return None


def expired(info, last_refresh=None, now=None):
    """The account has run out: its expiry time has passed AND a refresh after that time still reported it.
    (A renewal only shows up at the next refresh; until then the old date isn't trusted.)"""
    at = expiry(info)
    return bool(at and at <= (now or time.time()) and (last_refresh or 0) > at)


def recheck_due(info, last_refresh, now=None):
    """The saved expiry time has passed but nothing has looked since: refresh now to see if it was renewed."""
    at = expiry(info)
    return bool(at and at <= (now or time.time()) and (last_refresh or 0) <= at)


# ---------------------------------------------------------------- import filter
# Big playlists (tens of thousands of streams) can be cut down to the groups you want. Patterns are plain group names
# with * wildcards, comma separated, case ignored ("UK*, Sports*"); no regular expressions.

FILTER_MAX = 600


def group_patterns(text):
    import fnmatch
    import re
    pats = [p.strip() for p in (text or "")[:FILTER_MAX].split(",") if p.strip()]
    return [re.compile(fnmatch.translate(p.lower())) for p in pats]


def group_filter(keep, skip):
    """A test for group titles, or None when nothing is filtered."""
    k, s = group_patterns(keep), group_patterns(skip)
    if not k and not s:
        return None

    def ok(group):
        g = (group or "").lower()
        if k and not any(p.match(g) for p in k):
            return False
        return not any(p.match(g) for p in s)
    return ok


def filter_losses(c, source_id, keep, skip):
    """Switched-on channels that would lose every stream if this source used the new filter (only their streams
    from this source go; streams from other sources stay)."""
    ok = group_filter(keep, skip)
    if ok is None:
        return []
    gone = {r["id"] for r in c.execute("SELECT id, group_title FROM streams WHERE source_id=?", (source_id,))
            if not ok(r["group_title"])}
    if not gone:
        return []
    out = []
    for ch in c.execute("""SELECT DISTINCT ch.id, ch.name FROM channels ch JOIN channel_streams cs ON cs.channel_id=ch.id
                           JOIN streams s ON s.id=cs.stream_id WHERE ch.enabled=1 AND s.source_id=?""", (source_id,)):
        left = [r[0] for r in c.execute("SELECT stream_id FROM channel_streams WHERE channel_id=?", (ch["id"],))
                if r[0] not in gone]
        if not left:
            out.append(ch["name"])
    return out


def store_streams(c, source_id, entries, use_numbers=False):
    """Upsert a source's streams, drop the ones that vanished, attach new ones to channels."""
    now = time.time_ns()
    existing = {r["ext_id"]: r["id"] for r in c.execute("SELECT ext_id, id FROM streams WHERE source_id=?", (source_id,))}
    updates, new = [], []
    for e in entries:
        hdr = json.dumps(e["headers"]) if e.get("headers") else ""
        cu = (e.get("catchup") or "", e.get("catchup_src") or "", int(e.get("catchup_days") or 0))
        if e["ext_id"] in existing:
            updates.append((e["name"], e["group"], e["tvg_id"], e["logo"], e["url"], hdr, now, *cu, existing[e["ext_id"]]))
        else:
            cur = c.execute(
                """INSERT INTO streams(source_id, ext_id, name, group_title, tvg_id, logo, url, headers, seen, catchup, catchup_src,
                   catchup_days) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (source_id, e["ext_id"], e["name"], e["group"], e["tvg_id"], e["logo"], e["url"], hdr, now, *cu))
            existing[e["ext_id"]] = cur.lastrowid
            new.append((cur.lastrowid, e))
    c.executemany("""UPDATE streams SET name=?, group_title=?, tvg_id=?, logo=?, url=?, headers=?, seen=?, catchup=?, catchup_src=?,
                     catchup_days=? WHERE id=?""", updates)
    # channels added before 0.5.5 still have an HDHomeRun's number in their name: take it off, unless the name was chosen by hand
    c.executemany("""UPDATE channels SET name=?, match_key=? WHERE name=? AND name_manual=0
                     AND id IN (SELECT channel_id FROM channel_streams WHERE stream_id=?)""",
                  [(matching.clean_name(e["name"]), matching.key(e["name"]), matching.clean_name(e["listed"]), existing[e["ext_id"]])
                   for e in entries if e.get("listed")])
    removed = c.execute("DELETE FROM streams WHERE source_id=? AND seen<?", (source_id, now)).rowcount
    attach_new(c, new, use_numbers)
    # channels nobody switched on and that lost every stream are just clutter
    c.execute("DELETE FROM channels WHERE enabled=0 AND NOT EXISTS (SELECT 1 FROM channel_streams cs WHERE cs.channel_id=channels.id)")
    return len(new), removed


def attach_new(c, new, use_numbers=False):
    """Give each new stream a channel: the existing one with the same name (and no conflicting tvg-id), or a new one."""
    if not new:
        return
    merge = db_setting(c, "auto_merge", "1") == "1"
    by_key = {}
    if merge:
        for r in c.execute("SELECT id, tvg_id, match_key FROM channels"):
            by_key.setdefault(r["match_key"], []).append((r["id"], matching.id_key(r["tvg_id"])))
    next_prio = {}
    now = int(time.time())
    for stream_id, e in new:
        k = matching.key(e["name"])
        t = matching.id_key(e["tvg_id"])
        cid = None
        if merge:
            for ch_id, ch_tvg in by_key.get(k, []):
                if not t or not ch_tvg or t == ch_tvg:
                    cid = ch_id
                    break
        if cid is None:
            cur = c.execute(
                "INSERT INTO channels(name, match_key, group_title, logo, tvg_id, number, enabled, created) VALUES(?,?,?,?,?,?,0,?)",
                (matching.clean_name(e["name"]), k, e["group"], e["logo"], e["tvg_id"],
                 _number(e.get("chno")) if use_numbers else None, now))
            cid = cur.lastrowid
            by_key.setdefault(k, []).append((cid, t))
            next_prio[cid] = 0
        if cid not in next_prio:
            r = c.execute("SELECT COALESCE(MAX(priority), -1) + 1 AS p FROM channel_streams WHERE channel_id=?", (cid,)).fetchone()
            next_prio[cid] = r["p"]
        c.execute("INSERT OR IGNORE INTO channel_streams(channel_id, stream_id, priority) VALUES(?,?,?)",
                  (cid, stream_id, next_prio[cid]))
        next_prio[cid] += 1


def db_setting(c, key, default):
    r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def add_manual_stream(name, url, group=""):
    """Single streams typed in by hand live in one 'Manual' source."""
    with db.conn() as c:
        r = c.execute("SELECT id FROM sources WHERE kind='manual'").fetchone()
        sid = r["id"] if r else c.execute(
            "INSERT INTO sources(name, kind, refresh_hours) VALUES('Manual streams','manual',0)").lastrowid
        cur = c.execute("INSERT INTO streams(source_id, ext_id, name, group_title, url, seen) VALUES(?,?,?,?,?,?)",
                        (sid, f"manual-{time.time_ns()}", name, group, url, time.time_ns()))
        attach_new(c, [(cur.lastrowid, {"name": name, "group": group, "tvg_id": "", "logo": "", "url": url})])
        c.execute("UPDATE sources SET stream_count=(SELECT COUNT(*) FROM streams WHERE source_id=?) WHERE id=?", (sid, sid))
        cid = c.execute("SELECT channel_id FROM channel_streams WHERE stream_id=?", (cur.lastrowid,)).fetchone()["channel_id"]
        c.execute("UPDATE channels SET enabled=1 WHERE id=?", (cid,))
        automap(c)
    return cid


# ---------------------------------------------------------------- guide data

def refresh_epg(epg_id):
    with db.conn() as c:
        src = c.execute("SELECT * FROM epg_sources WHERE id=?", (epg_id,)).fetchone()
    if src is None:
        raise ValueError("no such guide source")
    t0 = time.time()
    now = int(t0)
    with db.conn() as c:
        past = catchup.keep_past_days(c) * 86400
    window = (now - max(6 * 3600, past), now + config.EPG_DAYS * 86400)
    try:
        path, tmp = fetch(src["url"])
        chans, progs = {}, 0
        try:
            with db.conn() as c:
                c.execute("DELETE FROM programmes_stage WHERE source_id=?", (epg_id,))
            batch = []

            def flush(batch):
                with db.conn() as c:
                    c.executemany("INSERT INTO programmes_stage VALUES(?,?,?,?,?,?,?,?,?,?)", batch)

            with xmltv.open_maybe_gzip(path) as f:
                for kind, d in xmltv.parse(f, config.EPG_DEFAULT_TZ, window):
                    if kind == "channel":
                        if d["xml_id"]:
                            chans[d["xml_id"]] = d
                    else:
                        batch.append((epg_id, d["xml_id"], d["start"], d["stop"], d["title"], d["sub_title"],
                                      d["descr"], d["category"], d["episode"], d["icon"]))
                        progs += 1
                        if len(batch) >= 5000:
                            flush(batch)
                            batch = []
            if batch:
                flush(batch)
        finally:
            if tmp:
                path.unlink(missing_ok=True)
        if not chans and not progs:
            raise ValueError("the guide file had no channels or programmes")
        with db.conn() as c:
            c.execute("DELETE FROM epg_channels WHERE source_id=?", (epg_id,))
            c.executemany("INSERT OR REPLACE INTO epg_channels(source_id, xml_id, display_name, icon, match_key) VALUES(?,?,?,?,?)",
                          [(epg_id, x, (d["names"] or [x])[0], d["icon"],
                            "\n".join(dict.fromkeys(matching.key(n) for n in (d["names"] or [x])))) for x, d in chans.items()])
            if past:
                # catch-up: shows older than the new file stay (most guide files hold only a day or so of the past)
                first = c.execute("SELECT MIN(start) FROM programmes_stage WHERE source_id=?", (epg_id,)).fetchone()[0] or now
                c.execute("DELETE FROM programmes WHERE source_id=? AND (stop>? OR stop<?)", (epg_id, first, now - past))
            else:
                c.execute("DELETE FROM programmes WHERE source_id=?", (epg_id,))
            c.execute("INSERT INTO programmes SELECT * FROM programmes_stage WHERE source_id=?", (epg_id,))
            c.execute("DELETE FROM programmes_stage WHERE source_id=?", (epg_id,))
            # automatic matches to this guide are redone; hand-picked ones stay
            c.execute("UPDATE channels SET epg_source_id=NULL, epg_xml_id=NULL WHERE epg_source_id=? AND epg_manual=0", (epg_id,))
            c.execute("UPDATE epg_sources SET last_refresh=?, last_error=NULL, channel_count=?, programme_count=? WHERE id=?",
                      (now, len(chans), progs, epg_id))
        with db.conn() as c:
            mapped = automap(c)
        msg = f"{len(chans)} guide channels, {progs} programmes, {mapped} channels matched, {time.time() - t0:.1f}s"
        log.info("guide %s: %s", src["name"], msg)
        return msg
    except Exception as e:
        msg = redact(f"{type(e).__name__}: {e}" if not str(e) else str(e))[:500]
        with db.conn() as c:
            c.execute("DELETE FROM programmes_stage WHERE source_id=?", (epg_id,))
            c.execute("UPDATE epg_sources SET last_error=?, last_refresh=? WHERE id=?", (msg, now, epg_id))
        log.warning("guide %s failed: %s", src["name"], msg)
        raise RuntimeError(msg) from None


def automap(c, fuzzy=True):
    """Match channels that have no guide yet: tvg-id first, then exact name, then (switched-on channels only) a close name.
    Name matches prefer guide entries for the channel's own country (from its stream's name or group)."""
    by_id, by_key = {}, {}
    for r in c.execute("""SELECT e.source_id, e.xml_id, e.icon, e.match_key FROM epg_channels e
                          JOIN epg_sources s ON s.id=e.source_id WHERE s.enabled=1 ORDER BY e.source_id"""):
        by_id.setdefault(matching.id_key(r["xml_id"]), r)
        for k in r["match_key"].split("\n"):
            if k:
                lst = by_key.setdefault(k, [])
                if not lst or lst[-1] is not r:
                    lst.append(r)
    if not by_id:
        return 0
    by_tight = {}
    for k, l in by_key.items():
        by_tight.setdefault(matching.tight(k), []).extend(l)
    fz = matching.Fuzzy(by_key) if fuzzy else None
    hits = []
    for ch in c.execute("""SELECT ch.id, ch.tvg_id, ch.match_key, ch.enabled, ch.group_title,
                                  (SELECT s.name || char(10) || s.group_title FROM channel_streams cs JOIN streams s ON s.id=cs.stream_id
                                   WHERE cs.channel_id=ch.id ORDER BY cs.priority LIMIT 1) AS first_stream
                           FROM channels ch WHERE ch.epg_manual=0 AND ch.epg_xml_id IS NULL"""):
        sname, _, sgroup = (ch["first_stream"] or "").partition("\n")
        tvg_cc = matching.xml_country(ch["tvg_id"])
        cc = matching.country(sname, sgroup, ch["group_title"]) or tvg_cc
        # a merged channel can carry another country's tvg-id ('Sky.Atlantic.HD.de' on a UK channel): don't follow it
        hit = by_id.get(matching.id_key(ch["tvg_id"])) if ch["tvg_id"] and not (tvg_cc and cc != tvg_cc) else None
        if hit is None:
            hit = matching.pick_for_country(by_key.get(ch["match_key"]), cc)
            if hit is None and ch["match_key"]:                  # the same name with its spaces in other places
                near = by_tight.get(matching.tight(ch["match_key"])) or []
                if cc or len({matching.xml_country(r["xml_id"]) for r in near}) == 1:      # no guessing between countries
                    hit = matching.pick_for_country(near, cc, exact=False)
            if hit is None and fuzzy and ch["enabled"]:
                k = fz.match(ch["match_key"])
                hit = matching.pick_for_country(by_key.get(k), cc, exact=False) if k else None
        if hit is not None:
            hits.append((hit["source_id"], hit["xml_id"], hit["icon"], ch["id"]))
    c.executemany("UPDATE channels SET epg_source_id=?, epg_xml_id=?, logo=CASE WHEN logo='' THEN ? ELSE logo END WHERE id=?", hits)
    return len(hits)


def due_jobs():
    """(kind, id) for every enabled source/guide whose refresh interval has passed."""
    now = int(time.time())
    out = []
    with db.conn() as c:
        for kind, table, extra in (("source", "sources", "AND kind!='manual'"), ("epg", "epg_sources", "")):
            info = ", info" if kind == "source" else ", NULL AS info"
            for r in c.execute(f"SELECT id, last_refresh, refresh_hours, last_error{info} FROM {table} WHERE enabled=1 AND refresh_hours>0 {extra}"):
                # a failed refresh is retried after an hour rather than waiting a whole interval
                every = min(3600, r["refresh_hours"] * 3600) if r["last_error"] else r["refresh_hours"] * 3600
                if not r["last_refresh"] or now - r["last_refresh"] >= every or recheck_due(r["info"], r["last_refresh"], now):
                    out.append((kind, r["id"]))
    return out
