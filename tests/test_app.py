import asyncio
import time
import gzip

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import FIX
from tunerkit import auth, catalog, config, db, lineups, main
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
    assert client.get("/", follow_redirects=False).status_code == 200            # signed straight in after setup
    client.post("/logout")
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


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _on_channel(name="BBC One"):
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1 WHERE name=?", (name,)); c.commit()
        return c.execute("SELECT id FROM channels WHERE name=?", (name,)).fetchone()[0]


def test_logo_upload_served_and_in_outputs(client, monkeypatch):
    p = _profile(client)
    cid = _on_channel()
    r = client.post(f"/channels/{cid}/logo", data={"action": "upload"}, files={"file": ("x.png", PNG, "image/png")}, follow_redirects=False)
    assert r.status_code == 303 and "#logo" in r.headers["location"] and "msg=" in r.headers["location"].split("#")[0]
    with db.conn() as c:
        logo = c.execute("SELECT logo FROM channels WHERE id=?", (cid,)).fetchone()[0]
    assert logo.startswith("/l/") and logo.endswith(".png")
    monkeypatch.setattr(config, "AUTH", True)          # media servers fetch logos without logging in
    r = client.get(logo)
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content == PNG
    monkeypatch.setattr(config, "AUTH", False)
    m3u = client.get(f"/o/{p['token']}/playlist.m3u").text
    assert f'tvg-logo="http://testserver{logo}"' in m3u
    assert f'src="http://testserver{logo}"' in client.get(f"/o/{p['token']}/epg.xml").text
    # saving the channel form keeps the logo; replacing it with a link deletes the stored file
    client.post(f"/channels/{cid}", data={"name": "BBC One", "enabled": "1"})
    with db.conn() as c:
        assert c.execute("SELECT logo FROM channels WHERE id=?", (cid,)).fetchone()[0] == logo
    client.post(f"/channels/{cid}/logo", data={"action": "url", "url": "https://example.invalid/one.png"})
    assert client.get(logo).status_code == 404


def test_logo_upload_rejects_non_images(client):
    cid = _on_channel()
    r = client.post(f"/channels/{cid}/logo", data={"action": "upload"}, files={"file": ("x.png", b"<svg onload=alert(1)>", "image/png")})
    assert "Use a PNG, JPG, GIF or WebP image." in r.text
    assert client.get("/l/../tunerkit.db").status_code == 404
    r = client.post(f"/channels/{cid}/logo", data={"action": "url", "url": "javascript:alert(1)"})
    assert "starts with http" in r.text


def test_logos_page_missing_filter(client):
    cid = _on_channel("ITV1")                         # no tvg-logo in the sample playlist
    r = client.get("/logos")
    assert r.status_code == 200 and f"/channels/{cid}#logo" in r.text
    client.post(f"/channels/{cid}/logo", data={"action": "url", "url": "https://example.invalid/one.png"})
    assert f"/channels/{cid}#logo" not in client.get("/logos").text
    assert f"/channels/{cid}#logo" in client.get("/logos?show=all").text


def test_tidy_names(client):
    cid = _on_channel()
    with db.conn() as c:
        c.execute("UPDATE channels SET name='UK: BBC One FHD' WHERE id=?", (cid,)); c.commit()
    r = client.get("/names")
    assert r.status_code == 200 and f'name="n_{cid}"' in r.text and ">BBC One (tags removed)<" in r.text
    r = client.post("/names", data={f"n_{cid}": "BBC One"})
    assert "Renamed 1 channel." in r.text
    with db.conn() as c:
        assert tuple(c.execute("SELECT name, name_manual FROM channels WHERE id=?", (cid,)).fetchone()) == ("BBC One", 1)
    assert f'name="n_{cid}"' not in client.get("/names").text          # chosen names aren't suggested again
    # "keep" stops suggestions without renaming; renaming on the channel page counts as chosen too
    cid2 = _on_channel("ITV1")
    with db.conn() as c:
        c.execute("UPDATE channels SET name='ITV1 HD', name_manual=0 WHERE id=?", (cid2,)); c.commit()
    client.post("/names", data={f"n_{cid2}": "__keep__"})
    with db.conn() as c:
        assert tuple(c.execute("SELECT name, name_manual FROM channels WHERE id=?", (cid2,)).fetchone()) == ("ITV1 HD", 1)
    client.post(f"/channels/{cid}", data={"name": "BBC One London", "enabled": "1"})
    with db.conn() as c:
        assert c.execute("SELECT name_manual FROM channels WHERE id=?", (cid,)).fetchone()[0] == 1


def test_name_suggestions_keep_numbers_and_fix_capitals(client):
    from tunerkit import main
    assert main._unshout("NORTH SPORT 7") == "North Sport 7" and main._unshout("City News") == "City News"
    assert main._tidy("UK: City Sports UHD") == "City Sports UHD"       # UHD tells channels apart, so it stays


def test_settings_save_apply_and_reset(client):
    assert client.get("/settings").status_code == 200
    r = client.post("/settings", data={"LINGER": "20", "EPG_DAYS": "3", "BASE_URL": "http://10.0.0.5:8795/", "merge": "1"})
    assert "Saved 3 changes" in r.text
    assert config.LINGER == 20.0 and config.EPG_DAYS == 3 and config.BASE_URL == "http://10.0.0.5:8795"
    p = _profile(client)
    assert "http://10.0.0.5:8795/s/" in client.get(f"/o/{p['token']}/playlist.m3u").text   # used straight away
    # a bad value is refused and the old one kept
    r = client.post("/settings", data={"EPG_DAYS": "99", "EPG_DEFAULT_TZ": "Mars/Base"})
    assert "Use a number from 1 to 14." in r.text and config.EPG_DAYS == 3
    # saved values survive a restart (load_config), and Reset goes back to the starting value
    config.EPG_DAYS = 7
    db.load_config()
    assert config.EPG_DAYS == 3
    client.post("/settings/reset", data={"name": "EPG_DAYS"})
    assert config.EPG_DAYS == config.ENV_DEFAULTS["EPG_DAYS"]
    assert client.post("/settings/reset", data={"name": "DATA"}).status_code == 400
    client.post("/settings/reset", data={"name": "BASE_URL"}); client.post("/settings/reset", data={"name": "LINGER"})


def test_settings_password_and_backup(client, monkeypatch):
    from tunerkit import auth
    auth.set_password("admin", "first-password-1")
    monkeypatch.setattr(config, "AUTH", True)
    tok = auth.check("admin", "first-password-1", "127.0.0.1")
    client.cookies.set(auth.COOKIE, tok)
    r = client.post("/settings/password", data={"current": "wrong-one-xx", "new": "second-password-2", "again": "second-password-2"})
    assert "Wrong password." in r.text
    r = client.post("/settings/password", data={"current": "first-password-1", "new": "short", "again": "short"})
    assert "10 or more" in r.text
    r = client.post("/settings/password", data={"current": "first-password-1", "new": "second-password-2", "again": "second-password-2"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/login")
    assert auth.check("admin", "second-password-2", "127.0.0.2")
    monkeypatch.setattr(config, "AUTH", False)
    r = client.post("/settings/backup")
    assert "Backed up to tunerkit-" in r.text
    name = r.text.split("Backed up to ")[1].split(".db")[0] + ".db"
    assert client.get(f"/settings/backup/{name}").content[:15] == b"SQLite format 3"
    assert client.get("/settings/backup/..%2Ftunerkit.db").status_code == 404


def _nums():
    with db.conn() as c:
        return {r["name"]: r["number"] for r in c.execute("SELECT name, number FROM channels WHERE enabled=1")}


def test_reorder_keeps_numbers(client):
    with db.conn() as c:
        rows = c.execute("SELECT id, name FROM channels WHERE enabled=1 ORDER BY name").fetchall()
        for n, r in enumerate(rows):
            c.execute("UPDATE channels SET number=?, group_title='UK' WHERE id=?", (n + 1, r["id"]))
    r = client.get("/channels/reorder")
    assert r.status_code == 200 and 'id="reorder-list"' in r.text and "BBC One" in r.text
    ids = [r["id"] for r in rows][::-1]                       # reversed
    r = client.post("/channels/reorder", data={"order": ",".join(map(str, ids)), "mode": "keep", "group": "UK"})
    assert "Saved the order of 3 channels" in r.text
    names = [r["name"] for r in rows]
    assert _nums() == {names[2]: 1, names[1]: 2, names[0]: 3}  # same numbers, new order


def test_reorder_number_from(client):
    with db.conn() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM channels WHERE enabled=1 ORDER BY name")]
        c.execute("UPDATE channels SET number=101 WHERE enabled=0 AND id=(SELECT min(id) FROM channels WHERE enabled=0)")
        c.execute("UPDATE channels SET enabled=1 WHERE number=101")
    r = client.post("/channels/reorder", data={"order": ",".join(map(str, ids)), "mode": "start", "start": "100", "all_groups": "1"})
    assert "Saved the order of 3" in r.text and "1 other switched-on channel has the same number" in r.text
    with db.conn() as c:
        assert [c.execute("SELECT number FROM channels WHERE id=?", (i,)).fetchone()[0] for i in ids] == [100, 101, 102]
    assert "Type the number" in client.post("/channels/reorder", data={"order": str(ids[0]), "mode": "start", "start": "x"}).text


def test_reorder_unnumbered_and_bad_input(client):
    with db.conn() as c:
        c.execute("UPDATE channels SET number=NULL")
        c.execute("UPDATE channels SET number=50 WHERE id=(SELECT min(id) FROM channels WHERE enabled=0)")
        ids = [r[0] for r in c.execute("SELECT id FROM channels WHERE enabled=1 ORDER BY name")]
    client.post("/channels/reorder", data={"order": ",".join(map(str, ids)), "mode": "keep", "all_groups": "1"})
    with db.conn() as c:                                       # no numbers to swap: placed after the highest number in use
        assert [c.execute("SELECT number FROM channels WHERE id=?", (i,)).fetchone()[0] for i in ids] == [51, 52, 53]
    assert "Nothing to save" in client.post("/channels/reorder", data={"order": f"{ids[0]},{ids[0]}"}).text
    assert client.get("/channels/reorder?group=nonsense").status_code == 200


PLEX_LINEUP = {"MediaContainer": {"Lineup": [{"uuid": "lineup://x/abc#Sky", "Channel": [
    {"channelVcn": "101", "title": "BBC One South HD", "callSign": "BBC1", "hd": True},
    {"channelVcn": "0101", "title": "BBC Radio 1", "callSign": "R1"},
    {"channelVcn": "103", "title": "ITV Meridian South HD", "callSign": "ITV"},
    {"channelVcn": "104", "title": "Channel 4 HD", "callSign": "C4"},
    {"channelVcn": "105", "title": "Channel 5 HD", "callSign": "C5"},
    {"channelVcn": "406", "title": "Sky Sports 1", "callSign": "SS1"},
    {"channelVcn": "968", "title": "BBC One Wales HD", "callSign": "BBC1W"},
    {"channelVcn": "004", "title": "Channel 4", "callSign": "C4SD"},
    {"channelVcn": "001", "title": "BBC1", "callSign": "BBC1SD"}]}]}}


def _fake_plex(monkeypatch):
    def plex(req):
        p = req.url.path
        if p == "/livetv/epg/countries":
            return httpx.Response(200, json={"MediaContainer": {"Country": [{"code": "gbr", "title": "United Kingdom", "key": "gbr/tv.plex.providers.epg.cloud/lineups", "example": "CF31"},
                                                                           {"code": "deu", "title": "Germany", "key": "deu/tv.plex.providers.epg.cloud/lineups", "example": "14050"}]}})
        if p.endswith("/lineups"):
            assert req.url.params["postalCode"] in ("SW1A", "CF31")     # typed, or the country's example
            return httpx.Response(200, json={"MediaContainer": {"Lineup": [{"title": "Sky Q (6 channels)", "uuid": "lineup://x/abc#Sky"}]}})
        if p == "/livetv/epg/lineupchannels":
            return httpx.Response(200, json=PLEX_LINEUP)
        if p == "/livetv/dvrs":
            return httpx.Response(200, json={"MediaContainer": {"Dvr": [{"country": "gbr", "postalCode": "SW1A"}]}})
        return httpx.Response(404)
    monkeypatch.setattr(catalog, "http_transport", httpx.MockTransport(plex))
    db.set_setting("plex_url", "http://plex.invalid:32400")
    db.set_setting("plex_token", "tok")


def test_lineups_match_apply_undo(client, monkeypatch):
    _fake_plex(monkeypatch)
    lineups._countries.update(at=0, list=[])
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=0")
        for n, (name, num) in enumerate([("BBC One", 1), ("UK: BBC One FHD", 2), ("ITV1", 3), ("Channel 4", 4),
                                         ("Sky Sports 2", 5), ("Dave", 6)]):
            c.execute("INSERT INTO channels(name, number, enabled, group_title, created) VALUES(?,?,1,'UK',0)", (name, num))
    r = client.get("/channels/lineups")
    assert r.status_code == 200 and 'value="SW1A"' in r.text           # postcode from Plex's DVR
    r = client.get("/channels/lineups?find=1&country=gbr&postcode=SW1A")
    assert "Sky Q (6 channels)" in r.text
    assert 'value="deu" data-example="14050"' in r.text and 'value="gbr" data-example="CF31" selected' in r.text
    r = client.get("/channels/lineups?find=1&country=gbr&postcode=")             # postcode is optional
    assert "Sky Q (6 channels)" in r.text and "No postcode typed" in r.text and "CF31" in r.text
    r = client.post("/channels/lineups/get", data={"uri": "lineup://x/abc#Sky", "title": "Sky Q (6 channels)", "country": "gbr"})
    assert "Saved Sky Q" in r.text
    with db.conn() as c:
        lid = c.execute("SELECT id FROM lineups").fetchone()[0]
        ids = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM channels WHERE enabled=1")}
    r = client.get(f"/channels/lineups?lineup={lid}&scope=g:UK")
    assert "<b>4</b> of your 6" in r.text and f'name="n_{ids["UK: BBC One FHD"]}" value="1.1"' in r.text
    assert f'name="n_{ids["Channel 4"]}" value="4"' in r.text             # Freeview-style 004 is TV, and the lowest number wins
    assert "Sky Sports 1" in r.text.split("you don't have")[1]           # Sky Sports 2 never matched to 1
    form = {"scope": "g:UK"}
    for name in ("BBC One", "UK: BBC One FHD", "ITV1", "Channel 4"):
        form[f"use_{ids[name]}"] = "1"
    form.update({f"n_{ids['BBC One']}": "101", f"n_{ids['UK: BBC One FHD']}": "101.1", f"n_{ids['ITV1']}": "103",
                 f"n_{ids['Channel 4']}": "4", "rest": "move", "rest_from": "1001"})
    r = client.post(f"/channels/lineups/{lid}/apply", data=form)
    assert "Renumbered 6 channels" in r.text
    with db.conn() as c:
        got = {r["name"]: r["number"] for r in c.execute("SELECT name, number FROM channels WHERE enabled=1")}
    assert got == {"BBC One": 101, "UK: BBC One FHD": 101.1, "ITV1": 103, "Channel 4": 4, "Sky Sports 2": 1001, "Dave": 1002}
    r = client.post("/channels/lineups/undo", data={"back_to": f"/channels/lineups?lineup={lid}"})
    assert "old numbers of 6" in r.text
    with db.conn() as c:
        assert {r["name"]: r["number"] for r in c.execute("SELECT name, number FROM channels WHERE enabled=1")}["Dave"] == 6
    client.post(f"/channels/lineups/{lid}/delete")
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM lineup_channels").fetchone()[0] == 0


def test_lineups_need_plex(client):
    lineups._countries.update(at=0, list=[])
    r = client.get("/channels/lineups")
    assert "Add Plex" in r.text and 'value="ita"' in r.text           # short country list without Plex
    r = client.get("/channels/lineups?find=1&country=gbr&postcode=X")
    assert "Settings page first" in r.text


def test_quick_setup(data, guide_file, monkeypatch):
    monkeypatch.setattr(config, "AUTH", True)
    with TestClient(main.app) as cl:
        r = cl.get("/", follow_redirects=False)
        assert r.headers["location"] == "/setup"
        r = cl.post("/setup", data={"username": "admin", "password": "longpassword1", "password2": "longpassword1"},
                    follow_redirects=False)
        assert r.headers["location"].startswith("/start") and auth.COOKIE in r.cookies     # signed straight in
        assert "Quick setup" in cl.get("/start").text
        assert "Paste your M3U link" in cl.post("/start/source", data={"kind": "m3u"}).text
        r = cl.post("/start/source", data={"kind": "m3u", "url": str(FIX / "sample.m3u"), "max_streams": "2"})
        assert "Loading your channels" in r.text
        assert 'http-equiv="refresh"' in cl.get("/start?step=2").text          # waits for the channels to load
        catalog.refresh_source(1)                  # what the background job does
        main.queued.clear()
        with db.conn() as c:
            src = c.execute("SELECT * FROM sources").fetchone()
            assert src["max_streams"] == 2 and src["last_refresh"]
            group = c.execute("SELECT group_title FROM channels WHERE group_title!='' LIMIT 1").fetchone()[0]
        r = cl.post("/start/guide", data={"url": str(guide_file)})
        assert "Guide added" in r.text
        r = cl.get("/start?step=3")
        assert f'value="{group}"' in r.text
        r = cl.post("/start/groups", data={"g": [group]})
        assert "Switched on" in r.text and "step=4" in str(r.url)
        with db.conn() as c:
            assert c.execute("SELECT COUNT(*) FROM channels WHERE enabled=1 AND group_title!=?", (group,)).fetchone()[0] == 0
        _fake_plex(monkeypatch)
        lineups._countries.update(at=0, list=[])
        db.set_setting("plex_token", "")
        r = cl.post("/start/server", data={"kind": "plex", "name": "", "plex_url": "plex.invalid:32400", "plex_token": "tok"})
        assert "/hdhr/" in r.text and "Set up Plex DVR" in r.text
        assert db.get_setting("plex_url") == "http://plex.invalid:32400" and db.get_setting("plex_token") == "tok"
        with db.conn() as c:
            pid = c.execute("SELECT id, name FROM profiles").fetchone()
        assert pid["name"] == "Plex"
        r = cl.get("/start?step=5")
        assert 'value="SW1A"' in r.text and "Sky Q (6 channels)" in r.text
        r = cl.post("/start/lineup", data={"pick": "0", "uri_0": "lineup://x/abc#Sky", "title_0": "Sky Q (6 channels)",
                                           "country": "gbr", "pid": str(pid["id"])})
        assert "Saved Sky Q" in r.text and f"scope=p%3A{pid['id']}" in str(r.url)


def test_free_guides(client):
    from tunerkit import guides
    url = guides.GUIDES[0][1][0][1]
    r = client.get("/epg")
    assert f'value="{url}"' in r.text and "EPGShare01" in r.text
    r = client.post("/epg/add-free", data={"url": url})
    assert "Guide added" in r.text
    assert "already added" in client.post("/epg/add-free", data={"url": url}).text
    assert client.post("/epg/add-free", data={"url": "http://evil.example/x.xml"}).status_code == 400
    with db.conn() as c:
        assert c.execute("SELECT name FROM epg_sources WHERE url=?", (url,)).fetchone()[0] == "United Kingdom: EPGShare01"
    assert f'value="{url}"' in client.get("/start?step=2").text


def test_audio_languages():
    from tunerkit import audio, proxy
    dump = """[info] Input #0, mpegts, from 'pipe:0':
[info]   Stream #0:0[0x100]: Video: h264 (High) ([27][0][0][0] / 0x001B), yuv420p, 1920x1080, 25 fps
[info]   Stream #0:1[0x101](eng): Audio: mp2 ([3][0][0][0] / 0x0003), 48000 Hz, stereo, fltp, 192 kb/s
[info]   Stream #0:2[0x102](eng): Audio: mp2, 48000 Hz, stereo, fltp, 64 kb/s (visual impaired) (descriptions)
[info]   Stream #0:3[0x103](ger): Audio: ac3, 48000 Hz, 5.1(side), fltp, 384 kb/s
[info]   Stream #0:4[0x104]: Audio: aac (LC), 48000 Hz, stereo, fltp
[info]   Stream #0:5[0x105](eng): Subtitle: dvb_teletext"""
    tracks = audio.parse_dump(dump)
    assert tracks == ["eng", "eng-ad", "deu", ""]
    assert audio.pick(tracks, "deu") == 2 and audio.pick(tracks, "eng") == 0 and audio.pick(tracks, "ita") == 0
    assert audio.pick(["eng-ad", "fra"], "eng") == 0 and audio.pick([], "deu") == 0
    assert audio.label("eng-ad", 1) == "English (audio description)" and audio.label("", 3) == "Track 4"
    se = proxy._Stderr()
    for line in dump.splitlines() + ["[info] Output #0, mpegts, to 'pipe:1':", "[tcp @ 0x1] [error] Connection refused"]:
        se.feed(line.encode())
    assert se.tracks == tracks and se.last_error() == "[error] Connection refused"
    from tunerkit import transcode
    args = transcode.variant_args("aac", 2)
    assert args[args.index("-map") + 3] == "0:a:2?" and "aac" in args and args[args.index("-c:v") + 1] == "copy"
    up = proxy.upstream_args("http://x/1.ts", {}, False)
    assert "0:a?" in up and "aac" not in up
    assert "-map" not in proxy.upstream_args("http://x/1.m3u8", {}, True)
    b = proxy.browser_args(3)
    assert "0:a:3?" in b and b[b.index("-c:a") + 1] == "aac"


def test_audio_language_setting(client):
    from tunerkit import proxy
    with db.conn() as c:
        pid = c.execute("INSERT INTO profiles(name, kind, token, device_id, audio_aac) VALUES('P','plex','tok','AB12',1)").lastrowid
    r = client.get(f"/profiles/{pid}")
    assert 'name="audio_lang"' in r.text and "Deutsch" in r.text
    client.post(f"/profiles/{pid}", data={"name": "P", "kind": "plex", "audio_aac": "1", "audio_lang": "deu"})
    client.post(f"/profiles/{pid}", data={"name": "P", "kind": "plex", "audio_aac": "1", "audio_lang": "deu"})
    with db.conn() as c:
        assert c.execute("SELECT audio_lang FROM profiles WHERE id=?", (pid,)).fetchone()[0] == "deu"
    client.post(f"/profiles/{pid}", data={"name": "P", "kind": "plex", "audio_lang": "xx<script>"})
    with db.conn() as c:
        assert c.execute("SELECT audio_lang FROM profiles WHERE id=?", (pid,)).fetchone()[0] == ""
    assert proxy.Manager._key(5, "", "deu") == (5, "", "") and proxy.Manager._key(5, "aac", "deu") == (5, "aac", "deu")
    assert proxy.Manager._key(5, "bogus", "deu") == (5, "", "")
    assert client.get("/watch/999/audio").json() == {"tracks": []}


def _fake_media_server(monkeypatch, kind):
    import json as _json
    import httpx
    from tunerkit import mediaservers
    state = {"TunerHosts": [], "ListingProviders": [], "ran": 0, "n": 0}
    prefix = "/emby" if kind == "emby" else ""

    def handler(req):
        ok_auth = (req.headers.get("authorization") == 'MediaBrowser Token="goodkey"') if kind == "jellyfin" \
            else req.headers.get("x-emby-token") == "goodkey"
        if not ok_auth:
            return httpx.Response(401)
        path = req.url.path.removeprefix(prefix)
        if path == "/System/Info":
            return httpx.Response(200, json={"Version": "1"})
        if path == "/System/Configuration/livetv":
            return httpx.Response(200, json={"TunerHosts": state["TunerHosts"], "ListingProviders": state["ListingProviders"]})
        if path == "/LiveTv/TunerHosts" and req.method == "POST":
            body = _json.loads(req.content)
            if body.get("Id"):
                state["TunerHosts"] = [body if t["Id"] == body["Id"] else t for t in state["TunerHosts"]]
            else:
                state["n"] += 1
                body["Id"] = f"t{state['n']}"
                state["TunerHosts"].append(body)
            return httpx.Response(200, json=body)
        if path == "/LiveTv/ListingProviders" and req.method == "POST":
            body = _json.loads(req.content)
            state["n"] += 1
            body["Id"] = f"l{state['n']}"
            state["ListingProviders"].append(body)
            return httpx.Response(200, json=body)
        if req.method == "DELETE":
            i = req.url.params.get("id") or req.url.params.get("Id")
            key = "TunerHosts" if "Tuner" in path else "ListingProviders"
            state[key] = [x for x in state[key] if x["Id"] != i]
            return httpx.Response(204)
        if path == "/ScheduledTasks":
            return httpx.Response(200, json=[{"Id": "abc", "Key": "RefreshGuide"}])
        if path == "/ScheduledTasks/Running/abc":
            state["ran"] += 1
            return httpx.Response(204)
        return httpx.Response(404)

    real = httpx.Client
    monkeypatch.setattr(mediaservers.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return state


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_media_server_setup(client, monkeypatch, kind):
    state = _fake_media_server(monkeypatch, kind)
    with db.conn() as c:
        pid = c.execute("INSERT INTO profiles(name, kind, token, device_id, tuner_count) VALUES('J',?,'tok1','CD34',3)", (kind,)).lastrowid
    r = client.get(f"/profiles/{pid}")
    assert 'action="/profiles/%d/connect"' % pid in r.text and "API key" in r.text
    form = {"server": "jf.local:8096", "key": "goodkey", "tk_base": "http://tk.local:8795"}
    r = client.post(f"/profiles/{pid}/connect", data=form)
    assert "is set up: added the tuner, added the guide, started a guide refresh" in r.text
    assert [t["Url"] for t in state["TunerHosts"]] == ["http://tk.local:8795/o/tok1/playlist.m3u"]
    assert state["TunerHosts"][0]["TunerCount"] == 3
    assert [p["Path"] for p in state["ListingProviders"]] == ["http://tk.local:8795/o/tok1/epg.xml"]
    client.post(f"/profiles/{pid}/connect", data=form)                 # again: nothing doubled
    assert len(state["TunerHosts"]) == 1 and len(state["ListingProviders"]) == 1
    client.post(f"/profiles/{pid}/token")                              # new addresses: the old ones are swapped out
    r = client.post(f"/profiles/{pid}/connect", data=form)
    assert "removed the old tuner" in r.text
    assert len(state["TunerHosts"]) == 1 and "/o/tok1/" not in state["TunerHosts"][0]["Url"]
    assert len(state["ListingProviders"]) == 1 and "/o/tok1/" not in state["ListingProviders"][0]["Path"]
    r = client.post(f"/profiles/{pid}/connect", data={**form, "key": "badkey"})
    assert "refused the API key" in r.text and "badkey" not in r.text
    with db.conn() as c:
        row = c.execute("SELECT media_server FROM profiles WHERE id=?", (pid,)).fetchone()
        assert row[0] == "http://jf.local:8096"
        assert "goodkey" not in str([tuple(x) for x in c.execute("SELECT * FROM profiles")]) and "goodkey" not in str(
            [tuple(x) for x in c.execute("SELECT * FROM settings")])
    assert state["ran"] == 3


def test_tips_intros_and_bubbles(client):
    from tunerkit import help as helptext, suggestions
    now = int(time.time())
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url, max_streams) VALUES('Prov','xtream','http://x',0)").lastrowid
        for i in range(6):
            st = c.execute("INSERT INTO streams(source_id, ext_id, name, url, last_fail) VALUES(?,?,?,?,?)",
                           (sid, f"e{i}", f"Ch {i}", f"http://x/{i}.ts", now if i == 0 else None)).lastrowid
            ch = c.execute("INSERT INTO channels(name, enabled, created) VALUES(?,1,?)", (f"Ch {i}", now)).lastrowid
            c.execute("INSERT INTO channel_streams(channel_id, stream_id, priority) VALUES(?,?,0)", (ch, st))
        c.execute("INSERT INTO profiles(name, kind, token, device_id, audio_aac, tuner_count) VALUES('Plex','plex','tk9','EF56',0,4)")
        c.execute("INSERT INTO profiles(name, kind, token, device_id) VALUES('Jelly','jellyfin','tk8','EF57')")
    suggestions.forget()
    ids = {t["id"] for t in suggestions.current()}
    assert {f"max-{sid}", "numbers", "logos", "failing", "aac-1", "connect-2"} <= ids and ids & {"no-guide", "noguide"}, ids
    r = client.get("/")
    assert "Tips for you" in r.text and "Set Max connections" in r.text and 'class="intro"' in r.text
    r = client.get("/sources")
    assert "has no connection limit" in r.text and 'class="tip-btn"' in r.text and "Most allow 1 or 2" not in r.text
    assert "most allow 1 or 2" in r.text                  # the bubble text is in the page (hidden until tapped)
    assert "failed to play" not in r.text                 # other pages' tips stay on their pages
    r = client.get("/channels?state=failing")
    assert "Ch 0" in r.text and "Ch 1</a>" not in r.text
    for t in suggestions.current():
        if t["id"].startswith("max-"):
            client.post("/tips/hide", data={"tip": t["id"], "next": "/sources"})
    assert "has no connection limit" not in client.get("/sources").text
    client.post("/tips/hide", data={"tip": "intros", "next": "/"})
    assert 'class="intro"' not in client.get("/sources").text
    r = client.post("/tips/show-all")
    assert "back on" in r.text and "has no connection limit" in client.get("/sources").text
    assert client.post("/tips/hide", data={"tip": "x", "next": "//evil.example"}).url.path == "/"
    assert helptext.intro("/channels/lineups").startswith("Give your channels") and helptext.intro("/start") == ""
    assert helptext.intro("/channels/5").startswith("Everything about one channel") and helptext.tip("nope") == ""
    for k in helptext.TIPS:                               # every bubble is used somewhere
        import pathlib
        tpl = pathlib.Path(helptext.__file__).parent / "templates"
        assert any(f"tip('{k}')" in f.read_text() for f in tpl.glob("*.html")), k
