"""EXPERIMENTAL, undocumented: HDHomeRun network discovery (SiliconDust's UDP 65001 protocol).
Packets match a real HDHomeRun's, but in testing Plex ignored the replies (it never fetched discover.json),
so the docs still say to add Tunerkit by its address.
Each server profile answers as its own tuner. Off unless TK_DISCOVERY=on: it only works with host networking, and it
tells every device on the LAN the profiles' private addresses."""
import asyncio
import logging
import struct
import zlib

from . import config, db, outputs

log = logging.getLogger("tunerkit.discovery")
PORT = 65001
REQ, RPY = 0x0002, 0x0003
TAG_DEVICE_TYPE, TAG_DEVICE_ID, TAG_TUNER_COUNT = 0x01, 0x02, 0x10
TAG_LINEUP_URL, TAG_BASE_URL, TAG_DEVICE_AUTH = 0x27, 0x2A, 0x2B
TYPE_TUNER, WILDCARD = 0x00000001, 0xFFFFFFFF
_CHECK = (0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0)


def _checksum(dev):
    x = 0
    for shift in (28, 20, 12, 4):
        x ^= _CHECK[(dev >> shift) & 0xF] ^ ((dev >> (shift - 4)) & 0xF)
    return x


def valid_device_id(dev):
    """HDHomeRun device ids carry a check digit; some clients ignore tuners whose id fails it."""
    return _checksum(dev) == 0


def make_device_id(rand4):
    """A valid id from 4 random bytes: the last hex digit is set so the check comes out right."""
    dev = int.from_bytes(rand4, "big") & 0xFFFFFFF0
    return f"{dev | _checksum(dev):08X}"


def _tlv(tag, value):
    n = len(value)
    ln = bytes([n]) if n < 0x80 else bytes([(n & 0x7F) | 0x80, n >> 7])
    return bytes([tag]) + ln + value


def packet(ptype, payload):
    head = struct.pack(">HH", ptype, len(payload))
    return head + payload + struct.pack("<I", zlib.crc32(head + payload) & 0xFFFFFFFF)


def parse(data):
    """(type, {tag: value}) of a packet, or None if it's malformed or its CRC is wrong."""
    if len(data) < 8:
        return None
    ptype, ln = struct.unpack(">HH", data[:4])
    if len(data) != 4 + ln + 4 or struct.unpack("<I", data[-4:])[0] != zlib.crc32(data[:-4]) & 0xFFFFFFFF:
        return None
    tags, i, body = {}, 0, data[4:-4]
    while i < len(body):
        if i + 2 > len(body):
            return None
        tag, n = body[i], body[i + 1]
        i += 2
        if n & 0x80:
            if i >= len(body):
                return None
            n = (n & 0x7F) | (body[i] << 7)
            i += 1
        tags[tag] = body[i:i + n]
        i += n
    return ptype, tags


def request(device_type=TYPE_TUNER, device_id=WILDCARD):
    return packet(REQ, _tlv(TAG_DEVICE_TYPE, struct.pack(">I", device_type)) + _tlv(TAG_DEVICE_ID, struct.pack(">I", device_id)))


def replies(data, base):
    """Reply packets for a discovery request (one per profile that matches), or []."""
    p = parse(data)
    if not p or p[0] != REQ or not base:
        return []
    tags = p[1]
    want_type = struct.unpack(">I", tags[TAG_DEVICE_TYPE])[0] if len(tags.get(TAG_DEVICE_TYPE, b"")) == 4 else WILDCARD
    want_id = struct.unpack(">I", tags[TAG_DEVICE_ID])[0] if len(tags.get(TAG_DEVICE_ID, b"")) == 4 else WILDCARD
    if want_type not in (WILDCARD, TYPE_TUNER):
        return []
    out = []
    with db.conn() as c:
        profiles = c.execute("SELECT * FROM profiles ORDER BY id").fetchall()
    for prof in profiles:
        try:
            dev = int(prof["device_id"], 16)
        except (TypeError, ValueError):
            continue
        if want_id not in (WILDCARD, dev):
            continue
        b = outputs.hdhr_base(base, prof)
        payload = (_tlv(TAG_DEVICE_TYPE, struct.pack(">I", TYPE_TUNER)) + _tlv(TAG_DEVICE_ID, struct.pack(">I", dev))
                   + _tlv(TAG_TUNER_COUNT, bytes([max(1, min(255, int(prof["tuner_count"] or 2)))]))
                   + _tlv(TAG_BASE_URL, b.encode()) + _tlv(TAG_LINEUP_URL, f"{b}/lineup.json".encode())
                   + _tlv(TAG_DEVICE_AUTH, b"tunerkit"))
        out.append(packet(RPY, payload))
    return out


class _Proto(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if len(data) > 1500:
            return
        try:
            base = config.BASE_URL
            for pkt in replies(data, base):
                self.transport.sendto(pkt, addr)
        except Exception:
            log.exception("discovery")


async def start():
    """Listen on UDP 65001. Returns the transport (close it to stop), or None."""
    if not config.DISCOVERY:
        return None
    if not config.BASE_URL:
        log.warning("TK_DISCOVERY is on but TK_BASE_URL is empty: discovery needs the address servers should use")
        return None
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("0.0.0.0", PORT))
    except OSError as e:
        sock.close()
        log.warning("discovery: can't listen on UDP %d (%s); is another HDHomeRun app using it?", PORT, e.strerror)
        return None
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(_Proto, sock=sock)
    log.info("answering HDHomeRun discovery on UDP %d", PORT)
    return transport
