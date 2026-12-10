"""Connecting a device with a code, devices of the account and API keys.

A TV (or an app: Noxa Player, Home Assistant) asks for a code and shows it with a QR code. A person already signed
in opens <server>/link, types the code (or scans the QR code), sees which device asks and accepts. The device,
which asks every few seconds, then receives its connection: a session for a device ("device"), an API key for a
service ("api"). Codes live in memory: single use, 10 minutes, attempts limited.
"""
import re
import secrets
import threading
import time
import urllib.parse

from .auth import Throttle, create_session, new_api_key
from .web import HTTPError, Response

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I: read on a TV from the sofa
CODE_LEN = 8
TTL = 600           # s a code stays valid
INTERVAL = 3        # s between two questions of the device
MAX_PENDING = 500   # codes waiting at the same time on the whole server
DEVICE_DAYS = 365   # a device connected with a code stays connected for a year (it can be disconnected in Settings)
KINDS = ("device", "api")
CODE_RE = r"(?P<code>[A-Za-z0-9-]{4,16})"


def clean_code(code):
    return re.sub(r"[\s-]", "", str(code or "")).upper()


def display(code):
    return f"{code[:4]}-{code[4:]}"


class Links:
    def __init__(self):
        self.lock = threading.Lock()
        self.by_code = {}
        self.by_secret = {}

    def _purge(self, now):
        for code, e in list(self.by_code.items()):
            if e["expires"] <= now:
                self.by_code.pop(code, None)
                self.by_secret.pop(e["secret"], None)

    def start(self, name, kind, ip, agent):
        now = time.time()
        with self.lock:
            self._purge(now)
            if len(self.by_code) >= MAX_PENDING:
                raise HTTPError(503, "Trop de connexions en attente : réessayez dans quelques minutes")
            code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
            while code in self.by_code:
                code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
            e = {"code": code, "secret": secrets.token_urlsafe(32), "name": name, "kind": kind, "ip": ip,
                 "agent": agent, "created": now, "expires": now + TTL, "state": "pending", "uid": None}
            self.by_code[code] = e
            self.by_secret[e["secret"]] = e
            return dict(e)

    def find(self, code):
        """Code waiting for a decision, or None."""
        with self.lock:
            e = self.by_code.get(clean_code(code))
            if not e or e["expires"] <= time.time() or e["state"] != "pending":
                return None
            return dict(e)

    def decide(self, code, uid, approve):
        with self.lock:
            e = self.by_code.get(clean_code(code))
            if not e or e["expires"] <= time.time() or e["state"] != "pending":
                return False
            e["state"], e["uid"] = ("approved" if approve else "denied"), uid
            return True

    def poll(self, secret):
        """-> state of the code ("pending", "approved", "denied") and its owner; a decided code is used up."""
        with self.lock:
            e = self.by_secret.get(str(secret or ""))
            if not e or e["expires"] <= time.time():
                return None
            if e["state"] != "pending":
                self.by_secret.pop(e["secret"], None)
                self.by_code.pop(e["code"], None)
            return dict(e)


def register(app, ctx, x):
    db = ctx.db
    links = ctx.links
    starts = Throttle(limit=20, window=600)  # codes asked for by one address

    def user_view(u):
        return {"id": u["id"], "username": u["username"], "display_name": u["display_name"]}

    # ------------------------------------------------------------ the device
    @app.route("POST", "/api/link/start", auth=None)
    def link_start(req):
        b = req.json()
        kind = b.get("kind") or "device"
        if kind not in KINDS:
            raise HTTPError(400, "Type de connexion invalide")
        name = " ".join(str(b.get("name") or "").split())[:60] or ("Appareil" if kind == "device" else "Service")
        starts.check("ip:" + req.client_ip)
        starts.fail("ip:" + req.client_ip)
        e = links.start(name, kind, req.client_ip, (req.headers.get("User-Agent") or "")[:200])
        return {"code": e["code"], "display": display(e["code"]), "secret": e["secret"], "expires_in": TTL,
                "interval": INTERVAL, "path": "/link?code=" + e["code"]}

    @app.route("POST", "/api/link/poll", auth=None)
    def link_poll(req):
        e = links.poll(req.json().get("secret"))
        if not e:
            raise HTTPError(410, "Code expiré : demandez-en un nouveau")
        if e["state"] == "pending":
            return {"status": "pending", "expires_in": max(0, int(e["expires"] - time.time()))}
        user = db.one("SELECT * FROM users WHERE id=? AND disabled=0", (e["uid"],)) if e["state"] == "approved" else None
        if not user:
            return {"status": "denied"}
        if e["kind"] == "api":
            _, token = new_api_key(db, user["id"], e["name"])
        else:
            token = create_session(db, req, user["id"], ctx.cookie_secure, name=e["name"], via="code", days=DEVICE_DAYS)
        return {"status": "approved", "kind": e["kind"], "token": token, "user": user_view(user)}

    # ------------------------------------------------------------ the person who accepts
    def pending(req):
        keys = ("ip:" + req.client_ip, f"link:{req.user['id']}")
        ctx.throttle.check(*keys)
        e = links.find(req.params["code"])
        if not e:
            ctx.throttle.fail(*keys)
            raise HTTPError(404, "Code inconnu ou expiré : vérifiez le code affiché sur l'appareil")
        return e

    @app.route("GET", f"/api/link/{CODE_RE}")
    def link_info(req):
        e = pending(req)
        return {"code": e["code"], "display": display(e["code"]), "name": e["name"], "kind": e["kind"], "ip": e["ip"],
                "agent": e["agent"], "expires_in": max(0, int(e["expires"] - time.time()))}

    @app.route("POST", f"/api/link/{CODE_RE}/approve")
    def link_approve(req):
        e = pending(req)
        links.decide(e["code"], req.user["id"], True)
        return {"ok": True, "name": e["name"], "kind": e["kind"]}

    @app.route("POST", f"/api/link/{CODE_RE}/deny")
    def link_deny(req):
        e = pending(req)
        links.decide(e["code"], req.user["id"], False)
        return {"ok": True}

    @app.route("GET", "/link", auth=None)
    def link_page(req):
        """Address shown on the TV and held by its QR code: the page that validates the code."""
        code = clean_code(req.arg("code"))[:16]
        target = "/#/link" + ("/" + urllib.parse.quote(code) if re.fullmatch(r"[A-Z0-9]{4,16}", code) else "")
        return Response(b"", 302, "text/plain", {"Location": target, "Cache-Control": "no-store"})

    # ------------------------------------------------------------ devices and keys of the account
    @app.route("GET", "/api/me/devices")
    def my_devices(req):
        uid = req.user["id"]
        sessions = db.all("SELECT rowid AS id, token_hash, name, via, user_agent, ip, created_at, last_seen, expires_at "
                          "FROM sessions WHERE user_id=? AND expires_at>? ORDER BY last_seen DESC", (uid, int(time.time())))
        for s in sessions:
            s["current"] = s.pop("token_hash") == req.session_hash
        keys = db.all("SELECT id, name, hint, created_at, last_used, last_ip FROM api_keys WHERE user_id=? "
                      "ORDER BY created_at DESC", (uid,))
        return {"sessions": sessions, "api_keys": keys}

    @app.route("DELETE", r"/api/me/sessions/(?P<sid>\d{1,12})")
    def my_session_delete(req):
        n = db.run("DELETE FROM sessions WHERE rowid=? AND user_id=?", (int(req.params["sid"]), req.user["id"])).rowcount
        if not n:
            raise HTTPError(404, "Appareil introuvable")
        return {"ok": True}

    @app.route("POST", "/api/me/apikeys")
    def my_key_create(req):
        name = " ".join(str(req.json().get("name") or "").split())[:60]
        if not name:
            raise HTTPError(400, "Donnez un nom à la clé (par exemple : Home Assistant)")
        if db.scalar("SELECT COUNT(*) FROM api_keys WHERE user_id=?", (req.user["id"],)) >= 50:
            raise HTTPError(400, "50 clés au plus : supprimez celles qui ne servent plus")
        kid, key = new_api_key(db, req.user["id"], name)
        return {"id": kid, "name": name, "key": key}

    @app.route("DELETE", r"/api/me/apikeys/(?P<kid>\d{1,10})")
    def my_key_delete(req):
        n = db.run("DELETE FROM api_keys WHERE id=? AND user_id=?", (int(req.params["kid"]), req.user["id"])).rowcount
        if not n:
            raise HTTPError(404, "Clé introuvable")
        return {"ok": True}
