"""ffmpeg settings for what a server gets from a channel's shared stream.

The provider stream is opened once per channel and kept as it is (every track). A server that needs something
else gets a "variant" made from that copy by its own ffmpeg, shared by everyone wanting the same variant:
  aac             video untouched, one audio track as AAC stereo (Plex-friendly audio)
  1080, 720, 480  video re-encoded to H.264 at most that tall, audio as AAC stereo
Re-encoding uses the CPU (libx264) or, if chosen in Settings and present, a graphics chip:
  vaapi  Intel / AMD through /dev/dri       qsv  Intel Quick Sync       nvenc  NVIDIA
"""
import logging
import subprocess

from . import config

log = logging.getLogger("tunerkit.transcode")

# name: (max height, video bitrate)
PRESETS = {"1080": (1080, 6000), "720": (720, 3000), "480": (480, 1200)}
VARIANTS = ("aac",) + tuple(PRESETS)
ENCODERS = {"cpu": "libx264", "vaapi": "h264_vaapi", "qsv": "h264_qsv", "nvenc": "h264_nvenc"}
ENCODER_NAMES = {"cpu": "CPU (works everywhere)", "vaapi": "Intel or AMD graphics (VAAPI)",
                 "qsv": "Intel Quick Sync", "nvenc": "NVIDIA (NVENC)"}
THREADS = 2
_found = None


def found():
    """The H.264 encoders this ffmpeg has, as keys of ENCODERS (asked once)."""
    global _found
    if _found is None:
        try:
            out = subprocess.run([config.FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True,
                                 timeout=15).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        names = {line.split()[1] for line in out.splitlines() if len(line.split()) > 1}
        _found = {k for k, enc in ENCODERS.items() if enc in names}
    return _found


_works = {}


def works(enc):
    """(ok, reason): whether a graphics encoder really works here. ffmpeg can include one whose device isn't
    passed in to the container; this makes a 2-second test picture once and remembers the answer."""
    if enc == "cpu":
        return True, ""
    if enc not in found():
        return False, f"this ffmpeg has no {ENCODERS[enc]}"
    if enc not in _works:
        args = variant_args("480", 0, enc=enc)
        i = args.index("-f")                       # replace the stdin input with a generated test picture
        args[i:args.index("pipe:0") + 1] = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=2",
                                            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        args = [a for a in args if a not in ("0:v:0?", "0:a:0?")]
        while "-map" in args:
            args.remove("-map")
        args[args.index("pipe:1")] = "-"
        args[args.index("mpegts")] = "null"
        args.insert(args.index("-c:a"), "-shortest")
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=30)
            err = [l for l in r.stderr.splitlines() if "[error]" in l or "[fatal]" in l]
            _works[enc] = (r.returncode == 0, (err[-1].split("] ", 1)[-1] if err else f"exit {r.returncode}")[:160])
        except (OSError, subprocess.TimeoutExpired) as e:
            _works[enc] = (False, type(e).__name__)
        if not _works[enc][0]:
            log.warning("%s doesn't work here (%s); transcoding uses the CPU", ENCODERS[enc], _works[enc][1])
    return _works[enc]


def encoder():
    """The encoder to use: the one chosen in Settings if it works here, else the CPU."""
    want = config.ENCODER if config.ENCODER in ENCODERS else "cpu"
    return want if works(want)[0] else "cpu"


def label(variant):
    return "AAC audio" if variant == "aac" else f"{variant}p"


def variant_args(variant, track=0, enc=None):
    """ffmpeg reading the shared MPEG-TS on stdin and writing the variant as MPEG-TS on stdout."""
    args = [config.FFMPEG, "-hide_banner", "-nostats", "-loglevel", "level+info"]
    enc = enc or ("cpu" if variant == "aac" else encoder())
    if variant in PRESETS:
        # 2 decoder and 2 encoder threads: measured on a Ryzen 7 5700G, a 1080i channel to 1080p runs 4.4x faster
        # than live using ~0.8 of a core and ~280 MB; automatic threads used up to 770 MB for no gain at live pace
        args += ["-threads", str(THREADS)]
        if enc == "vaapi":
            args += ["-vaapi_device", config.VAAPI_DEVICE]
        elif enc == "qsv":
            args += ["-init_hw_device", "qsv=hw", "-filter_hw_device", "hw"]
    args += ["-fflags", "+genpts+discardcorrupt", "-f", "mpegts", "-i", "pipe:0",
             "-map", "0:v:0?", "-map", f"0:a:{int(track)}?"]
    if variant in PRESETS:
        h, kbps = PRESETS[variant]
        # deinterlace only frames marked interlaced (UK/EU broadcast is often 1080i/576i); never upscale
        vf = f"yadif=deint=interlaced,scale=-2:'min({h},ih)'"
        if enc in ("vaapi", "qsv"):
            vf += ",format=nv12,hwupload" + ("=extra_hw_frames=64" if enc == "qsv" else "")
        else:
            vf += ",format=yuv420p"
        args += ["-vf", vf, "-c:v", ENCODERS[enc]]
        if enc == "cpu":
            args += ["-threads", str(THREADS), "-preset", "veryfast", "-profile:v", "high"]
        elif enc == "nvenc":
            args += ["-preset", "p4", "-forced-idr", "1"]
        elif enc == "qsv":
            args += ["-preset", "veryfast"]
        args += ["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k",
                 "-force_key_frames", "expr:gte(t,n_forced*2)"]       # a keyframe every 2 s: quick to start
    else:
        args += ["-c:v", "copy"]
    args += ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000", "-f", "mpegts", "pipe:1"]
    return args
