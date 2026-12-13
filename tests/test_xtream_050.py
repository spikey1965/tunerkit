"""0.5.0: Xtream Codes output, signed in with an account's app password, limited to its line-up."""
import base64
import re

from tunerkit import auth, db
from test_accounts_050 import two, PW  # noqa: F401  (fixtures)
from test_app import client, _profile  # noqa: F401


def _app_pw(cl, user="bob"):
    r = cl.post("/settings/users/app-password", data={"username": user})
    return re.search(rf'New app password for <b>{user}</b>: <code class="url">([^<]+)</code>', r.text).group(1)


def test_sign_in(two):
    cl, p, ch = two
    pw = _app_pw(cl)
    cl.cookies.clear()                                   # apps have no browser session
    r = cl.get("/player_api.php", params={"username": "bob", "password": pw}).json()
    ui = r["user_info"]
    assert ui["auth"] == 1 and ui["status"] == "Active" and ui["username"] == "bob"
    assert ui["allowed_output_formats"] == ["ts"] and isinstance(ui["max_connections"], str)
    assert r["server_info"]["timezone"] == "UTC" and isinstance(r["server_info"]["timestamp_now"], int)
    assert cl.get("/player_api.php", params={"username": "bob", "password": PW}).json()["user_info"]["auth"] == 0
    assert cl.get("/player_api.php", params={"username": "bob", "password": "x"}).json()["user_info"]["auth"] == 0
    assert cl.get("/player_api.php", params={"username": "admin", "password": pw}).json()["user_info"]["auth"] == 0
    # POST form (some apps) works too
    assert cl.post("/player_api.php", data={"username": "bob", "password": pw}).json()["user_info"]["auth"] == 1


def test_lineup_and_guide(two):
    cl, p, ch = two
    pw = _app_pw(cl)
    cl.cookies.clear()
    q = {"username": "bob", "password": pw}
    cats = cl.get("/player_api.php", params=q | {"action": "get_live_categories"}).json()
    assert cats and all(isinstance(c["category_id"], str) and c["parent_id"] == 0 for c in cats)
    live = cl.get("/player_api.php", params=q | {"action": "get_live_streams"}).json()
    names = {s["name"] for s in live}
    assert "BBC One" in names and "ITV1" not in names                       # hidden on bob's server
    bbc = next(s for s in live if s["name"] == "BBC One")
    assert isinstance(bbc["stream_id"], int) and bbc["epg_channel_id"] == f"tk{bbc['stream_id']}" and bbc["stream_type"] == "live"
    one = cl.get("/player_api.php", params=q | {"action": "get_live_streams", "category_id": bbc["category_id"]}).json()
    assert one and all(s["category_id"] == bbc["category_id"] for s in one)
    epg = cl.get("/player_api.php", params=q | {"action": "get_short_epg", "stream_id": bbc["stream_id"]}).json()
    titles = [base64.b64decode(e["title"]).decode() for e in epg["epg_listings"]]
    assert titles and any("News" in t for t in titles)
    full = cl.get("/player_api.php", params=q | {"action": "get_simple_data_table", "stream_id": bbc["stream_id"]}).json()
    assert any(e["now_playing"] == 1 for e in full["epg_listings"])
    hidden = cl.get("/player_api.php", params=q | {"action": "get_short_epg", "stream_id": ch["ITV1"]}).json()
    assert hidden == {"epg_listings": []}
    assert cl.get("/player_api.php", params=q | {"action": "get_vod_streams"}).json() == []
    m3u = cl.get("/get.php", params=q | {"type": "m3u_plus", "output": "ts"}).text
    assert f"/live/bob/{pw}/{bbc['stream_id']}.ts" in m3u and "ITV1" not in m3u and 'tvg-id="tk' in m3u
    xml = cl.get("/xmltv.php", params=q).text
    assert f'<channel id="tk{bbc["stream_id"]}">' in xml and f'tk{ch["ITV1"]}"' not in xml
    assert cl.get("/get.php", params={"username": "bob", "password": "x"}).status_code == 401
    assert cl.get("/xmltv.php", params={"username": "bob", "password": "x"}).status_code == 401


def test_live_stream(two):
    cl, p, ch = two
    pw = _app_pw(cl)
    cl.cookies.clear()
    assert cl.get(f"/live/bob/{pw}/{ch['ITV1']}.ts").status_code == 404
    assert cl.get(f"/live/bob/nope/{ch['BBC One']}.ts").status_code == 401
    with cl.stream("GET", f"/live/bob/{pw}/{ch['BBC One']}.ts") as r:
        assert r.status_code == 200
        assert next(r.iter_bytes())[:1] == b"G"


def test_web_pages_still_need_login(two):
    cl, p, ch = two
    cl.cookies.clear()
    for path in ("/series/1", "/series", "/films/1", "/live", "/live/bob"):
        r = cl.get(path, follow_redirects=False)
        assert r.status_code in (303, 404) and (r.status_code == 404 or r.headers["location"].startswith("/login")), path


def test_admin_without_lineup_gets_first_server(two):
    cl, p, ch = two
    pw = _app_pw(cl, "admin")
    cl.cookies.clear()
    live = cl.get("/player_api.php", params={"username": "admin", "password": pw, "action": "get_live_streams"}).json()
    assert {s["name"] for s in live} == {r["name"] for r in live} and "BBC One" in {s["name"] for s in live}


def test_app_password_masked_in_logs():
    import logging
    from tunerkit.main import _HideAppPasswords
    f = _HideAppPasswords()
    r = logging.LogRecord("tunerkit.proxy", logging.WARNING, __file__, 1,
                          "GET %s failed", ("/live/bob/S3cretPw/12.ts?x=1 and /player_api.php?username=bob&password=S3cretPw",), None)
    assert f.filter(r) and "S3cretPw" not in r.getMessage() and "/live/bob/***/12.ts" in r.getMessage()
    try:
        raise ValueError("bad /live/bob/S3cretPw/9.ts")
    except ValueError:
        import sys
        r = logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
    assert f.filter(r) and "S3cretPw" not in r.exc_text


def test_server_info_uses_base_url(two, monkeypatch):
    from tunerkit import config as cfg
    cl, p, ch = two
    pw = _app_pw(cl)
    cl.cookies.clear()
    monkeypatch.setattr(cfg, "BASE_URL", "https://tv.example.org:8443", raising=False)
    si = cl.get("/player_api.php", params={"username": "bob", "password": pw}).json()["server_info"]
    assert si["url"] == "tv.example.org" and si["port"] == "8443" and si["server_protocol"] == "https"
