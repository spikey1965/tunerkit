from conftest import FIX
from tunerkit import catalog, db


def _add_m3u(path):
    with db.conn() as c:
        return c.execute("INSERT INTO sources(name, kind, url) VALUES('t','m3u',?)", (str(path),)).lastrowid


def test_refresh_merges_and_numbers(data):
    sid = _add_m3u(FIX / "sample.m3u")
    catalog.refresh_source(sid)
    with db.conn() as c:
        chans = {r["name"]: r for r in c.execute("SELECT * FROM channels")}
        assert "BBC One" in chans and "Channel 4" in chans and "France 24" in chans
        bbc = chans["BBC One"]
        streams = c.execute("SELECT s.name FROM channel_streams cs JOIN streams s ON s.id=cs.stream_id WHERE channel_id=? ORDER BY priority",
                            (bbc["id"],)).fetchall()
        assert [s["name"] for s in streams] == ["UK: BBC One FHD", "UK: BBC One HD"]
        assert chans["Channel 4"]["number"] == 7
        assert all(not r["enabled"] for r in chans.values())
        n_channels = len(chans)
    # second refresh changes nothing
    catalog.refresh_source(sid)
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM channels").fetchone()[0] == n_channels
        assert c.execute("SELECT COUNT(*) FROM streams").fetchone()[0] == 6


def test_vanished_streams(data, tmp_path):
    p = tmp_path / "a.m3u"
    p.write_text((FIX / "sample.m3u").read_text())
    sid = _add_m3u(p)
    catalog.refresh_source(sid)
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1 WHERE name='Channel 4'")
    p.write_text("\n".join(line for line in (FIX / "sample.m3u").read_text().splitlines()
                           if "Channel 4" not in line and "live/3.ts" not in line and "France 24" not in line and "5.m3u8" not in line))
    msg = catalog.refresh_source(sid)
    assert "2 gone" in msg
    with db.conn() as c:
        names = [r["name"] for r in c.execute("SELECT name FROM channels")]
    assert "Channel 4" in names          # switched on: kept so the user sees it lost its stream
    assert "France 24" not in names      # switched off and empty: tidied away


def test_refresh_error_is_recorded(data):
    sid = _add_m3u("/nonexistent.m3u")
    try:
        catalog.refresh_source(sid)
    except RuntimeError:
        pass
    with db.conn() as c:
        assert "not found" in c.execute("SELECT last_error FROM sources WHERE id=?", (sid,)).fetchone()[0]


def test_epg_and_automap(data, guide_file):
    sid = _add_m3u(FIX / "sample.m3u")
    catalog.refresh_source(sid)
    with db.conn() as c:
        eid = c.execute("INSERT INTO epg_sources(name, url) VALUES('g',?)", (str(guide_file),)).lastrowid
    msg = catalog.refresh_epg(eid)
    assert "4 guide channels" in msg and "3 programmes" in msg
    with db.conn() as c:
        m = {r["name"]: r["epg_xml_id"] for r in c.execute("SELECT name, epg_xml_id FROM channels")}
        logo = c.execute("SELECT logo FROM channels WHERE name='Channel 4'").fetchone()[0]
    assert m["BBC One"] == "BBCOne.uk"     # by tvg-id
    assert m["Channel 4"] == "C4.uk"       # by name
    assert m["ITV1"] == "ITV1.uk"          # by tvg-id
    assert logo == ""                      # guide had no icon for C4
    # a hand-picked match survives a guide refresh
    with db.conn() as c:
        c.execute("UPDATE channels SET epg_xml_id='f24', epg_source_id=?, epg_manual=1 WHERE name='France 24'", (eid,))
    catalog.refresh_epg(eid)
    with db.conn() as c:
        assert c.execute("SELECT epg_xml_id FROM channels WHERE name='France 24'").fetchone()[0] == "f24"
        assert c.execute("SELECT COUNT(*) FROM programmes").fetchone()[0] == 3
        assert c.execute("SELECT COUNT(*) FROM programmes_stage").fetchone()[0] == 0


def test_manual_stream(data):
    cid = catalog.add_manual_stream("My Cam", "http://cam.invalid/live.ts", "Cams")
    with db.conn() as c:
        ch = c.execute("SELECT * FROM channels WHERE id=?", (cid,)).fetchone()
    assert ch["enabled"] == 1 and ch["group_title"] == "Cams"


def test_errors_hide_credentials(data, monkeypatch):
    import httpx
    from tunerkit.redact import redact
    monkeypatch.setattr(catalog, "http_transport", httpx.MockTransport(lambda r: httpx.Response(404)))
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('t','m3u',?)",
                        ("http://prov.invalid/get.php?username=u1&password=secretpw&type=m3u",)).lastrowid
        xid = c.execute("INSERT INTO sources(name, kind, url, username, password) VALUES('x','xtream','prov.invalid','xuser','xsecret!')").lastrowid
    for s in (sid, xid):
        try:
            catalog.refresh_source(s)
        except RuntimeError as e:
            assert "secretpw" not in str(e) and "xsecret" not in str(e)
    with db.conn() as c:
        errs = " ".join(r[0] for r in c.execute("SELECT last_error FROM sources"))
    assert "404" in errs and "secretpw" not in errs and "xsecret" not in errs and "xuser" not in errs
    msg = redact("Error opening input file http://h:8080/live/xuser/xsecret%21/1.ts")
    assert "xsecret" not in msg and "xuser" not in msg and "h:8080" in msg
    assert redact("http://a:b@host/x?token=zz") == "http://host/x?…"


def test_daily_backup(data):
    import sqlite3
    t = db.backup(keep=2)
    assert t and t.exists() and db.backup() is None          # once per day
    assert sqlite3.connect(t).execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0
    for d in ("20200101", "20200102", "20200103"):
        (t.parent / f"tunerkit-{d}.db").write_bytes(b"x")
    t.unlink()
    db.backup(keep=2)
    assert len(list(t.parent.glob("tunerkit-*.db"))) == 2 and t.exists()
