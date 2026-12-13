"""0.4.16: guide matching by country, cached guide files, expired accounts, fail-over to another source, log filter."""
import gzip
import json
import logging
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tunerkit import catalog, config, db, main, matching, outputs, suggestions
from tunerkit.proxy import manager


def test_country_detection():
    assert matching.country("UK: BBC One") == "uk"
    assert matching.country("UKFHD BBC One") == "uk"
    assert matching.country("|DE| ZDF") == "de"
    assert matching.country("(MX) Cartoon Network") == "mx"
    assert matching.country("Sky Sports", "United Kingdom") == "uk"
    assert matching.country("Canada (Bell)") == "ca"
    assert matching.country("It Takes Two") == "" and matching.country("ITV 1") == ""
    assert matching.xml_country("Channel4.de@HD") == "de" and matching.xml_country("12345") == ""


def _guide(tmp_path, ids):
    p = tmp_path / "multi.xml"
    p.write_text('<?xml version="1.0"?><tv>' + "".join(
        f'<channel id="{i}"><display-name>{n}</display-name></channel>' for i, n in ids) + "</tv>")
    return p


def test_automap_prefers_country(data, tmp_path):
    pl = tmp_path / "p.m3u"
    pl.write_text("#EXTM3U\n"
                  '#EXTINF:-1 group-title="United Kingdom",UK: Channel 4\nhttp://s.invalid/1.ts\n'
                  '#EXTINF:-1 group-title="Germany",DE: Sixx\nhttp://s.invalid/2.ts\n'
                  '#EXTINF:-1 tvg-id="Sky.Atlantic.de" group-title="United Kingdom",UK: Sky Atlantic\nhttp://s.invalid/3.ts\n'
                  '#EXTINF:-1 group-title="Misc",Sky Atlantic Plus\nhttp://s.invalid/4.ts\n'
                  '#EXTINF:-1 group-title="United Kingdom",UK: Star Plus\nhttp://s.invalid/5.ts\n')
    g = _guide(tmp_path, [("channel4.de", "Channel 4"), ("channel4.uk", "Channel 4"), ("sixx.uk", "Sixx"), ("sixx.fr", "Sixx"),
                          ("starplus.in", "Star Plus"),
                          ("Sky.Atlantic.de", "Sky Atlantic"), ("skyatlantic.uk", "Sky Atlantic"),
                          ("skyatlanticplus.de", "Sky Atlantic Plus")])
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('t','m3u',?)", (str(pl),)).lastrowid
        eid = c.execute("INSERT INTO epg_sources(name, url) VALUES('g',?)", (str(g),)).lastrowid
    catalog.refresh_source(sid)
    catalog.refresh_epg(eid)
    with db.conn() as c:
        got = {r["name"]: r["epg_xml_id"] for r in c.execute("SELECT name, epg_xml_id FROM channels")}
    assert got["Channel 4"] == "channel4.uk"        # not the German one listed first
    assert got["Sixx"] is None                      # a German channel doesn't take the UK or French guide
    assert got["Star Plus"] == "starplus.in"        # only India has it: that's the one
    assert got["Sky Atlantic"] == "skyatlantic.uk"  # its own tvg-id is German: ignored for a UK stream
    assert got["Sky Atlantic Plus"] == "skyatlanticplus.de"   # no country known: first match as before


async def _endless():
    while True:
        yield b"G" * 188 * 50
        import asyncio
        await asyncio.sleep(0.01)


def _up(req):
    return httpx.Response(200, content=_endless(), headers={"content-type": "video/mp2t"})


@pytest.fixture()
def app(data, guide_file, monkeypatch):
    from conftest import FIX
    monkeypatch.setattr(config, "LINGER", 0.1)
    manager.transport = httpx.MockTransport(_up)
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('t','m3u',?)", (str(FIX / "sample.m3u"),)).lastrowid
        eid = c.execute("INSERT INTO epg_sources(name, url) VALUES('g',?)", (str(guide_file),)).lastrowid
    catalog.refresh_source(sid)
    catalog.refresh_epg(eid)
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1 WHERE name IN ('BBC One','Channel 4','ITV1')")
    with TestClient(main.app) as cl:
        cl.post("/profiles/add", data={"name": "T", "kind": "jellyfin"})
        with db.conn() as c:
            cl.profile = dict(c.execute("SELECT * FROM profiles ORDER BY id DESC").fetchone())
        cl.source_id = sid
        yield cl
    manager.transport = None


def test_guide_cache(app):
    tok, pid = app.profile["token"], app.profile["id"]
    xml = app.get(f"/o/{tok}/epg.xml").text
    gz_path = outputs.cache_paths(pid)[0]
    assert gz_path.is_file() and "Countdown" in xml
    assert gzip.decompress(app.get(f"/o/{tok}/epg.xml.gz").content).decode() == xml
    stamp = gz_path.stat().st_mtime_ns
    app.get(f"/o/{tok}/epg.xml.gz")
    assert gz_path.stat().st_mtime_ns == stamp                  # nothing changed: served from the file
    with db.conn() as c:
        c.execute("UPDATE channels SET name='BBC One Renamed' WHERE name='BBC One'")
    assert "BBC One Renamed" in app.get(f"/o/{tok}/epg.xml").text   # a change makes it rebuild
    meta = json.loads(outputs.cache_paths(pid)[1].read_text())
    with db.conn() as c:
        assert meta["gen"] == db.out_gen(c)


def test_expired_account(app):
    tok = app.profile["token"]
    with db.conn() as c:
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
        # the saved date has passed but no refresh has looked since: maybe renewed, so it still plays and is re-checked
        c.execute("UPDATE sources SET info=?, last_refresh=?", (json.dumps({"exp_date": str(int(time.time()) - 60)}), int(time.time()) - 3600))
    assert ("source", app.source_id) in catalog.due_jobs()
    with app.stream("GET", f"/s/{tok}/{bbc}.ts") as r:
        assert r.status_code == 200
        next(r.iter_bytes())
    suggestions.forget()
    with db.conn() as c:
        assert not any(t["id"].startswith("expired-") for t in suggestions.compute(c))
        # a refresh after the expiry time still reported it: really expired
        c.execute("UPDATE sources SET last_refresh=?", (int(time.time()),))
    assert ("source", app.source_id) not in catalog.due_jobs()
    deadline = time.time() + 5
    while manager.info() and time.time() < deadline:     # let the first stream finish lingering
        time.sleep(0.05)
    r = app.get(f"/s/{tok}/{bbc}.ts")
    assert r.status_code == 503 and "expired" in r.text
    suggestions.forget()
    with db.conn() as c:
        tips = suggestions.compute(c)
    assert any(t["id"].startswith("expired-") for t in tips)
    assert not any(t["id"] == "failing" for t in tips)
    assert "Account expired" in app.get("/sources").text
    with db.conn() as c:
        c.execute("UPDATE sources SET info=?", (json.dumps({"exp_date": str(int(time.time()) + 86400)}),))
        tips = suggestions.compute(c)
    assert any(t["id"].startswith("expiring-") and "hours" in t["text"] for t in tips)
    assert "Runs out" in app.get("/sources").text


def test_failover_to_other_source_when_full(app):
    tok = app.profile["token"]
    with db.conn() as c:
        c.execute("UPDATE sources SET max_streams=1 WHERE id=?", (app.source_id,))
        ch = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM channels")}
        sid2 = c.execute("INSERT INTO sources(name, kind, max_streams) VALUES('backup','manual',1)").lastrowid
        st = c.execute("INSERT INTO streams(source_id, ext_id, name, url) VALUES(?,?,?,?)",
                       (sid2, "b1", "ITV1 backup", "http://backup.invalid/itv.ts")).lastrowid
        c.execute("INSERT INTO channel_streams(channel_id, stream_id, priority) VALUES(?,?,9)", (ch["ITV1"], st))
    with app.stream("GET", f"/s/{tok}/{ch['BBC One']}.ts") as r:     # takes the first source's only connection
        next(r.iter_bytes())
        with app.stream("GET", f"/s/{tok}/{ch['ITV1']}.ts") as r2:   # first source full: plays from the backup
            assert r2.status_code == 200
            next(r2.iter_bytes())
            assert any(s["source"] == "backup" for s in manager.info() if s.get("source"))


def test_cut_read_log_filter():
    f = main._CutReads()
    try:
        raise RuntimeError("Too little data for declared Content-Length")
    except RuntimeError:
        import sys
        other = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0, "x", None, sys.exc_info())
    LocalProtocolError = type("LocalProtocolError", (Exception,), {})
    try:
        raise LocalProtocolError("Too little data for declared Content-Length")
    except LocalProtocolError:
        import sys
        cut = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0, "x", None, sys.exc_info())
    before = main._CutReads.count
    assert f.filter(cut) is False and main._CutReads.count == before + 1
    assert f.filter(other) is True
