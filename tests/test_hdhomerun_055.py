from tunerkit import catalog, db, matching
from tunerkit.parsers import m3u

BOX = """#EXTM3U
#EXTINF:-1 channel-id="1" channel-number="1" tvg-name="BBC ONE South",1 BBC ONE South
http://box/auto/v1
#EXTINF:-1 channel-id="5" channel-number="5" tvg-name="5",5 5
http://box/auto/v5
#EXTINF:-1 channel-id="21" channel-number="21" tvg-name="5USA",21 5USA
http://box/auto/v21
#EXTINF:-1 channel-id="3" channel-number="3" tvg-name="ITV1",3 ITV1
http://box/auto/v3
#EXTINF:-1 channel-id="103" channel-number="103" tvg-name="ITV1 HD",103 ITV1 HD
http://box/auto/v103
"""
GUIDE = [("BBC1S.uk", "BBC One Sth HD"), ("C5.uk", "Channel 5 HD"), ("5USA.uk", "5 USA"), ("ITV1.uk", "ITV1 HD"), ("Fox.us", "Fox News"), ("Fox.au", "Foxnews")]


def _guide(c):
    c.execute("INSERT INTO epg_sources(id, name, url) VALUES(1,'g','http://g')")
    c.executemany("INSERT INTO epg_channels(source_id, xml_id, display_name, icon, match_key) VALUES(1,?,?,'',?)", [(i, n, matching.key(n)) for i, n in GUIDE])


def test_the_number_comes_off_the_name():
    got = [(e["name"], e["chno"], e["ext_id"]) for e in m3u.with_ext_ids(m3u.parse(BOX.splitlines()))]
    assert got[0] == ("BBC ONE South", "1", "1 BBC ONE South||")          # the id stays what 0.5.4 stored
    assert got[1][:2] == ("5", "5")
    other = '#EXTM3U\n#EXTINF:-1 tvg-chno="4" tvg-name="Music",4 Music\nhttp://x/1\n#EXTINF:-1 tvg-chno="4",4 Music\nhttp://x/2\n'
    assert [e["name"] for e in m3u.parse(other.splitlines())] == ["4 Music", "4 Music"]


def test_a_box_on_the_aerial_finds_its_guide(data, tmp_path):
    p = tmp_path / "box.m3u"
    p.write_text(BOX)
    with db.conn() as c:
        _guide(c)
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('box','m3u',?)", (str(p),)).lastrowid
    catalog.refresh_source(sid)
    with db.conn() as c:
        catalog.automap(c)
        got = {r["name"]: (r["number"], r["epg_xml_id"]) for r in c.execute("SELECT * FROM channels")}
    assert got == {"BBC ONE South": (1, "BBC1S.uk"), "5": (5, "C5.uk"), "5USA": (21, "5USA.uk"), "ITV1": (3, "ITV1.uk")}


def test_channels_from_an_older_version_are_corrected(data, tmp_path):
    p = tmp_path / "box.m3u"
    p.write_text(BOX)
    with db.conn() as c:
        _guide(c)
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('box','m3u',?)", (str(p),)).lastrowid
        old = [dict(e, name=e.get("listed") or e["name"]) for e in m3u.with_ext_ids(m3u.parse(BOX.splitlines()))]
        for e in old:
            e.pop("listed", None)
        catalog.store_streams(c, sid, old, use_numbers=True)               # as 0.5.4 stored them
        c.execute("UPDATE channels SET enabled=1")
        c.execute("UPDATE channels SET name='My five', name_manual=1 WHERE name='5 5'")
        c.execute("UPDATE channels SET number=77 WHERE name='21 5USA'")
        before = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM channels")}
    assert "1 BBC ONE South" in before.values()
    catalog.refresh_source(sid)
    with db.conn() as c:
        catalog.automap(c)
        rows = {r["id"]: r for r in c.execute("SELECT * FROM channels")}
        assert c.execute("SELECT COUNT(*) FROM streams").fetchone()[0] == 5
    assert set(rows) == set(before) and all(r["enabled"] for r in rows.values())
    new = {r["name"]: (r["number"], r["epg_xml_id"]) for r in rows.values()}
    assert new["BBC ONE South"] == (1, "BBC1S.uk") and new["5USA"] == (77, "5USA.uk") and "My five" in new


def test_only_spaces_apart():
    def t(n):
        return matching.tight(matching.key(n))
    for a, b in (("5USA", "5 USA"), ("More 4", "More4 HD"), ("That's TV 2", "Thats TV 2"), ("5 +1", "Channel 5+1")):
        assert t(a) == t(b), (a, b)
    for a, b in (("5USA", "5USA+1"), ("That's TV", "Thats TV 2"), ("5", "5STAR"), ("BBC ONE South", "BBC One S East HD")):
        assert t(a) != t(b), (a, b)


def test_no_guess_between_countries(data):
    with db.conn() as c:
        _guide(c)
        c.execute("INSERT INTO channels(name, match_key, enabled, created) VALUES('FoxNe ws',?,0,0)", (matching.key("FoxNe ws"),))
        catalog.automap(c)
        assert c.execute("SELECT epg_xml_id FROM channels").fetchone()[0] is None
