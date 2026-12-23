"""Settings read from the environment once at start-up."""
import os
from pathlib import Path

VERSION = "0.5.5"


def _flag(name, default):
    return os.environ.get(name, default).strip().lower() not in ("off", "0", "false", "no")


DATA = Path(os.environ.get("TK_DATA", "/config"))
DB_PATH = DATA / "tunerkit.db"
LISTEN = os.environ.get("TK_LISTEN", "0.0.0.0")
PORT = int(os.environ.get("TK_PORT", "8795"))
AUTH = _flag("TK_AUTH", "on")
# Address other servers use to reach Tunerkit, e.g. http://192.168.1.10:8795.
# Empty = work it out from each request (fine unless a proxy rewrites the Host header).
BASE_URL = os.environ.get("TK_BASE_URL", "").strip().rstrip("/")
EPG_DAYS = int(os.environ.get("TK_EPG_DAYS", "7"))
EPG_DEFAULT_TZ = os.environ.get("TK_EPG_DEFAULT_TZ", "UTC")
FFMPEG = os.environ.get("TK_FFMPEG", "ffmpeg")
USER_AGENT = os.environ.get("TK_USER_AGENT", f"Tunerkit/{VERSION}")
# how long a channel keeps its upstream open after the last viewer leaves (seconds)
LINGER = float(os.environ.get("TK_LINGER", "5"))
# wait this long for the first bytes from a stream before trying the next one
FIRST_BYTE_TIMEOUT = float(os.environ.get("TK_FIRST_BYTE_TIMEOUT", "15"))
TRUSTED_PROXIES = [p.strip() for p in os.environ.get("TK_TRUSTED_PROXIES", "").split(",") if p.strip()]

# recordings: a folder Plex (or any media server) watches. Empty = recording switched off.
RECORDINGS = Path(os.environ["TK_RECORDINGS"]) if os.environ.get("TK_RECORDINGS") else None
# films and series: a folder Jellyfin/Emby use as a library; Tunerkit writes .strm files there. Empty = off.
VOD_LIBRARY = Path(os.environ["TK_VOD_LIBRARY"]) if os.environ.get("TK_VOD_LIBRARY") else None
# experimental: answer HDHomeRun network discovery (UDP 65001). Needs host networking. Not documented yet.
DISCOVERY = _flag("TK_DISCOVERY", "off")
REC_BEFORE = int(os.environ.get("TK_REC_BEFORE", "60"))     # seconds to start early
REC_AFTER = int(os.environ.get("TK_REC_AFTER", "180"))      # seconds to run over
# transcoding (servers set to 1080p/720p/480p): the encoder, and how many may run at once (0 = switched off)
ENCODER = os.environ.get("TK_ENCODER", "cpu").strip().lower()
MAX_TRANSCODES = int(os.environ.get("TK_MAX_TRANSCODES", "2"))
VAAPI_DEVICE = os.environ.get("TK_VAAPI_DEVICE", "/dev/dri/renderD128")


# ---------------------------------------------------------------- settings editable on the Settings page
# The environment gives the starting value; a value saved on the Settings page (settings table, key "cfg.<NAME>")
# wins over it until it is reset. Everything here is read when it is used, so a change applies straight away.
EDITABLE = {
    # name: (kind, min, max)
    "BASE_URL": ("url", None, None),
    "EPG_DAYS": ("int", 1, 14),
    "EPG_DEFAULT_TZ": ("tz", None, None),
    "LINGER": ("float", 0, 300),
    "FIRST_BYTE_TIMEOUT": ("float", 3, 120),
    "USER_AGENT": ("text", None, None),
    "REC_BEFORE": ("int", 0, 3600),
    "REC_AFTER": ("int", 0, 7200),
    "TRUSTED_PROXIES": ("list", None, None),
    "ENCODER": ("choice", ("cpu", "vaapi", "qsv", "nvenc"), None),
    "MAX_TRANSCODES": ("int", 0, 16),
}
ENV_DEFAULTS = {name: globals()[name] for name in EDITABLE}


def parse(name, raw):
    """Turn text from the form into the setting's value, or raise ValueError with a reason a person can act on."""
    kind, lo, hi = EDITABLE[name]
    raw = (raw or "").strip()
    if kind == "choice":
        if raw.lower() not in lo:
            raise ValueError("Pick one of the choices.")
        return raw.lower()
    if kind == "url":
        raw = raw.rstrip("/")
        if raw and not (raw.startswith(("http://", "https://")) and len(raw) > 8 and " " not in raw):
            raise ValueError("The address must start with http:// or https://, like http://192.168.1.10:8795.")
        return raw
    if kind in ("int", "float"):
        try:
            v = int(raw) if kind == "int" else float(raw)
        except ValueError:
            raise ValueError("Enter a number.") from None
        if not (lo <= v <= hi):
            raise ValueError(f"Use a number from {lo} to {hi}.")
        return v
    if kind == "tz":
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(raw or "UTC")
        except Exception:
            raise ValueError("Unknown time zone. Use a name like Europe/London or UTC.") from None
        return raw or "UTC"
    if kind == "list":
        import ipaddress
        items = [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
        for p in items:
            try:
                ipaddress.ip_network(p, strict=False)
            except ValueError:
                raise ValueError(f"{p} isn't an IP address or range (like 172.16.0.0/12).") from None
        return items
    if not raw:
        raise ValueError("This can't be empty.")
    return raw[:300]


def show(name, value=None):
    """A setting's value as text for the form."""
    v = globals()[name] if value is None else value
    return ", ".join(v) if isinstance(v, list) else ("" if v is None else (f"{v:g}" if isinstance(v, float) else str(v)))


OVERRIDDEN = set()


def apply(saved):
    """Set editable settings from the saved values ({name: text}); a setting no longer saved goes back to the environment's value."""
    g = globals()
    for name in EDITABLE:
        if name in saved:
            try:
                g[name] = parse(name, saved[name])
                OVERRIDDEN.add(name)
                continue
            except ValueError:
                pass            # a bad stored value falls back to the environment's
        if name in OVERRIDDEN:
            g[name] = ENV_DEFAULTS[name]
            OVERRIDDEN.discard(name)
