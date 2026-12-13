"""0.5.2: films and series over the Xtream login (get_vod_*, get_series*, /movie/ and /series/ addresses)."""
from tunerkit import db, main, vod, xtream_out
from test_vod import FILM, _xtream_source, app  # noqa: F401  (fixture)

Q = {"username": "tunerkit", "password": "x"}          # login off in tests: any name works


def _api(cl, **kw):
    return cl.get("/player_api.php", params=Q | kw).json()


def _setup(cl):
    assert cl.post("/profiles/add", data={"name": "Apps", "kind": "generic"}, follow_redirects=False).status_code == 303
    return _xtream_source()[0]


def test_films(app):
    sid = _setup(app)
    cats = _api(app, action="get_vod_categories")
    assert [c["category_name"] for c in cats] and all(isinstance(c["category_id"], str) for c in cats)
    films = _api(app, action="get_vod_streams")
    big = next(f for f in films if f["title"] == "Big Adventure")
    assert big["name"] == "Big Adventure (2019)" and big["stream_type"] == "movie" and isinstance(big["stream_id"], int)
    assert big["container_extension"] == "mp4" and big["rating"] == "7.4" and big["stream_icon"] == "http://img.invalid/a.jpg"
    assert next(f for f in films if f["title"] == "Old Reel")["container_extension"] == "mkv"
    assert _api(app, action="get_vod_streams", category_id=big["category_id"]) and \
        _api(app, action="get_vod_streams", category_id="1") == []
    info = _api(app, action="get_vod_info", vod_id=str(big["stream_id"]))
    assert info["info"]["plot"] == "A long way from home." and info["info"]["duration_secs"] == 112 * 60
    assert info["info"]["duration"] == "01:52:00" and info["movie_data"]["stream_id"] == big["stream_id"]
    assert _api(app, action="get_vod_info", vod_id="999999") == {}
    # play it, with a range (apps seek this way), through the same proxy and connection count as the browser
    r = app.get(f"/movie/tunerkit/x/{big['stream_id']}.mp4", headers={"Range": "bytes=100-199"})
    assert r.status_code == 206 and r.content == FILM[100:200]
    assert app.get(f"/movie/tunerkit/x/{big['stream_id']}.mp4").content == FILM
    assert vod.usage.count(sid) == 0
    assert app.get("/movie/tunerkit/x/999999.mp4").status_code == 404


def test_series(app):
    _setup(app)
    shows = _api(app, action="get_series")
    assert [s["name"] for s in shows] == ["Harbour Town"] and _api(app, action="get_series_categories")
    s = shows[0]
    assert isinstance(s["series_id"], int) and s["cover"] == "http://img.invalid/h.jpg" and s["plot"] == "A town by the sea."
    info = _api(app, action="get_series_info", series_id=str(s["series_id"]))
    assert [x["season_number"] for x in info["seasons"]] == [1, 2] and info["seasons"][0]["episode_count"] == 2
    ep = info["episodes"]["1"][0]
    assert ep["title"] == "Arrival" and ep["episode_num"] == 1 and ep["info"]["duration_secs"] == 45 * 60
    assert [e["title"] for e in info["episodes"]["2"]] == ["Storm"]
    r = app.get(f"/series/tunerkit/x/{ep['id']}.{ep['container_extension']}", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.content == FILM[:10]


def test_who_gets_them(app):
    _setup(app)
    with db.conn() as c:
        assert main._xt_vod_ok(c, {"role": "admin", "vod": 0})
        assert main._xt_vod_ok(c, {"role": "viewer", "vod": 1})
        assert not main._xt_vod_ok(c, {"role": "viewer", "vod": 0})
        assert main._xt_vod(c, {"role": "viewer", "vod": 0}, "get_vod_streams", {}) == []
        assert main._xt_vod(c, {"role": "viewer", "vod": 0}, "get_series_info", {"series_id": "1"}) == {}
    db.set_setting("vod", "0")                         # films and series switched off: nothing offered
    assert _api(app, action="get_vod_streams") == [] and _api(app, action="get_series") == []
    assert app.get("/movie/tunerkit/x/1.mp4").status_code == 404
    db.set_setting("vod", "1")
    with db.conn() as c:                               # a switched-off source's titles aren't offered
        c.execute("UPDATE sources SET enabled=0")
    assert _api(app, action="get_vod_streams") == []


def test_addresses_skip_the_web_login():
    m = main.XTREAM_STREAM.match
    assert m("/movie/bob/pw/12.mp4") and m("/series/bob/pw/7.mkv") and m("/live/bob/pw/3.ts")
    assert not m("/series/7") and not m("/movie/bob/pw/12") and not m("/films/3") and not m("/movie/bob/12.mp4")


def test_durations():
    assert xtream_out._secs("01:52:00") == 6720 and xtream_out._secs("45") == 2700 and xtream_out._secs("5400") == 5400
    assert xtream_out._secs("") == 0 and xtream_out._secs("n/a") == 0
