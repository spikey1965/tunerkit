"""0.5.0: one provider connection per channel, whatever servers, languages and qualities watch it.
Variants (AAC audio, 1080/720/480p) are made from the shared stream by their own ffmpeg."""
import asyncio
import json
import subprocess
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import FIX
from tunerkit import catalog, config, db, main, transcode
from tunerkit.proxy import NoStream, manager


@pytest.fixture(scope="module")
def ts_file(tmp_path_factory):
    f = tmp_path_factory.mktemp("ts") / "src.ts"
    subprocess.run([config.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4", "-c:v", "libx264",
                    "-preset", "ultrafast", "-g", "25", "-c:a", "mp2", "-f", "mpegts", str(f)], check=True, timeout=120)
    return f.read_bytes()


@pytest.fixture()
def real(data, guide_file, monkeypatch, ts_file):
    monkeypatch.setattr(config, "LINGER", 0.1)

    async def endless():
        while True:
            for i in range(0, len(ts_file), 188 * 350):
                yield ts_file[i:i + 188 * 350]
                await asyncio.sleep(0.01)

    def up(req):
        if req.url.path.endswith("/live/2.ts"):
            return httpx.Response(200, content=endless(), headers={"content-type": "video/mp2t"})
        return httpx.Response(502)
    manager.transport = httpx.MockTransport(up)
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('t','m3u',?)", (str(FIX / "sample.m3u"),)).lastrowid
    catalog.refresh_source(sid)
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1 WHERE name='BBC One'")
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
    with TestClient(main.app) as cl:
        yield cl, bbc
    manager.transport = None


def _drain(q, buf):
    """Read a viewer's queue straight away, as a player would (a stalled viewer is dropped)."""
    async def run():
        while True:
            chunk = await q.get()
            if chunk is None:
                return
            buf.extend(chunk)
    return asyncio.create_task(run())


async def _wait_for(buf, n):
    for _ in range(300):
        if len(buf) >= n:
            return bytes(buf)
        await asyncio.sleep(0.1)
    raise AssertionError(f"only {len(buf)} bytes")


def _probe(tmp_path, data):
    f = tmp_path / "out.ts"
    f.write_bytes(data)
    import re
    import shutil
    if not shutil.which("ffprobe"):              # the NVIDIA image ships ffmpeg only
        err = subprocess.run([config.FFMPEG, "-hide_banner", "-i", str(f)], capture_output=True, text=True, timeout=30).stderr
        out = []
        for line in err.splitlines():
            m = re.search(r"Stream #.*?: (Video|Audio): (\w+)", line)
            if m:
                h = re.search(r", \d+x(\d+)", line)
                out.append({"codec_name": m.group(2), "height": int(h.group(1)) if h and m.group(1) == "Video" else None,
                            "channels": 2 if "stereo" in line else 1 if "mono" in line else None})
        return out
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,height,channels", "-of", "json", str(f)],
                       capture_output=True, text=True, timeout=30)
    return json.loads(r.stdout)["streams"]


def test_one_connection_for_every_variant(real, tmp_path):
    cl, bbc = real

    async def run():
        b_plex, b_jf, b_tv = bytearray(), bytearray(), bytearray()
        s_plex, q_plex = await manager.join(bbc, "Plex · 10.0.0.1", "aac", "eng")
        t = [_drain(q_plex, b_plex)]
        s_jf, q_jf = await manager.join(bbc, "Jellyfin · 10.0.0.2")
        t.append(_drain(q_jf, b_jf))
        s_tv, q_tv = await manager.join(bbc, "Phone · 10.0.0.3", "720")
        t.append(_drain(q_tv, b_tv))
        base = manager.sessions[manager._key(bbc)]
        assert s_jf is base and s_plex.parent is base and s_tv.parent is base
        rows = manager.info()
        assert len(rows) == 1 and manager.in_use(base.source_id) == 1 and rows[0]["transcodes"] == 1
        assert rows[0]["viewers"] == ["Jellyfin · 10.0.0.2", "Phone · 10.0.0.3", "Plex · 10.0.0.1"]
        assert "720p" in rows[0]["mode"] and "AAC audio" in rows[0]["mode"]
        plex, tv = await _wait_for(b_plex, 400_000), await _wait_for(b_tv, 400_000)
        procs = [s_plex.proc, s_tv.proc]
        for task in t:
            task.cancel()
        for s, q in ((s_plex, q_plex), (s_jf, q_jf), (s_tv, q_tv)):
            manager.leave(s, q)
        for _ in range(100):
            if not manager.sessions and all(p.returncode is not None for p in procs):
                break
            await asyncio.sleep(0.1)
        return plex, tv, procs
    plex, tv, procs = cl.portal.call(run)
    assert not manager.sessions and all(p.returncode is not None for p in procs)     # no ffmpeg left behind
    a = {s["codec_name"]: s for s in _probe(tmp_path, plex)}
    assert a["h264"]["height"] == 1080 and a["aac"]["channels"] == 2
    v = {s["codec_name"]: s for s in _probe(tmp_path, tv)}
    assert v["h264"]["height"] == 720 and "aac" in v
    for _ in range(50):
        with db.conn() as c:
            rows = c.execute("SELECT viewers FROM watch_log WHERE channel_id=?", (bbc,)).fetchall()
        if rows:
            break
        time.sleep(0.1)
    assert len(rows) == 1 and rows[0]["viewers"] == "Jellyfin, Phone, Plex"


def test_transcode_limit(real, monkeypatch):
    cl, bbc = real
    monkeypatch.setattr(config, "MAX_TRANSCODES", 1)

    async def run():
        s1, q1 = await manager.join(bbc, "a", "720")
        s1b, q1b = await manager.join(bbc, "b", "720")             # same variant: shared, not a second transcode
        assert s1b is s1 and manager.transcodes() == 1
        with pytest.raises(NoStream, match="all 1 transcodes"):
            await manager.join(bbc, "c", "480")
        s2, q2 = await manager.join(bbc, "d", "aac")               # audio only never counts
        for s, q in ((s1, q1), (s1b, q1b), (s2, q2)):
            manager.leave(s, q)
        for _ in range(100):
            if not manager.sessions and s1.proc.returncode is not None and s2.proc.returncode is not None:
                break
            await asyncio.sleep(0.1)
    cl.portal.call(run)
    monkeypatch.setattr(config, "MAX_TRANSCODES", 0)

    async def off():
        with pytest.raises(NoStream, match="switched off"):
            await manager.join(bbc, "e", "480")
        for _ in range(50):
            if not manager.sessions:
                break
            await asyncio.sleep(0.1)
    cl.portal.call(off)
    assert not manager.sessions


def test_server_setting_and_stream(real, tmp_path):
    cl, bbc = real
    cl.post("/profiles/add", data={"name": "Tablet", "kind": "generic"})
    with db.conn() as c:
        p = dict(c.execute("SELECT * FROM profiles ORDER BY id DESC").fetchone())
    assert "Transcode to 720p" in cl.get(f"/profiles/{p['id']}").text
    cl.post(f"/profiles/{p['id']}", data={"name": "Tablet", "kind": "generic", "transcode": "480", "all_groups": "1"})
    cl.post(f"/profiles/{p['id']}", data={"name": "Tablet", "kind": "generic", "transcode": "999", "all_groups": "1"})
    with db.conn() as c:
        assert c.execute("SELECT transcode FROM profiles WHERE id=?", (p["id"],)).fetchone()[0] == ""
    cl.post(f"/profiles/{p['id']}", data={"name": "Tablet", "kind": "generic", "transcode": "480", "all_groups": "1"})
    data = b""
    with cl.stream("GET", f"/s/{p['token']}/{bbc}.ts") as r:
        assert r.status_code == 200
        for chunk in r.iter_bytes():
            data += chunk
            if len(data) > 300_000:
                break
    v = {s["codec_name"]: s for s in _probe(tmp_path, data)}
    assert v["h264"]["height"] == 480
    assert "Transcodes at once" in cl.get("/settings").text and 'name="ENCODER"' in cl.get("/settings").text


def test_encoder_args():
    a = transcode.variant_args("720", 1, enc="vaapi")
    assert a[a.index("-vaapi_device") + 1] == config.VAAPI_DEVICE and "h264_vaapi" in a and "0:a:1?" in a
    assert "hwupload" in a[a.index("-vf") + 1]
    n = transcode.variant_args("480", 0, enc="nvenc")
    assert "h264_nvenc" in n and "min(480,ih)" in n[n.index("-vf") + 1]
    assert transcode.variant_args("aac", 0)[transcode.variant_args("aac", 0).index("-c:v") + 1] == "copy"
    assert "cpu" in transcode.found()
    c = transcode.variant_args("1080", 0, enc="cpu")
    assert c.count("-threads") == 2 and c.index("-threads") < c.index("-i") < len(c) - c[::-1].index("-threads")


def test_variant_survives_stream_change(data, guide_file, monkeypatch, ts_file, tmp_path):
    """When the channel moves to another stream (reconnect, fail-over), its PIDs and size can change: every
    variant must start a fresh ffmpeg on the new stream and keep its viewers."""
    other = tmp_path / "other.ts"
    subprocess.run([config.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000", "-t", "3", "-c:v", "libx264",
                    "-preset", "ultrafast", "-g", "25", "-c:a", "mp2", "-mpegts_start_pid", "0x300",
                    "-mpegts_pmt_start_pid", "0x1100", "-f", "mpegts", str(other)], check=True, timeout=120)
    second = other.read_bytes()
    monkeypatch.setattr(config, "LINGER", 0.1)
    calls = []

    async def once(blob, loops):
        for _ in range(loops):
            for i in range(0, len(blob), 188 * 350):
                yield blob[i:i + 188 * 350]
                await asyncio.sleep(0.01)

    def up(req):
        if req.url.path.endswith("/live/2.ts"):
            calls.append(1)
            blob, loops = (ts_file, 1) if len(calls) == 1 else (second, 50)
            return httpx.Response(200, content=once(blob, loops), headers={"content-type": "video/mp2t"})
        return httpx.Response(502)
    manager.transport = httpx.MockTransport(up)
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('t','m3u',?)", (str(FIX / "sample.m3u"),)).lastrowid
    catalog.refresh_source(sid)
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1 WHERE name='BBC One'")
        bbc = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
    try:
        with TestClient(main.app) as cl:
            async def run():
                buf = bytearray()
                s, q = await manager.join(bbc, "Plex · 1", "aac")
                t = _drain(q, buf)
                for _ in range(300):
                    if len(calls) >= 2 and s.restarts >= 1 and len(buf) > s.restart_at + 300_000:
                        break
                    await asyncio.sleep(0.1)
                assert len(calls) >= 2 and not s.done, (len(calls), s.done, s.failed)
                after = bytes(buf[s.restart_at:])
                t.cancel()
                manager.leave(s, q)
                for _ in range(100):
                    if not manager.sessions:
                        break
                    await asyncio.sleep(0.1)
                return after
            after = cl.portal.call(run)
    finally:
        manager.transport = None
    v = {x["codec_name"]: x for x in _probe(tmp_path, after)}
    assert v["h264"]["height"] == 720 and v["aac"]["channels"] == 2


def test_broken_encoder_falls_back_to_cpu(monkeypatch):
    monkeypatch.setattr(transcode, "_works", {})
    monkeypatch.setattr(transcode, "_found", {"cpu", "vaapi"})
    monkeypatch.setattr(config, "ENCODER", "vaapi")
    monkeypatch.setattr(config, "VAAPI_DEVICE", "/dev/nonexistent-render")
    ok, why = transcode.works("vaapi")
    assert not ok and why
    assert transcode.encoder() == "cpu" and "libx264" in transcode.variant_args("720", 0)
    assert transcode.works("cpu") == (True, "")
