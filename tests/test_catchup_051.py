"""0.5.1: catch-up. Past shows play again from the provider's archive (Xtream timeshift, or the playlist's catchup tags),
in the browser and through Tunerkit's own Xtream login. Tunerkit stores nothing; it only builds the provider's address."""
import subprocess
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tunerkit import auth, catalog, catchup, config, db, main, vod
from tunerkit.parsers import m3u
from tunerkit.proxy import manager

PW = "a-long-password"


# ---------------------------------------------------------------- reading playlists

def test_m3u_catchup_tags():
    text = """#EXTM3U catchup="shift" catchup-days="3"
#EXTINF:-1 tvg-id="a",Shifted
http://p.test/a.ts
#EXTINF:-1 catchup="default" catchup-source="http://p.test/arch/b?start={utc}&end={utcend}" catchup-days="5",Templated
http://p.test/b.ts
#EXTINF:-1 catchup="flussonic" catchup-days="30",Fluss
http://p.test/c/index.m3u8?token=x
#EXTINF:-1 catchup="",Plain no header days override
http://p.test/d.ts
""".splitlines()
    got = {e["name"]: (e["catchup"], e["catchup_src"], e["catchup_days"]) for e in m3u.parse(text)}
    assert got["Shifted"] == ("shift", "", 3)
    assert got["Templated"] == ("default", "http://p.test/arch/b?start={utc}&end={utcend}", 5)
    assert got["Fluss"] == ("flussonic", "", catchup.MAX_DAYS)                 # capped
    assert got["Plain no header days override"][0] == "shift"                 # empty value: the header's applies
    none = list(m3u.parse(["#EXTM3U", "#EXTINF:-1,X", "http://p.test/x.ts"]))[0]
    assert none["catchup"] == "" and none["catchup_days"] == 0


def test_xtream_and_xc_inference():
    assert catchup.from_xtream({"tv_archive": 1, "tv_archive_duration": "7"}) == ("xc", "", 7)
    assert catchup.from_xtream({"tv_archive": 0, "tv_archive_duration": 7}) == ("", "", 0)
    assert catchup.from_m3u({"catchup-days": "2"}, "http://p.test/live/u/p/55.ts") == ("xc", "", 2)
    assert catchup.from_m3u({"catchup-days": "2"}, "http://p.test/other/55.ts") == ("", "", 0)


def test_addresses():
    start, stop, now = 1765656000, 1765659600, 1765670000          # 2025-12-13 20:00-21:00 UTC
    xc = {"catchup": "xc", "url": "http://p.test:8080/live/us%20er/pw/123.ts", "catchup_src": ""}
    assert catchup.url_for(xc, start, stop, now) == "http://p.test:8080/timeshift/us%20er/pw/65/2025-12-13:20-00/123.ts"
    assert "/2025-12-13:15-00/" in catchup.url_for(xc, start, stop, now, "America/New_York")   # provider's own clock
    bare = {"catchup": "xc", "url": "http://p.test/u/pw/9", "catchup_src": ""}                  # short Xtream links
    assert catchup.url_for(bare, start, stop, now) == "http://p.test/timeshift/u/pw/65/2025-12-13:20-00/9.ts"
    d = {"catchup": "default", "url": "http://p.test/b.ts",
         "catchup_src": "http://p.test/b?s={utc}&e={utcend}&n={lutc}&d={duration}&o={offset}&t={Y}{m}{d}-{H}{M}&x=${start}"}
    u = catchup.url_for(d, start, stop, now)
    assert u == f"http://p.test/b?s={start}&e={stop + 300}&n={now}&d={3900}&o={now - start}&t=20251213-2000&x={start}"
    assert catchup.url_for({"catchup": "append", "url": "http://p.test/b.ts", "catchup_src": "?from={utc:Y-m-d}"},
                           start, stop, now) == "http://p.test/b.ts?from=2025-12-13"
    assert catchup.url_for({"catchup": "shift", "url": "http://p.test/b.ts?k=1", "catchup_src": ""}, start, stop, now) \
        == f"http://p.test/b.ts?k=1&utc={start}&lutc={now}"
    f = {"catchup": "flussonic", "url": "http://p.test/ch/index.m3u8?token=x", "catchup_src": ""}
    assert catchup.url_for(f, start, stop, now) == f"http://p.test/ch/index-{start}-3900.m3u8?token=x"
    f2 = {"catchup": "flussonic", "url": "http://p.test/ch/mpegts", "catchup_src": ""}
    assert catchup.url_for(f2, start, stop, now) == f"http://p.test/ch/timeshift_abs-{start}.ts"
    assert catchup.parse_xc_start("2025-12-13:20-00") == start
    assert catchup.available(7, start, now) and not catchup.available(0, start, now)
    assert not catchup.available(1, now - 2 * 86400, now) and not catchup.available(7, now + 60, now)


# ---------------------------------------------------------------- end to end, against a pretend provider

@pytest.fixture(scope="module")
def ts_bytes(tmp_path_factory):
    f = tmp_path_factory.mktemp("cu") / "arch.ts"
    subprocess.run([config.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "3", "-c:v", "libx264",
                    "-preset", "ultrafast", "-g", "25", "-c:a", "mp2", "-f", "mpegts", str(f)], check=True, timeout=120)
    return f.read_bytes()


@pytest.fixture()
def cu(data, tmp_path, monkeypatch, ts_bytes):
    monkeypatch.setattr(config, "LINGER", 0.1)
    asked = []

    def up(req):
        asked.append(str(req.url))
        if "/timeshift/u/p/" in req.url.path:
            return httpx.Response(200, content=ts_bytes, headers={"content-type": "video/mp2t"})
        if req.url.path.startswith("/live/"):
            return httpx.Response(200, content=ts_bytes, headers={"content-type": "video/mp2t"})
        return httpx.Response(404)
    manager.transport = httpx.MockTransport(up)
    pl = tmp_path / "cu.m3u"
    pl.write_text('#EXTM3U\n#EXTINF:-1 tvg-id="arch.uk" catchup="xc" catchup-days="3" group-title="UK",Archive One\n'
                  "http://p.test/live/u/p/101.ts\n"
                  '#EXTINF:-1 tvg-id="none.uk" group-title="UK",No Archive\nhttp://p.test/live/u/p/102.ts\n')
    now = int(time.time())
    hour = now - now % 3600

    def t(e):
        return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(e))
    shows = "".join(f'<programme channel="{ch}" start="{t(s)}" stop="{t(s + 3600)}"><title>{ch} at {s}</title></programme>'
                    for ch in ("arch.uk", "none.uk") for s in range(hour - 5 * 3600, hour + 3 * 3600, 3600))
    g = tmp_path / "g.xml"
    g.write_text('<tv><channel id="arch.uk"><display-name>Archive One</display-name></channel>'
                 '<channel id="none.uk"><display-name>No Archive</display-name></channel>' + shows + "</tv>")
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('prov','m3u',?)", (str(pl),)).lastrowid
        eid = c.execute("INSERT INTO epg_sources(name, url) VALUES('g',?)", (str(g),)).lastrowid
    assert "1 with catch-up" in catalog.refresh_source(sid)
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1")
        ids = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM channels")}
    catalog.refresh_epg(eid)
    with TestClient(main.app) as cl:
        assert cl.post("/profiles/add", data={"name": "Apps", "kind": "generic"}, follow_redirects=False).status_code == 303
        with db.conn() as c:
            assert c.execute("SELECT epg_xml_id FROM channels WHERE name='Archive One'").fetchone()[0] == "arch.uk"
        yield cl, ids, hour, asked, sid, eid, g
    manager.transport = None


def test_guide_show_and_player(cu):
    cl, ids, hour, asked, *_ = cu
    a, n = ids["Archive One"], ids["No Archive"]
    past = hour - 2 * 3600
    html = cl.get(f"/guide?t={hour - 4 * 3600}").text
    assert html.count("↺ ") >= 3 and "catch-up: click to watch again" in html
    show = cl.get(f"/guide/show?c={a}&s={past}").text
    assert f'/catchup/{a}?s={past}' in show and "Watch again" in show and "Record this" not in show
    assert "/catchup/" not in cl.get(f"/guide/show?c={n}&s={past}").text           # no archive on that channel
    assert "Missed the start?" in cl.get(f"/watch/{a}").text
    page = cl.get(f"/catchup/{a}?s={past}&o=10")
    assert page.status_code == 200 and f"/catchup/{a}/{past}.mp4?o=10" in page.text
    assert "outside the channel" in cl.get(f"/catchup/{n}?s={past}").headers.get("location", "") or \
        cl.get(f"/catchup/{n}?s={past}", follow_redirects=True).status_code == 200
    r = cl.get(f"/catchup/{a}/{past}.mp4")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4" and b"ftyp" in r.content[:64]
    ts = [u for u in asked if "/timeshift/" in u]
    assert ts and ts[-1].endswith("/101.ts") and "/65/" in ts[-1]
    assert time.strftime("%Y-%m-%d:%H-%M", time.gmtime(past)) in ts[-1]
    r = cl.get(f"/catchup/{a}/{past}.mp4?o=20")
    assert time.strftime("%Y-%m-%d:%H-%M", time.gmtime(past + 1200)) in asked[-1] and "/45/" in asked[-1]
    assert vod.usage.count(1) == 0                                                   # the connection was handed back


def test_connection_limit(cu):
    cl, ids, hour, asked, sid, *_ = cu
    with db.conn() as c:
        c.execute("UPDATE sources SET max_streams=1 WHERE id=?", (sid,))
    vod.usage.open(sid, "f999", "busy film")
    try:
        r = cl.get(f"/catchup/{ids['Archive One']}/{hour - 2 * 3600}.mp4")
        assert r.status_code == 503 and "connections are in use" in r.text
    finally:
        vod.usage.close(sid, "f999")


def test_past_listings_kept_for_catchup(cu):
    cl, ids, hour, asked, sid, eid, g = cu
    old = hour - 5 * 3600
    # the next guide file starts later: the shows it no longer has stay for catch-up
    text = g.read_text()
    g.write_text(text.replace(time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(old)), "19700101000000 +0000"))
    catalog.refresh_epg(eid)
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM programmes WHERE xml_id='arch.uk' AND start=?", (old,)).fetchone()[0] == 1
        n = c.execute("SELECT COUNT(*) FROM programmes WHERE xml_id='arch.uk' AND start>=?", (hour,)).fetchone()[0]
    assert n == 3                                                                    # no doubles


def test_xtream_catchup(cu, monkeypatch):
    cl, ids, hour, asked, *_ = cu
    monkeypatch.setattr(config, "AUTH", True)
    cl.post("/setup", data={"username": "admin", "password": PW, "password2": PW})
    with db.conn() as c:
        pid = c.execute("SELECT id FROM profiles").fetchone()[0]
    import re
    r = cl.post("/settings/users/app-password", data={"username": "admin"})
    app_pw = re.search(r'New app password for <b>admin</b>: <code class="url">([^<]+)</code>', r.text).group(1)
    q = {"username": "admin", "password": app_pw}
    lst = cl.get("/player_api.php", params={**q, "action": "get_live_streams"}).json()
    by = {x["name"]: x for x in lst}
    assert by["Archive One"]["tv_archive"] == 1 and by["Archive One"]["tv_archive_duration"] == 3
    assert by["No Archive"]["tv_archive"] == 0
    a = ids["Archive One"]
    tbl = cl.get("/player_api.php", params={**q, "action": "get_simple_data_table", "stream_id": a}).json()["epg_listings"]
    assert any(x["has_archive"] == 1 for x in tbl) and len(tbl) >= 6
    assert 'catchup="xc" catchup-days="3"' in cl.get("/get.php", params=q).text
    past = hour - 2 * 3600
    st = time.strftime("%Y-%m-%d:%H-%M", time.gmtime(past))
    cl.cookies.clear()
    r = cl.get(f"/timeshift/admin/{app_pw}/60/{st}/{a}.ts")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp2t" and r.content[:1] == b"\x47"
    r = cl.get("/streaming/timeshift.php", params={**q, "stream": a, "start": st, "duration": 60})
    assert r.status_code == 200 and r.content[:1] == b"\x47"
    assert cl.get(f"/timeshift/admin/wrong-password/60/{st}/{a}.ts").status_code == 401
    assert cl.get(f"/timeshift/admin/{app_pw}/60/{st}/{ids['No Archive']}.ts").status_code == 404
    assert pid


def test_viewers_may_use_catchup():
    for path in ("/catchup/5", "/catchup/5/1765656000.mp4"):
        assert main.viewer_allowed("GET", path, {"vod": 0})
    assert not main.viewer_allowed("POST", "/catchup/5", {"vod": 0})
    assert main.XTREAM_STREAM.match("/timeshift/bob/pw/60/2026-12-13:20-00/5.ts")
    assert not main.XTREAM_STREAM.match("/timeshift/bob/pw/60/x/y/5.ts")


def test_connection_freed_when_player_leaves(cu):
    cl, ids, hour, asked, sid, *_ = cu
    a, past = ids["Archive One"], hour - 2 * 3600
    for url in (f"/catchup/{a}/{past}.mp4", f"/catchup/{a}/{past}.mp4?o=5"):
        with cl.stream("GET", url) as r:
            assert r.status_code == 200
            next(r.iter_bytes())                     # the player reads a little, then goes away
        for _ in range(40):
            if vod.usage.count(sid) == 0:
                break
            time.sleep(0.05)
        assert vod.usage.count(sid) == 0, url
