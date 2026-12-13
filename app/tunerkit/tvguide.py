"""TV guide grid, favourites, programme search and recording schedules (database side; no HTTP here)."""
import re
import time

from . import config, outputs

SLOT = 1800          # the grid starts on a half hour
HOURS = 3


def lineups(c):
    """Profiles worth a guide tab: one per distinct channel list (a Plex and a Jellyfin output of the same
    channels show once, under the first name)."""
    seen, tabs = {}, []
    for p in c.execute("SELECT * FROM profiles WHERE in_guide=1 ORDER BY id"):
        chans = outputs.channels_for(c, p)
        key = tuple(sorted(ch["id"] for ch in chans))
        if not key or key in seen:
            continue
        seen[key] = p["id"]
        tabs.append({"id": p["id"], "name": p["name"], "count": len(chans), "profile": p})
    return tabs


def groups(chans):
    """A lineup's channel groups, in the order their lowest channel number comes; 'Other' last.
    Only worth showing when there is more than one."""
    first = {}
    for ch in chans:
        name = ch["group_title"] or ""
        num = ch["number"] if ch["number"] is not None else float("inf")
        if name and (name not in first or num < first[name]):
            first[name] = num
    order = sorted(first, key=lambda n: (n.lower() == "other", first[n], n.lower()))
    return order if len(order) > 1 else []


def guide_ids(c):
    """Channels that appear on some TV Guide tab (search and favourites stay within these)."""
    ids = set()
    for p in c.execute("SELECT * FROM profiles WHERE in_guide=1"):
        ids.update(ch["id"] for ch in outputs.channels_for(c, p))
    return ids


def window(t=None, now=None):
    now = now or int(time.time())
    start = (t if t else now) // SLOT * SLOT
    return start, start + HOURS * 3600


def favourite_ids(c, user):
    return {r[0] for r in c.execute("SELECT channel_id FROM favourites WHERE username=?", (user or "",))}


def toggle_favourite(c, user, cid):
    if c.execute("DELETE FROM favourites WHERE username=? AND channel_id=?", (user or "", cid)).rowcount == 0:
        c.execute("INSERT OR IGNORE INTO favourites(username, channel_id) VALUES(?,?)", (user or "", cid))
        return True
    return False


def favourite_channels(c, user):
    rows = c.execute("""SELECT ch.* FROM channels ch JOIN favourites f ON f.channel_id=ch.id
                        WHERE f.username=? AND ch.enabled=1
                        ORDER BY ch.number IS NULL, ch.number, ch.name COLLATE NOCASE""", (user or "",)).fetchall()
    out, shown = [], guide_ids(c)
    for r in rows:
        if r["id"] not in shown:
            continue
        d = dict(r)
        d["guide_number"] = outputs.fmt_number(r["number"]) if r["number"] is not None else ""
        out.append(d)
    return out


def grid(c, chans, start, end):
    """[(channel, [programme blocks])] for the window. Each block has left/width in % of the window."""
    span = end - start
    by_src = {}
    for ch in chans:
        if ch.get("epg_xml_id"):
            by_src.setdefault(ch["epg_source_id"], set()).add(ch["epg_xml_id"])
    progs = {}
    for src, ids in by_src.items():
        ids = list(ids)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            q = f"""SELECT xml_id, start, stop, title, sub_title, episode, category FROM programmes
                    WHERE source_id=? AND xml_id IN ({','.join('?' * len(part))}) AND stop>? AND start<?
                    ORDER BY start"""
            for r in c.execute(q, [src, *part, start, end]):
                progs.setdefault((src, r["xml_id"]), []).append(dict(r))
    rows = []
    for ch in chans:
        blocks = []
        for p in progs.get((ch.get("epg_source_id"), ch.get("epg_xml_id")), []):
            a, b = max(p["start"], start), min(p["stop"], end)
            if b <= a:
                continue
            p["left"] = round((a - start) * 100 / span, 3)
            p["width"] = round((b - a) * 100 / span, 3)
            blocks.append(p)
        if not blocks:
            ch = dict(ch)
            ch["live_title"] = outputs.live_title(c, ch)
        rows.append((ch, blocks))
    return rows


def programme(c, cid, start):
    ch = c.execute("SELECT * FROM channels WHERE id=?", (cid,)).fetchone()
    if not ch or not ch["epg_xml_id"]:
        return ch, None
    p = c.execute("SELECT * FROM programmes WHERE source_id=? AND xml_id=? AND start=?",
                  (ch["epg_source_id"], ch["epg_xml_id"], start)).fetchone()
    return ch, p


def search(c, q, now=None, limit=150):
    """Upcoming or on-now programmes whose title or episode title contains q, on switched-on channels."""
    now = now or int(time.time())
    like = f"%{q.strip()}%"
    shown = guide_ids(c)
    rows = c.execute("""SELECT p.*, ch.id AS channel_id, ch.name AS channel_name, ch.number, ch.logo
                        FROM programmes p JOIN channels ch
                          ON ch.epg_source_id=p.source_id AND ch.epg_xml_id=p.xml_id AND ch.enabled=1
                        WHERE p.stop>? AND (p.title LIKE ? OR p.sub_title LIKE ?)
                        GROUP BY ch.id, p.start
                        ORDER BY p.start, ch.number""", (now, like, like)).fetchall()
    found = [dict(r) for r in rows if r["channel_id"] in shown]
    return (search_events(c, q, shown) + found)[:limit]


def search_events(c, q, shown):
    """Event channels (pay-per-view or event slots) whose current event, read from the top stream's name, matches q."""
    out, ql = [], q.strip().lower()
    for r in c.execute("""SELECT ch.id, ch.name, ch.number, ch.logo FROM channels ch
                           JOIN channel_streams cs ON cs.channel_id=ch.id
                           JOIN streams s ON s.id=cs.stream_id
                           WHERE ch.enabled=1 AND s.name LIKE ?
                             AND cs.priority=(SELECT MIN(priority) FROM channel_streams WHERE channel_id=ch.id)
                           ORDER BY ch.number""", (f"%{q.strip()}%",)):
        if r["id"] not in shown:
            continue
        title = outputs.live_title(c, r)
        if title and ql in title.lower():
            out.append({"event": True, "channel_id": r["id"], "channel_name": r["name"], "number": r["number"],
                        "logo": r["logo"], "title": title, "sub_title": "", "episode": "", "start": None, "stop": None})
    return out


# ---------------------------------------------------------------- recordings

def schedule(c, ch, p, rule_id=None, owner=None):
    """Book one airing for `owner` (an account name). Returns the recording id, or None if it was already booked."""
    cur = c.execute("""INSERT OR IGNORE INTO recordings(channel_id, channel_name, title, sub_title, episode, descr,
                       start, stop, rule_id, created, owner) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (ch["id"], ch["name"], p["title"] or ch["name"], p["sub_title"] or "", p["episode"] or "",
                     p["descr"] or "", p["start"], p["stop"], rule_id, int(time.time()), owner))
    return cur.lastrowid if cur.rowcount else None


def clashes(c, now=None):
    """Upcoming recordings that need more of a provider's connections at once than it allows.
    Returns {recording id: (source name, limit, how many channels at once)}. Each recording is counted on its
    channel's first stream's source; recordings of the same channel share one connection. Live viewers and
    recordings made by Plex itself aren't known in advance, so this can only under-count."""
    now = now or int(time.time())
    rows = [dict(r) for r in c.execute(
        """SELECT r.id, r.channel_id, r.start - ? AS a, r.stop + ? AS b, src.id AS sid, src.name AS sname, src.max_streams
           FROM recordings r
           JOIN channel_streams cs ON cs.channel_id=r.channel_id
                AND cs.priority=(SELECT MIN(priority) FROM channel_streams WHERE channel_id=r.channel_id)
           JOIN streams s ON s.id=cs.stream_id JOIN sources src ON src.id=s.source_id
           WHERE r.status IN ('scheduled','recording') AND r.stop + ? > ? AND src.max_streams > 0""",
        (config.REC_BEFORE, config.REC_AFTER, config.REC_AFTER, now))]
    out = {}
    for r in rows:
        same = [x for x in rows if x["sid"] == r["sid"] and x["a"] < r["b"] and x["b"] > r["a"]]
        for t in {max(x["a"], r["a"]) for x in same}:          # the busiest moment starts when one of them starts
            chans = {x["channel_id"] for x in same if x["a"] <= t < x["b"]}
            if len(chans) > r["max_streams"]:
                out[r["id"]] = (r["sname"], r["max_streams"], len(chans))
                break
    return out


def add_rule(c, ch, title, owner=None):
    c.execute("INSERT OR IGNORE INTO record_rules(channel_id, title, created, owner) VALUES(?,?,?,?)",
              (ch["id"], title, int(time.time()), owner))
    rid = c.execute("SELECT id FROM record_rules WHERE channel_id=? AND title=?", (ch["id"], title)).fetchone()[0]
    return rid, apply_rules(c, rid)


def apply_rules(c, rule_id=None, now=None):
    """Book every upcoming airing that matches a series rule. Returns how many were newly booked."""
    now = now or int(time.time())
    q = ("SELECT ch.*, r.id AS rule_id, r.title AS rule_title, r.owner AS rule_owner FROM record_rules r "
         "JOIN channels ch ON ch.id=r.channel_id")
    rules = c.execute(q + (" WHERE r.id=?" if rule_id else ""), (rule_id,) if rule_id else ()).fetchall()
    n = 0
    for r in rules:
        if not r["epg_xml_id"]:
            continue
        for p in c.execute("""SELECT * FROM programmes WHERE source_id=? AND xml_id=? AND title=? AND start>?""",
                           (r["epg_source_id"], r["epg_xml_id"], r["rule_title"], now)).fetchall():
            if schedule(c, r, p, r["rule_id"], r["rule_owner"]):
                n += 1
    return n


_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _clean(s, limit=80):
    s = _BAD.sub("", s or "").strip(" .")
    return re.sub(r"\s+", " ", s)[:limit].strip(" .") or "Untitled"


def rec_path(rec):
    """Plex-friendly path: 'Show/Season 1/Show - S01E02 - Title.ts', or a dated episode when there's no number."""
    title = _clean(rec["title"])
    sub = _clean(rec["sub_title"], 60) if rec["sub_title"] else ""
    m = re.search(r"S(\d{1,3})\s*E(\d{1,4})", rec["episode"] or "", re.I)
    if m:
        s, e = int(m.group(1)), int(m.group(2))
        name = f"{title} - S{s:02d}E{e:02d}" + (f" - {sub}" if sub else "")
        return f"{title}/Season {s}/{name}.ts"
    when = time.strftime("%Y-%m-%d %H.%M", time.localtime(rec["start"]))
    name = f"{title} - {when}" + (f" - {sub}" if sub else "")
    return f"{title}/{name}.ts"
