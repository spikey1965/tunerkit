"""0.5.0: several accounts. Viewers are refused everything but the guide, watching and their own recordings,
and only see their line-up's channels."""
import time

import pytest

from tunerkit import auth, config, db
from test_app import client, _profile  # noqa: F401  (fixtures)

PW = "a-long-password"


def _login(cl, user, pw=PW):
    cl.cookies.clear()
    r = cl.post("/login", data={"username": user, "password": pw}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]


@pytest.fixture()
def two(client, monkeypatch):
    monkeypatch.setattr(config, "AUTH", True)
    client.post("/setup", data={"username": "admin", "password": PW, "password2": PW})
    p = _profile(client)
    with db.conn() as c:
        ch = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM channels WHERE enabled=1")}
        c.execute("INSERT INTO profile_hidden(profile_id, channel_id) VALUES(?,?)", (p["id"], ch["ITV1"]))
    r = client.post("/settings/users/add", data={"username": "bob", "password": PW, "role": "viewer",
                                                  "profile_id": str(p["id"]), "vod": ""}, follow_redirects=False)
    assert "added" in r.headers["location"]
    return client, p, ch


def test_viewer_refused_admin_pages(two):
    cl, p, ch = two
    _login(cl, "bob")
    assert cl.get("/", follow_redirects=False).headers["location"] == "/guide"
    for path in ("/settings", "/sources", "/channels", "/epg", "/profiles", f"/profiles/{p['id']}", "/stats", "/start",
                 "/channels/lineups", "/logos", "/names", "/films", "/series", f"/o/x/playlist.m3u?"):
        code = cl.get(path, follow_redirects=False).status_code
        assert code in (403, 404), (path, code)
    assert cl.get("/api/sessions").status_code == 403
    for path, data in (("/sources/add", {"name": "x", "url": "http://x"}), ("/settings", {}), ("/profiles/add", {"name": "x"}),
                       ("/settings/users/add", {"username": "eve", "password": PW, "role": "admin"}),
                       ("/settings/users/edit", {"username": "bob", "role": "admin"}), ("/settings/backup", {}),
                       ("/channels/bulk", {}), ("/epg/automap", {}), ("/settings/alerts/test", {})):
        assert cl.post(path, data=data, follow_redirects=False).status_code == 403, path
    assert auth.user("bob")["role"] == "viewer" and auth.user("eve") is None
    for path in ("/guide", "/guide/search?q=news", "/recordings", "/account", "/watch"):
        assert cl.get(path, follow_redirects=False).status_code in (200, 303), path
    assert "Dashboard" not in cl.get("/guide").text                       # no admin menu


def test_viewer_sees_only_their_lineup(two):
    cl, p, ch = two
    _login(cl, "bob")
    g = cl.get("/guide").text
    assert "BBC One" in g and "ITV1" not in g
    itv = ch["ITV1"]
    with db.conn() as c:
        start = c.execute("SELECT p.start FROM programmes p JOIN channels ch ON ch.epg_xml_id=p.xml_id WHERE ch.id=?",
                          (itv,)).fetchone()
    assert cl.get(f"/watch/{itv}").status_code == 404
    assert cl.get(f"/watch/{itv}/audio").status_code == 404
    assert cl.get(f"/watch/{itv}/live.mp4").status_code == 404
    assert cl.post("/guide/fav", data={"channel_id": itv}).status_code == 404
    if start:
        assert cl.get(f"/guide/show?c={itv}&s={start[0]}").status_code == 404
        assert cl.post("/recordings/add", data={"channel_id": itv, "start": start[0]}).status_code == 404
    assert cl.get("/watch", follow_redirects=False).headers["location"] == f"/watch/{ch['BBC One']}" \
        or cl.get("/watch", follow_redirects=False).headers["location"].startswith("/watch/")


def test_recordings_are_per_account(two, tmp_path, monkeypatch):
    cl, p, ch = two
    monkeypatch.setattr(config, "RECORDINGS", tmp_path / "recs")
    bbc = ch["BBC One"]
    with db.conn() as c:
        progs = [r[0] for r in c.execute("""SELECT p.start FROM programmes p JOIN channels ch ON ch.epg_xml_id=p.xml_id
                                            WHERE ch.id=? AND p.stop>? ORDER BY p.start""", (bbc, int(time.time())))]
    assert len(progs) >= 2
    cl.post("/recordings/add", data={"channel_id": bbc, "start": progs[0]})        # admin's
    _login(cl, "bob")
    r = cl.post("/recordings/add", data={"channel_id": bbc, "start": progs[1]}, follow_redirects=False)
    assert "Booked" in r.headers["location"]
    with db.conn() as c:
        own = dict(c.execute("SELECT id, owner FROM recordings ORDER BY id").fetchall())
    (admin_rec, admin_owner), (bob_rec, bob_owner) = sorted(own.items())
    assert (admin_owner, bob_owner) == ("admin", "bob")
    assert cl.post(f"/recordings/{admin_rec}/cancel").status_code == 404
    assert cl.post(f"/recordings/{admin_rec}/delete").status_code == 404
    assert cl.post(f"/recordings/{bob_rec}/cancel", follow_redirects=False).status_code == 303
    page = cl.get("/recordings").text
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM recordings WHERE id=?", (admin_rec,)).fetchone()[0] == 1


def test_admin_rules(two):
    cl, p, ch = two
    # the only admin can't be demoted or deleted, and changing bob's password leaves the admin signed in
    assert "at least one admin" in cl.post("/settings/users/edit", data={"username": "admin", "role": "viewer",
                                                                          "profile_id": str(p["id"])}).text
    assert auth.user("admin")["role"] == "admin"
    with pytest.raises(ValueError):
        auth.delete_user("admin")
    cl.post("/settings/users/password", data={"username": "bob", "password": "another-long-pw"})
    assert cl.get("/settings").status_code == 200
    _login(cl, "bob", "another-long-pw")
    # a viewer needs a line-up; usernames go into URLs so they're checked
    _login(cl, "admin")
    assert "line-up" in cl.post("/settings/users/add", data={"username": "carol", "password": PW, "role": "viewer"}).text
    assert "no spaces" in cl.post("/settings/users/add", data={"username": "a b/c", "password": PW, "role": "admin"}).text
    assert "already" in cl.post("/settings/users/add", data={"username": "BOB", "password": PW, "role": "admin"}).text


def test_app_password(two):
    cl, p, ch = two
    r = cl.post("/settings/users/app-password", data={"username": "bob"})
    assert r.status_code == 200 and "shown only now" in r.text
    import re
    pw = re.search(r'New app password for <b>bob</b>: <code class="url">([^<]+)</code>', r.text).group(1)
    assert auth.check_app("bob", pw, "10.0.0.9")["username"] == "bob"
    with pytest.raises(ValueError):
        auth.check_app("bob", PW, "10.0.0.9")                 # the web password is not an app password
    for _ in range(auth.MAX_FAILS):
        with pytest.raises(ValueError):
            auth.check_app("bob", "nope", "10.0.0.8")
    with pytest.raises(ValueError):
        auth.check_app("bob", pw, "10.0.0.8")                 # locked out after repeated wrong tries
    _login(cl, "bob")
    r = cl.post("/account/app-password")
    assert "Your new app password" in r.text
    with pytest.raises(ValueError):
        auth.check_app("bob", pw, "10.0.0.9")                 # the old one stops working
    assert "?" not in r.url.path


def test_first_admin_migrated(data):
    with db.conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        rcols = {r[1] for r in c.execute("PRAGMA table_info(recordings)")}
    assert {"role", "profile_id", "vod", "app_hash"} <= cols and "owner" in rcols
