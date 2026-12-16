"""Passwords, sessions, login throttling."""
import base64
import hashlib
import hmac
import re
import secrets
import threading
import unicodedata
import time

from .web import HTTPError

COOKIE = "seance_session"
# a session expires after this many days WITHOUT use (each use pushes the date back): a browser after a month,
# the Noxa apps (TV, phone, computer) after a year, so a device in daily use never has to sign in again
SESSION_DAYS = 30
APP_SESSION_DAYS = 365
APP_AGENTS = ("NoxaApp/", "NexisApp/", "Electron/")  # TV and phone apps; the desktop app is Electron


def session_days(req):
    ua = req.headers.get("User-Agent") or ""
    return APP_SESSION_DAYS if any(a in ua for a in APP_AGENTS) else SESSION_DAYS
SCRYPT = dict(n=2 ** 14, r=8, p=1)


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=32, **SCRYPT)
    return "scrypt${n}${r}${p}${s}${h}".format(
        s=base64.b64encode(salt).decode(), h=base64.b64encode(digest).decode(), **SCRYPT)


def verify_password(password, stored):
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        calc = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt),
                              n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(calc, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


# A fixed hash so that unknown usernames take as long as wrong passwords.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


USERNAME = re.compile(r"^[\w.-]{2,32}$")  # lettres (accents compris), chiffres, . _ -
USERNAME_RULE = "Identifiant : 2 à 32 caractères (lettres, accents compris, chiffres, . _ -)"


def normalize_username(name):
    """Single form of a username ("é" typed as one or two characters depending on the keyboard)."""
    return unicodedata.normalize("NFC", str(name or "")).strip()


def find_user(db, username):
    """Account by username, ignoring case, accents included ("Léa" = "LÉA")."""
    username = normalize_username(username)
    if not username:
        return None
    user = db.one("SELECT * FROM users WHERE username=?", (username,))
    if user or username.isascii():
        return user
    key = username.casefold()
    return next((u for u in db.all("SELECT * FROM users") if u["username"].casefold() == key), None)


def check_credentials(db, username, password):
    user = find_user(db, username)
    if not user:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, user["password_hash"]) or user["disabled"]:
        return None
    return user


def validate_password(password):
    if not isinstance(password, str) or len(password) < 8:
        raise HTTPError(400, "Le mot de passe doit faire au moins 8 caractères")
    if len(password) > 256:
        raise HTTPError(400, "Mot de passe trop long")


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(db, req, user_id, secure, name=None, via=None, days=None):
    """New session, sent as a cookie. -> the token (apps that do not keep cookies send it as a Bearer header)."""
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    days = days or session_days(req)
    db.run("INSERT INTO sessions(token_hash,user_id,created_at,expires_at,last_seen,user_agent,ip,name,via) "
           "VALUES(?,?,?,?,?,?,?,?,?)",
           (_token_hash(token), user_id, now, now + days * 86400, now,
            (req.headers.get("User-Agent") or "")[:200], req.client_ip, (name or "")[:60] or None, via))
    req.set_cookies.append(_cookie(token, days * 86400, secure))
    return token


def _cookie(value, max_age, secure):
    c = f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"
    return c + "; Secure" if secure else c


def clear_session(db, req, secure):
    token = req.cookies.get(COOKIE)
    if req.session_hash or token:  # session of the request (cookie or header), otherwise the cookie's
        db.run("DELETE FROM sessions WHERE token_hash=?", (req.session_hash or _token_hash(token),))
    req.set_cookies.append(_cookie("", 0, secure))


TOKEN_RE = re.compile(r"^(nxk_)?[A-Za-z0-9_-]{43}$")


def bearer(req):
    """Noxa token given in a header (apps, scripts, Home Assistant): "Authorization: Bearer ..." or "X-Api-Key".
    Anything else in Authorization (basic auth or the token of a proxy in front of Noxa) is not Noxa's: ignored."""
    h = (req.headers.get("Authorization") or "").strip()
    token = h[7:].strip() if h[:7].lower() == "bearer " else (req.headers.get("X-Api-Key") or "").strip()
    return token if TOKEN_RE.match(token) else ""


def load_user(db, req, secure=False):
    header = bearer(req)
    if header.startswith(API_KEY_PREFIX):
        user = _api_key_user(db, req, header)
    elif header:
        user = _session_user(db, req, header)
    else:
        user = None
    if user:
        req.header_auth = True  # not sent by a browser on its own: no CSRF risk
        return user
    # a Noxa token that is not valid (any more): refused, the cookie is not looked at
    return None if header else _session_user(db, req, req.cookies.get(COOKIE), secure)


def _session_user(db, req, token, secure=None):
    if not token or len(token) > 100:
        return None
    h = _token_hash(token)
    now = int(time.time())
    row = db.one("SELECT u.*, s.last_seen AS s_last_seen FROM sessions s JOIN users u ON u.id=s.user_id "
                 "WHERE s.token_hash=? AND s.expires_at>?", (h, now))
    if not row or row["disabled"]:
        return None
    if now - row["s_last_seen"] > 300:
        # in use: the expiry moves back (at most every 5 minutes), and so does the cookie's
        days = session_days(req)
        db.run("UPDATE sessions SET last_seen=?, expires_at=MAX(expires_at, ?) WHERE token_hash=?",
               (now, now + days * 86400, h))
        if secure is not None:  # (a token sent in a header has no cookie)
            req.set_cookies.append(_cookie(token, days * 86400, secure))
    req.session_hash = h
    return _public(row, "s_last_seen")


def _public(row, *extra):
    for k in ("password_hash", "totp_secret", "totp_pending", "totp_recovery", *extra):
        row.pop(k, None)  # secrets: never kept in the request
    return row


# ------------------------------------------------------------ API keys
API_KEY_PREFIX = "nxk_"
# what an API key cannot do: the account's security (password, two-factor, PIN, keys, devices, profiles) stays
# in the hands of a person signed in
API_KEY_DENIED = re.compile(r"^/api/(me/(password|2fa|pin|apikeys|sessions|family)|link/[^/]+/(approve|deny)|logout"
                            r"|profiles/\d+/switch|admin/users)")  # admin/users: passwords, PINs and 2FA of every account


MAX_API_KEYS = 50


def new_api_key(db, user_id, name):
    """-> (id, key). The key is shown once: only its hash is stored."""
    if db.scalar("SELECT COUNT(*) FROM api_keys WHERE user_id=?", (user_id,)) >= MAX_API_KEYS:
        raise HTTPError(400, "50 clés au plus : supprimez celles qui ne servent plus")
    key = API_KEY_PREFIX + secrets.token_urlsafe(32)
    kid = db.run("INSERT INTO api_keys(user_id,name,token_hash,hint,created_at) VALUES(?,?,?,?,?)",
                 (user_id, (name or "")[:60] or "API", _token_hash(key), key[-4:], int(time.time()))).lastrowid
    return kid, key


def _api_key_user(db, req, key):
    h = _token_hash(key)
    row = db.one("SELECT u.*, k.id AS k_id, k.last_used AS k_last_used FROM api_keys k JOIN users u ON u.id=k.user_id "
                 "WHERE k.token_hash=?", (h,))
    if not row or row["disabled"]:
        return None
    now = int(time.time())
    if now - (row["k_last_used"] or 0) > 300:
        db.run("UPDATE api_keys SET last_used=?, last_ip=? WHERE id=?", (now, req.client_ip, row["k_id"]))
    req.api_key = row["k_id"]
    return _public(row, "k_id", "k_last_used")


class Throttle:
    """Counts failed logins per IP and per username in a sliding window."""

    def __init__(self, limit=8, window=600):
        self.limit = limit
        self.window = window
        self.fails = {}
        self.lock = threading.Lock()

    def _recent(self, key, now):
        lst = [t for t in self.fails.get(key, []) if now - t < self.window]
        self.fails[key] = lst
        return lst

    def check(self, *keys):
        now = time.time()
        with self.lock:
            for k in keys:
                if len(self._recent(k, now)) >= self.limit:
                    raise HTTPError(429, "Trop de tentatives. Réessayez dans quelques minutes.")

    def fail(self, *keys):
        now = time.time()
        with self.lock:
            for k in keys:
                self._recent(k, now).append(now)
            if len(self.fails) > 10000:
                self.fails = {k: v for k, v in self.fails.items() if v and now - v[-1] < self.window}

    def reset(self, *keys):
        with self.lock:
            for k in keys:
                self.fails.pop(k, None)
