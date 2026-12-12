"""Built-in login: one admin account, PBKDF2 hashes, server-side sessions, lock-out after repeated failures."""
import hashlib
import hmac
import ipaddress
import secrets
import time

from . import config, db

ITERATIONS = 310_000
SESSION_DAYS = 30
MAX_FAILS = 5
LOCK_SECONDS = 300
COOKIE = "tk_session"


def _hash(password, salt, iterations):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), iterations).hex()


def has_user():
    with db.conn() as c:
        return c.execute("SELECT 1 FROM users").fetchone() is not None


def set_password(username, password):
    salt = secrets.token_hex(16)
    with db.conn() as c:
        c.execute("DELETE FROM users")
        c.execute("DELETE FROM sessions")
        c.execute("INSERT INTO users(username, salt, hash, iterations) VALUES(?,?,?,?)",
                  (username, salt, _hash(password, salt, ITERATIONS), ITERATIONS))


def check(username, password, ip):
    """Returns a new session token, or raises ValueError with the reason."""
    now = int(time.time())
    with db.conn() as c:
        f = c.execute("SELECT count, until FROM login_fail WHERE ip=?", (ip,)).fetchone()
        if f and f["until"] > now:
            raise ValueError(f"Too many wrong tries. Wait {f['until'] - now} seconds.")
        u = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        ok = u is not None and hmac.compare_digest(u["hash"], _hash(password, u["salt"], u["iterations"]))
        if not ok:
            count = (f["count"] if f and f["until"] == 0 else 0) + 1
            until = now + LOCK_SECONDS if count >= MAX_FAILS else 0
            c.execute("INSERT INTO login_fail(ip, count, until) VALUES(?,?,?) ON CONFLICT(ip) DO UPDATE SET count=?, until=?",
                      (ip, 0 if until else count, until, 0 if until else count, until))
    if not ok:  # raised outside the transaction so the failure is saved
        raise ValueError("Wrong username or password.")
    with db.conn() as c:
        c.execute("DELETE FROM login_fail WHERE ip=?", (ip,))
        c.execute("DELETE FROM sessions WHERE expires<?", (now,))
        token = secrets.token_urlsafe(32)
        c.execute("INSERT INTO sessions(token, username, expires) VALUES(?,?,?)", (token, username, now + SESSION_DAYS * 86400))
    return token


def session_user(token):
    if not token:
        return None
    with db.conn() as c:
        r = c.execute("SELECT username FROM sessions WHERE token=? AND expires>?", (token, int(time.time()))).fetchone()
    return r["username"] if r else None


def logout(token):
    with db.conn() as c:
        c.execute("DELETE FROM sessions WHERE token=?", (token,))


def client_ip(request):
    """Peer address; X-Forwarded-For is only believed when the peer is a trusted proxy."""
    peer = request.client.host if request.client else ""
    fwd = request.headers.get("x-forwarded-for")
    if fwd and config.TRUSTED_PROXIES:
        try:
            addr = ipaddress.ip_address(peer)
            if any(addr in ipaddress.ip_network(n, strict=False) for n in config.TRUSTED_PROXIES):
                return fwd.split(",")[0].strip()
        except ValueError:
            pass
    return peer
