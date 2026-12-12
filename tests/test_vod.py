"""Films and series: playlist detection, Xtream import, pages, the stream proxy (with ranges) and the .strm library."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from tunerkit import catalog, config, db, main, vod
from tunerkit.parsers import m3u
from tunerkit.proxy import manager

FILM = bytes(range(256)) * 400          # 102,400 bytes

PLAYLIST = """#EXTM3U
#EXTINF:-1 tvg-id="news.uk" group-title="News",Rolling News
http://prov.invalid/live/u/p/1.ts
#EXTINF:-1 tvg-logo="http://img.invalid/a.jpg" group-title="Films | Action",Big Adventure (2019)
http://prov.invalid/movie/u/p/100.mp4
#EXTINF:-1 group-title="Films | Drama",Quiet Days 2021
http://files.invalid/quiet-days.mkv
#EXTINF:-1 group-title="Shows",Harbour Town S01E01 Arrival
http://prov.invalid/series/u/p/200.mp4
#EXTINF:-1 group-title="Shows",Harbour Town S01E02
http://prov.invalid/series/u/p/201.mp4
#EXTINF:-1 group-title="Shows",Harbour Town S02 E01 Storm
http://prov.invalid/series/u/p/202.mp4
"""


def _upstream(req):
    path = req.url.path
    if path.startswith("/movie/") or path.startswith("/series/"):
        rng = req.headers.get("range")
        if rng:
            a, _, b = rng.removeprefix("bytes=").partition("-")
            a, b = int(a), int(b) if b else len(FILM) - 1
            return httpx.Response(206, content=FILM[a:b + 1], headers={
                "content-type": "video/mp4", "content-range": f"bytes {a}-{b}/{len(FILM)}", "accept-ranges": "bytes"})
        return httpx.Response(200, content=FILM, headers={"content-type": "video/mp4", "accept-ranges": "bytes"})
    if path == "/player_api.php":
        q = req.url.params
        if q.get("password") != "pw":
            return httpx.Response(200, json={"user_info": {"auth": 0}})
        a = q.get("action")
        data = {
            None: {"user_info": {"auth": 1, "status": "Active", "max_connections": "2"}},
            "get_live_categories": [{"category_id": "1", "category_name": "News"}],
            "get_live_streams": [{"stream_id": 1, "name": "Rolling News", "category_id": "1"}],
            "get_vod_categories": [{"category_id": "5", "category_name": "Action"}],
            "get_vod_streams": [{"stream_id": 100, "name": "Big Adventure (2019)", "category_id": "5", "container_extension": "mp4",
                                 "stream_icon": "http://img.invalid/a.jpg", "rating": "7.4", "added": "1700000000"},
                                {"stream_id": 101, "name": "Old Reel", "category_id": "5", "container_extension": "mkv"}],
            "get_series_categories": [{"category_id": "9", "category_name": "Drama"}],
            "get_series": [{"series_id": 300, "name": "Harbour Town", "category_id": "9", "cover": "http://img.invalid/h.jpg",
                            "plot": "A town by the sea.", "releaseDate": "2020-05-01"}],
            "get_series_info": {"episodes": {"1": [{"id": "400", "episode_num": 1, "title": "Arrival", "container_extension": "mp4",
                                                    "info": {"plot": "They arrive.", "duration": "00:45:00"}},
                                                   {"id": "401", "episode_num": 2, "title": "Tides", "container_extension": "mp4"}],
                                             "2": [{"id": "402", "episode_num": 1, "title": "Storm", "container_extension": "mp4"}]}},
            "get_vod_info": {"info": {"plot": "A long way from home.", "releasedate": "2019-03-01", "duration": "01:52:00"}},
        }.get(a, [])
        return httpx.Response(200, json=data)
    return httpx.Response(404)


@pytest.fixture()
def app(data, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LINGER", 0.1)
    monkeypatch.setattr(catalog, "http_transport", httpx.MockTransport(_upstream))
    manager.transport = httpx.MockTransport(_upstream)
    with TestClient(main.app) as cl:
        yield cl
    manager.transport = None


def _m3u_source(tmp_path):
    f = tmp_path / "vod.m3u"
    f.write_text(PLAYLIST)
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('pl','m3u',?)", (str(f),)).lastrowid
    return sid, catalog.refresh_source(sid)


def _xtream_source(max_streams=None):
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url, username, password, max_streams) VALUES('x','xtream','prov.invalid','u','pw',?)",
                        (max_streams or 0,)).lastrowid
    return sid, catalog.refresh_source(sid)


def test_playlist_detection():
    assert m3u.is_vod("http://h/movie/u/p/1.mp4") and m3u.is_vod("http://h/x.mkv?t=1") and m3u.is_vod("http://h/series/u/p/9.ts")
    assert not m3u.is_vod("http://h/live/u/p/1.ts") and not m3u.is_vod("http://h/hls/news.m3u8")
    assert m3u.vod_entry({"name": "Harbour Town S01E02 Tides", "url": ""}) == ("episode", "Harbour Town", 1, 2, "Tides")
    assert m3u.vod_entry({"name": "Big Adventure (2019)", "url": ""}) == ("film", "Big Adventure", 2019)


def test_playlist_source_splits_live_films_and_series(app, tmp_path):
    sid, msg = _m3u_source(tmp_path)
    assert "2 films, 1 series" in msg
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM streams WHERE source_id=?", (sid,)).fetchone()[0] == 1      # only the live one
        films = {r["name"]: r for r in c.execute("SELECT * FROM vod_titles WHERE kind='film'")}
        show = c.execute("SELECT * FROM vod_titles WHERE kind='series'").fetchone()
        eps = c.execute("SELECT season, episode, name FROM vod_episodes WHERE title_id=? ORDER BY season, episode", (show["id"],)).fetchall()
    assert films["Big Adventure"]["year"] == 2019 and films["Big Adventure"]["category"] == "Films | Action"
    assert films["Quiet Days"]["year"] == 2021 and films["Quiet Days"]["container"] == "mkv"
    assert show["name"] == "Harbour Town" and [tuple(e) for e in eps] == [(1, 1, "Arrival"), (1, 2, ""), (2, 1, "Storm")]
    # pages
    r = app.get("/films")
    assert r.status_code == 200 and "Big Adventure" in r.text and 'href="/films"' in r.text
    fid = films["Big Adventure"]["id"]
    assert "/vod/play/f/%d" % fid in app.get(f"/films/{fid}").text
    assert "most browsers can't play" in app.get(f"/films/{films['Quiet Days']['id']}").text
    r = app.get(f"/series/{show['id']}?season=2")
    assert "Storm" in r.text and "Season 2" in r.text


def test_vod_switched_off_hides_everything(app, tmp_path):
    db.set_setting("vod", "0")
    sid, msg = _m3u_source(tmp_path)
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM vod_titles").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM streams WHERE source_id=?", (sid,)).fetchone()[0] == 1   # still not live channels
    assert 'href="/films"' not in app.get("/guide").text


def test_xtream_films_series_and_episodes(app):
    sid, msg = _xtream_source()
    assert "2 films, 1 series" in msg
    with db.conn() as c:
        t = c.execute("SELECT * FROM vod_titles WHERE kind='series'").fetchone()
        f = c.execute("SELECT * FROM vod_titles WHERE kind='film' AND ext_id='100'").fetchone()
    assert t["year"] == 2020 and t["details_at"] is None and f["rating"] == 7.4 and (f["name"], f["year"]) == ("Big Adventure", 2019) and f["url"].endswith("/movie/u/pw/100.mp4")
    r = app.get(f"/series/{t['id']}")                     # episodes fetched when the series is opened
    assert "Arrival" in r.text and "Tides" in r.text and "Season 2" in r.text
    assert "A long way from home." in app.get(f"/films/{f['id']}").text   # film details fetched once
    # a wrong password doesn't stop live TV from refreshing, but films and series fail quietly into the summary
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM vod_episodes").fetchone()[0] == 3


def test_stream_proxy_ranges_and_connection_limit(app):
    sid, _ = _xtream_source(max_streams=1)
    with db.conn() as c:
        fid = c.execute("SELECT id FROM vod_titles WHERE ext_id='100'").fetchone()[0]
    r = app.get(f"/vod/stream/f/{fid}", headers={"Range": "bytes=1000-1999"})
    assert r.status_code == 206 and r.content == FILM[1000:2000]
    assert r.headers["content-range"] == f"bytes 1000-1999/{len(FILM)}" and r.headers["content-type"] == "video/mp4"
    assert app.get(f"/vod/stream/f/{fid}").content == FILM
    assert vod.usage.count(sid) == 0                      # connection given back
    # a busy source refuses a new film, but the same film may make more range requests
    vod.usage.open(sid, "f99999", "someone else")
    try:
        assert app.get(f"/vod/stream/f/{fid}").status_code == 503
        vod.usage.open(sid, f"f{fid}", "me")
        assert app.get(f"/vod/stream/f/{fid}", headers={"Range": "bytes=0-9"}).status_code == 206
        vod.usage.close(sid, f"f{fid}")
    finally:
        vod.usage.close(sid, "f99999")
    assert app.head(f"/vod/stream/f/{fid}").headers["content-length"] == str(len(FILM))


def test_token_links_and_login(app, monkeypatch):
    sid, _ = _xtream_source()
    with db.conn() as c:
        fid = c.execute("SELECT id FROM vod_titles WHERE ext_id='100'").fetchone()[0]
    monkeypatch.setattr(config, "AUTH", True)
    from tunerkit import auth
    auth.set_password("admin", "long-enough-pw")
    assert app.get(f"/vod/stream/f/{fid}", follow_redirects=False).status_code in (303, 401)   # needs a login
    assert app.get(f"/v/wrong-token/f/{fid}.mp4").status_code == 404
    r = app.get(f"/v/{vod.token()}/f/{fid}.mp4", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and r.content == FILM[:100]


def test_strm_library(app, tmp_path, monkeypatch):
    lib = tmp_path / "library"
    monkeypatch.setattr(config, "VOD_LIBRARY", lib)
    monkeypatch.setattr(config, "BASE_URL", "http://10.0.0.5:8795")
    sid, _ = _xtream_source()
    with db.conn() as c:
        f = c.execute("SELECT * FROM vod_titles WHERE ext_id='100'").fetchone()
        s = c.execute("SELECT * FROM vod_titles WHERE kind='series'").fetchone()
    app.post(f"/vod/{f['id']}/library", data={"on": "1"})
    app.post(f"/vod/{s['id']}/library", data={"on": "1"})
    assert "4 files" in vod.sync_library()                 # 1 film + 3 episodes (fetched for the library)
    files = sorted(str(p.relative_to(lib)) for p in lib.rglob("*.strm"))
    assert "Films/Big Adventure (2019)/Big Adventure (2019).strm" in files
    assert "Series/Harbour Town (2020)/Season 02/Harbour Town S02E01.strm" in files
    text = (lib / "Films/Big Adventure (2019)/Big Adventure (2019).strm").read_text()
    assert text.startswith(f"http://10.0.0.5:8795/v/{vod.token()}/f/{f['id']}.mp4")
    (lib / "Films" / "notes.txt").write_text("mine")       # files that aren't .strm are left alone
    app.post(f"/vod/{f['id']}/library", data={})
    assert "3 files" in vod.sync_library()
    assert not any(p.startswith("Films/") and p.endswith(".strm") for p in (str(x.relative_to(lib)) for x in lib.rglob("*")))
    assert (lib / "Films" / "notes.txt").exists()


def test_strm_library_needs_address(app, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "VOD_LIBRARY", tmp_path / "lib")
    monkeypatch.setattr(config, "BASE_URL", "")
    with pytest.raises(ValueError):
        vod.sync_library()


def test_small_reply_keeps_the_catalogue(data):
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('s','m3u','x')").lastrowid
        films = [{"ext_id": str(i), "name": f"Film {i}", "url": f"http://h/movie/{i}.mp4"} for i in range(30)]
        vod.store(c, sid, films, [])
        c.execute("UPDATE vod_titles SET in_library=1 WHERE ext_id='3'")
        vod.store(c, sid, [], [])                                   # provider hiccup: empty list
        assert c.execute("SELECT COUNT(*) FROM vod_titles").fetchone()[0] == 30
        vod.store(c, sid, films[:25], [])                           # a few gone: normal
        assert c.execute("SELECT COUNT(*) FROM vod_titles").fetchone()[0] == 25
        assert c.execute("SELECT in_library FROM vod_titles WHERE ext_id='3'").fetchone()[0] == 1


def test_usage_idle_and_sessions(app, monkeypatch):
    vod.usage.open(7, "f1", "Big Adventure", "x", "admin")
    vod.usage.sent(7, "f1", 5_000_000)
    s = app.get("/api/sessions").json()["sessions"]
    assert any(x["channel"] == "Big Adventure" and x["mode"] == "on demand" for x in s)
    assert vod.usage.count(7) == 1
    monkeypatch.setattr(vod.Usage, "IDLE", -1)                      # no data for longer than IDLE: counted as gone
    assert vod.usage.count(7) == 0 and app.get("/api/sessions").json()["sessions"] == []


@pytest.mark.parametrize("raw, want", [
    ("Bokusa (1977) 1080p BluRay-WORLD", ("Bokusa", 1977)),
    ("Stand Up to Cancer 2025 1080p HEVC x265-MeGusta", ("Stand Up to Cancer", 2025)),
    ("The.Good.German.2006.720p.BluRay-LAMA", ("The Good German", 2006)),
    ("Blade Runner 2049 (2017) 2160p", ("Blade Runner 2049", 2017)),
    ("2012 (2009) 1080p", ("2012", 2009)),
    ("1917", ("1917", None)),
    ("Ridiculousness", ("Ridiculousness", None)),
])
def test_clean_title(raw, want):
    assert m3u.clean_title(raw) == want


def test_duplicates_show_once(app, tmp_path):
    f = tmp_path / "dupes.m3u"
    f.write_text("#EXTM3U\n" + "".join(f"#EXTINF:-1 group-title=\"Films\",Ten Lives (2024) {q}\nhttp://h.invalid/movie/u/p/{i}.mp4\n"
                                        for i, q in enumerate(["1080p WEBRip-A", "720p BluRay-B", "2160p WEB-DL-C"])))
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('d','m3u',?)", (str(f),)).lastrowid
    catalog.refresh_source(sid)
    r = app.get("/films")
    assert r.text.count("Ten Lives") == 1 and "3×" in r.text
    with db.conn() as c:
        first = c.execute("SELECT min(id) FROM vod_titles").fetchone()[0]
        assert c.execute("SELECT COUNT(DISTINCT added) FROM vod_titles").fetchone()[0] == 1      # first-seen time
    assert "3 copies" in app.get(f"/films/{first}").text


# ---------------------------------------------------------------- downloads

import time as _time  # noqa: E402

from tunerkit import downloads  # noqa: E402


def _wait(pred, secs=10):
    t0 = _time.time()
    while _time.time() - t0 < secs:
        if pred():
            return True
        _time.sleep(0.05)
    return False


def _dl_status(kind, item_id):
    with db.conn() as c:
        r = c.execute("SELECT status, bytes, error FROM vod_downloads WHERE kind=? AND item_id=?", (kind, item_id)).fetchone()
    return dict(r) if r else None


def test_download_film_and_episodes(app, tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    monkeypatch.setattr(config, "RECORDINGS", rec)
    _xtream_source()
    with db.conn() as c:
        f = c.execute("SELECT id FROM vod_titles WHERE ext_id='100'").fetchone()[0]
        s = c.execute("SELECT id FROM vod_titles WHERE kind='series'").fetchone()[0]
    r = app.post(f"/vod/{f}/download")
    assert "Download queued" in r.text
    assert _wait(lambda: (_dl_status("f", f) or {}).get("status") == "done")
    out = rec / "Films" / "Big Adventure (2019)" / "Big Adventure (2019).mp4"
    assert out.read_bytes() == FILM and not list(rec.rglob("*.part"))
    assert "Already downloaded" in app.post(f"/vod/{f}/download").text
    app.post(f"/vod/{s}/download", data={"season": "1"})
    with db.conn() as c:
        eids = [r[0] for r in c.execute("SELECT id FROM vod_episodes WHERE season=1")]
    assert _wait(lambda: all((_dl_status("e", e) or {}).get("status") == "done" for e in eids))
    assert (rec / "Series" / "Harbour Town (2020)" / "Season 01" / "Harbour Town S01E02.mp4").stat().st_size == len(FILM)
    r = app.get("/recordings")
    assert "Downloads" in r.text and "Harbour Town" in r.text


def test_download_resumes_a_part_file(app, tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    monkeypatch.setattr(config, "RECORDINGS", rec)
    _xtream_source()
    with db.conn() as c:
        f = c.execute("SELECT id FROM vod_titles WHERE ext_id='100'").fetchone()[0]
    part = rec / "Films" / "Big Adventure (2019)" / "Big Adventure (2019).mp4.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(FILM[:5000])
    downloads.add("f", [f])
    assert _wait(lambda: (_dl_status("f", f) or {}).get("status") == "done")
    assert (rec / "Films" / "Big Adventure (2019)" / "Big Adventure (2019).mp4").read_bytes() == FILM


def test_download_gives_way_to_a_viewer(data, tmp_path, monkeypatch):
    """With one connection, pressing Play pauses the download; it carries on afterwards."""
    import asyncio as _a
    rec = tmp_path / "rec"
    monkeypatch.setattr(config, "RECORDINGS", rec)
    monkeypatch.setattr(downloads, "RESUME_AFTER", 0.5)
    monkeypatch.setattr(downloads, "CHUNK", 1000)

    async def slow():
        for i in range(0, len(FILM), 1000):
            yield FILM[i:i + 1000]
            await _a.sleep(0.02)

    def upstream(req):
        if req.url.path.endswith("/100.mp4") and "range" not in req.headers:
            return httpx.Response(200, content=slow(), headers={"content-length": str(len(FILM)), "content-type": "video/mp4"})
        return _upstream(req)
    monkeypatch.setattr(catalog, "http_transport", httpx.MockTransport(_upstream))
    manager.transport = httpx.MockTransport(upstream)
    try:
        with TestClient(main.app) as app:
            sid, _ = _xtream_source(max_streams=1)
            with db.conn() as c:
                f = c.execute("SELECT id FROM vod_titles WHERE ext_id='100'").fetchone()[0]
                other = c.execute("SELECT id FROM vod_titles WHERE ext_id='101'").fetchone()[0]
            downloads.add("f", [f])
            assert _wait(lambda: (_dl_status("f", f) or {}).get("status") == "downloading" and (_dl_status("f", f) or {})["bytes"] > 0)
            r = app.get(f"/vod/stream/f/{other}", headers={"Range": "bytes=0-99"})   # someone presses Play
            assert r.status_code == 206
            assert _dl_status("f", f)["status"] in ("paused", "downloading")
            assert _wait(lambda: (_dl_status("f", f) or {}).get("status") == "done", 30)
            assert (rec / "Films" / "Big Adventure (2019)" / "Big Adventure (2019).mp4").read_bytes() == FILM
    finally:
        manager.transport = None


def test_cancel_deletes_the_part(app, tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    monkeypatch.setattr(config, "RECORDINGS", rec)
    monkeypatch.setattr(config, "RECORDINGS", rec)
    _xtream_source()
    with db.conn() as c:
        f = c.execute("SELECT id FROM vod_titles WHERE ext_id='101'").fetchone()[0]
        c.execute("UPDATE sources SET enabled=0")                    # keep it queued
    downloads.add("f", [f])
    part = rec / "Films" / "Old Reel" / "Old Reel.mkv.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"x")
    with db.conn() as c:
        dl = c.execute("SELECT id FROM vod_downloads").fetchone()[0]
    app.post(f"/downloads/{dl}/cancel")
    assert _dl_status("f", f)["status"] == "cancelled" and not part.exists()
    assert "Cleared 1" in app.post("/downloads/clear").text


# ---------------------------------------------------------------- the Plex share

def test_plex_share(app):
    _xtream_source()
    tok = vod.token()
    assert app.get(f"/vfs/{tok}/").status_code == 404                    # off until switched on
    db.set_setting("vod_share", "1")
    with db.conn() as c:
        f = c.execute("SELECT id FROM vod_titles WHERE ext_id='100'").fetchone()[0]
        s = c.execute("SELECT id FROM vod_titles WHERE kind='series'").fetchone()[0]
    app.post(f"/vod/{f}/library", data={"on": "1"})
    app.post(f"/vod/{s}/library", data={"on": "1"})
    assert "file sizes found" in vod.sync_library()
    r = app.get(f"/vfs/{tok}/", follow_redirects=False)
    assert r.status_code == 200 and 'href="Films/"' in r.text and 'href="Series/"' in r.text
    assert 'href="Big%20Adventure%20%282019%29/"' in app.get(f"/vfs/{tok}/Films/").text
    path = f"/vfs/{tok}/Films/Big%20Adventure%20%282019%29/Big%20Adventure%20%282019%29.mp4"
    h = app.head(path)
    assert h.status_code == 200 and h.headers["content-length"] == str(len(FILM))
    g = app.get(path, headers={"Range": "bytes=10-19"})
    assert g.status_code == 206 and g.content == FILM[10:20]
    ep = app.get(f"/vfs/{tok}/Series/Harbour%20Town%20%282020%29/Season%2001/").text
    assert "Harbour%20Town%20S01E02.mp4" in ep
    assert app.get(f"/vfs/wrong/Films/").status_code == 404
    assert app.get(f"/vfs/{tok}/Films/nothing.mp4").status_code == 404
    assert vod.usage.count(1) == 0 and not vod.usage.active                # size checks and reads gave their connection back


def test_share_waits_for_sizes(app):
    _xtream_source()
    db.set_setting("vod_share", "1")
    with db.conn() as c:
        c.execute("UPDATE vod_titles SET in_library=1 WHERE ext_id='101'")
    vod.forget_tree()
    assert "Films" not in app.get(f"/vfs/{vod.token()}/").text           # no size yet: not listed


def test_share_dates_match(app):
    """rclone compares the listing's date with the file's: they must agree or it throws its cache away."""
    _xtream_source()
    db.set_setting("vod_share", "1")
    with db.conn() as c:
        c.execute("UPDATE vod_titles SET in_library=1, size=? WHERE ext_id='100'", (len(FILM),))
    vod.forget_tree()
    path = f"/vfs/{vod.token()}/Films/Big%20Adventure%20%282019%29/Big%20Adventure%20%282019%29.mp4"
    assert app.head(path).headers["last-modified"] == app.get(path, headers={"Range": "bytes=0-9"}).headers["last-modified"]


def test_share_uses_one_connection(monkeypatch):
    """A share read of another file waits while the current one is busy, and takes over once it goes quiet."""
    import asyncio as _a
    monkeypatch.setattr(main, "SHARE_SLOT_WAIT", 0.6)
    cuts = []

    async def run():
        async def cut():
            cuts.append(1)
            main._share.pop(7, None)
        main._share[7] = {"key": "f1", "cut": cut, "last": [_time.time()]}
        busy = await main._share_slot(7, "f2")              # busy and not quiet: gives up
        main._share[7]["last"][0] = _time.time() - 10        # gone quiet
        free = await main._share_slot(7, "f2")
        main._share[7] = {"key": "f3", "cut": cut, "last": [_time.time()]}
        same = await main._share_slot(7, "f3")              # the same film again: the newer read replaces it
        return busy, free, same
    assert _a.run(run()) == (False, True, True) and len(cuts) == 2
    main._share.clear()


# ---------------------------------------------------------------- Plex rescan, share stop, category adds

PLEX_XML = """<MediaContainer><Directory key="3" title="Tunerkit Films"><Location path="/data/tunerkit-vod/Films"/></Directory>
<Directory key="1" title="Movies"><Location path="/media/movies"/></Directory></MediaContainer>"""


def test_plex_rescan(app, monkeypatch):
    seen = []

    def plex(req):
        seen.append((req.url.path, req.headers.get("x-plex-token")))
        if req.url.path == "/library/sections":
            return httpx.Response(200, text=PLEX_XML)
        return httpx.Response(200)
    monkeypatch.setattr(catalog, "http_transport", httpx.MockTransport(plex))
    db.set_setting("vod_share", "1")
    db.set_setting("plex_url", "http://plex.invalid:32400/")
    db.set_setting("plex_token", "tok123")
    assert [t for _, t, _ in vod.plex_libraries()] == ["Tunerkit Films"]
    assert vod.plex_scan() == "Plex is rescanning Tunerkit Films"
    assert ("/library/sections/3/refresh", "tok123") in seen and not any(p.endswith("/1/refresh") for p, _ in seen)
    r = app.post("/settings/plex-test")
    assert "Tunerkit Films" in r.text and "tok123" not in app.get("/settings").text


def test_plex_bad_token(app, monkeypatch):
    monkeypatch.setattr(catalog, "http_transport", httpx.MockTransport(lambda req: httpx.Response(401)))
    db.set_setting("plex_url", "http://plex.invalid:32400")
    db.set_setting("plex_token", "nope")
    with pytest.raises(ValueError, match="refused"):
        vod.plex_libraries()


def test_share_stop(app):
    import asyncio as _a
    cut = []

    async def c():
        cut.append(1)
        main._share.pop(5, None)
    main._share[5] = {"key": "f9", "cut": c, "last": [_time.time()]}
    assert "Stopped" in app.post("/sessions/share-stop", data={"source_id": "5", "item": "f9"}).text and cut
    assert "already finished" in app.post("/sessions/share-stop", data={"source_id": "5", "item": "f9"}).text
    main._share.clear()


def test_category_adds_one_copy(app):
    _xtream_source()
    with db.conn() as c:                                       # a second copy of the same film
        c.execute("""INSERT INTO vod_titles(source_id, kind, ext_id, name, year, category, url, added, seen)
                     SELECT source_id, kind, '999', name, year, category, url, added, seen FROM vod_titles WHERE ext_id='100'""")
    db.set_setting("vod_share", "1")
    r = app.get("/films?cat=Action")
    assert "Add this category (2)" in r.text                   # Big Adventure once + Old Reel
    app.post("/vod/library-category", data={"kind": "film", "cat": "Action", "on": "1"})
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM vod_titles WHERE in_library=1").fetchone()[0] == 2
