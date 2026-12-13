"""Tips for what to set up next, worked out from how Tunerkit is set up. Each has an id (so it can be hidden),
the text, a link that goes straight to the fix, and the pages it also shows on (the Dashboard shows all of them)."""
import json
import time

from . import config, db

_cache = {"at": 0.0, "tips": []}
CACHE_SECONDS = 60
FAILING_HOURS = 24


def hidden():
    try:
        return set(json.loads(db.get_setting("hidden_tips", "[]") or "[]"))
    except ValueError:
        return set()


def hide(tip_id):
    h = hidden() | {tip_id}
    db.set_setting("hidden_tips", json.dumps(sorted(h)))
    _cache["at"] = 0


def show_all():
    db.set_setting("hidden_tips", "[]")
    db.set_setting("intros", "on")
    _cache["at"] = 0


def forget():
    _cache["at"] = 0


def _n(c, sql, *a):
    return c.execute(sql, a).fetchone()[0]


def compute(c):
    tips = []

    def add(tid, text, href, label, pages=()):
        tips.append({"id": tid, "text": text, "href": href, "label": label, "pages": pages})

    sources = c.execute("SELECT id, name, kind, max_streams, enabled FROM sources").fetchall()
    on = _n(c, "SELECT COUNT(*) FROM channels WHERE enabled=1")
    profiles = c.execute("SELECT * FROM profiles ORDER BY id").fetchall()
    if not sources:
        add("no-source", "Add your IPTV login or playlist to get your channels.", "/start", "Start Quick setup", ("/sources",))
        return tips
    if not on and _n(c, "SELECT COUNT(*) FROM channels"):
        add("none-on", "None of your channels are switched on yet. Pick a group and press Switch all on.", "/channels",
            "Go to Channels", ("/channels",))
    for s in sources:
        if s["enabled"] and s["kind"] != "manual" and not s["max_streams"]:
            add(f"max-{s['id']}", f"\"{s['name']}\" has no connection limit. Most providers allow 1 or 2 streams at once; "
                f"setting it stops recordings and viewers knocking each other off.", "/sources", "Set Max connections", ("/sources",))
    if on:
        if not _n(c, "SELECT COUNT(*) FROM epg_sources"):
            add("no-guide", "You have no TV guide yet. Add a free one for your country in one click.", "/epg", "Add a guide",
                ("/epg", "/channels", "/guide"))
        else:
            noguide = _n(c, "SELECT COUNT(*) FROM channels WHERE enabled=1 AND epg_xml_id IS NULL")
            if noguide >= 3:
                add("noguide", f"{noguide} switched-on channels have no guide. Add a second free guide, or pick their guide entry by hand.",
                    "/channels?state=noguide", "See them", ("/channels", "/epg"))
        unnumbered = _n(c, "SELECT COUNT(*) FROM channels WHERE enabled=1 AND number IS NULL")
        if unnumbered >= max(5, on // 2):
            add("numbers", f"{unnumbered} switched-on channels have no number. A line-up (Sky Q, Freeview, US cable…) numbers them "
                f"the way your TV does.", "/channels/lineups", "Use a line-up", ("/channels",))
        nologo = _n(c, "SELECT COUNT(*) FROM channels WHERE enabled=1 AND logo=''")
        if nologo >= 5:
            add("logos", f"{nologo} switched-on channels have no logo.", "/logos", "Fill them in", ("/channels",))
        since = int(time.time()) - FAILING_HOURS * 3600
        failing = _n(c, """SELECT COUNT(*) FROM channels ch WHERE ch.enabled=1
                           AND EXISTS (SELECT 1 FROM channel_streams cs WHERE cs.channel_id=ch.id)
                           AND NOT EXISTS (SELECT 1 FROM channel_streams cs JOIN streams s ON s.id=cs.stream_id
                                           WHERE cs.channel_id=ch.id AND (s.last_fail IS NULL OR s.last_fail < ?
                                                 OR coalesce(s.last_ok, 0) > s.last_fail))""", since)
        if failing:
            add("failing", f"{failing} channel{'s' if failing > 1 else ''} failed to play in the last day. Their streams may be down: "
                f"add a backup stream or switch them off.", "/channels?state=failing", "See them", ("/channels",))
        if not profiles:
            add("no-server", "Add your media server (Plex, Jellyfin, Emby) or player app to watch your channels there.", "/profiles",
                "Add a server", ("/profiles",))
    limit = sum(s["max_streams"] for s in sources if s["enabled"] and s["kind"] != "manual")
    limited = all(s["max_streams"] for s in sources if s["enabled"] and s["kind"] != "manual")
    for p in profiles:
        url = f"/profiles/{p['id']}"
        if p["kind"] == "plex":
            if limited and limit and p["tuner_count"] > limit:
                add(f"tuners-{p['id']}", f"\"{p['name']}\" tells Plex it has {p['tuner_count']} tuners, but your providers allow "
                    f"{limit} stream{'s' if limit > 1 else ''} at once. Plex may try to record more than it can.", url, "Fix it", ("/profiles", url))
            if not p["audio_aac"]:
                add(f"aac-{p['id']}", f"Turn on Plex-friendly audio for \"{p['name']}\": without it Plex in a browser drops channels "
                    f"with AC3 or MP2 sound.", url, "Open server", ("/profiles", url))
            if p["all_groups"] and on > 500:
                add(f"many-{p['id']}", f"\"{p['name']}\" gets all {on:,} switched-on channels. Plex's guide gets slow above about 500: "
                    f"give it just the groups you watch.", url, "Choose groups", ("/profiles", url))
        elif p["kind"] in ("jellyfin", "emby") and not p["media_server"]:
            add(f"connect-{p['id']}", f"Let Tunerkit set up {p['kind'].capitalize()} for \"{p['name']}\": paste its address and an API key "
                f"and it adds the tuner and guide.", url + "#connect", "Set it up", ("/profiles", url))
    bdir = config.DATA / "backups"
    newest = max((b.stat().st_mtime for b in bdir.glob("tunerkit-*.db")), default=0) if bdir.is_dir() else 0
    if on and time.time() - newest > 3 * 86400:
        add("backup", "Tunerkit hasn't made a backup for over 3 days.", "/settings#backups", "Back up now", ("/settings",))
    return tips


def current():
    """All tips not hidden (cached for a minute: every page asks)."""
    if time.time() - _cache["at"] > CACHE_SECONDS:
        with db.conn() as c:
            _cache["tips"] = compute(c)
        _cache["at"] = time.time()
    h = hidden()
    return [t for t in _cache["tips"] if t["id"] not in h]


def for_page(path):
    if path == "/":
        return current()
    return [t for t in current() if path in t["pages"]][:2]
