"""Stream proxy. One upstream connection per channel, shared by every viewer of it (saves provider slots),
with ordered fail-over across the channel's streams and per-source connection limits."""
import asyncio
import json
import logging
import time

import httpx

from . import audio, catalog, config, db
from .redact import redact

log = logging.getLogger("tunerkit.proxy")
CHUNK = 64 * 1024
QUEUE_MAX = 512          # chunks buffered per viewer (~32 MB) before a stalled viewer is dropped
MAX_SHORT_RUNS = 5       # give up after this many reconnects that each lasted under SHORT_RUN seconds
SHORT_RUN = 10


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


def browser_args(a):
    """Per-viewer ffmpeg for the browser: shared MPEG-TS in, fragmented MP4 out, audio track `a` as AAC stereo
    (the shared stream keeps every track and its original audio)."""
    return [config.FFMPEG, "-hide_banner", "-nostats", "-loglevel", "level+info", "-fflags", "+genpts+discardcorrupt",
            "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0?", "-map", f"0:a:{int(a)}?",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
            "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000", "pipe:1"]


def upstream_args(url, hdrs, hls, audio_aac, track=0):
    """ffmpeg reading the provider: copy as is (every audio track), or for Plex-friendly audio one track as AAC.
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
    elif audio_aac:
        args += ["-map", "0:v:0?", "-map", f"0:a:{int(track)}?"]
    else:
        args += ["-map", "0:v?", "-map", "0:a?"]   # keep every audio language of a single programme
    if audio_aac:
        # video untouched; audio to plain AAC stereo, which Plex passes through instead of re-encoding
        args += ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"]
    else:
        args += ["-c", "copy"]
    return args + ["-f", "mpegts", "pipe:1"]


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
    def __init__(self, channel_id, audio_aac=False, lang=""):
        self.channel_id = channel_id
        self.audio_aac = audio_aac
        self.lang = lang                 # preferred audio language when only one track is kept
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

    def info(self):
        now = time.time()
        return [{"channel_id": s.channel_id, "channel": s.channel_name, "source": s.source_name,
                 "stream": s.stream_name, "mode": s.mode, "viewers": sorted(s.clients.values()),
                 "seconds": int(now - s.started), "mbytes": round(s.bytes / 1e6, 1),
                 "kbps": int(s.bytes * 8 / 1000 / max(1, now - s.started))}
                for s in self.sessions.values() if not s.done]

    @staticmethod
    def _key(channel_id, audio_aac, lang=""):
        return (channel_id, bool(audio_aac), lang if audio_aac else "")

    # ------------------------------------------------------------ viewers

    async def join(self, channel_id, label, audio_aac=False, lang=""):
        lang = lang if audio_aac else ""
        key = self._key(channel_id, audio_aac, lang)
        async with self._lock:
            s = self.sessions.get(key)
            if s is None or s.done:
                s = Session(channel_id, audio_aac, lang)
                self.sessions[key] = s
                s.task = asyncio.create_task(self._run(s))
            if s.linger:
                s.linger.cancel()
                s.linger = None
            q = asyncio.Queue(QUEUE_MAX)
            s.clients[q] = label
            s.seen.add(label)
        try:
            await asyncio.wait_for(s.event.wait(), timeout=max(30, config.FIRST_BYTE_TIMEOUT * 4))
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
        args = browser_args(a)
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
                                                        stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE)
        except (FileNotFoundError, PermissionError):
            self.leave(s, q)
            raise NoStream("ffmpeg is not installed")

        async def writer():
            try:
                while True:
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
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                asyncio.get_running_loop().create_task(proc.wait())
        return gen()

    def leave(self, s, q):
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
            try:
                q.put_nowait(chunk)
            except asyncio.QueueFull:
                log.info("dropping a stalled viewer of %s", s.channel_name)
                self._end(q)
                self.leave(s, q)      # starts the idle timer if that was the last viewer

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
            key = self._key(s.channel_id, s.audio_aac, s.lang)
            if self.sessions.get(key) is s:
                del self.sessions[key]
            if s.bytes:
                asyncio.get_running_loop().run_in_executor(
                    None, log_watch, s.channel_id, s.channel_name, s.source_name, sorted(s.seen), s.started, time.time(), s.bytes)

    async def _pump(self, s, st):
        """Stream one upstream into the session. Raises _Failed if nothing arrived; returns bytes sent otherwise."""
        hdrs = json.loads(st["headers"]) if st["headers"] else {}
        url = st["url"]
        hls = url.split("?")[0].lower().endswith(".m3u8")
        if st["remux"] or hls or s.audio_aac:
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
        track = audio.pick(s.tracks, s.lang) if s.audio_aac and not hls else 0
        args = upstream_args(url, hdrs, hls, s.audio_aac, track)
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
            s.mode = "ffmpeg+aac" if s.audio_aac else "ffmpeg"
            await asyncio.to_thread(_mark, st["id"], True)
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


manager = Manager()
