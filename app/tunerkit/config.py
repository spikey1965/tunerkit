"""Settings read from the environment once at start-up."""
import os
from pathlib import Path

VERSION = "0.1.0"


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
REC_BEFORE = int(os.environ.get("TK_REC_BEFORE", "60"))     # seconds to start early
REC_AFTER = int(os.environ.get("TK_REC_AFTER", "180"))      # seconds to run over
