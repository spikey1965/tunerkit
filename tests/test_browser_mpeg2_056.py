"""0.5.6: ordinary (SD) aerial channels are MPEG-2, which no browser shows: Tunerkit's own player converts them."""
import asyncio
import subprocess

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import FIX
from tunerkit import catalog, config, db, main
from tunerkit.proxy import NoStream, manager, video_type


def _ts(path, codec, *more):
    subprocess.run([config.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=720x576:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4", "-c:v", codec, *more,
                    "-g", "12", "-c:a", "mp2", "-f", "mpegts", str(path)], check=True, timeout=120)
    return path.read_bytes()


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("ts")
    return {"mpeg2": _ts(d / "a.ts", "mpeg2video", "-b:v", "3M"), "h264": _ts(d / "b.ts", "libx264", "-preset", "ultrafast")}


@pytest.fixture()
def tv(data, monkeypatch, clips):
    monkeypatch.setattr(config, "LINGER", 0.1)
    now = {"clip": clips["mpeg2"]}

    async def endless():
        while True:
            for i in range(0, len(now["clip"]), 188 * 100):
                yield now["clip"][i:i + 188 * 100]
                await asyncio.sleep(0.01)
    manager.transport = httpx.MockTransport(lambda r: httpx.Response(200, content=endless(), headers={"content-type": "video/mp2t"}))
    with db.conn() as c:
        sid = c.execute("INSERT INTO sources(name, kind, url) VALUES('t','m3u',?)", (str(FIX / "sample.m3u"),)).lastrowid
    catalog.refresh_source(sid)
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled=1 WHERE name='BBC One'")
        cid = c.execute("SELECT id FROM channels WHERE name='BBC One'").fetchone()[0]
    with TestClient(main.app) as cl:
        yield cl, cid, now
    manager.transport = None


def _codec(tmp_path, data):
    f = tmp_path / "out.mp4"
    f.write_bytes(data)
    r = subprocess.run([config.FFMPEG, "-hide_banner", "-i", str(f)], capture_output=True, text=True, timeout=30).stderr
    return next(line for line in r.splitlines() if "Video:" in line)


def _watch(cl, cid, want=250_000):
    async def go():
        s, q = await manager.join(cid, "browser test")
        gen, out = await manager.browser_mp4(s, q), bytearray()
        busy = 0
        async for d in gen:
            out += d
            busy = max(busy, manager.transcodes())
            if len(out) > want:
                break
        await gen.aclose()
        return bytes(out), busy
    return cl.portal.call(go)


def test_the_format_is_read_from_the_stream(clips):
    assert video_type(clips["mpeg2"][:40000]) == 2 and video_type(clips["h264"][:40000]) == 0x1b
    assert video_type(b"\0" * 5000) is None and video_type(b"") is None
    assert video_type(b"x" * 77 + clips["mpeg2"][:40000]) == 2                 # starting part way through a packet


def test_mpeg2_is_converted(tv, tmp_path):
    cl, cid, now = tv
    data, busy = _watch(cl, cid)
    line = _codec(tmp_path, data)
    assert "h264" in line and "720x576" in line and busy == 1, line


def test_h264_isnt_converted(tv, tmp_path, clips):
    cl, cid, now = tv
    now["clip"] = clips["h264"]
    data, busy = _watch(cl, cid)
    assert "h264" in _codec(tmp_path, data) and busy == 0


def test_the_limit_counts_and_frees(tv, monkeypatch):
    cl, cid, now = tv
    monkeypatch.setattr(config, "MAX_TRANSCODES", 0)
    with pytest.raises(NoStream, match="converted for a browser"):
        _watch(cl, cid)
    monkeypatch.setattr(config, "MAX_TRANSCODES", 1)
    for _ in range(4):                                                          # each one gives its place back at once
        assert _watch(cl, cid, 60_000)[1] == 1


def test_a_full_uk_postcode_is_cut_to_what_plex_knows():
    from tunerkit.lineups import area
    assert [area("gbr", x) for x in ("SW1A 1AA", "sw1a1aa", "M1 1AE", "de13 0aa", "SW1A", "B33", "")] == \
        ["SW1A", "SW1A", "M1", "DE13", "SW1A", "B33", ""]
    assert area("can", "M5V 3L9") == "M5V 3L9" and area("usa", "10001") == "10001"


def test_an_hdhomeruns_second_local_name_is_replaced():
    from tunerkit.parsers import m3u
    go = lambda url, src: m3u.reachable([{"url": url}], src)[0]["url"]
    assert go("http://hdhr-1234abcd.local:5004/auto/v1", "http://hdhomerun.local/lineup.m3u") == "http://hdhomerun.local:5004/auto/v1"
    assert go("http://hdhr-1234ABCD.local:5004/auto/v1", "http://192.168.1.20/lineup.m3u") == "http://192.168.1.20:5004/auto/v1"
    for same in ("http://192.168.1.20:5004/auto/v1", "http://tv.example/hdhr-1234abcd.local:5004/x"):
        assert go(same, "http://hdhomerun.local/lineup.m3u") == same
    assert go("http://hdhr-1234abcd.local:5004/auto/v1", "/config/list.m3u") == "http://hdhr-1234abcd.local:5004/auto/v1"
