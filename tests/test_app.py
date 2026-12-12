import asyncio
import gzip

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import FIX
from tunerkit import catalog, config, db, main
from tunerkit.proxy import manager


async def _endless():
    while True:
        yield b"G" * 188 * 50
        await asyncio.sleep(0.01)


def _upstream(req):
    if req.url.path.endswith("/live/1.ts"):
        return httpx.Response(502)                       # first BBC stream is down: fail over
    if req.url.path.endswith("/live/2.ts"):
        return httpx.Response(200, content=_endless(), headers={"content-type": "video/mp2t"})
    return httpx.Response(404)


@pytest.fixture()
def client(data, guide_file, monkeypatch):
    monkeypatch.setattr(config, "LINGER", 0.1)
    manager.transport = httpx.MockTransport(_upstream)
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('t','m3u',?)", (str(FIX / "sample.m3u"),)).lastrowid
        eid = c.execute("INSERT INTO epg_sources(name, url) VALUES('g',?)", (str(guide_file),)).lastrowid
    catalog.refresh_source(sid)
    catalog.refresh_epg(eid)
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1 WHERE name IN ('BBC One','Channel 4','ITV1')")
    with TestClient(main.app) as cl:
        yield cl
    manager.transport = None


def _profile(cl, kind="generic"):
    r = cl.post("/profiles/add", data={"name": "Test", "kind": kind}, follow_redirects=False)
    assert r.status_code == 303
    with db.conn() as c:
        return dict(c.execute("SELECT * FROM profiles ORDER BY id DESC").fetchone())


def test_pages_render(client):
    p = _profile(client)
    with db.conn() as c:
        cid = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
    for url in ["/", "/sources", "/epg", "/channels", "/channels?state=on&q=bbc", f"/channels/{cid}?sq=bbc&eq=one",
                "/profiles", f"/profiles/{p['id']}", "/guide"]:
        r = client.get(url)
        assert r.status_code == 200, url
        assert "Tunerkit" in r.text
    assert "News &amp; Weather" in client.get("/guide").text


def test_m3u_and_epg(client):
    p = _profile(client, "jellyfin")
    m3u = client.get(f"/o/{p['token']}/playlist.m3u").text
    assert m3u.startswith("#EXTM3U")
    assert m3u.count("#EXTINF") == 3
    assert 'tvg-chno="7"' in m3u and "Channel 4" in m3u
    # channels without a number go after the highest one
    assert 'tvg-chno="8"' in m3u and 'tvg-chno="9"' in m3u
    xml = client.get(f"/o/{p['token']}/epg.xml").text
    assert "<title>News &amp; Weather</title>" in xml and "S01E05" in xml
    assert "Ancient" not in xml
    gz = client.get(f"/o/{p['token']}/epg.xml.gz").content
    assert gzip.decompress(gz).decode() == xml
    assert client.get("/o/wrongtoken/playlist.m3u").status_code == 404


def test_profile_groups_and_hide(client):
    p = _profile(client, "generic")
    with db.conn() as c:
        itv = c.execute("SELECT id FROM channels WHERE name='ITV1'").fetchone()[0]
    client.post(f"/profiles/{p['id']}", data={"name": "T", "numbering": "sequential", "start_number": "100",
                                               "tuner_count": "2", "groups_sent": "1", "groups": "UK | General, Main"})
    m3u = client.get(f"/o/{p['token']}/playlist.m3u").text
    assert "ITV1" not in m3u and m3u.count("#EXTINF") == 2 and 'tvg-chno="100"' in m3u
    client.post(f"/profiles/{p['id']}", data={"name": "T", "all_groups": "1", "groups_sent": "1"})
    client.post(f"/profiles/{p['id']}/hide", data={"channel_id": itv, "hide": "1"})
    assert "ITV1" not in client.get(f"/o/{p['token']}/playlist.m3u").text
    assert client.get(f"/s/{p['token']}/{itv}.ts").status_code == 404


def test_hdhr(client):
    p = _profile(client)
    d = client.get(f"/hdhr/{p['token']}/discover.json").json()
    assert d["BaseURL"].endswith(f"/hdhr/{p['token']}") and d["TunerCount"] == 2 and d["DeviceID"] == p["device_id"]
    lineup = client.get(f"/hdhr/{p['token']}/lineup.json").json()
    assert {x["GuideName"] for x in lineup} == {"BBC One", "Channel 4", "ITV1"}
    assert all("/s/" in x["URL"] for x in lineup)
    assert client.get(f"/hdhr/{p['token']}/lineup_status.json").json()["ScanInProgress"] == 0
    assert "<URLBase>" in client.get(f"/hdhr/{p['token']}/device.xml").text
    assert client.post(f"/hdhr/{p['token']}/lineup.post").status_code == 200


def test_stream_failover(client):
    p = _profile(client)
    with db.conn() as c:
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
    with client.stream("GET", f"/s/{p['token']}/{bbc}.ts") as r:
        assert r.status_code == 200
        first = next(r.iter_bytes())
        assert first[:1] == b"G"
    with db.conn() as c:
        fails = {r["name"]: r["fails"] for r in c.execute("SELECT name, fails FROM streams")}
    assert fails["UK: BBC One FHD"] >= 1 and fails["UK: BBC One HD"] == 0


def test_stream_all_fail(client):
    p = _profile(client)
    with db.conn() as c:
        c4 = c.execute("SELECT id FROM channels WHERE name='Channel 4'").fetchone()[0]
    r = client.get(f"/s/{p['token']}/{c4}.ts")
    assert r.status_code == 503 and "HTTP 404" in r.text


def test_slot_limit(client):
    p = _profile(client)
    with db.conn() as c:
        c.execute("UPDATE sources SET max_streams=1")
        ch = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM channels")}
    with client.stream("GET", f"/s/{p['token']}/{ch['BBC One']}.ts") as r:
        next(r.iter_bytes())
        r2 = client.get(f"/s/{p['token']}/{ch['ITV1']}.ts")
        assert r2.status_code == 503 and "connections in use" in r2.text


def test_login_flow(client, monkeypatch):
    monkeypatch.setattr(config, "AUTH", True)
    r = client.get("/", follow_redirects=False)
    assert r.headers["location"] == "/setup"
    assert client.post("/setup", data={"username": "admin", "password": "short", "password2": "short"}).status_code == 200
    client.post("/setup", data={"username": "admin", "password": "a-long-password", "password2": "a-long-password"})
    assert client.get("/", follow_redirects=False).headers["location"].startswith("/login")
    assert "Wrong" in client.post("/login", data={"username": "admin", "password": "nope"}).text
    r = client.post("/login", data={"username": "admin", "password": "a-long-password", "next": "/\\evil.example"},
                    follow_redirects=False)
    assert r.headers["location"] == "/"
    assert client.get("/").status_code == 200
    # outputs stay reachable without a login (token in the URL)
    assert client.get("/health").status_code == 200
    assert client.get("/api/sessions").status_code == 200
    client.post("/logout")
    assert client.get("/api/sessions").status_code == 401


def test_lockout(client, monkeypatch):
    monkeypatch.setattr(config, "AUTH", True)
    client.post("/setup", data={"username": "admin", "password": "a-long-password", "password2": "a-long-password"})
    for _ in range(5):
        client.post("/login", data={"username": "admin", "password": "x"})
    assert "Too many" in client.post("/login", data={"username": "admin", "password": "a-long-password"}).text


def test_cross_site_post_refused(client):
    r = client.post("/profiles/add", data={"name": "x"}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403


def test_bulk_and_group(client):
    with db.conn() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM channels WHERE enabled=1")]
    client.post("/channels/bulk", data={"ids": ids, "action": "disable"})
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM channels WHERE enabled=1").fetchone()[0] == 0
    client.post("/channels/group", data={"group": "UK | General, Main", "action": "enable"})
    client.post("/channels/group", data={"group": "UK | General, Main", "action": "number", "start": "101"})
    with db.conn() as c:
        nums = sorted(r[0] for r in c.execute("SELECT number FROM channels WHERE enabled=1"))
    assert nums == [101, 102]


def test_channel_stream_order_and_guide(client):
    with db.conn() as c:
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
        s = [r[0] for r in c.execute("SELECT stream_id FROM channel_streams WHERE channel_id=? ORDER BY priority", (bbc,))]
    client.post(f"/channels/{bbc}/streams", data={"action": "down", "stream_id": s[0]})
    with db.conn() as c:
        assert [r[0] for r in c.execute("SELECT stream_id FROM channel_streams WHERE channel_id=? ORDER BY priority", (bbc,))] == s[::-1]
    client.post(f"/channels/{bbc}/guide", data={"action": "none"})
    with db.conn() as c:
        assert c.execute("SELECT epg_xml_id, epg_manual FROM channels WHERE id=?", (bbc,)).fetchone()[:] == (None, 1)
    client.post(f"/channels/{bbc}/guide", data={"action": "auto"})
    with db.conn() as c:
        assert c.execute("SELECT epg_xml_id FROM channels WHERE id=?", (bbc,)).fetchone()[0] == "BBCOne.uk"
    r = client.post(f"/channels/{bbc}", data={"name": "BBC One", "number": "-3"})
    assert "positive" in r.text


def test_plex_profile_converts_audio(client, monkeypatch):
    from tunerkit import config as cfg
    monkeypatch.setattr(cfg, "FFMPEG", "/nonexistent/ffmpeg")
    p = _profile(client, "plex")
    assert p["audio_aac"] == 1 and _profile(client, "jellyfin")["audio_aac"] == 0
    with db.conn() as c:
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
    r = client.get(f"/s/{p['token']}/{bbc}.ts")
    assert r.status_code == 503 and "ffmpeg is not installed" in r.text   # went the conversion route


def test_watch_page_and_stream(client, monkeypatch):
    from tunerkit import config as cfg
    with db.conn() as c:
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
    r = client.get("/watch", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/watch/")
    r = client.get(f"/watch/{bbc}")
    assert r.status_code == 200 and f'src="/watch/{bbc}/live.mp4"' in r.text and "Next channel" in r.text
    assert client.get("/watch/999999").status_code == 404
    assert client.get("/watch/999999/live.mp4").status_code == 404
    monkeypatch.setattr(cfg, "FFMPEG", "/nonexistent/ffmpeg")
    r = client.get(f"/watch/{bbc}/live.mp4")
    assert r.status_code == 503 and "ffmpeg is not installed" in r.text


def test_dropped_viewer_releases_session(client):
    from tunerkit import proxy
    async def run():
        s = proxy.Session(1)
        q = asyncio.Queue(1)
        s.clients[q] = "slow"
        s.task = asyncio.create_task(asyncio.sleep(60))
        manager._send(s, b"x")
        manager._send(s, b"y")          # queue full: viewer dropped
        assert not s.clients and s.linger is not None
        await asyncio.sleep(config.LINGER + 0.1)
        assert s.task.cancelled() or s.task.done()
    asyncio.run(run())


def test_tv_guide_favourites_search(client):
    _profile(client)
    with db.conn() as c:
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
        start = c.execute("SELECT start FROM programmes WHERE title='News & Weather'").fetchone()[0]
    r = client.get("/guide")
    assert r.status_code == 200 and "News &amp; Weather" in r.text and "Countdown" in r.text and "tvg-now" in r.text
    assert "No favourites yet" in client.get("/guide?tab=fav").text
    r = client.post("/guide/fav", data={"channel_id": bbc, "back_to": "/guide?tab=fav"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/guide?tab=fav"
    r = client.get("/guide?tab=fav")
    assert "News &amp; Weather" in r.text and "Countdown" not in r.text
    client.post("/guide/fav", data={"channel_id": bbc})                       # toggles off again
    assert "No favourites yet" in client.get("/guide?tab=fav").text
    assert client.post("/guide/fav", data={"channel_id": bbc, "back_to": "//evil.example"},
                       follow_redirects=False).headers["location"] == "/"
    r = client.get("/guide/search?q=countd")
    assert "Countdown" in r.text and "Ancient" not in r.text                  # past programmes left out
    r = client.get(f"/guide/show?c={bbc}&s={start}")
    assert r.status_code == 200 and "Headlines." in r.text and "isn't set up" in r.text
    assert client.get(f"/guide/show?c={bbc}&s=1").status_code == 404


def test_recording_paths():
    from tunerkit import tvguide
    base = {"title": "Doctor Who?", "sub_title": "The: Return", "episode": "S01E05", "start": 1797000000}
    assert tvguide.rec_path(base) == "Doctor Who/Season 1/Doctor Who - S01E05 - The Return.ts"
    p = tvguide.rec_path(dict(base, episode="", sub_title=""))
    assert p.startswith("Doctor Who/Doctor Who - 20") and p.endswith(".ts")
    assert tvguide.rec_path(dict(base, title="../../etc", episode="")).startswith("etc/")


def test_record_and_series(client, tmp_path, monkeypatch):
    import time as _t
    from tunerkit import recorder
    rec_dir = tmp_path / "recs"
    monkeypatch.setattr(config, "RECORDINGS", rec_dir)
    monkeypatch.setattr(config, "REC_AFTER", 0)
    with db.conn() as c:
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
        film = c.execute("SELECT start FROM programmes WHERE title='Film'").fetchone()[0]
    r = client.post("/recordings/add", data={"channel_id": bbc, "start": film, "series": "1"}, follow_redirects=False)
    assert r.status_code == 303 and "Recording%20every" in r.headers["location"]
    with db.conn() as c:
        assert c.execute("SELECT count(*) FROM recordings WHERE title='Film' AND status='scheduled'").fetchone()[0] == 1
        rid = c.execute("SELECT id FROM recordings").fetchone()[0]
        c.execute("UPDATE recordings SET stop=? WHERE id=?", (int(_t.time()) + 2, rid))   # make it short
        rec = dict(c.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone())
    client.portal.call(recorder.record, rec)
    with db.conn() as c:
        done = c.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone()
    assert done["status"] == "done" and done["bytes"] > 0, dict(done)
    f = rec_dir / done["path"]
    assert f.is_file() and f.stat().st_size == done["bytes"] and done["path"].startswith("Film/Film - ")
    assert "done" in client.get("/recordings").text
    client.post(f"/recordings/{rid}/delete", data={"delete_file": "1"})
    assert not f.exists()


def test_guide_hides_outputs_not_in_guide(client):
    _profile(client)
    with db.conn() as c:
        ids = {t["id"] for t in main.tvguide.lineups(c)}
        assert ids
        pid = min(ids)
        c.execute("UPDATE profiles SET in_guide=0 WHERE id=?", (pid,)); c.commit()
        assert pid not in {t["id"] for t in main.tvguide.lineups(c)}
        assert main.tvguide.search(c, 'News') == []
        c.execute("UPDATE profiles SET in_guide=1 WHERE id=?", (pid,)); c.commit()


def test_guide_group_filter(client):
    _profile(client)
    with db.conn() as c:
        c.execute("UPDATE channels SET group_title='Movies' WHERE name='BBC One'"); c.commit()
    r = client.get("/guide")
    assert "g=Movies" in r.text
    r = client.get("/guide?tab=&g=Movies")
    assert r.status_code == 200 and "BBC One" in r.text and "Countdown" not in r.text


def test_event_channel_title_from_stream_name(client):
    _profile(client)
    with db.conn() as c:
        cid = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
        c.execute("UPDATE channels SET epg_xml_id=NULL WHERE id=?", (cid,))
        sid = c.execute("SELECT stream_id FROM channel_streams WHERE channel_id=? ORDER BY priority LIMIT 1", (cid,)).fetchone()[0]
        c.execute("UPDATE channels SET name='Events 05' WHERE id=?", (cid,))
        c.execute("UPDATE streams SET name='Events 05: Riverside vs. Hilltop (12.11 12:30PM ET)' WHERE id=?", (sid,))
        c.commit()
        assert main.outputs.live_title(c, {"id": cid, "name": "Events 05"}) == "Riverside vs. Hilltop (12.11 12:30PM ET)"
        assert main.outputs.live_title(c, {"id": cid, "name": "Events 05: Riverside vs. Hilltop (12.11 12:30PM ET)"}) is None
    r = client.get("/guide")
    assert "Riverside vs. Hilltop" in r.text


@pytest.mark.parametrize("own,stream,want", [
    ("Live Event 01", "LIVE EVENT 01 8:30am ONE Friday Fights 182", "8:30am ONE Friday Fights 182"),
    ("Boxing 03", "BOXING 03 | Tyson Fury vs Anthony Joshua 20:00 Feed", "Tyson Fury vs Anthony Joshua 20:00 Feed"),
    ("UFC 01", "UFC 01 : 559 FIGHTS: 129 start:2026 12 07 02:55:00 stop:2026 12 07 08:00:00", "559 FIGHTS: 129"),
    ("Live Event 11", "LIVE EVENT 11 NO EVENT", None),
    ("Event 15", "Event 15: 15. No Scheduled Event", None),
    ("Box Office 1", "Box Office 1: Smith vs Jones", "Smith vs Jones"),
    ("Boxing 05", "Boxing  05  :  Canelo vs Mbilli UK 2:00pm", "Canelo vs Mbilli UK 2:00pm"),
    ("Boxing 06", "Boxing 6: Canelo vs Mbilli UK 2:00pm", "Canelo vs Mbilli UK 2:00pm"),
    ("Boxing 01 (FHD)", "BOXING 01 : Tyson fury vs Anthony joshua FHD 20:00pm", "Tyson fury vs Anthony joshua FHD 20:00pm"),
    ("Live Event 04 (HD)", "LIVE EVENT 04   11:15am Soro v Liddard", "11:15am Soro v Liddard"),
    ("Boxing 10", "Boxing 1: other slot", "Boxing 1: other slot"),
    ("Racing 13", "(Racing 13) | 2623 Grand Prix Race (2026 12 06 08:00:00)", "2623 Grand Prix Race (2026 12 06 08:00:00)"),
    ("Racing 15", "(Racing 15) | (2098 12 31 08:00:01)", None),
    ("Sports+", "UK: HEVC HD Sports Plus", None),
    ("Arts Channel", "UK FHD Arts Channel", None),
])
def test_live_title_formats(client, own, stream, want):
    _profile(client)
    with db.conn() as c:
        cid = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
        sid = c.execute("SELECT stream_id FROM channel_streams WHERE channel_id=? ORDER BY priority LIMIT 1", (cid,)).fetchone()[0]
        c.execute("UPDATE streams SET name=? WHERE id=?", (stream, sid)); c.commit()
        assert main.outputs.live_title(c, {"id": cid, "name": own}) == want


def test_search_finds_event_channels(client):
    _profile(client)
    with db.conn() as c:
        cid = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
        sid = c.execute("SELECT stream_id FROM channel_streams WHERE channel_id=? ORDER BY priority LIMIT 1", (cid,)).fetchone()[0]
        c.execute("UPDATE channels SET name='Box Office 1' WHERE id=?", (cid,))
        c.execute("UPDATE streams SET name='Box Office 1: Smith vs Jones' WHERE id=?", (sid,)); c.commit()
    r = client.get("/guide/search?q=smith")
    assert r.status_code == 200 and "Smith vs Jones" in r.text and f"/watch/{cid}" in r.text
    r = client.get("/guide/search?q=box office")   # the slot's own name is not an event
    assert "Smith vs Jones" not in r.text


def test_server_page_shows_its_own_settings(client):
    r = client.post("/profiles/add", data={"name": "Lounge Plex", "kind": "plex"}, follow_redirects=False)
    pid = r.headers["location"].split("/profiles/")[1].split("?")[0]
    r = client.get(f"/profiles/{pid}")
    assert r.status_code == 200
    assert 'value="Lounge Plex"' in r.text and "/hdhr/" in r.text and "/o//" not in r.text
