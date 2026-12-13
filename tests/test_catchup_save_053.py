"""0.5.3: save a past show from catch-up into Recordings (fetched from the provider's archive by ffmpeg)."""
import http.server
import threading
import time

from tunerkit import config, db, main, recorder, vod
from test_catchup_051 import cu, ts_bytes  # noqa: F401  (fixtures)


def _run(rec, secs=40):
    """The app's own recorder loop (running in the test client) does the save; wait until it has finished."""
    t = time.monotonic()
    while time.monotonic() - t < secs:
        with db.conn() as c:
            if c.execute("SELECT status FROM recordings WHERE id=?", (rec["id"],)).fetchone()[0] in ("done", "failed"):
                break
        time.sleep(0.2)
    while rec["id"] in recorder.running and time.monotonic() - t < secs:   # its clean-up has run too
        time.sleep(0.1)


def _archive_server(payload, hits, hang=0):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            if not hang:
                self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            time.sleep(hang)                                  # a provider that stops sending but keeps the line open

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_save_past_show(cu, ts_bytes, tmp_path, monkeypatch):
    cl, ids, hour, asked, sid, eid, g = cu
    monkeypatch.setattr(config, "RECORDINGS", tmp_path / "rec")
    payload = ts_bytes * 8                                # a few hundred KB of real MPEG-TS
    hits = []
    srv = _archive_server(payload, hits)
    try:
        port = srv.server_address[1]
        with db.conn() as c:
            c.execute("UPDATE streams SET catchup='default', catchup_src=? WHERE catchup!=''",
                      (f"http://127.0.0.1:{port}/arch.ts?start={{utc}}&end={{utcend}}",))
        cid, past = ids["Archive One"], hour - 3 * 3600
        # the show page and the player offer it for a finished show
        assert "Save to Recordings" in cl.get(f"/guide/show?c={cid}&s={past}").text
        assert "Save to Recordings" in cl.get(f"/catchup/{cid}?s={past}").text
        # still on: refused; no catch-up on the channel: refused
        r = cl.post(f"/catchup/{cid}/{hour}/save", follow_redirects=False)
        assert r.status_code == 303 and "/recordings" not in r.headers["location"]
        r = cl.post(f"/catchup/{ids['No Archive']}/{past}/save", follow_redirects=False)
        assert r.status_code in (303, 404) and "/recordings" not in r.headers.get("location", "")
        # save it
        r = cl.post(f"/catchup/{cid}/{past}/save", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/recordings")
        with db.conn() as c:
            rec = dict(c.execute("SELECT * FROM recordings WHERE channel_id=? AND start=?", (cid, past)).fetchone())
            # the "missed while Tunerkit was down" sweep leaves it alone, and it's due straight away
            due = recorder._due(c, past + 6 * 3600)
        assert rec["catchup"] == 1 and rec["status"] == "scheduled" and rec["id"] in [d["id"] for d in due]
        assert "already in Recordings" in cl.post(f"/catchup/{cid}/{past}/save").text
        _run(rec)
        with db.conn() as c:
            done = dict(c.execute("SELECT * FROM recordings WHERE id=?", (rec["id"],)).fetchone())
        assert done["status"] == "done", done["error"]
        f = config.RECORDINGS / done["path"]
        assert f.exists() and f.stat().st_size == done["bytes"] > 100_000 and f.read_bytes()[:1] == b"\x47"
        assert hits and f"start={past}" in hits[0]                  # asked the archive for that show
        assert vod.usage.count(sid) == 0                             # connection given back
        page = cl.get("/recordings").text
        assert "↺ catch-up" in page and done["path"] in page
    finally:
        srv.shutdown()


def test_archive_refuses(cu, tmp_path, monkeypatch):
    cl, ids, hour, asked, sid, eid, g = cu
    monkeypatch.setattr(config, "RECORDINGS", tmp_path / "rec")
    monkeypatch.setattr(recorder, "_alert_failed", lambda *a: None)
    with db.conn() as c:                                   # nothing listening there
        c.execute("UPDATE streams SET catchup='default', catchup_src='http://127.0.0.1:9/none.ts?s={utc}' WHERE catchup!=''")
    cid, past = ids["Archive One"], hour - 2 * 3600
    assert cl.post(f"/catchup/{cid}/{past}/save", follow_redirects=False).status_code == 303
    with db.conn() as c:
        rec = dict(c.execute("SELECT * FROM recordings WHERE channel_id=? AND start=?", (cid, past)).fetchone())
    _run(rec)
    with db.conn() as c:
        r = c.execute("SELECT status, error FROM recordings WHERE id=?", (rec["id"],)).fetchone()
    assert r["status"] == "failed" and r["error"]
    assert vod.usage.count(sid) == 0
    # a failed try can be saved again
    assert cl.post(f"/catchup/{cid}/{past}/save", follow_redirects=False).headers["location"].startswith("/recordings")


def test_viewers_may_save():
    ok = lambda p: main.viewer_allowed("POST", p, {"role": "viewer"})  # noqa: E731
    assert ok("/catchup/12/1765656000/save") and not ok("/catchup/12/save")


def test_provider_stalls(cu, ts_bytes, tmp_path, monkeypatch):
    cl, ids, hour, asked, sid, eid, g = cu
    monkeypatch.setattr(config, "RECORDINGS", tmp_path / "rec")
    monkeypatch.setattr(recorder, "STALL_KILL", 3)
    hits = []
    srv = _archive_server(ts_bytes * 20, hits, hang=40)
    try:
        with db.conn() as c:
            c.execute("UPDATE streams SET catchup='default', catchup_src=? WHERE catchup!=''",
                      (f"http://127.0.0.1:{srv.server_address[1]}/a.ts?s={{utc}}",))
        cid, past = ids["Archive One"], hour - 4 * 3600
        cl.post(f"/catchup/{cid}/{past}/save", follow_redirects=False)
        with db.conn() as c:
            rec = dict(c.execute("SELECT * FROM recordings WHERE channel_id=? AND start=?", (cid, past)).fetchone())
        t = time.monotonic()
        _run(rec)
        assert time.monotonic() - t < 30                              # didn't wait for the provider
        with db.conn() as c:
            r = dict(c.execute("SELECT * FROM recordings WHERE id=?", (rec["id"],)).fetchone())
        assert r["status"] == "done" and "stopped sending part way" in r["error"] and r["bytes"] > 1_000_000
        assert vod.usage.count(sid) == 0
    finally:
        srv.shutdown()


def test_save_starts_straight_away(cu, ts_bytes, tmp_path, monkeypatch):
    cl, ids, hour, asked, sid, eid, g = cu
    monkeypatch.setattr(config, "RECORDINGS", tmp_path / "rec")
    srv = _archive_server(ts_bytes * 8, [])
    try:
        with db.conn() as c:
            c.execute("UPDATE streams SET catchup='default', catchup_src=? WHERE catchup!=''",
                      (f"http://127.0.0.1:{srv.server_address[1]}/a.ts?s={{utc}}",))
        time.sleep(3.5)                                   # past the loop's first wait, so the next tick is up to 10 s away
        cid, past = ids["Archive One"], hour - 5 * 3600
        t = time.monotonic()
        cl.post(f"/catchup/{cid}/{past}/save", follow_redirects=False)
        while time.monotonic() - t < 5:
            with db.conn() as c:
                st = c.execute("SELECT status FROM recordings WHERE channel_id=? AND start=?", (cid, past)).fetchone()[0]
            if st != "scheduled":
                break
            time.sleep(0.1)
        assert st != "scheduled" and time.monotonic() - t < 3
        with db.conn() as c:
            _run(dict(c.execute("SELECT * FROM recordings WHERE channel_id=? AND start=?", (cid, past)).fetchone()))
    finally:
        srv.shutdown()


def test_poke_without_a_loop():
    recorder.poke()                                      # nothing running: does nothing, raises nothing
