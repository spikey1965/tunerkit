"""Stream proxy. One upstream connection per channel, shared by every viewer of it (saves provider slots),
with ordered fail-over across the channel's streams and per-source connection limits.

The channel's session keeps the stream as it is. Servers that want it changed (AAC audio, or a smaller video)
get a variant session fed from it by its own ffmpeg (transcode.py), shared by everyone wanting the same variant,
so however many servers, languages and qualities are watching, the provider sees one connection."""
import asyncio
import json
import logging
import time

import httpx

from . import audio, catalog, config, db, transcode
from .redact import redact

log = logging.getLogger("tunerkit.proxy")
CHUNK = 64 * 1024
QUEUE_MAX = 512          # chunks buffered per viewer (~32 MB) before a stalled viewer is dropped
MAX_SHORT_RUNS = 5       # give up after this many reconnects that each lasted under SHORT_RUN seconds
SHORT_RUN = 10
VARIANT_BUFFER = 64 * 2**20   # bytes of the channel's stream a variant's ffmpeg may fall behind before it is stopped
NEW_STREAM = object()         # put on variants' queues when the channel moves to another stream


class NoStream(Exception):
    pass


class _Failed(Exception):
    pass


def _candidates(channel_id):
    with db.conn() as c:
        return [dict(r) for r in c.execute(
            """SELECT s.id, s.name, s.url, s.headers, s.source_id, src.name AS source_name, src.max_streams,
                      src.enabled AS source_enabled, src.username, src.password, src.info AS source_info, src.last_refresh AS source_refreshed, ch.remux, ch.name AS channel_name
                      , s.audio_langs
               FROM channel_streams cs JOIN streams s ON s.id=cs.stream_id JOIN sources src ON src.id=s.source_id
               JOIN channels ch ON ch.id=cs.channel_id
               WHERE cs.channel_id=? ORDER BY cs.priority, s.id""", (channel_id,))]


def video_type(buf):
    """The video stream type in an MPEG-TS buffer's programme table (1 and 2 = MPEG-1/2, 0x1b = H.264, 0x24 = HEVC), or None
    if the table hasn't arrived yet. 0 = the table is there but has no video."""
    n = len(buf)
    o = next((i for i in range(min(188, n)) if i + 376 < n and buf[i] == buf[i + 188] == buf[i + 376] == 0x47), None)
    if o is None:
        return None
    pmts, seen = set(), False
    for _ in range(2):                                  # the first pass finds the table's PID, the second reads it
        for i in range(o, n - 187, 188):
            if buf[i] != 0x47 or not buf[i + 1] & 0x40 or not buf[i + 3] & 0x10:
                continue
            pid = (buf[i + 1] & 0x1f) << 8 | buf[i + 2]
            if pid != 0 and pid not in pmts:
                continue
            q = i + 4 + (buf[i + 4] + 1 if buf[i + 3] & 0x20 else 0)
            if q >= i + 187:
                continue
            q += buf[q] + 1
            if q + 12 > i + 188:
                continue
            end = min(q + 3 + ((buf[q + 1] & 0x0f) << 8 | buf[q + 2]) - 4, i + 188)
            if pid == 0 and buf[q] == 0:
                for k in range(q + 8, end - 3, 4):
                    if buf[k] << 8 | buf[k + 1]:        # programme 0 is the network table
                        pmts.add((buf[k + 2] & 0x1f) << 8 | buf[k + 3])
            elif pid and buf[q] == 2:
                seen = True
                k = q + 12 + ((buf[q + 10] & 0x0f) << 8 | buf[q + 11])
                while k + 5 <= end:
                    if buf[k] in (0x01, 0x02, 0x10, 0x1b, 0x24):
                        return buf[k]
                    k += 5 + ((buf[k + 3] & 0x0f) << 8 | buf[k + 4])
    return 0 if seen else None


def browser_args(a, convert=False):
    """Per-viewer ffmpeg for the browser: shared MPEG-TS in, fragmented MP4 out, audio track `a` as AAC stereo
    (the shared stream keeps every track and its original audio). convert: re-encode the picture to H.264 too."""
    if convert:
        args = transcode.variant_args("1080", a)        # never makes it bigger: a 576-line channel stays 576
        return args[:-2] + ["mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000", "pipe:1"]
    return [config.FFMPEG, "-hide_banner", "-nostats", "-loglevel", "level+info", "-fflags", "+genpts+discardcorrupt",
            "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0?", "-map", f"0:a:{int(a)}?",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
            "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000", "pipe:1"]


def upstream_args(url, hdrs, hls):
    """ffmpeg reading the provider and copying it as is (every audio track; variants pick from them).
    HLS keeps ffmpeg's own choice of the best video and audio."""
    args = [config.FFMPEG, "-hide_banner", "-nostats", "-loglevel", "level+info", "-nostdin"]
    if url.lower().startswith(("http://", "https://")):
        args += ["-user_agent", hdrs.get("user_agent") or config.USER_AGENT]
        if hdrs.get("referrer"):
            args += ["-headers", f"Referer: {hdrs['referrer']}\r\n"]
        args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
    if hls:
        # FAST/ad-inserted playlists use segment URLs without a .ts extension; ffmpeg 7.1+ refuses them by default
        args += ["-extension_picky", "0"]
    args += ["-i", url]
    if hls:
        # HLS master playlists carry every quality: let ffmpeg pick the best video + audio, not all of them
        args += ["-sn", "-dn"]
    else:
        args += ["-map", "0:v?", "-map", "0:a?"]   # keep every audio language of a single programme
    return args + ["-c", "copy", "-f", "mpegts", "pipe:1"]


class _Stderr:
    """Reads ffmpeg's stderr (-loglevel level+info): keeps the last problems for error messages, and the
    input description until the output starts, for the audio languages."""

    def __init__(self):
        self.err = bytearray()
        self.info = []
        self.tracks = None

    def feed(self, line):
        text = line.decode(errors="replace").rstrip()
        if text.startswith(("[error]", "[fatal]", "[panic]", "[warning]")) or "] [error]" in text or "] [fatal]" in text:
            self.err.extend((text.split("] ", 1)[-1] if text.startswith("[") else text).encode() + b"\n")
            del self.err[:-2000]
        elif self.tracks is None:
            if "Output #0" in text or "Stream mapping" in text:
                self.tracks = audio.parse_dump("\n".join(self.info))
            elif len(self.info) < 200:
                self.info.append(text)

    def last_error(self):
        lines = self.err.decode(errors="replace").strip().splitlines()
        return lines[-1][:200] if lines else "no data"


def _save_langs(stream_id, tracks):
    with db.conn() as c:
        c.execute("UPDATE streams SET audio_langs=? WHERE id=?", (audio.store(tracks), stream_id))


def _mark(stream_id, ok):
    with db.conn() as c:
        if ok:
            c.execute("UPDATE streams SET fails=0, last_ok=? WHERE id=?", (int(time.time()), stream_id))
        else:
            c.execute("UPDATE streams SET fails=fails+1, last_fail=? WHERE id=?", (int(time.time()), stream_id))


WATCH_KEEP_DAYS = 90


def viewer_kind(label):
    """'UK · 192.168.1.20' -> 'UK', 'browser 192.168.1.30' -> 'browser', 'recording' -> 'recording'."""
    label = label or ""
    if "·" in label:
        return label.split("·", 1)[0].strip()
    return label.split(" ", 1)[0] if label.startswith("browser") else label


def log_watch(channel_id, channel_name, source_name, viewers, start, stop, nbytes):
    try:
        with db.conn() as c:
            c.execute("""INSERT INTO watch_log(channel_id, channel_name, source_name, viewers, start, stop, bytes)
                         VALUES(?,?,?,?,?,?,?)""",
                      (channel_id, channel_name, source_name, ", ".join(sorted({viewer_kind(v) for v in viewers})),
                       int(start), int(stop), int(nbytes)))
            c.execute("DELETE FROM watch_log WHERE start<?", (int(time.time()) - WATCH_KEEP_DAYS * 86400,))
    except Exception:
        log.exception("watch history")


class Session:
    def __init__(self, channel_id, variant="", lang="", parent=None):
        self.channel_id = channel_id
        self.variant = variant           # "" = the stream as it is; else a transcode.VARIANTS name made from parent
        self.lang = lang                 # preferred audio language when only one track is kept (variants)
        self.parent = parent             # the channel's session a variant reads from
        self.pq = None                   # a variant's queue on its parent (unbounded; pq_bytes is its limit)
        self.pq_bytes = 0
        self.variant_qs = {}             # on a channel's session: variant queue -> variant session
        self.proc = None                 # a variant's ffmpeg
        self.restarts = 0                # a variant's ffmpeg restarts (the channel moved to another stream)
        self.restart_at = 0              # self.bytes when it last restarted
        self.key = Manager._key(channel_id, variant, lang)
        self.tracks = []                 # audio languages of the stream now playing (audio.parse_dump)
        self.stream_id = None
        self.channel_name = ""
        self.clients = {}            # queue -> viewer label
        self.seen = set()            # every viewer label that joined (for the watch history)
        self.source_id = None
        self.source_name = ""
        self.stream_name = ""
        self.mode = ""
        self.started = time.time()
        self.bytes = 0
        self.event = asyncio.Event()  # set once streaming started or every stream failed
        self.failed = None
        self.done = False
        self.task = None
        self.linger = None


class Manager:
    def __init__(self):
        self.sessions = {}
        self.client = None
        self.transport = None        # tests inject an httpx transport
        self.browser_procs = set()   # ffmpegs converting MPEG-2 for a browser; they count as transcodes
        self._lock = asyncio.Lock()

    async def start(self):
        self.client = httpx.AsyncClient(
            transport=self.transport, follow_redirects=True,
            timeout=httpx.Timeout(connect=10, read=30, write=10, pool=10),
            headers={"User-Agent": config.USER_AGENT})

    async def stop(self):
        for s in list(self.sessions.values()):
            if s.task:
                s.task.cancel()
        if self.client:
            await self.client.aclose()

    def in_use(self, source_id, besides=None):
        from .vod import usage            # films and episodes being played use the same connections
        return usage.count(source_id) + sum(1 for s in self.sessions.values()
                                            if s is not besides and not s.done and s.source_id == source_id)

    def _variants(self, s):
        return [v for v in s.variant_qs.values() if not v.done]

    def viewers(self, s):
        """Everyone watching a channel: on its own stream, and on every variant made from it."""
        own = [label for q, label in s.clients.items() if q not in s.variant_qs]
        return sorted(own + [label for v in self._variants(s) for label in v.clients.values()])

    def info(self):
        """One row per channel being fetched (provider connections), whatever variants are made from it."""
        now = time.time()
        out = []
        for s in self.sessions.values():
            if s.done or s.parent is not None:
                continue
            vs = self._variants(s)
            mode = " + ".join([s.mode] + [transcode.label(v.variant) + (f" ({v.lang})" if v.lang else "")
                                          for v in vs if v.mode]) if s.mode else s.mode
            out.append({"channel_id": s.channel_id, "channel": s.channel_name, "source": s.source_name,
                        "stream": s.stream_name, "mode": mode, "viewers": self.viewers(s),
                        "seconds": int(now - s.started), "mbytes": round(s.bytes / 1e6, 1),
                        "kbps": int(s.bytes * 8 / 1000 / max(1, now - s.started)),
                        "transcodes": sum(1 for v in vs if v.variant in transcode.PRESETS)})
        return out

    def transcodes(self):
        return (sum(1 for s in self.sessions.values() if not s.done and s.variant in transcode.PRESETS)
                + sum(1 for p in self.browser_procs if p.returncode is None))

    @staticmethod
    def _key(channel_id, variant="", lang=""):
        variant = variant if variant in transcode.VARIANTS else ""
        return (channel_id, variant, lang if variant else "")

    # ------------------------------------------------------------ viewers

    def _session(self, channel_id):
        """The channel's own session, started if needed (call with the lock held)."""
        key = self._key(channel_id)
        s = self.sessions.get(key)
        if s is None or s.done:
            s = Session(channel_id)
            self.sessions[key] = s
            s.task = asyncio.create_task(self._run(s))
        if s.linger:
            s.linger.cancel()
            s.linger = None
        return s

    async def join(self, channel_id, label, variant="", lang=""):
        """Watch a channel: as it is (variant ""), or as a transcode.VARIANTS variant."""
        key = self._key(channel_id, variant, lang)
        variant = key[1]
        async with self._lock:
            live = self.sessions.get(key)
            if (variant in transcode.PRESETS and (live is None or live.done)
                    and self.transcodes() >= config.MAX_TRANSCODES):      # checked before opening the provider
                raise NoStream("transcoding is switched off in Settings" if config.MAX_TRANSCODES <= 0 else
                               f"all {config.MAX_TRANSCODES} transcodes are in use")
            base = self._session(channel_id)
            if not variant:
                s = base
            else:
                s = self.sessions.get(key)
                if s is None or s.done:
                    s = Session(channel_id, variant, key[2], parent=base)
                    s.pq = asyncio.Queue()
                    base.clients[s.pq] = f"{transcode.label(variant)} for {channel_id}"
                    base.variant_qs[s.pq] = s
                    self.sessions[key] = s
                    s.task = asyncio.create_task(self._run_variant(s))
                if s.linger:
                    s.linger.cancel()
                    s.linger = None
                base.seen.add(label)                 # the watch history is kept per provider connection
            q = asyncio.Queue(QUEUE_MAX)
            s.clients[q] = label
            s.seen.add(label)
        try:
            await asyncio.wait_for(s.event.wait(), timeout=max(30, config.FIRST_BYTE_TIMEOUT * 4) + (40 if variant else 0))
        except asyncio.TimeoutError:
            self.leave(s, q)
            raise NoStream("no stream started in time")
        if s.failed:
            self.leave(s, q)
            raise NoStream(s.failed)
        return s, q

    async def feed(self, s, q):
        try:
            while True:
                chunk = await q.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            self.leave(s, q)

    async def browser_mp4(self, s, q, track=None, lang=""):
        """Start a per-viewer ffmpeg that repackages the shared MPEG-TS into fragmented MP4 for a <video> tag.
        The session keeps every audio track; this viewer gets `track` (an index), else its language's track,
        else the first, converted to AAC stereo. Returns the async generator to stream; raises NoStream if ffmpeg
        can't start."""
        a = track if track is not None and 0 <= track < 32 else audio.pick(s.tracks, lang)
        # Browsers can't show MPEG-2, which ordinary (SD) Freeview and many aerial channels use: look before passing it on
        first, kind, until = bytearray(), None, time.monotonic() + 4
        ended = False
        while kind is None and len(first) < 2_000_000 and time.monotonic() < until:
            try:
                chunk = await asyncio.wait_for(q.get(), max(0.1, until - time.monotonic()))
            except asyncio.TimeoutError:
                break
            except asyncio.CancelledError:
                self.leave(s, q)
                raise
            if chunk is None:
                ended = True
                break
            first += chunk
            kind = video_type(first)
        convert = kind in (0x01, 0x02)
        if convert and self.transcodes() >= config.MAX_TRANSCODES:
            self.leave(s, q)
            raise NoStream("this channel has to be converted for a browser, and " + (
                "transcoding is switched off in Settings" if config.MAX_TRANSCODES <= 0 else
                f"all {config.MAX_TRANSCODES} transcodes are in use"))
        try:
            args = await asyncio.to_thread(browser_args, a, convert)
            proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
                                                        stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE)
        except BaseException as e:
            self.leave(s, q)
            if isinstance(e, (FileNotFoundError, PermissionError)):
                raise NoStream("ffmpeg is not installed")
            raise
        if convert:
            self.browser_procs = {p for p in self.browser_procs if p.returncode is None} | {proc}

        async def writer():
            try:
                if first:
                    proc.stdin.write(bytes(first))
                    first.clear()
                    await proc.stdin.drain()
                while not ended:
                    chunk = await q.get()
                    if chunk is None:
                        break
                    proc.stdin.write(chunk)
                    await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        se = _Stderr()

        async def drain():
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                se.feed(line)
                if se.tracks is not None and se.tracks != s.tracks:
                    s.tracks = se.tracks
                    if s.stream_id:
                        await asyncio.to_thread(_save_langs, s.stream_id, se.tracks)

        async def gen():
            w = asyncio.create_task(writer())
            d = asyncio.create_task(drain())
            try:
                while True:
                    data = await proc.stdout.read(CHUNK)
                    if not data:
                        break
                    yield data
            finally:
                # no awaits here: a disconnect cancels every await in this block, so release first, reap later
                self.leave(s, q)
                w.cancel()
                d.cancel()
                self.browser_procs.discard(proc)        # its place is free at once: the viewer may just be changing channel
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                asyncio.get_running_loop().create_task(proc.wait())
        return gen()

    def leave(self, s, q):
        if q is not None:
            s.clients.pop(q, None)
        if not s.clients and not s.done and s.linger is None:
            s.linger = asyncio.get_running_loop().call_later(config.LINGER, self._close_if_idle, s)

    def _close_if_idle(self, s):
        s.linger = None
        if not s.clients and s.task and not s.task.done():
            s.task.cancel()

    def _send(self, s, chunk):
        s.bytes += len(chunk)
        for q in list(s.clients):
            v = s.variant_qs.get(q)
            if v is not None:
                if v.pq_bytes + len(chunk) <= VARIANT_BUFFER:
                    v.pq_bytes += len(chunk)
                    q.put_nowait(chunk)
                    continue
                log.warning("%s: the %s fell %d MB behind the stream, so its %d viewer(s) were stopped%s",
                            s.channel_name, transcode.label(v.variant), VARIANT_BUFFER // 2**20, len(v.clients),
                            " (if this keeps happening: a lower quality, a graphics chip, or fewer transcodes)"
                            if v.variant in transcode.PRESETS else "")
            else:
                try:
                    q.put_nowait(chunk)
                    continue
                except asyncio.QueueFull:
                    log.info("dropping a stalled viewer of %s", s.channel_name)
            self._end(q)
            self.leave(s, q)      # starts the idle timer if that was the last viewer

    def _new_stream(self, s):
        """The channel starts sending from a (possibly different) stream: variants restart their ffmpeg on it."""
        for q in s.variant_qs:
            q.put_nowait(NEW_STREAM)

    @staticmethod
    def _end(q):
        while True:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                break
        q.put_nowait(None)

    # ------------------------------------------------------------ upstream

    async def _run(self, s):
        short_runs = 0
        try:
            while True:
                cands = await asyncio.to_thread(_candidates, s.channel_id)
                if cands:
                    s.channel_name = cands[0]["channel_name"]
                reasons = []
                delivered = 0
                for st in cands:
                    if not st["source_enabled"]:
                        reasons.append(f"{st['source_name']}: source switched off")
                        continue
                    if catalog.expired(st["source_info"], st["source_refreshed"]):
                        reasons.append(f"{st['source_name']}: the account has expired")
                        continue
                    if st["max_streams"] and self.in_use(st["source_id"], besides=s) >= st["max_streams"]:
                        from . import downloads          # a film download gives way to someone watching
                        if not (await downloads.give_way(st["source_id"])
                                and self.in_use(st["source_id"], besides=s) < st["max_streams"]):
                            reasons.append(f"{st['source_name']}: all {st['max_streams']} connections in use")
                            continue
                    s.source_id, s.source_name, s.stream_name = st["source_id"], st["source_name"], st["name"]
                    s.stream_id, s.tracks = st["id"], audio.load(st["audio_langs"])
                    t0 = time.time()
                    try:
                        delivered = await self._pump(s, st)
                    except _Failed as e:
                        reasons.append(f"{st['name']}: {redact(str(e), {st['username'], st['password']})}")
                        await asyncio.to_thread(_mark, st["id"], False)
                        s.source_id = None
                        continue
                    # it played and then ended: go round again (best stream first), unless it keeps dying quickly
                    short_runs = short_runs + 1 if time.time() - t0 < SHORT_RUN else 0
                    break
                if not delivered:
                    raise NoStream("; ".join(reasons) or "channel has no streams")
                if short_runs >= MAX_SHORT_RUNS:
                    raise NoStream("stream keeps dropping")
                log.info("%s: upstream ended, reconnecting", s.channel_name)
        except asyncio.CancelledError:
            pass
        except NoStream as e:
            s.failed = str(e)
            log.warning("channel %s: %s", s.channel_name or s.channel_id, e)
        except Exception as e:  # never leave viewers hanging
            s.failed = "proxy error: " + redact(f"{type(e).__name__}: {e}")
            log.warning("channel %s: %s", s.channel_id, s.failed)
        finally:
            s.done = True
            s.event.set()
            for q in list(s.clients):
                self._end(q)
            if self.sessions.get(s.key) is s:
                del self.sessions[s.key]
            if s.bytes:
                asyncio.get_running_loop().run_in_executor(
                    None, log_watch, s.channel_id, s.channel_name, s.source_name, sorted(s.seen), s.started, time.time(), s.bytes)

    async def _pump(self, s, st):
        """Stream one upstream into the session. Raises _Failed if nothing arrived; returns bytes sent otherwise."""
        hdrs = json.loads(st["headers"]) if st["headers"] else {}
        url = st["url"]
        hls = url.split("?")[0].lower().endswith(".m3u8")
        if st["remux"] or hls:
            return await self._pump_ffmpeg(s, st, url, hdrs, hls)
        req_headers = {}
        if hdrs.get("user_agent"):
            req_headers["User-Agent"] = hdrs["user_agent"]
        if hdrs.get("referrer"):
            req_headers["Referer"] = hdrs["referrer"]
        try:
            resp = await self.client.send(self.client.build_request("GET", url, headers=req_headers), stream=True)
        except httpx.HTTPError as e:
            raise _Failed(type(e).__name__)
        sent = 0
        try:
            if resp.status_code >= 400:
                raise _Failed(f"HTTP {resp.status_code}")
            if "mpegurl" in resp.headers.get("content-type", "").lower():
                await resp.aclose()
                return await self._pump_ffmpeg(s, st, url, hdrs, True)
            it = resp.aiter_raw(CHUNK)
            try:
                first = await asyncio.wait_for(anext(it), config.FIRST_BYTE_TIMEOUT)
            except (StopAsyncIteration, asyncio.TimeoutError, httpx.HTTPError) as e:
                raise _Failed("no data" if not isinstance(e, httpx.HTTPError) else type(e).__name__)
            s.mode = "direct"
            await asyncio.to_thread(_mark, st["id"], True)
            self._new_stream(s)
            s.event.set()
            self._send(s, first)
            sent = len(first)
            try:
                async for chunk in it:
                    self._send(s, chunk)
                    sent += len(chunk)
            except httpx.HTTPError as e:
                log.info("%s: upstream error %s", s.channel_name, type(e).__name__)
            return sent
        finally:
            await resp.aclose()

    async def _pump_ffmpeg(self, s, st, url, hdrs, hls=False):
        args = upstream_args(url, hdrs, hls)
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError:
            raise _Failed("ffmpeg is not installed")
        se = _Stderr()

        async def drain():
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                se.feed(line)
                if se.tracks is not None and not hls and se.tracks != s.tracks and st["id"] == s.stream_id:
                    s.tracks = se.tracks            # used from the next tune on; this one keeps its track
                    await asyncio.to_thread(_save_langs, st["id"], se.tracks)

        drainer = asyncio.create_task(drain())
        sent = 0
        try:
            try:
                first = await asyncio.wait_for(proc.stdout.read(CHUNK), config.FIRST_BYTE_TIMEOUT)
            except asyncio.TimeoutError:
                first = b""
            if not first:
                raise _Failed("ffmpeg: " + se.last_error())
            s.mode = "ffmpeg"
            await asyncio.to_thread(_mark, st["id"], True)
            self._new_stream(s)
            s.event.set()
            self._send(s, first)
            sent = len(first)
            while True:
                chunk = await proc.stdout.read(CHUNK)
                if not chunk:
                    break
                self._send(s, chunk)
                sent += len(chunk)
            return sent
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            drainer.cancel()


    # ------------------------------------------------------------ variants (transcode.py)

    async def _run_variant(self, s):
        """Make a variant from the parent session's stream with ffmpeg, for every viewer of that variant. When the
        channel moves to another stream (its ids, codecs or size may differ) ffmpeg is restarted on it; the
        viewers stay connected and see a jump."""
        base, tasks = s.parent, []
        try:
            try:
                await asyncio.wait_for(base.event.wait(), timeout=max(30, config.FIRST_BYTE_TIMEOUT * 4))
            except asyncio.TimeoutError:
                raise NoStream("no stream started in time")
            if base.failed:
                raise NoStream(base.failed)
            while True:
                restart = await self._variant_pass(s, base, tasks)
                if not restart:
                    break
                s.restarts += 1
                s.restart_at = s.bytes
                log.info("%s: %s restarted on the new stream", base.channel_name, transcode.label(s.variant))
            if base.failed:
                s.failed = base.failed
        except asyncio.CancelledError:
            pass
        except NoStream as e:
            s.failed = str(e)
            log.warning("channel %s: %s", base.channel_name or s.channel_id, e)
        except Exception as e:
            s.failed = "proxy error: " + redact(f"{type(e).__name__}: {e}")
            log.warning("channel %s: %s", s.channel_id, s.failed)
        finally:
            s.done = True
            s.event.set()
            for q in list(s.clients):
                self._end(q)
            if self.sessions.get(s.key) is s:
                del self.sessions[s.key]
            base.variant_qs.pop(s.pq, None)
            self.leave(base, s.pq)                   # the channel lingers, then closes, if no one else watches
            for t in tasks:
                t.cancel()
            self._reap(s.proc)

    @staticmethod
    def _reap(proc):
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            asyncio.get_running_loop().create_task(proc.wait())

    async def _variant_pass(self, s, base, tasks):
        """One ffmpeg run of a variant. Returns True if the channel moved to a new stream (run again)."""
        track = audio.pick(base.tracks, s.lang)
        args = await asyncio.to_thread(transcode.variant_args, s.variant, track)   # may test the encoder once
        try:
            proc = await asyncio.create_subprocess_exec(*args,
                                                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE)
        except (FileNotFoundError, PermissionError):
            raise NoStream("ffmpeg is not installed")
        s.proc = proc
        se = _Stderr()
        moved = asyncio.Event()

        async def writer():
            written = 0
            try:
                while True:
                    item = await s.pq.get()
                    if item is None:
                        break
                    if item is NEW_STREAM:
                        if written:
                            moved.set()
                            break
                        continue                    # nothing sent to this ffmpeg yet: carry on with it
                    s.pq_bytes -= len(item)
                    proc.stdin.write(item)
                    written += len(item)
                    await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        async def drain():
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                se.feed(line)
                if se.tracks is not None and se.tracks != base.tracks and not base.mode.startswith("ffmpeg"):
                    base.tracks = se.tracks          # learnt here when the stream is passed straight through
                    if base.stream_id:
                        await asyncio.to_thread(_save_langs, base.stream_id, se.tracks)

        for t in tasks:
            t.cancel()
        tasks[:] = [asyncio.create_task(writer()), asyncio.create_task(drain())]
        try:
            try:
                first = await asyncio.wait_for(proc.stdout.read(CHUNK), max(20, config.FIRST_BYTE_TIMEOUT * 2))
            except asyncio.TimeoutError:
                first = b""
            if not first:
                if moved.is_set():
                    return True
                raise NoStream(f"{transcode.label(s.variant)}: ffmpeg: " + se.last_error())
            if not s.event.is_set():
                s.channel_name, s.source_id = base.channel_name, None
                s.mode = transcode.label(s.variant)
                s.event.set()
            self._send(s, first)
            while True:
                chunk = await proc.stdout.read(CHUNK)
                if not chunk:
                    break
                self._send(s, chunk)
            if moved.is_set():
                return True
            if not base.failed and not base.done and s.clients:
                log.warning("channel %s: the %s stopped (ffmpeg: %s)", base.channel_name, transcode.label(s.variant),
                            se.last_error())
            return False
        finally:
            self._reap(proc)


manager = Manager()
