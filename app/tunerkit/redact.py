"""Keep provider credentials out of anything stored, shown or logged (people paste logs into bug reports)."""
import re
from urllib.parse import quote, urlsplit, urlunsplit

from . import db

_URL = re.compile(r"(?i)\b(?:https?|rtmps?|rtsp|udp)://[^\s\"'<>]+")


def known_secrets():
    """Every username/password saved on a source."""
    out = set()
    try:
        with db.conn() as c:
            for r in c.execute("SELECT username, password FROM sources"):
                out.update(v for v in (r["username"], r["password"]) if v)
    except Exception:
        pass
    return out


def redact(text, secrets=None):
    """Drop query strings and user:pass@ from URLs, then blank any known username/password."""
    if not text:
        return text
    text = str(text)

    def fix(m):
        try:
            p = urlsplit(m.group(0))
            host = p.hostname or ""
            if p.port:
                host += f":{p.port}"
        except ValueError:
            return "<url>"
        return urlunsplit((p.scheme, host, p.path, "…" if p.query else "", ""))

    text = _URL.sub(fix, text)
    for s in sorted(known_secrets() if secrets is None else secrets, key=len, reverse=True):
        if s and len(s) >= 3:
            for form in {s, quote(s, safe="")}:
                text = text.replace(form, "***")
    return text
