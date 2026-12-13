"""Built-in login: accounts (admin or viewer), PBKDF2 hashes, server-side sessions, lock-out after repeated failures,
and a separate app password per account for Xtream apps (TiviMate, IPTV Smarters...)."""
import hashlib
import hmac
import ipaddress
import re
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


ROLES = ("admin", "viewer")
NAME_RE = re.compile(r"^[A-Za-z0-9._@-]{3,40}$")   # it goes into Xtream URLs, so no spaces or slashes


def set_password(username, password):
    """First run: create the admin. Afterwards: change this account's password and sign it out everywhere."""
    salt = secrets.token_hex(16)
    h = _hash(password, salt, ITERATIONS)
    with db.conn() as c:
        if c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            c.execute("UPDATE users SET salt=?, hash=?, iterations=? WHERE username=?", (salt, h, ITERATIONS, username))
            c.execute("DELETE FROM sessions WHERE username=?", (username,))
        elif c.execute("SELECT 1 FROM users").fetchone() is None:
            c.execute("INSERT INTO users(username, salt, hash, iterations, role, created) VALUES(?,?,?,?, 'admin', ?)",
                      (username, salt, h, ITERATIONS, int(time.time())))
        else:
            raise ValueError("no such account")


def check_name(username):
    if not NAME_RE.match(username or ""):
        raise ValueError("Usernames are 3 to 40 letters, numbers, dots, dashes, @ or _ (no spaces).")


def add_user(username, password, role="viewer", profile_id=None, vod=True):
    check_name(username)
    if role not in ROLES:
        raise ValueError("Pick admin or viewer.")
    if len(password) < 10:
        raise ValueError("Use a password of 10 or more characters.")
    salt = secrets.token_hex(16)
    with db.conn() as c:
        if c.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone():
            raise ValueError(f"There's already an account called {username}.")
        c.execute("""INSERT INTO users(username, salt, hash, iterations, role, profile_id, vod, created)
                     VALUES(?,?,?,?,?,?,?,?)""",
                  (username, salt, _hash(password, salt, ITERATIONS), ITERATIONS, role, profile_id, 1 if vod else 0,
                   int(time.time())))


def _admins(c):
    return c.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0]


def update_user(username, role, profile_id, vod):
    if role not in ROLES:
        raise ValueError("Pick admin or viewer.")
    with db.conn() as c:
        u = c.execute("SELECT role FROM users WHERE username=?", (username,)).fetchone()
        if not u:
            raise ValueError("no such account")
        if u["role"] == "admin" and role != "admin" and _admins(c) <= 1:
            raise ValueError("Keep at least one admin account.")
        c.execute("UPDATE users SET role=?, profile_id=?, vod=? WHERE username=?",
                  (role, profile_id, 1 if vod else 0, username))
        if role != u["role"]:
            c.execute("DELETE FROM sessions WHERE username=?", (username,))   # sign in again with the new rights


def delete_user(username):
    with db.conn() as c:
        u = c.execute("SELECT role FROM users WHERE username=?", (username,)).fetchone()
        if not u:
            raise ValueError("no such account")
        if u["role"] == "admin" and _admins(c) <= 1:
            raise ValueError("Keep at least one admin account.")
        c.execute("DELETE FROM sessions WHERE username=?", (username,))
        c.execute("DELETE FROM favourites WHERE username=?", (username,))
        c.execute("DELETE FROM users WHERE username=?", (username,))


def users():
    with db.conn() as c:
        return [dict(r) for r in c.execute("""SELECT username, role, profile_id, vod, created, app_hash != '' AS has_app
                                              FROM users ORDER BY role, username COLLATE NOCASE""")]


def user(username):
    if not username:
        return None
    with db.conn() as c:
        r = c.execute("SELECT username, role, profile_id, vod, app_hash != '' AS has_app FROM users WHERE username=?",
                      (username,)).fetchone()
    return dict(r) if r else None


def _app_hash(p):
    return hashlib.sha256(p.encode()).hexdigest()   # a random 20-character password: a fast hash is enough


def new_app_password(username):
    """A fresh Xtream app password for this account (shown once). The old one stops working."""
    p = secrets.token_urlsafe(15)
    with db.conn() as c:
        if not c.execute("UPDATE users SET app_hash=? WHERE username=?", (_app_hash(p), username)).rowcount:
            raise ValueError("no such account")
    return p


def clear_app_password(username):
    with db.conn() as c:
        c.execute("UPDATE users SET app_hash='' WHERE username=?", (username,))


def _fail(c, ip, now, f):
    count = (f["count"] if f and f["until"] == 0 else 0) + 1
    until = now + LOCK_SECONDS if count >= MAX_FAILS else 0
    c.execute("INSERT INTO login_fail(ip, count, until) VALUES(?,?,?) ON CONFLICT(ip) DO UPDATE SET count=?, until=?",
              (ip, 0 if until else count, until, 0 if until else count, until))


def check_app(username, password, ip):
    """Xtream sign-in with the app password (never the web password). Returns the account, or raises ValueError.
    Wrong tries count towards the same lock-out as the login page."""
    now = int(time.time())
    with db.conn() as c:
        f = c.execute("SELECT count, until FROM login_fail WHERE ip=?", (ip,)).fetchone()
        if f and f["until"] > now:
            raise ValueError("locked")
        u = c.execute("SELECT username, role, profile_id, vod, app_hash FROM users WHERE username=?", (username,)).fetchone()
        ok = bool(u and u["app_hash"] and password and hmac.compare_digest(u["app_hash"], _app_hash(password)))
        if not ok:
            _fail(c, ip, now, f)
        elif f:
            c.execute("DELETE FROM login_fail WHERE ip=?", (ip,))
    if not ok:
        raise ValueError("wrong")
    return {k: u[k] for k in ("username", "role", "profile_id", "vod")}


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
            _fail(c, ip, now, f)
    if not ok:  # raised outside the transaction so the failure is saved
        raise ValueError("Wrong username or password.")
    with db.conn() as c:
        c.execute("DELETE FROM login_fail WHERE ip=?", (ip,))
        c.execute("DELETE FROM sessions WHERE expires<?", (now,))
        token = secrets.token_urlsafe(32)
        c.execute("INSERT INTO sessions(token, username, expires) VALUES(?,?,?)", (token, username, now + SESSION_DAYS * 86400))
    return token


def session_user(token):
    """The signed-in account for a session cookie: {username, role, profile_id, vod}, or None."""
    if not token:
        return None
    with db.conn() as c:
        r = c.execute("""SELECT u.username, u.role, u.profile_id, u.vod FROM sessions s JOIN users u ON u.username=s.username
                         WHERE s.token=? AND s.expires>?""", (token, int(time.time()))).fetchone()
    return dict(r) if r else None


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
