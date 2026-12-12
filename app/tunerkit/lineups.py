"""Channel line-ups (Sky Q, Virgin, Freeview...) fetched from Plex's TV guide service through your own Plex server,
stored in Tunerkit, and matched to your channels so they can take the line-up's numbers."""
import difflib
import re
import time

import httpx

from . import db

EPG = "tv.plex.providers.epg.cloud"

# region / platform words left out when matching "BBC One South HD" to "BBC One"
REGION_WORDS = ("south east", "south west", "north east", "north west", "east midlands", "west midlands", "northern ireland",
                "channel islands", "tyne tees", "west country", "westcountry", "south", "north", "east", "west", "london",
                "midlands", "yorkshire", "wales", "scotland", "cymru", "ni", "meridian", "granada", "anglia", "central",
                "border", "calendar", "oxford", "cambridge", "england", "lincolnshire", "cumbria")
QUALITY = r"\b(?:hd|uhd|fhd|sd|4k|hevc|h265|h264|50fps|60fps|1080p?|720p?|raw|backup|vip|multi|\(uk\)|uk)\b"
ITV_REGIONS = ("meridian", "granada", "anglia", "central", "border", "calendar", "tyne tees", "westcountry", "west country",
               "london", "wales", "channel")


def _client():
    from .catalog import _client as cl
    return cl()


def plex_get(client, path, **params):
    from .vod import plex_settings
    url, tok, _ = plex_settings()
    if not url or not tok:
        raise ValueError("Add your Plex address and token on the Settings page first (Films and series section).")
    r = client.get(f"{url}{path}", params=params, headers={"X-Plex-Token": tok, "Accept": "application/json"}, timeout=60)
    if r.status_code == 401:
        raise ValueError("Plex refused the token.")
    r.raise_for_status()
    return r.json().get("MediaContainer", {})


def countries():
    with _client() as c:
        return [(x["code"], x["title"], x["key"]) for x in plex_get(c, "/livetv/epg/countries").get("Country", [])]


def plex_dvr_area():
    """Country and postcode of a DVR already set up in Plex, to fill in the form."""
    try:
        with _client() as c:
            for d in plex_get(c, "/livetv/dvrs").get("Dvr", []):
                if d.get("country"):
                    return d.get("country"), d.get("postalCode") or ""
    except Exception:
        pass
    return "", ""


def find(country, postcode):
    """Line-ups Plex offers for a country and postcode: [(title, uri)]."""
    with _client() as c:
        key = next((k for code, _, k in countries() if code == country), f"{country}/{EPG}/lineups")
        mc = plex_get(c, f"/livetv/epg/countries/{key}", postalCode=postcode.strip())
        return [(x.get("title", ""), x.get("uuid") or x.get("uri") or "") for x in mc.get("Lineup", []) if x.get("uuid") or x.get("uri")]


def load(uri, title, country=""):
    """Fetch a line-up's channels from Plex and store them (replacing an older copy). Returns its id."""
    with _client() as c:
        mc = plex_get(c, "/livetv/epg/lineupchannels", lineup=uri)
    chans = (mc.get("Lineup") or [{}])[0].get("Channel", [])
    if not chans:
        raise ValueError("Plex returned no channels for that line-up.")
    now = int(time.time())
    base = uri.split("#")[0]
    with db.conn() as c:
        row = c.execute("SELECT id FROM lineups WHERE uri=?", (base,)).fetchone()
        if row:
            lid = row["id"]
            c.execute("UPDATE lineups SET title=?, country=?, fetched=? WHERE id=?", (title, country, now, lid))
            c.execute("DELETE FROM lineup_channels WHERE lineup_id=?", (lid,))
        else:
            lid = c.execute("INSERT INTO lineups(uri, title, country, fetched) VALUES(?,?,?,?)", (base, title, country, now)).lastrowid
        for ch in chans:
            vcn = str(ch.get("channelVcn") or ch.get("identifier") or "").strip()
            if not vcn:
                continue
            c.execute("INSERT INTO lineup_channels(lineup_id, vcn, title, call_sign, hd, radio) VALUES(?,?,?,?,?,?)",
                      (lid, vcn, ch.get("title") or "", ch.get("callSign") or "", 1 if ch.get("hd") else 0,
                       1 if _radio(vcn, ch.get("title") or "") else 0))
    return lid


def _radio(vcn, title):
    """Sky lists radio as 0101, 0102...; Freeview's 001-099 are TV. Radio never matches a TV name anyway."""
    return (vcn.startswith("0") and len(vcn) >= 4) or bool(re.search(r"\bradio\b", title, re.I))


# ---------------------------------------------------------------- matching

def norm(name):
    s = (name or "").lower()
    s = re.sub(r"^\s*[a-z]{2,3}\s*[:|\-]\s*", "", s)          # "UK: ", "UK | "
    s = s.replace("&", " and ").replace("+1", " plus1 ").replace("+ 1", " plus1 ").replace("+", " plus ")
    s = re.sub(QUALITY, " ", s)
    k = re.sub(r"[^a-z0-9]+", "", s)
    return ALIASES.get(k, k)


# the same channel under different names in different line-ups
ALIASES = {"bbc1": "bbcone", "bbc2": "bbctwo", "bbc3": "bbcthree", "bbc4": "bbcfour", "channel5": "5", "five": "5",
           "channelfive": "5", "channelfour": "channel4", "c4": "channel4", "uanddave": "dave", "uandgold": "gold", "uandalibi": "alibi",
           "uandw": "w", "uandyesterday": "yesterday", "uandeden": "eden", "uanddrama": "drama",
           "discovery": "discoverychannel", "id": "investigationdiscovery", "really": "reallyuktv", "disneyjr": "disneyjunior",
           "france24": "france24english", "comedyxtra": "comedycentralextra", "bloomberg": "bloombergtv",
           "crimeplusinvestigation": "crimeandinvestigationnetwork", "crimeandinvestigation": "crimeandinvestigationnetwork"}


def loose(name):
    """norm() without region words: "BBC One South" -> "bbcone", "ITV Meridian" -> "itv1"."""
    s = (name or "").lower()
    s = re.sub(QUALITY, " ", s)
    s = re.sub(r"\(.*?\)", " ", s)
    if s.strip().startswith("itv") and any(w in s for w in ITV_REGIONS) and not re.search(r"itv\s*[2-4]|itvbe|itv quiz", s):
        return "itv1"
    for w in REGION_WORDS:
        s = re.sub(rf"\b{w}\b", " ", s)
    s = re.sub(r"\bitv\b(?!\s*[0-9a-z])", "itv1", s.strip())
    return norm(s)


def _sort_key(vcn):
    try:
        return float(vcn)
    except ValueError:
        return 1e9


def index(lineup_id):
    """Line-up channels (no radio), with lookup tables for matching."""
    with db.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM lineup_channels WHERE lineup_id=? AND radio=0", (lineup_id,))]
    rows.sort(key=lambda r: _sort_key(r["vcn"]))
    exact, lo = {}, {}
    for r in rows:                          # lowest number wins (the main channel, not an overflow or regional copy)
        exact.setdefault(norm(r["title"]), r)
        lo.setdefault(loose(r["title"]), r)
    return rows, exact, lo


def _digits(s):
    return re.findall(r"\d+", s)


def scope_channels(c, scope):
    """Switched-on channels for a scope: 'p:<server id>' (what that server shows), 'g:<group>' or 'all'."""
    q = "SELECT id, name, number, group_title, epg_xml_id FROM channels WHERE enabled=1"
    args = []
    if scope.startswith("p:") and scope[2:].isdigit():
        prof = c.execute("SELECT id, all_groups FROM profiles WHERE id=?", (int(scope[2:]),)).fetchone()
        if not prof:
            return []
        q += " AND id NOT IN (SELECT channel_id FROM profile_hidden WHERE profile_id=?)"
        args.append(prof["id"])
        if not prof["all_groups"]:
            q += " AND group_title IN (SELECT group_title FROM profile_groups WHERE profile_id=?)"
            args.append(prof["id"])
    elif scope.startswith("g:"):
        q += " AND coalesce(group_title,'')=?"
        args.append(scope[2:])
    elif scope != "all":
        return []
    return [dict(r) for r in c.execute(q + " ORDER BY number IS NULL, number, name COLLATE NOCASE", args)]


def plan(lineup_id, channels):
    """Match channels to a line-up. Returns (rows, missing) where each row is
    {ch, lc (line-up channel or None), how: exact|loose|close|'' , new (number or None), dup (bool)}.
    Several of your channels matching one line-up channel (HD/FHD/backup copies) get .1, .2... after it."""
    lrows, exact, lo = index(lineup_id)
    keys = list(lo)
    out, used = [], {}
    for ch in channels:
        n, l = norm(ch["name"]), loose(ch["name"])
        lc, how = None, ""
        if l and l == n and l in lo:              # a plain name ("ITV1", "BBC One"): the main slot, not a regional copy
            lc, how = lo[l], "exact"
        elif n and n in exact:
            lc, how = exact[n], "exact"
        elif l and l in lo:
            lc, how = lo[l], "loose"
        elif len(l) >= 5:
            for k in difflib.get_close_matches(l, keys, n=3, cutoff=0.86):
                if _digits(k) == _digits(l):          # never Sky Sports 1 -> Sky Sports 2
                    lc, how = lo[k], "close"
                    break
        new, dup = None, False
        if lc:
            try:
                base = float(lc["vcn"])
            except ValueError:
                base = None
            if base is not None:
                k = used.get(lc["vcn"], 0)
                used[lc["vcn"]] = k + 1
                if k < 10:                            # .1 to .9, never into the next whole number
                    new, dup = (base if k == 0 else round(base + k / 10, 1)), k > 0
        out.append({"ch": ch, "lc": lc, "how": how, "new": new, "dup": dup})
    have = {r["lc"]["vcn"] for r in out if r["lc"]}
    missing = [r for r in lrows if r["vcn"] not in have]
    return out, missing
