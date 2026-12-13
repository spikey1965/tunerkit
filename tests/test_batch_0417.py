"""0.4.16: group filter, stats, recording clashes, alerts."""
import json
import time

import httpx
import pytest

from conftest import FIX
from tunerkit import catalog, config, db, notify, suggestions, tvguide
from test_batch_0416 import app  # noqa: F401  (fixture)


def test_group_filter(data, tmp_path):
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url, keep_groups, skip_groups) VALUES('t','m3u',?,?,?)",
                        (str(FIX / "sample.m3u"), "uk*", "*news*")).lastrowid
    msg = catalog.refresh_source(sid)
    assert "left out by the group filter" in msg
    with db.conn() as c:
        groups = {r[0] for r in c.execute("SELECT DISTINCT group_title FROM streams")}
    assert groups == {"UK | General, Main"}
    ok = catalog.group_filter("", "Entertainment")
    assert ok("UK | General") and not ok("entertainment")
    assert catalog.group_filter("", "") is None


def test_group_filter_asks_before_emptying_channels(app):
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1 WHERE name='ITV1'")
    form = {"name": "t", "max_streams": "0", "refresh_hours": "24", "enabled": "1", "keep_groups": "UK*"}
    r = app.post(f"/sources/{app.source_id}/edit", data=form, follow_redirects=False)
    assert "Not+saved" in r.headers["location"] or "Not%20saved" in r.headers["location"]
    assert "ITV1" in r.headers["location"]
    with db.conn() as c:
        assert c.execute("SELECT keep_groups FROM sources WHERE id=?", (app.source_id,)).fetchone()[0] == ""
    r = app.post(f"/sources/{app.source_id}/edit", data={**form, "drop_ok": "1"}, follow_redirects=False)
    with db.conn() as c:
        assert c.execute("SELECT keep_groups FROM sources WHERE id=?", (app.source_id,)).fetchone()[0] == "UK*"


def test_watch_history_and_stats(app):
    tok = app.profile["token"]
    with db.conn() as c:
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
    with app.stream("GET", f"/s/{tok}/{bbc}.ts") as r:
        it = r.iter_bytes()
        for _ in range(3):
            next(it)
    deadline = time.time() + 5
    row = None
    while time.time() < deadline and row is None:
        with db.conn() as c:
            row = c.execute("SELECT * FROM watch_log").fetchone()
        time.sleep(0.1)
    assert row and row["channel_name"] == "BBC One" and row["bytes"] > 0 and row["viewers"] == "T"
    page = app.get("/stats").text
    assert "Most watched" in page and "BBC One" in page
    assert app.get("/stats?days=30").status_code == 200


def test_recording_clash(app, monkeypatch):
    monkeypatch.setattr(config, "RECORDINGS", config.DATA)
    now = int(time.time())
    with db.conn() as c:
        c.execute("UPDATE sources SET max_streams=1")
        ch = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM channels")}
        for name, start in (("BBC One", now + 3600), ("ITV1", now + 4000), ("BBC One", now + 4200)):
            c.execute("INSERT INTO recordings(channel_id, channel_name, title, start, stop) VALUES(?,?,?,?,?)",
                      (ch[name], name, "Show", start, start + 1800))
        clash = tvguide.clashes(c)
        assert len(clash) == 3 and all(v[1] == 1 and v[2] == 2 for v in clash.values())
        c.execute("UPDATE sources SET max_streams=2")
        assert tvguide.clashes(c) == {}            # two channels, two connections: fine
        c.execute("UPDATE sources SET max_streams=1")
        tips = suggestions.compute(c)
    assert any(t["id"].startswith("rec-clash-") for t in tips)
    assert "clash:" in app.get("/recordings").text


def test_alerts(app, monkeypatch):
    got = []

    def handler(req):
        got.append((str(req.url), dict(req.headers), req.content))
        return httpx.Response(200)
    monkeypatch.setattr(notify, "transport", httpx.MockTransport(handler))
    r = app.post("/settings/alerts", data={"kind": "gotify", "url": "https://gotify.invalid", "token": "SECRET1"},
                 follow_redirects=False)
    assert r.status_code == 303
    assert "SECRET1" not in app.get("/settings").text
    app.post("/settings/alerts/test")
    assert got and got[-1][0] == "https://gotify.invalid/message" and got[-1][1]["x-gotify-key"] == "SECRET1"
    n = len(got)
    assert notify.send("source-1", "source", "x", "y") is True
    assert notify.send("source-1", "source", "x", "y") is False    # cool-down
    notify.forget("source-1")
    assert notify.send("source-1", "source", "x", "y") is True
    assert len(got) == n + 2
    with db.conn() as c:
        c.execute("UPDATE sources SET info=?", (json.dumps({"exp_date": str(int(time.time()) + 3600)}),))
    notify.check_periodic()
    notify.check_periodic()
    assert sum(1 for g in got if b"runs out" in g[2]) == 1
    app.post("/settings/alerts", data={"kind": "ntfy", "url": "https://ntfy.invalid/topic"})
    notify.deliver("T", "hello")
    assert got[-1][0] == "https://ntfy.invalid/topic" and got[-1][2] == b"hello" and got[-1][1]["authorization"] == "Bearer SECRET1"
    r = app.post("/settings/alerts", data={"kind": "webhook", "url": "ftp://x"}, follow_redirects=False)
    assert "Not+saved" in r.headers["location"] or "Not%20saved" in r.headers["location"]
