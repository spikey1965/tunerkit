"""HDHomeRun UDP discovery (0.4.16)."""
import asyncio
import os
import socket
import struct

from tunerkit import config, db, discovery as d


def test_device_ids():
    assert d.valid_device_id(0x5B48AE6F)            # a valid id
    assert not d.valid_device_id(0x5B48AE6E)
    for _ in range(50):
        assert d.valid_device_id(int(d.make_device_id(os.urandom(4)), 16))


def test_replies(data):
    with db.conn() as c:
        c.execute("INSERT INTO profiles(name, kind, token, device_id, tuner_count) VALUES('UK','plex','tokA','5B48AE6F',3)")
        c.execute("INSERT INTO profiles(name, kind, token, device_id) VALUES('US','plex','tokB','1AA8CA7A')")
    out = d.replies(d.request(), "http://10.0.0.5:8795")
    assert len(out) == 2
    typ, tags = d.parse(out[0])
    assert typ == d.RPY and tags[d.TAG_BASE_URL] == b"http://10.0.0.5:8795/hdhr/tokA"
    assert tags[d.TAG_LINEUP_URL].endswith(b"/lineup.json") and tags[d.TAG_TUNER_COUNT] == b"\x03"
    assert struct.unpack(">I", tags[d.TAG_DEVICE_ID])[0] == 0x5B48AE6F
    assert len(d.replies(d.request(device_id=0x1AA8CA7A), "http://x")) == 1     # asked for one device
    assert d.replies(d.request(device_type=5), "http://x") == []                 # not a tuner request
    assert d.replies(d.request(), "") == []                                      # no address to give
    bad = bytearray(d.request())
    bad[-1] ^= 1
    assert d.replies(bytes(bad), "http://x") == []                               # CRC wrong
    long_url = "http://h/" + "a" * 200                                           # two-byte TLV length
    assert d.parse(d.packet(d.RPY, d._tlv(d.TAG_BASE_URL, long_url.encode())))[1][d.TAG_BASE_URL] == long_url.encode()


def test_listener(data, monkeypatch):
    with db.conn() as c:
        c.execute("INSERT INTO profiles(name, kind, token, device_id) VALUES('UK','plex','tokA','5B48AE6F')")
    monkeypatch.setattr(config, "DISCOVERY", True)
    monkeypatch.setattr(config, "BASE_URL", "http://10.0.0.5:8795")
    monkeypatch.setattr(d, "PORT", 0)

    async def run():
        tr = await d.start()
        port = tr.get_extra_info("sockname")[1]
        cl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        cl.setblocking(False)
        cl.sendto(d.request(), ("127.0.0.1", port))
        loop = asyncio.get_running_loop()
        data = await asyncio.wait_for(loop.sock_recv(cl, 2000), 3)
        tr.close()
        cl.close()
        return d.parse(data)
    typ, tags = asyncio.run(run())
    assert typ == d.RPY and tags[d.TAG_BASE_URL].endswith(b"/hdhr/tokA")


def test_new_device_id_button(data):
    from fastapi.testclient import TestClient
    from tunerkit import main
    with db.conn() as c:
        pid = c.execute("INSERT INTO profiles(name, kind, token, device_id) VALUES('UK','plex','tokA','43DF6C11')").lastrowid
    with TestClient(main.app) as cl:
        assert "Make a new device ID" in cl.get(f"/profiles/{pid}").text
        cl.post(f"/profiles/{pid}/device-id")
        with db.conn() as c:
            dev = c.execute("SELECT device_id FROM profiles WHERE id=?", (pid,)).fetchone()[0]
        assert dev != "43DF6C11" and d.valid_device_id(int(dev, 16))
        assert "Make a new device ID" not in cl.get(f"/profiles/{pid}").text
