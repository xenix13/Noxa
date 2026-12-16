"""Accounts: setup, sign-in, preferences, profiles ("Who's watching?") and PIN code."""
import base64
import json
import logging
import os
import re
import subprocess
import tempfile
import time

from .. import __version__ as VERSION, i18n, media, twofa, update
from ..auth import (USERNAME, USERNAME_RULE, SESSION_DAYS, check_credentials, clear_session, create_session, hash_password,
                    normalize_username, validate_password, verify_password)
from ..catalog import HEX, validate_prefs
from ..web import HTTPError, Response


log = logging.getLogger("noxa.account")
AVATAR_MAX = 500 * 1024


def avatar_url(u):
    ver = u.get("avatar_ver") if hasattr(u, "get") else None
    return f"/api/users/{u['id']}/avatar?v={ver}" if ver else None


def register(app, ctx, x):
    db = ctx.db
    # tools of the shared catalogue (noxa/catalog.py)
    allowed_set, get_prefs, libraries_all = x.allowed_set, x.get_prefs, x.libraries_all

    # ---------------------------------------------------------- public / auth
    @app.route("GET", "/api/status", auth=None)
    def status(req):
        return {"setup": db.scalar("SELECT COUNT(*) FROM users") == 0,
                "libraries": db.scalar("SELECT COUNT(*) FROM libraries"),
                "ffmpeg": media.available(), "version": VERSION,
                "language": i18n.default_language(db), "languages": i18n.LANGUAGES}

    @app.route("GET", "/tv", auth=None)
    def tv_app(req):
        """Short address to type in the TV's Downloader app: redirects to the latest published APK."""
        try:
            owner, repo, _ = update.read_source()
        except update.UpdateError:
            owner, repo = "xenix13", "Noxa"
        return Response(b"", 302, "text/plain",
                        {"Location": f"https://github.com/{owner}/{repo}/releases/latest/download/noxa-tv.apk",
                         "Cache-Control": "no-store"})

    @app.route("POST", "/api/setup", auth="setup")
    def setup(req):
        if db.scalar("SELECT COUNT(*) FROM users"):
            raise HTTPError(409, "Déjà configuré")
        b = req.json()
        username = normalize_username(b.get("username"))
        if not USERNAME.match(username):
            raise HTTPError(400, USERNAME_RULE)
        validate_password(b.get("password"))
        lang = i18n.valid(b.get("language"))
        with db.tx():
            if db.scalar("SELECT COUNT(*) FROM users"):
                raise HTTPError(409, "Déjà configuré")
            if lang:  # language chosen at setup: the server's, so that of the accounts to come
                db.set_setting("default_language", lang)
                i18n.set_server_default(lang)
            uid = db.run("INSERT INTO users(username,display_name,password_hash,is_admin,created_at) "
                         "VALUES(?,?,?,1,?)", (username, (b.get("display_name") or username)[:50],
                                               hash_password(b["password"]), int(time.time()))).lastrowid
        ctx.setup_code = None
        try:
            os.remove(os.path.join(ctx.data_dir, "setup-code.txt"))
        except OSError:
            pass
        create_session(db, req, uid, ctx.cookie_secure)
        return {"ok": True}

    @app.route("POST", "/api/login", auth=None)
    def login(req):
        b = req.json()
        username = str(b.get("username") or "").strip()[:64]
        password = str(b.get("password") or "")[:256]
        keys = ("ip:" + req.client_ip, "u:" + normalize_username(username).casefold())
        ctx.throttle.check(*keys)
        user = check_credentials(db, username, password)
        if not user:
            ctx.throttle.fail(*keys)
            raise HTTPError(401, "Identifiant ou mot de passe incorrect")
        ctx.throttle.reset(keys[1])
        if user.get("totp_enabled"):
            # right password: the authenticator app code is still asked for
            return {"two_factor": True, "ticket": tickets.create(user["id"])}
        create_session(db, req, user["id"], ctx.cookie_secure, name=device_name(b))
        return {"ok": True}

    def device_name(b):
        """Name an app gives itself at sign-in (TV model...): shown in Settings -> Devices."""
        return " ".join(str(b.get("device_name") or "").split())[:60] or None

    tickets = twofa.Tickets()

    @app.route("POST", "/api/login/2fa", auth=None)
    def login_second_factor(req):
        b = req.json()
        ticket = str(b.get("ticket") or "")[:64]
        uid = tickets.peek(ticket)
        if not uid:
            raise HTTPError(401, "Délai dépassé : saisissez à nouveau votre mot de passe")
        keys = ("ip:" + req.client_ip, f"2fa:{uid}")
        ctx.throttle.check(*keys)
        user = db.one("SELECT * FROM users WHERE id=? AND disabled=0", (uid,))
        how = twofa.verify_second_factor(db, user, b.get("code")) if user and user["totp_enabled"] else None
        if not how:
            ctx.throttle.fail(*keys)
            tickets.failed(ticket)
            raise HTTPError(401, "Code incorrect")
        tickets.consume(ticket)
        ctx.throttle.reset(keys[1])
        create_session(db, req, uid, ctx.cookie_secure, name=device_name(b))
        left = twofa.recovery_left(db.scalar("SELECT totp_recovery FROM users WHERE id=?", (uid,)))
        return {"ok": True, "recovery_used": how == "recovery", "recovery_left": left}

    @app.route("POST", "/api/logout", auth=None)
    def logout(req):
        clear_session(db, req, ctx.cookie_secure)
        return {"ok": True}

    # ------------------------------------------------------------------- me
    def user_view(u):
        return {"id": u["id"], "username": u["username"], "display_name": u["display_name"],
                "is_admin": bool(u["is_admin"]), "avatar_color": u["avatar_color"],
                "managed": bool(u.get("managed")), "has_pin": bool(u.get("pin_hash")),
                "max_age": u.get("max_age"), "home": bool(u.get("home", 1)), "kids": bool(u.get("kids")),
                "avatar": avatar_url(u), "two_factor": bool(u.get("totp_enabled")),
                "language": i18n.valid(u.get("language")) or i18n.default_language(db),
                "family": bool(family_key(u)), "can_family": can_family(u)}

    # ------------------------------------------------------------ families of their own (5.0)
    # The household (home=1) is the administrator's. An account outside it can create profiles (children) of its own:
    # they form its family, shown only to it and its profiles in "Who's watching?".
    MAX_FAMILY = 10

    def can_family(u):
        return bool(u.get("uid")) and not u.get("home", 1) and not u.get("managed") and not u.get("is_admin") \
            and not u.get("family") and u.get("password_hash") != "!"

    def family_key(u):
        """uid of the account whose family u is part of (its own when it has profiles), else None."""
        if u.get("family"):
            return u["family"]
        if u.get("uid") and not u.get("home", 1) and db.one("SELECT 1 FROM users WHERE family=? AND disabled=0", (u["uid"],)):
            return u["uid"]
        return None

    def family_rows(key):
        return db.all("SELECT * FROM users WHERE (uid=? OR family=?) AND disabled=0 "
                      "ORDER BY managed, display_name COLLATE NOCASE", (key, key))

    @app.route("GET", "/api/me")
    def me(req):
        allowed = allowed_set(req.user)
        warning = None if media.available() else i18n.tr("ffmpeg n'est pas installé sur le serveur : la lecture est impossible.")
        return {"user": user_view(req.user), "prefs": get_prefs(req.user["id"]),
                "libraries": [l for l in libraries_all() if l["id"] in allowed], "warning": warning,
                "features": {"discover": bool(db.setting("tmdb_key") or ctx.fed.provider("tmdb")),
                             "requests": bool(db.setting("seerr_url") and db.setting("seerr_key") or ctx.fed.provider("seerr")),
                             "live": x.live_available(req.user),
                             "downloads": db.setting("downloads", "1") == "1",
                             "opensubtitles": ctx.opensubs.configured(),
                             "whisper": bool(req.user["is_admin"] and ctx.whisper.backend())},
                "update": ctx.update_latest if req.user["is_admin"] else None,
                # linked servers that joined this one: import their accounts? (banner for the administrators)
                "fed_pending": [{"id": p["id"], "name": p["name"]} for p in db.all(
                    "SELECT id, name FROM peers WHERE import_users IS NULL ORDER BY id")] if req.user["is_admin"] else [],
                "notifications": x.unread_notifications(req.user)}

    @app.route("PUT", "/api/me/prefs")
    def me_prefs(req):
        p = get_prefs(req.user["id"])
        p.update(validate_prefs(req.json()))
        db.run("INSERT INTO prefs(user_id,data) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data",
               (req.user["id"], json.dumps(p)))
        return p

    @app.route("POST", "/api/me/prefs/reset")
    def me_prefs_reset(req):
        """Back to the default settings (on all the linked servers)."""
        db.run("INSERT INTO prefs(user_id,data) VALUES(?, '{}') ON CONFLICT(user_id) DO UPDATE SET data='{}'", (req.user["id"],))
        return get_prefs(req.user["id"])

    @app.route("PUT", "/api/me/language")
    def me_language(req):
        lang = i18n.valid(req.json().get("language"))
        if not lang:
            raise HTTPError(400, "Langue invalide")
        db.run("UPDATE users SET language=? WHERE id=?", (lang, req.user["id"]))
        i18n.set_lang(lang)
        return {"language": lang}

    @app.route("PUT", "/api/me/profile")
    def me_profile(req):
        b = req.json()
        name = str(b.get("display_name") or "").strip()
        color = b.get("avatar_color")
        if not 1 <= len(name) <= 50:
            raise HTTPError(400, "Nom affiché : 1 à 50 caractères")
        if not (isinstance(color, str) and HEX.match(color)):
            raise HTTPError(400, "Couleur invalide")
        db.run("UPDATE users SET display_name=?, avatar_color=? WHERE id=?", (name, color, req.user["id"]))
        return {"ok": True}

    # ------------------------------------------------------------ avatar picture
    # The browser sends a picture already cropped (256 × 256); the server encodes it again with ffmpeg:
    # only a real picture gets through, and the metadata (EXIF, GPS position of photos) is dropped.
    avatar_dir = os.path.join(ctx.data_dir, "avatars")
    DEMUXERS = {b"\xff\xd8\xff": "jpeg_pipe", b"\x89PNG": "png_pipe", b"RIFF": "webp_pipe"}

    @app.route("PUT", "/api/me/avatar")
    def me_avatar(req):
        raw = req.json().get("image")
        try:
            data = base64.b64decode(str(raw or "").split(",")[-1], validate=True)
        except ValueError:
            raise HTTPError(400, "Image illisible")
        if not 100 <= len(data) <= AVATAR_MAX:
            raise HTTPError(400, "Image trop lourde (500 Ko au maximum)")
        demuxer = next((d for magic, d in DEMUXERS.items() if data.startswith(magic)), None)
        if not demuxer or (demuxer == "webp_pipe" and data[8:12] != b"WEBP"):
            raise HTTPError(400, "Format non pris en charge (JPEG, PNG ou WebP)")
        os.makedirs(avatar_dir, exist_ok=True)
        uid = req.user["id"]
        dest = os.path.join(avatar_dir, f"{uid}.jpg")
        with tempfile.TemporaryDirectory(dir=avatar_dir) as tmp:
            src, out = os.path.join(tmp, "in"), os.path.join(tmp, "out.jpg")
            with open(src, "wb") as f:
                f.write(data)
            cmd = [media.FFMPEG, "-hide_banner", "-loglevel", "error", *media.LOCAL_ONLY, "-f", demuxer, "-i", src,
                   "-frames:v", "1", "-vf", "scale=256:256:force_original_aspect_ratio=increase,crop=256:256",
                   "-map_metadata", "-1", "-q:v", "3", "-y", out]
            try:
                p = subprocess.run(cmd, capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired):
                raise HTTPError(500, "Traitement de l'image impossible")
            if p.returncode != 0 or not os.path.isfile(out) or os.path.getsize(out) < 100:
                raise HTTPError(400, "Image illisible")
            os.replace(out, dest)
        ver = int(time.time())
        db.run("UPDATE users SET avatar_ver=? WHERE id=?", (ver, uid))
        return {"avatar": avatar_url({"id": uid, "avatar_ver": ver})}

    # ------------------------------------------------------------ wallpaper
    wall_dir = os.path.join(ctx.data_dir, "wallpapers")
    WALL_MAX = 8 * 1024 * 1024

    @app.route("GET", "/api/me/wallpaper/daily")
    def me_wallpaper_daily(req):
        """"One of your titles each day": the backdrop of a title from your list, from those you liked
        or watched recently; the same all day."""
        import hashlib
        uid = req.user["id"]
        cands = db.all("SELECT i.id, i.img_version FROM items i WHERE i.type IN ('movie','show') AND (i.backdrop IS NOT NULL "
                       "AND i.backdrop<>'') AND (i.id IN (SELECT item_id FROM watchlist WHERE user_id=?) OR i.id IN "
                       "(SELECT item_id FROM stars WHERE user_id=? AND stars>=4) OR CAST(i.id AS TEXT) IN (SELECT COALESCE("
                       "show_key, rating_key) FROM progress WHERE user_id=? ORDER BY updated_at DESC LIMIT 40)) ORDER BY i.id",
                       (uid, uid, uid))
        cands = [c for c in cands if x.visible(req.user, db.one("SELECT i.*, COALESCE(sh.age, i.age) AS eff_age FROM items i "
                                                              "LEFT JOIN items sh ON sh.id=i.show_id WHERE i.id=?", (c["id"],)))]
        if not cands:  # nothing personal yet: a recent addition from your libraries
            allowed = sorted(int(i) for i in x.allowed_set(req.user) if str(i).isdigit()) or [0]
            cands = db.all(f"SELECT id, img_version FROM items WHERE type IN ('movie','show') AND backdrop IS NOT NULL "
                           f"AND backdrop<>'' AND library_id IN ({','.join('?' * len(allowed))}) ORDER BY added_at DESC LIMIT 30",
                           allowed)
        if not cands:
            return {"path": None}
        day = time.strftime("%Y-%m-%d")
        pick = cands[int(hashlib.sha256(f"{uid}|{day}".encode()).hexdigest(), 16) % len(cands)]  # draw of the day, not security
        return {"path": f"/library/metadata/{pick['id']}/art/{pick['img_version']}"}

    @app.route("POST", "/api/me/wallpaper")
    def me_wallpaper_upload(req):
        """Background picture picked on the device: encoded again (1920 px at most, no metadata)."""
        try:
            length = int(req.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 100 <= length <= WALL_MAX:
            raise HTTPError(400, "Image trop lourde (8 Mo au maximum)")
        os.makedirs(wall_dir, exist_ok=True)
        uid = req.user["id"]
        with tempfile.TemporaryDirectory(dir=wall_dir) as tmp:
            src, out = os.path.join(tmp, "in"), os.path.join(tmp, "out.jpg")
            req._body = b""  # read here in chunks (beyond the limit of ordinary requests)
            left = length
            with open(src, "wb") as f:
                while left:
                    chunk = req.handler.rfile.read(min(left, 1024 * 1024))
                    if not chunk:
                        req.handler.close_connection = True
                        raise HTTPError(400, "Envoi interrompu")
                    f.write(chunk)
                    left -= len(chunk)
            with open(src, "rb") as f:
                head = f.read(12)
            demuxer = next((d for magic, d in DEMUXERS.items() if head.startswith(magic)), None)
            if not demuxer or (demuxer == "webp_pipe" and head[8:12] != b"WEBP"):
                raise HTTPError(400, "Format non pris en charge (JPEG, PNG ou WebP)")
            cmd = [media.FFMPEG, "-hide_banner", "-loglevel", "error", *media.LOCAL_ONLY, "-f", demuxer, "-i", src,
                   "-frames:v", "1", "-vf", "scale='min(1920,iw)':-2", "-map_metadata", "-1", "-q:v", "3", "-y", out]
            try:
                p = subprocess.run(cmd, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired):
                raise HTTPError(500, "Traitement de l'image impossible")
            if p.returncode != 0 or not os.path.isfile(out) or os.path.getsize(out) < 100:
                raise HTTPError(400, "Image illisible")
            os.replace(out, os.path.join(wall_dir, f"{uid}.jpg"))
        prefs = get_prefs(uid)
        prefs.update(wallpaper_mode="upload")
        db.run("INSERT INTO prefs(user_id,data) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data",
               (uid, json.dumps(prefs)))
        return dict(prefs, wallpaper_version=int(time.time()))

    @app.route("GET", "/api/me/wallpaper/image")
    def me_wallpaper_image(req):
        path = os.path.join(wall_dir, f"{req.user['id']}.jpg")
        if not os.path.isfile(path):
            raise HTTPError(404, "Pas d'image de fond")
        with open(path, "rb") as f:
            return Response(f.read(), 200, "image/jpeg", {"Cache-Control": "private, max-age=86400"})

    @app.route("DELETE", "/api/me/wallpaper")
    def me_wallpaper_delete(req):
        try:
            os.remove(os.path.join(wall_dir, f"{req.user['id']}.jpg"))
        except OSError:
            pass
        return {"ok": True}

    @app.route("DELETE", "/api/me/avatar")
    def me_avatar_delete(req):
        remove_avatar(req.user["id"])
        return {"ok": True}

    @app.route("GET", r"/api/users/(?P<uid>\d{1,10})/avatar")
    def user_avatar(req):
        try:
            with open(os.path.join(avatar_dir, f"{int(req.params['uid'])}.jpg"), "rb") as f:
                data = f.read()
        except OSError:
            raise HTTPError(404, "Pas d'image")
        # versioned address (?v=…): a new picture has a new address
        return Response(data, 200, "image/jpeg", {"Cache-Control": "private, max-age=31536000, immutable"})

    def remove_avatar(uid):
        try:
            os.remove(os.path.join(avatar_dir, f"{int(uid)}.jpg"))
        except OSError:
            pass
        db.run("UPDATE users SET avatar_ver=NULL WHERE id=?", (uid,))
    x.remove_avatar = remove_avatar

    @app.route("PUT", "/api/me/password")
    def me_password(req):
        b = req.json()
        row = db.one("SELECT password_hash FROM users WHERE id=?", (req.user["id"],))
        if not verify_password(str(b.get("current") or ""), row["password_hash"]):
            raise HTTPError(400, "Mot de passe actuel incorrect")
        validate_password(b.get("new"))
        db.run("UPDATE users SET password_hash=? WHERE id=?", (hash_password(b["new"]), req.user["id"]))
        db.run("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (req.user["id"], req.session_hash))
        # API keys too: a key created with a stolen session must not outlive the new password
        keys = db.run("DELETE FROM api_keys WHERE user_id=?", (req.user["id"],)).rowcount
        return {"ok": True, "api_keys_deleted": keys}

    # ------------------------------------------------------------ profils
    def hash_pin(pin):
        if pin in (None, ""):
            return None
        if not (isinstance(pin, str) and re.match(r"^\d{4,8}$", pin)):
            raise HTTPError(400, "Le code PIN doit faire 4 à 8 chiffres")
        return hash_password(pin)

    @app.route("GET", "/api/profiles")
    def profiles(req):
        if req.user.get("home"):
            rows = db.all("SELECT * FROM users WHERE home=1 AND disabled=0 ORDER BY managed, display_name COLLATE NOCASE")
        else:
            key = family_key(req.user)
            if not key:
                return []
            rows = family_rows(key)
        out = []
        for u in rows:
            v = user_view(u)
            v["current"] = u["id"] == req.user["id"]
            # without a PIN, a full account (with a password) or an administrator asks for its password
            v["needs"] = "pin" if u["pin_hash"] else ("none" if u["managed"] and not u["is_admin"] else "password")
            v["needs_code"] = bool(u["totp_enabled"])
            out.append(v)
        return out

    def less_restricted(target, current):
        """Does the target profile see more than the current one (age, unrated content, libraries)?"""
        if target["max_age"] is None or target["max_age"] > current["max_age"]:
            return True
        if target["allow_unrated"] and not current.get("allow_unrated"):
            return True
        if target["all_libraries"] and not current.get("all_libraries"):
            return True
        if not target["all_libraries"]:
            mine = {r["section_id"] for r in db.all("SELECT section_id FROM user_libraries WHERE user_id=?",
                                                     (current["id"],))}
            theirs = {r["section_id"] for r in db.all("SELECT section_id FROM user_libraries WHERE user_id=?",
                                                       (target["id"],))}
            return not current.get("all_libraries") and not theirs <= mine
        return False

    @app.route("POST", r"/api/profiles/(?P<uid>\d{1,10})/switch")
    def profile_switch(req):
        uid = int(req.params["uid"])
        if req.user.get("home"):
            target = db.one("SELECT * FROM users WHERE id=? AND home=1 AND disabled=0", (uid,))
        else:
            key = family_key(req.user)
            if not key:
                raise HTTPError(403, "Ce compte ne fait pas partie du foyer")
            target = next((u for u in family_rows(key) if u["id"] == uid), None)
        if not target:
            raise HTTPError(404, "Profil introuvable")
        if uid != req.user["id"]:
            b = req.json()
            key = f"profile:{uid}"
            ctx.throttle.check(key, "ip:" + req.client_ip)
            if target["pin_hash"]:
                ok = verify_password(str(b.get("pin") or "")[:8], target["pin_hash"])
            elif target["managed"] and not target["is_admin"]:
                # open profile (no PIN): an age-limited profile cannot use it to lift its limit
                if req.user.get("max_age") is not None and less_restricted(target, req.user):
                    raise HTTPError(403, "Ce profil n'a pas de code PIN : il doit en définir un, ou être ouvert avec son mot de passe")
                ok = True
            else:
                ok = verify_password(str(b.get("password") or "")[:256], target["password_hash"])
            if not ok:
                ctx.throttle.fail(key, "ip:" + req.client_ip)
                raise HTTPError(400, "Code PIN incorrect" if target["pin_hash"] else "Mot de passe incorrect")
            if target["totp_enabled"] and not twofa.verify_second_factor(db, target, b.get("code")):
                ctx.throttle.fail(key, "ip:" + req.client_ip)
                raise HTTPError(400, "Code de double authentification incorrect")
            ctx.throttle.reset(key)
            # the device keeps its name and how it was connected (code) in Settings -> Devices
            old = db.one("SELECT name, via, expires_at FROM sessions WHERE token_hash=?", (req.session_hash,)) or {}
            clear_session(db, req, ctx.cookie_secure)
            req.set_cookies.clear()
            days = max(1, round(((old.get("expires_at") or 0) - time.time()) / 86400)) if old.get("via") else SESSION_DAYS
            token = create_session(db, req, uid, ctx.cookie_secure, name=old.get("name"), via=old.get("via"), days=days)
            if req.header_auth:  # an app that sends its token in a header: its old token is gone, here is the new one
                return {"ok": True, "user": user_view(target), "token": token}
        return {"ok": True, "user": user_view(target)}

    # ------------------------------------------------------------ double authentification
    def two_factor_account(req):
        u = db.one("SELECT * FROM users WHERE id=?", (req.user["id"],))
        if u["managed"] or u["password_hash"] == "!":
            raise HTTPError(403, "La double authentification concerne les comptes qui se connectent avec un mot de passe")
        return u

    @app.route("GET", "/api/me/2fa")
    def me_2fa(req):
        u = db.one("SELECT * FROM users WHERE id=?", (req.user["id"],))
        return {"available": not u["managed"] and u["password_hash"] != "!", "enabled": bool(u["totp_enabled"]),
                "recovery_left": twofa.recovery_left(u["totp_recovery"]) if u["totp_enabled"] else 0}

    @app.route("POST", "/api/me/2fa/setup")
    def me_2fa_setup(req):
        u = two_factor_account(req)
        b = req.json()
        key = f"pw:{u['id']}"
        ctx.throttle.check(key)
        if not verify_password(str(b.get("password") or "")[:256], u["password_hash"]):
            ctx.throttle.fail(key)
            raise HTTPError(400, "Mot de passe incorrect")
        if u["totp_enabled"]:
            raise HTTPError(409, "La double authentification est déjà activée")
        secret = twofa.new_secret()
        db.run("UPDATE users SET totp_pending=? WHERE id=?", (secret, u["id"]))
        return {"secret": secret, "uri": twofa.otpauth_uri(secret, u["username"])}

    @app.route("POST", "/api/me/2fa/enable")
    def me_2fa_enable(req):
        u = two_factor_account(req)
        step = twofa.check_code(u["totp_pending"], req.json().get("code"))
        if not u["totp_pending"] or not step:
            raise HTTPError(400, "Code incorrect : vérifiez l'heure du téléphone et saisissez le code affiché")
        codes, hashed = twofa.new_recovery_codes()
        db.run("UPDATE users SET totp_enabled=1, totp_secret=totp_pending, totp_pending=NULL, totp_last_step=?, "
               "totp_recovery=? WHERE id=?", (step, hashed, u["id"]))
        # the other sessions of this account (other devices) will have to go through two-factor authentication
        db.run("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (u["id"], req.session_hash))
        keys = db.run("DELETE FROM api_keys WHERE user_id=?", (u["id"],)).rowcount  # they would skip the second factor
        log.warning("Double authentification activée pour %s", u["username"])
        return {"enabled": True, "recovery_codes": codes, "api_keys_deleted": keys}

    @app.route("POST", "/api/me/2fa/disable")
    def me_2fa_disable(req):
        u = two_factor_account(req)
        b = req.json()
        key = f"pw:{u['id']}"
        ctx.throttle.check(key)
        if not verify_password(str(b.get("password") or "")[:256], u["password_hash"]) or \
                not twofa.verify_second_factor(db, u, b.get("code")):
            ctx.throttle.fail(key)
            raise HTTPError(400, "Mot de passe ou code incorrect")
        twofa.disable(db, u["id"])
        log.warning("Double authentification désactivée par %s", u["username"])
        return {"enabled": False}

    @app.route("POST", "/api/me/2fa/recovery")
    def me_2fa_recovery(req):
        u = two_factor_account(req)
        if not u["totp_enabled"]:
            raise HTTPError(400, "La double authentification n'est pas activée")
        key = f"pw:{u['id']}"
        ctx.throttle.check(key)
        if not twofa.verify_second_factor(db, u, req.json().get("code")):
            ctx.throttle.fail(key)
            raise HTTPError(400, "Code incorrect")
        codes, hashed = twofa.new_recovery_codes()
        db.run("UPDATE users SET totp_recovery=? WHERE id=?", (hashed, u["id"]))
        return {"recovery_codes": codes}

    @app.route("PUT", "/api/me/pin")
    def me_pin(req):
        b = req.json()
        if not req.user["managed"]:
            row = db.one("SELECT password_hash FROM users WHERE id=?", (req.user["id"],))
            if not verify_password(str(b.get("password") or ""), row["password_hash"]):
                raise HTTPError(400, "Mot de passe actuel incorrect")
        db.run("UPDATE users SET pin_hash=? WHERE id=?", (hash_pin(b.get("pin")), req.user["id"]))
        return {"ok": True, "has_pin": bool(b.get("pin"))}

    # ------------------------------------------------------------ my family: profiles of my own
    AGES = (None, 0, 7, 10, 12, 13, 14, 16, 17, 18)

    def family_owner(req):
        u = req.user
        if not (can_family(u) or (not u.get("family") and family_key(u))):
            raise HTTPError(403, "Les profils de famille se créent depuis un compte personnel qui ne fait pas partie du foyer")
        return u

    def my_member(req):
        me = family_owner(req)
        t = db.one("SELECT * FROM users WHERE id=? AND family=?", (int(req.params["uid"]), me["uid"]))
        if not t:
            raise HTTPError(404, "Profil introuvable")
        return me, t

    def family_fields(b):
        fields = {}
        if "display_name" in b:
            name = str(b["display_name"] or "").strip()
            if not 1 <= len(name) <= 50:
                raise HTTPError(400, "Nom affiché : 1 à 50 caractères")
            fields["display_name"] = name
        if "avatar_color" in b:
            if not (isinstance(b["avatar_color"], str) and HEX.match(b["avatar_color"])):
                raise HTTPError(400, "Couleur invalide")
            fields["avatar_color"] = b["avatar_color"]
        if "max_age" in b:
            if b["max_age"] not in AGES:
                raise HTTPError(400, "Restriction d'âge invalide")
            fields["max_age"] = b["max_age"]
        if "kids" in b:
            fields["kids"] = 1 if b["kids"] else 0
        if "pin" in b:
            fields["pin_hash"] = hash_pin(b["pin"])
        return fields

    def copy_access(owner, uid):
        """A family profile sees at most what its parent account sees."""
        db.run("UPDATE users SET all_libraries=? WHERE id=?", (owner["all_libraries"], uid))
        db.run("DELETE FROM user_libraries WHERE user_id=?", (uid,))
        db.run("INSERT INTO user_libraries(user_id, section_id) SELECT ?, section_id FROM user_libraries WHERE user_id=?",
               (uid, owner["id"]))

    @app.route("GET", "/api/me/family")
    def me_family(req):
        me = family_owner(req)
        return [user_view(u) for u in db.all("SELECT * FROM users WHERE family=? ORDER BY display_name COLLATE NOCASE",
                                              (me["uid"],))]

    @app.route("POST", "/api/me/family")
    def me_family_add(req):
        me, b = family_owner(req), req.json()
        if db.scalar("SELECT COUNT(*) FROM users WHERE family=?", (me["uid"],)) >= MAX_FAMILY:
            raise HTTPError(400, f"{MAX_FAMILY} profils au plus par famille")
        b.setdefault("display_name", "")
        fields = family_fields(b)
        base = re.sub(r"[^\w.-]", "", normalize_username(fields["display_name"]).replace(" ", "-"))[:12] or "profil"
        prefix = me["username"][:16]
        username = next(n for n in (f"{prefix}.{base}" + (f"{k}" if k else "") for k in range(0, 1000))
                        if not db.one("SELECT 1 FROM users WHERE username=?", (n,)))
        with db.tx():
            uid = db.run("INSERT INTO users(username, display_name, password_hash, managed, home, family, language, created_at) "
                         "VALUES(?,?,?,?,?,?,?,?)", (username, fields.pop("display_name"), "!", 1, 0, me["uid"],
                                                     me.get("language"), int(time.time()))).lastrowid
            if fields:
                db.run(f"UPDATE users SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", [*fields.values(), uid])
            copy_access(me, uid)
        log.warning("Profil de famille %s créé par %s", username, me["username"])
        return user_view(db.one("SELECT * FROM users WHERE id=?", (uid,)))

    @app.route("PUT", r"/api/me/family/(?P<uid>\d{1,10})")
    def me_family_edit(req):
        me, t = my_member(req)
        fields = family_fields(req.json())
        if fields:
            db.run(f"UPDATE users SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", [*fields.values(), t["id"]])
        return user_view(db.one("SELECT * FROM users WHERE id=?", (t["id"],)))

    @app.route("DELETE", r"/api/me/family/(?P<uid>\d{1,10})")
    def me_family_delete(req):
        me, t = my_member(req)
        x.remove_avatar(t["id"])
        for s in db.all("SELECT id FROM streams WHERE user_id=?", (t["id"],)):
            x.stop_stream(s["id"])
        db.run("DELETE FROM users WHERE id=?", (t["id"],))
        log.warning("Profil de famille %s supprimé par %s", t["username"], me["username"])
        return {"ok": True}

    x.__dict__.update(user_view=user_view, hash_pin=hash_pin, copy_family_access=copy_access)
