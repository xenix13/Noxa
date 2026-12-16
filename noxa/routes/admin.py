"""Administration: users, libraries, scan, settings, webhook, streams, shares, identification."""
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time

from .. import __version__ as VERSION, i18n, media, mountd, transcoder, twofa, update
from ..limits import valid_limits
from ..auth import USERNAME, USERNAME_RULE, find_user, hash_password, normalize_username, validate_password
from ..catalog import HEX, RK, SID
from ..metadata import MetaError
from ..scanner import like_prefix
from ..transcoder import DOWNMIX_ALGOS, TONEMAPS, system_memory
from ..web import HTTPError, Response
from .. import env

log = logging.getLogger("noxa.admin")
IN_DOCKER = env("DOCKER") == "1"


def register(app, ctx, x):
    db = ctx.db
    # tools of the shared catalogue (noxa/catalog.py)
    hash_pin, item_row, stop_stream, user_view = x.hash_pin, x.item_row, x.stop_stream, x.user_view

    # -------------------------------------------------------- admin users
    def admin_user_view(u):
        v = user_view(u)
        v.update(all_libraries=bool(u["all_libraries"]), disabled=bool(u["disabled"]), created_at=u["created_at"],
                 allow_unrated=bool(u["allow_unrated"]),
                 max_streams=u["max_streams"], remote_kbps=u["remote_kbps"], daily_minutes=u["daily_minutes"],
                 bedtime=u["bedtime"],
                 screen_used=(ctx.account_limits.used_today(u["id"]) // 60) if u["daily_minutes"] else None,
                 libraries=[r["section_id"] for r in db.all(
                     "SELECT section_id FROM user_libraries WHERE user_id=?", (u["id"],))],
                 last_seen=db.scalar("SELECT MAX(last_seen) FROM sessions WHERE user_id=?", (u["id"],)),
                 family_of=db.scalar("SELECT display_name FROM users WHERE uid=?", (u["family"],)) if u.get("family") else None)
        return v

    @app.route("GET", "/api/admin/users", auth="admin")
    def admin_users(req):
        return [admin_user_view(u) for u in db.all("SELECT * FROM users ORDER BY username COLLATE NOCASE")]

    def apply_user_fields(uid, b, creating=False):
        fields = {}
        if "display_name" in b:
            name = str(b["display_name"] or "").strip()
            if not 1 <= len(name) <= 50:
                raise HTTPError(400, "Nom affiché : 1 à 50 caractères")
            fields["display_name"] = name
        for k in ("is_admin", "all_libraries", "disabled"):
            if k in b:
                fields[k] = 1 if b[k] else 0
        if "avatar_color" in b:
            if not (isinstance(b["avatar_color"], str) and HEX.match(b["avatar_color"])):
                raise HTTPError(400, "Couleur invalide")
            fields["avatar_color"] = b["avatar_color"]
        if b.get("password"):
            validate_password(b["password"])
            fields["password_hash"] = hash_password(b["password"])
        for k in ("managed", "home", "allow_unrated", "kids"):
            if k in b:
                fields[k] = 1 if b[k] else 0
        if "max_age" in b:
            if b["max_age"] not in (None, 0, 7, 10, 12, 13, 14, 16, 17, 18):
                raise HTTPError(400, "Restriction d'âge invalide")
            fields["max_age"] = b["max_age"]
        if "pin" in b:
            fields["pin_hash"] = hash_pin(b["pin"])
        try:
            fields.update(valid_limits(b))  # simultaneous streams, bandwidth away from home, screen time
        except ValueError as e:
            raise HTTPError(400, {"max_streams": "Lectures simultanées : de 1 à 20",
                                  "remote_kbps": "Débit hors de la maison : de 0,5 à 200 Mbit/s",
                                  "daily_minutes": "Temps d'écran : de 10 minutes à 24 heures par jour",
                                  "bedtime": "Heure du coucher invalide (ex. 21:00-07:00)"}.get(str(e), "Limite invalide"))
        if "language" in b:
            if b["language"] is not None and not i18n.valid(b["language"]):
                raise HTTPError(400, "Langue invalide")
            fields["language"] = b["language"]
        cur = db.one("SELECT is_admin, managed, password_hash FROM users WHERE id=?", (uid,))
        managed = fields.get("managed", cur["managed"])
        if managed and fields.get("is_admin", cur["is_admin"]):
            raise HTTPError(400, "Un profil géré (sans mot de passe) ne peut pas être administrateur")
        if managed and fields.get("managed") and "password_hash" not in fields:
            fields["password_hash"] = "!"  # no more password sign-in: only through "Switch profile"
        if managed and fields.get("managed"):
            twofa.disable(db, uid)  # a managed profile does not sign in: no two-factor authentication
        if not managed and cur["password_hash"] == "!" and "password_hash" not in fields:
            raise HTTPError(400, "Un mot de passe est requis pour ce compte")
        if fields:
            sets = ",".join(f"{k}=?" for k in fields)
            db.run(f"UPDATE users SET {sets} WHERE id=?", [*fields.values(), uid])
        if "libraries" in b:
            libs = b["libraries"]
            if not isinstance(libs, list) or not all(isinstance(x, str) and x.isdigit() for x in libs):
                raise HTTPError(400, "Bibliothèques invalides")
            db.run("DELETE FROM user_libraries WHERE user_id=?", (uid,))
            for sid in set(libs):
                db.run("INSERT INTO user_libraries(user_id,section_id) VALUES(?,?)", (uid, sid))
                # libraries of a linked server merged with this one: same access
                db.run("INSERT OR IGNORE INTO user_libraries(user_id,section_id) SELECT ?, CAST(id AS TEXT) FROM libraries "
                       "WHERE merge_into=?", (uid, int(sid)))
        if not creating and (fields.get("disabled") or "password_hash" in fields):
            db.run("DELETE FROM sessions WHERE user_id=?", (uid,))
        if not creating and ("libraries" in b or "all_libraries" in fields):
            # the profiles of its own family see at most what the account sees
            owner = db.one("SELECT * FROM users WHERE id=?", (uid,))
            for r in db.all("SELECT id FROM users WHERE family=?", (owner["uid"],)) if owner["uid"] else []:
                x.copy_family_access(owner, r["id"])

    @app.route("POST", r"/api/admin/users/(?P<uid>\d{1,10})/prefs", auth="admin")
    def admin_copy_prefs(req):
        """Copies all the settings of an account to another one (set up the children's profiles in one go)."""
        uid, src = int(req.params["uid"]), req.json().get("from")
        if not isinstance(src, (int, str)) or not str(src).isdigit() or int(src) == uid:
            raise HTTPError(400, "Compte d'origine invalide")
        if not db.one("SELECT 1 FROM users WHERE id=?", (uid,)) or not db.one("SELECT 1 FROM users WHERE id=?", (int(src),)):
            raise HTTPError(404, "Utilisateur introuvable")
        data = db.scalar("SELECT data FROM prefs WHERE user_id=?", (int(src),)) or "{}"
        db.run("INSERT INTO prefs(user_id,data) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data", (uid, data))
        return {"ok": True}

    @app.route("POST", "/api/admin/users", auth="admin")
    def admin_create_user(req):
        b = req.json()
        username = normalize_username(b.get("username"))
        if not USERNAME.match(username):
            raise HTTPError(400, USERNAME_RULE)
        if not b.get("managed"):
            validate_password(b.get("password"))
        if find_user(db, username):
            raise HTTPError(409, "Cet identifiant existe déjà")
        with db.tx():
            uid = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES(?,?,?,?)",
                         (username, username, "!", int(time.time()))).lastrowid
            b.setdefault("display_name", username)
            b.setdefault("language", i18n.default_language(db))  # language chosen for new accounts
            apply_user_fields(uid, b, creating=True)
        return admin_user_view(db.one("SELECT * FROM users WHERE id=?", (uid,)))

    def other_admins(uid):
        return db.scalar("SELECT COUNT(*) FROM users WHERE is_admin=1 AND disabled=0 AND id<>?", (uid,))

    @app.route("PUT", r"/api/admin/users/(?P<uid>\d{1,10})", auth="admin")
    def admin_update_user(req):
        uid = int(req.params["uid"])
        u = db.one("SELECT * FROM users WHERE id=?", (uid,))
        if not u:
            raise HTTPError(404, "Utilisateur introuvable")
        b = req.json()
        b.pop("username", None)
        losing_admin = ("is_admin" in b and not b["is_admin"]) or b.get("disabled")
        if losing_admin and u["is_admin"]:
            if uid == req.user["id"]:
                raise HTTPError(400, "Impossible de retirer ses propres droits d'administration ou de désactiver son propre compte")
            if not other_admins(uid):
                raise HTTPError(400, "Il doit rester au moins un administrateur actif")
        with db.tx():
            apply_user_fields(uid, b)
        return admin_user_view(db.one("SELECT * FROM users WHERE id=?", (uid,)))

    @app.route("POST", r"/api/admin/users/(?P<uid>\d{1,10})/2fa/reset", auth="admin")
    def admin_reset_2fa(req):
        """Phone lost, no recovery codes left: the administrator turns off two-factor authentication."""
        uid = int(req.params["uid"])
        u = db.one("SELECT username, totp_enabled FROM users WHERE id=?", (uid,))
        if not u:
            raise HTTPError(404, "Utilisateur introuvable")
        twofa.disable(db, uid)
        log.warning("Double authentification de %s réinitialisée par %s", u["username"], req.user["username"])
        return admin_user_view(db.one("SELECT * FROM users WHERE id=?", (uid,)))

    @app.route("DELETE", r"/api/admin/users/(?P<uid>\d{1,10})", auth="admin")
    def admin_delete_user(req):
        uid = int(req.params["uid"])
        if uid == req.user["id"]:
            raise HTTPError(400, "Impossible de supprimer son propre compte")
        u = db.one("SELECT is_admin, uid FROM users WHERE id=?", (uid,))
        if not u:
            raise HTTPError(404, "Utilisateur introuvable")
        if u["is_admin"] and not other_admins(uid):
            raise HTTPError(400, "Il doit rester au moins un administrateur actif")
        # the profiles of its own family go with the account
        ids = [uid] + [r["id"] for r in db.all("SELECT id FROM users WHERE family=?", (u["uid"],))] if u["uid"] else [uid]
        for i in ids:
            x.remove_avatar(i)
            for s in db.all("SELECT id FROM streams WHERE user_id=?", (i,)):
                stop_stream(s["id"])
            db.run("DELETE FROM users WHERE id=?", (i,))
        return {"ok": True, "deleted": len(ids)}

    # ----------------------------------------------------- admin libraries
    def library_view(l):
        counts = {r["type"]: r["n"] for r in db.all(
            "SELECT type, COUNT(*) AS n FROM items WHERE library_id=? AND peer_id IS NULL GROUP BY type", (l["id"],))}
        unmatched = db.scalar("SELECT COUNT(*) FROM items WHERE library_id=? AND type IN ('movie','show') "
                              "AND meta_state IN ('nomatch','error') AND peer_id IS NULL", (l["id"],))
        return {"id": str(l["id"]), "name": l["name"], "kind": l["kind"], "paths": json.loads(l["paths"]),
                "scanned_at": l["scanned_at"], "counts": counts, "unmatched": unmatched,
                "paths_ok": [os.path.isdir(p) for p in json.loads(l["paths"])],
                # Noxa only needs to read the media: a folder the service can write to is flagged (audit)
                "paths_writable": [os.path.isdir(p) and os.access(p, os.W_OK) for p in json.loads(l["paths"])]}

    def validate_library(b):
        name = str(b.get("name") or "").strip()
        if not 1 <= len(name) <= 40:
            raise HTTPError(400, "Nom : 1 à 40 caractères")
        if b.get("kind") not in ("movie", "show", "photo", "audiobook"):
            raise HTTPError(400, "Type invalide")
        paths = b.get("paths")
        if not isinstance(paths, list) or not paths or len(paths) > 20:
            raise HTTPError(400, "Au moins un dossier est requis")
        clean = []
        for p in paths:
            p = os.path.normpath(str(p).strip())
            if not os.path.isabs(p):
                raise HTTPError(400, f"Chemin absolu attendu : {p}")
            if not os.path.isdir(p):
                raise HTTPError(400, f"Dossier introuvable depuis le serveur : {p}")
            if p not in clean:
                clean.append(p)
        return name, b["kind"], clean

    def scan_view():
        """Scan state, step and errors in the request's language."""
        st = dict(ctx.scanner.status())
        st["phase"] = i18n.tr(st.get("phase"))
        st["errors"] = [i18n.tr(e) for e in st.get("errors") or []]
        return st

    @app.route("GET", "/api/admin/libraries", auth="admin")
    def admin_libraries(req):
        # libraries of a linked server: managed by that server (Linked servers page)
        return {"libraries": [library_view(l) for l in db.all("SELECT * FROM libraries WHERE peer_id IS NULL "
                                                                "ORDER BY position, name")],
                "scan": scan_view()}

    @app.route("POST", "/api/admin/libraries", auth="admin")
    def admin_library_create(req):
        name, kind, paths = validate_library(req.json())
        pos = (db.scalar("SELECT MAX(position) FROM libraries") or 0) + 1
        lid = db.run("INSERT INTO libraries(name,kind,paths,position,created_at) VALUES(?,?,?,?,?)",
                     (name, kind, json.dumps(paths), pos, int(time.time()))).lastrowid
        db.release()
        ctx.scanner.start([lid], queue=True)
        return library_view(db.one("SELECT * FROM libraries WHERE id=?", (lid,)))

    @app.route("PUT", r"/api/admin/libraries/(?P<lid>\d{1,6})", auth="admin")
    def admin_library_update(req):
        lid = int(req.params["lid"])
        l = db.one("SELECT * FROM libraries WHERE id=? AND peer_id IS NULL", (lid,))
        if not l:
            raise HTTPError(404, "Bibliothèque introuvable")
        name, kind, paths = validate_library(req.json())
        if kind != l["kind"] and db.scalar("SELECT COUNT(*) FROM items WHERE library_id=?", (lid,)):
            db.run("DELETE FROM items WHERE library_id=? AND peer_id IS NULL", (lid,))
        db.run("UPDATE libraries SET name=?, kind=?, paths=? WHERE id=?", (name, kind, json.dumps(paths), lid))
        ctx.fed.relink_all()  # a merge with a library of another type no longer applies
        db.release()
        ctx.scanner.start([lid], queue=True)
        return library_view(db.one("SELECT * FROM libraries WHERE id=?", (lid,)))

    @app.route("DELETE", r"/api/admin/libraries/(?P<lid>\d{1,6})", auth="admin")
    def admin_library_delete(req):
        if ctx.scanner.status()["running"]:
            raise HTTPError(409, "Un scan est en cours. Réessayez une fois terminé.")
        if not db.scalar("SELECT 1 FROM libraries WHERE id=? AND peer_id IS NULL", (int(req.params["lid"]),)):
            raise HTTPError(404, "Bibliothèque introuvable")
        db.run("DELETE FROM libraries WHERE id=?", (int(req.params["lid"]),))
        db.run("DELETE FROM user_libraries WHERE section_id=?", (req.params["lid"],))
        return {"ok": True}

    @app.route("POST", "/api/admin/scan", auth="admin")
    def admin_scan(req):
        b = req.json()
        lib = b.get("library")
        ids = [int(lib)] if lib and str(lib).isdigit() else None
        db.release()
        if not ctx.scanner.start(ids, refresh_metadata=bool(b.get("refresh_metadata"))):
            raise HTTPError(409, "Un scan est déjà en cours")
        return scan_view()

    @app.route("GET", "/api/admin/scan", auth="admin")
    def admin_scan_status(req):
        return scan_view()

    @app.route("GET", "/api/admin/browse", auth="admin")
    def admin_browse(req):
        path = os.path.normpath(req.arg("path") or "/")
        if not os.path.isabs(path) or not os.path.isdir(path):
            raise HTTPError(400, "Dossier introuvable")
        try:
            dirs = sorted((d for d in os.listdir(path) if not d.startswith(".") and
                           os.path.isdir(os.path.join(path, d))), key=str.lower)[:500]
        except OSError as e:
            raise HTTPError(400, f"Lecture impossible : {e.strerror}")
        return {"path": path, "parent": os.path.dirname(path) if path != "/" else None, "dirs": dirs}

    # ---------------------------------------------------- admin settings
    def webhook_folders(payload):
        """Folders named by Radarr / Sonarr (as seen from their machine)."""
        out = []
        for obj, key in (("movie", "folderPath"), ("series", "path")):
            v = (payload.get(obj) or {}).get(key) if isinstance(payload.get(obj), dict) else None
            if isinstance(v, str) and v:
                out.append(v)
        for obj in ("movieFile", "episodeFile"):
            f = payload.get(obj)
            if isinstance(f, dict) and isinstance(f.get("path"), str) and f["path"]:
                out.append(os.path.dirname(f["path"]))
        for f in payload.get("episodeFiles") or []:
            if isinstance(f, dict) and isinstance(f.get("path"), str):
                out.append(os.path.dirname(f["path"]))
        return out[:50]

    def local_dirs(remote):
        """Finds the matching local folder (paths differ between Radarr and Noxa) by comparing
        the end of the path: /movies/Inception (2010) -> /mnt/films/Inception (2010)."""
        # ".." refused: the webhook must not be able to point to a folder outside the libraries
        parts = [p for p in remote.replace("\\", "/").split("/") if p and p not in (".", "..")]
        found = []
        for lib in db.all("SELECT id, paths FROM libraries WHERE peer_id IS NULL"):
            for root in json.loads(lib["paths"]):
                real_root = os.path.realpath(root)
                for k in range(len(parts), 0, -1):
                    cand = os.path.join(root, *parts[-k:])
                    if not os.path.realpath(cand).startswith(os.path.join(real_root, "")):
                        continue
                    if os.path.isdir(cand):
                        found.append((lib["id"], cand))
                        break
                    # deleted folder: found again through the files indexed under it
                    like = like_prefix(cand)
                    if db.scalar("SELECT 1 FROM items WHERE library_id=? AND key LIKE ? ESCAPE '\\' LIMIT 1",
                                 (lib["id"], like)):
                        found.append((lib["id"], cand))
                        break
        return found

    def webhook_scope(payload):
        scope = {}
        for remote in webhook_folders(payload):
            for lib_id, d in local_dirs(remote):
                dirs = scope.setdefault(lib_id, set())
                dirs.add(d)
                dirs.add(os.path.dirname(d))
                for dp, dn, _ in os.walk(d):  # new folder: its sub-folders (seasons…) too
                    dirs.update(os.path.join(dp, x) for x in dn)
        return scope

    @app.route("POST", "/api/hooks/scan", auth="webhook")
    def hook_scan(req):
        """Webhook for Radarr / Sonarr / scripts: scan limited to the folders named (grouped over 10 s)."""
        try:
            payload = req.json() or {}
        except HTTPError:
            payload = {}
        payload = payload if isinstance(payload, dict) else {}
        event = payload.get("eventType", "")
        if event == "Test":
            return {"ok": True, "message": "Noxa a bien reçu le test"}
        scope = webhook_scope(payload)
        ctx.watcher.request_scan(f"webhook {event}".strip(), scope=scope or None)
        return {"ok": True, "partial": bool(scope)}

    @app.route("GET", "/api/hooks/scan", auth="webhook")
    def hook_scan_get(req):
        ctx.watcher.request_scan("webhook")
        return {"ok": True}

    @app.route("POST", "/api/admin/webhook/regenerate", auth="admin")
    def admin_webhook_regenerate(req):
        db.set_setting("webhook_token", secrets.token_urlsafe(24))
        return admin_settings(req)

    @app.route("GET", "/api/admin/settings", auth="admin")
    def admin_settings(req):
        max_streams, max_transcodes = ctx.limits()
        return {"watch_interval": ctx.setting_int("watch_interval", 60),
                "subs_prefetch": db.setting("subs_prefetch", "1") == "1",
                "trickplay": db.setting("trickplay", "1") == "1",
                "downloads": db.setting("downloads", "1") == "1",
                "downloads_priority": ctx.downloads.priority(), "cpus": os.cpu_count() or 1,
                "downmix_algo": db.setting("downmix_algo", "none"),
                "downmix_boost": float(db.setting("downmix_boost", "2") or 2),
                "tonemap": db.setting("tonemap", "hable"), "tonemap_ok": media.has_filter("zscale") and media.has_filter("tonemap"),
                "subs_queue": len(ctx.subtitles.urgent) + len(ctx.subtitles.idle),
                "webhook_path": f"/api/hooks/scan?token={db.setting('webhook_token')}",
                "watch_events": [dict(e, text=i18n.tr(e["text"])) for e in ctx.watcher.events[:8]],"tmdb_set": bool(db.setting("tmdb_key")),
                "tmdb_shared": (lambda p: p["name"] if p else None)(ctx.fed.provider("tmdb")), "language": db.setting("meta_language", "fr-FR"),
                "max_streams": max_streams,
                "max_transcodes": max_transcodes, "ffmpeg": media.available(),
                "hw_engine": db.setting("hw_engine", "none"), "hw_device": db.setting("hw_device", "/dev/dri/renderD128"),
                "hw_devices": transcoder.hw_devices(), "version": VERSION,
                "default_language": i18n.default_language(db), "languages": i18n.LANGUAGES}

    @app.route("PUT", "/api/admin/settings", auth="admin")
    def admin_settings_put(req):
        b = req.json()
        if "tmdb_key" in b:
            key = str(b.get("tmdb_key") or "").strip()
            if key:
                if len(key) > 400 or not re.match(r"^[A-Za-z0-9._-]+$", key):
                    raise HTTPError(400, "Clé TMDB invalide")
                from ..metadata import TMDB
                try:
                    TMDB(key).check()
                except MetaError as e:
                    raise HTTPError(400, str(e))
            db.set_setting("tmdb_key", key or None)
        if "language" in b:
            if not re.match(r"^[a-z]{2}-[A-Z]{2}$", str(b["language"])):
                raise HTTPError(400, "Langue invalide (ex. fr-FR)")
            db.set_setting("meta_language", b["language"])
            db.set_setting("meta_country", b["language"][-2:])
        if "default_language" in b:
            if not i18n.valid(b["default_language"]):
                raise HTTPError(400, "Langue invalide")
            db.set_setting("default_language", b["default_language"])
            i18n.set_server_default(b["default_language"])
        if "tonemap" in b:
            if b["tonemap"] not in TONEMAPS:
                raise HTTPError(400, "Conversion HDR inconnue")
            db.set_setting("tonemap", b["tonemap"])
        if "downmix_algo" in b:
            if b["downmix_algo"] not in DOWNMIX_ALGOS:
                raise HTTPError(400, "Algorithme de mixage inconnu")
            db.set_setting("downmix_algo", b["downmix_algo"])
        if "downmix_boost" in b:
            try:
                boost = float(b["downmix_boost"])
            except (TypeError, ValueError):
                raise HTTPError(400, "Gain invalide")
            if not 0.5 <= boost <= 4:
                raise HTTPError(400, "Gain : entre 0,5 et 4")
            db.set_setting("downmix_boost", f"{boost:g}")
        if "trickplay" in b:
            db.set_setting("trickplay", "1" if b["trickplay"] else "0")
            if b["trickplay"]:
                threading.Thread(target=ctx.prefetch_missing_subtitles, daemon=True).start()
        if "downloads" in b:
            db.set_setting("downloads", "1" if b["downloads"] else "0")
        if "downloads_priority" in b:
            if b["downloads_priority"] not in ("low", "normal", "high"):
                raise HTTPError(400, "Priorité invalide")
            db.set_setting("downloads_priority", b["downloads_priority"])
        if "subs_prefetch" in b:
            db.set_setting("subs_prefetch", "1" if b["subs_prefetch"] else "0")
            if b["subs_prefetch"]:
                for r in db.all("SELECT id, key, probe, file_size, file_mtime, duration_ms FROM items WHERE type IN ('movie','episode') "
                                "ORDER BY added_at DESC"):
                    if ctx.subtitles.has_work(r):
                        ctx.subtitles.enqueue(r["id"])
        if "hw_engine" in b:
            engine, device = b["hw_engine"], b.get("hw_device") or db.setting("hw_device", "/dev/dri/renderD128")
            if engine not in transcoder.HW_ENGINES:
                raise HTTPError(400, "Moteur de transcodage inconnu")
            if not re.match(r"^/dev/dri/renderD\d{3}$", str(device)):
                raise HTTPError(400, "Périphérique invalide (attendu : /dev/dri/renderD128…)")
            if engine != "none":
                try:  # only an engine that really works on this machine is saved
                    transcoder.hw_test({"engine": engine, "device": device}, ctx.transcoder.work_dir)
                except media.MediaError as e:
                    raise HTTPError(400, f"Test du transcodage matériel en échec : {e}")
            db.set_setting("hw_engine", engine)
            db.set_setting("hw_device", device)
        for k, lo, hi in (("max_streams", 1, 50), ("max_transcodes", 0, 16),
                          ("watch_interval", 0, 3600)):
            if k in b:
                try:
                    v = int(b[k])
                except (TypeError, ValueError):
                    raise HTTPError(400, f"Valeur invalide : {k}")
                if not lo <= v <= hi:
                    raise HTTPError(400, f"{k} doit être entre {lo} et {hi}")
                db.set_setting(k, v)
        return admin_settings(req)

    @app.route("GET", "/api/admin/streams", auth="admin")
    def admin_streams(req):
        rows = db.all("SELECT s.id, s.title, s.quality, s.position_ms, s.state, s.created_at, s.last_seen, s.params, "
                      "u.display_name AS user, u.id AS uid FROM streams s JOIN users u ON u.id=s.user_id "
                      "WHERE s.last_seen > ? ORDER BY s.created_at DESC", (int(time.time()) - 180,))
        for r in rows:
            p = json.loads(r.pop("params") or "{}")
            r["mode"] = p.get("mode")
            r["reasons"] = [i18n.tr(x) for x in p.get("reasons", [])]
            r["peer"] = p.get("peer")  # playback of a title from a linked server, relayed by this server
            if x.get_prefs(r["uid"]).get("private_mode"):
                r["title"] = i18n.tr("Lecture privée")
                r["private"] = True
            r.pop("uid", None)
            r.update(ctx.transcoder.stats(r["id"]))
            if p.get("video_codec"):
                r["source"] = f"{str(p['video_codec']).upper()} {p.get('src_height') or '?'}p"
        return rows

    @app.route("GET", "/api/admin/system", auth="admin")
    def admin_system(req):
        """Server load, to understand a playback that stutters (memory, swap, running ffmpegs)."""
        load = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
        # access security: active settings and what the server sees of this request
        security = {"cookie_secure": bool(ctx.cookie_secure), "trust_proxy": bool(ctx.trust_proxy),
                    "client_ip": req.client_ip, "https": (req.headers.get("X-Forwarded-Proto") or "").lower() == "https",
                    "via_proxy": bool(req.headers.get("X-Forwarded-For")),
                    "admins": db.scalar("SELECT COUNT(*) FROM users WHERE is_admin=1 AND disabled=0"),
                    "admins_2fa": db.scalar("SELECT COUNT(*) FROM users WHERE is_admin=1 AND disabled=0 AND totp_enabled=1")}
        return {**system_memory(), **ctx.transcoder.processes(), "cpus": os.cpu_count(), "load": round(load[0], 2),
                "security": security}

    @app.route("DELETE", f"/api/admin/streams/{SID}", auth="admin")
    def admin_stop_stream(req):
        stop_stream(req.params["sid"])
        return {"ok": True}

    @app.route("PUT", f"/api/admin/markers/{RK}", auth="admin")
    def admin_markers(req):
        rk = req.params["rk"]
        b = req.json()
        kind = b.get("kind")
        if kind not in ("intro", "recap", "credits"):
            raise HTTPError(400, "Type de marqueur invalide")
        if b.get("clear"):
            db.run("DELETE FROM markers WHERE rating_key=? AND kind=?", (rk, kind))
            return {"ok": True}
        try:
            start, end = int(b["start"]), int(b["end"])
        except (KeyError, TypeError, ValueError):
            raise HTTPError(400, "Début et fin requis (ms)")
        if not 0 <= start < end:
            raise HTTPError(400, "La fin doit être après le début")
        db.run("INSERT INTO markers(rating_key,kind,start_ms,end_ms,source) VALUES(?,?,?,?, 'manual') "
               "ON CONFLICT(rating_key,kind) DO UPDATE SET start_ms=excluded.start_ms, end_ms=excluded.end_ms, "
               "source='manual'", (rk, kind, start, end))
        return {"ok": True}

    # ---------------------------------------------------- sauvegardes
    BK = r"(?P<name>(?:noxa|nexis)-[0-9a-z_-]{15,70}\.tar\.gz)"  # nexis-: backups made before 4.5

    def backups_view():
        from .. import backup  # noqa: F811
        d = backup.directory(ctx)
        try:
            free = shutil.disk_usage(d if os.path.isdir(d) else ctx.data_dir).free
        except OSError:
            free = None
        last = ctx.tasks.last("backup")
        conf = ctx.tasks.conf("backup")
        return {"backups": backup.listing(ctx), "dir": d, "custom_dir": bool(db.setting("backup_dir")),
                "default_dir": os.path.join(ctx.data_dir, "backups"), "free": free, "last": last,
                "schedule": conf["schedule"], "keep": conf["options"].get("keep", 7),
                "restored": ctx.restored and {"version": ctx.restored.get("version"), "created": ctx.restored.get("created"),
                                              "server": ctx.restored.get("server")},
                "can_restart": bool(ctx.restart), "server": ctx.fed.name(),
                "passphrase_set": bool(db.setting("backup_passphrase")),
                "to_peers": db.setting("backup_to_peers", "1") == "1", "from_peers": db.setting("backup_from_peers", "1") == "1",
                "peers": [{"id": str(p["id"]), "name": p["name"], "online": bool(p["online"]),
                           "last": backup.copies_status(ctx).get(f"peer:{p['id']}")} for p in ctx.fed.peers()]}

    def backup_error(e):
        return HTTPError(400, str(e))

    @app.route("GET", "/api/admin/backups", auth="admin")
    def admin_backups(req):
        return backups_view()

    @app.route("POST", "/api/admin/backups", auth="admin")
    def admin_backup_now(req):
        from .. import backup
        try:
            b = backup.create(ctx)
        except backup.BackupError as e:
            raise backup_error(e)
        return {"backup": b, **backups_view()}

    @app.route("PUT", "/api/admin/backups/settings", auth="admin")
    def admin_backup_settings(req):
        from .. import backup
        b = req.json()
        if "dir" in b:
            if not b["dir"]:
                db.set_setting("backup_dir", None)
            else:
                try:
                    db.set_setting("backup_dir", backup.check_directory(b["dir"]))
                except backup.BackupError as e:
                    raise backup_error(e)
        if b.get("passphrase"):
            pw = str(b["passphrase"])
            if len(pw) < 10 or len(pw) > 200:
                raise HTTPError(400, "Phrase secrète : de 10 à 200 caractères")
            db.set_setting("backup_passphrase", pw)
        if b.get("clear_passphrase"):
            db.set_setting("backup_passphrase", None)
        for k, setting in (("to_peers", "backup_to_peers"), ("from_peers", "backup_from_peers")):
            if k in b:
                db.set_setting(setting, "1" if b[k] else "0")
        if "schedule" in b or "keep" in b:
            try:
                ctx.tasks.update("backup", schedule=b.get("schedule"),
                                 options={"keep": b["keep"]} if "keep" in b else None)
            except ValueError as e:
                raise HTTPError(400, str(e))
        return backups_view()

    @app.route("GET", f"/api/admin/backups/{BK}", auth="admin")
    def admin_backup_download(req):
        from .. import backup
        try:
            path = backup.path_of(ctx, req.params["name"])
        except backup.BackupError as e:
            raise HTTPError(404, str(e))
        size = os.path.getsize(path)
        f = open(path, "rb")
        db.release()

        def gen():
            while True:
                chunk = f.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
        return Response(stream=gen(), content_type="application/gzip", length=size, on_close=f.close,
                        headers={"Content-Disposition": f'attachment; filename="{req.params["name"]}"',
                                 "Cache-Control": "no-store"})

    @app.route("DELETE", f"/api/admin/backups/{BK}", auth="admin")
    def admin_backup_delete(req):
        from .. import backup
        try:
            os.remove(backup.path_of(ctx, req.params["name"]))
        except backup.BackupError as e:
            raise HTTPError(404, str(e))
        return backups_view()

    @app.route("POST", "/api/admin/backups/upload", auth="admin")
    def admin_backup_upload(req):
        """Archive from another server (or from before a reinstall), added to the list to restore it."""
        from .. import backup
        db.release()
        try:
            b = backup.receive(ctx, req)
        except backup.BackupError as e:
            raise backup_error(e)
        return {"backup": b, **backups_view()}

    @app.route("POST", f"/api/admin/backups/{BK}/restore", auth="admin")
    def admin_backup_restore(req):
        """Prepares the restore, then restarts Noxa (the database cannot be replaced while running)."""
        from .. import backup
        try:
            man = backup.stage(ctx.data_dir, backup.path_of(ctx, req.params["name"]))
        except backup.BackupError as e:
            raise backup_error(e)
        log.warning("Restauration de %s demandée par %s", req.params["name"], req.user["username"])
        restarting = bool(ctx.restart)
        if restarting:
            threading.Timer(1.5, ctx.restart).start()  # time to send the answer
        return {"ok": True, "restarting": restarting, "version": man.get("version"), "created": man.get("created")}

    # ---------------------------------------------------- Noxa update
    @app.route("GET", "/api/admin/update", auth="admin")
    def admin_update(req):
        db.release()  # network calls: no database connection kept meanwhile
        out = {"current": VERSION, "channels": update.CHANNELS}
        try:
            out["branch"] = update.read_source()[2]
        except update.UpdateError:
            pass
        if req.arg("refresh") == "1":
            update.forget()  # "Check for updates" button: the result kept for 30 min is not trusted
        try:
            out.update(update.check_latest())
            out["available"] = update.newer(out["latest"], VERSION)
            ctx.note_latest(out["latest"])
        except update.UpdateError as e:
            out["check_error"] = i18n.tr(str(e))
        if IN_DOCKER:
            out.update(can_update=False, update_error=i18n.tr("Avec Docker, la mise à jour passe par l'image : docker compose pull && docker compose up -d"))
            return out
        try:
            st = mountd.call("update_status", sock_path=env("MOUNTD_SOCK"), timeout=10)
            if st.get("step"):
                st["step"] = i18n.tr(st["step"])
            out.update(st)
            out["can_update"] = True
        except mountd.MountError as e:
            out.update(can_update=False, update_error=i18n.tr(str(e)))
        return out

    @app.route("PUT", "/api/admin/update/channel", auth="admin")
    def admin_update_channel(req):
        branch = str(req.json().get("branch") or "")
        if branch not in update.CHANNELS:
            raise HTTPError(400, "Canal inconnu")
        if IN_DOCKER:
            raise HTTPError(400, "Avec Docker, le canal se choisit par l'étiquette de l'image")
        log.warning("Canal de mise à jour : %s (par %s)", branch, req.user["username"])
        r = mounts("update_channel", {"branch": branch})
        ctx.update_checked = 0  # indicator checked again on the next pass
        return r

    @app.route("POST", "/api/admin/update", auth="admin")
    def admin_update_start(req):
        log.warning("Mise à jour de Noxa lancée par %s", req.user["username"])
        return mounts("update")

    # ---------------------------------------------------- admin partages SMB
    def mounts(cmd, args=None):
        try:
            return mountd.call(cmd, args, sock_path=env("MOUNTD_SOCK"))
        except mountd.MountError as e:
            raise HTTPError(503 if "pas démarré" in str(e) else 400, str(e))

    @app.route("GET", "/api/admin/shares", auth="admin")
    def admin_shares(req):
        db.release()
        try:
            st = mountd.call("status", sock_path=env("MOUNTD_SOCK"), timeout=20)
        except mountd.MountError as e:
            if IN_DOCKER:
                e = "Avec Docker, les partages se montent sur l'hôte puis se transmettent au conteneur (volumes du docker-compose.yml)"
            return {"available": False, "error": i18n.tr(str(e)), "shares": [], "env": None}
        libs = db.all("SELECT id, name, paths FROM libraries WHERE peer_id IS NULL")
        st["shares"] = [sh for sh in st["shares"] if not sh["name"].startswith("cold-")]  # stockages froids : leur page
        for sh in st["shares"]:
            sh["libraries"] = [l["name"] for l in libs if any(
                p == sh["path"] or p.startswith(sh["path"] + os.sep) for p in json.loads(l["paths"]))]
        st["available"] = True
        return st

    @app.route("POST", "/api/admin/shares/discover", auth="admin")
    def admin_shares_discover(req):
        b = req.json()
        db.release()
        return mounts("discover", {k: b.get(k) for k in ("host", "username", "password", "domain", "version", "reuse")})

    @app.route("POST", "/api/admin/shares", auth="admin")
    def admin_shares_add(req):
        b = req.json()
        db.release()
        return mounts("add", {k: b.get(k) for k in ("name", "host", "share", "subdir", "username", "password",
                                                     "domain", "version")})

    @app.route("POST", r"/api/admin/shares/(?P<name>[a-z0-9_-]{1,32})/remount", auth="admin")
    def admin_shares_remount(req):
        db.release()
        return mounts("remount", {"name": req.params["name"]})

    @app.route("DELETE", r"/api/admin/shares/(?P<name>[a-z0-9_-]{1,32})", auth="admin")
    def admin_shares_remove(req):
        db.release()
        return mounts("remove", {"name": req.params["name"]})

    # ------------------------------------------------- admin identification
    def root_item(r):
        if r["type"] in ("season", "episode"):
            return db.one("SELECT * FROM items WHERE id=?", (r["show_id"],))
        return db.one("SELECT * FROM items WHERE id=?", (r["id"],))

    @app.route("GET", f"/api/admin/identify/{RK}", auth="admin")
    def admin_identify_search(req):
        r = root_item(item_row(req.params["rk"]))
        tmdb = ctx.metadata.tmdb()
        if not tmdb.enabled:
            raise HTTPError(400, "Une clé TMDB est nécessaire (Paramètres → Métadonnées)")
        q = (req.arg("q") or r["title"]).strip()[:100]
        year = req.arg("year")
        try:
            res = tmdb.search("movie" if r["type"] == "movie" else "tv", q, int(year) if year and year.isdigit() else None)
        except MetaError as e:
            raise HTTPError(502, str(e))
        for x in res:
            x["poster"] = f"/api/admin/tmdb-img?p={x['poster']}" if x.get("poster") else None
        return {"query": q, "results": res, "current": r["tmdb_id"]}

    @app.route("POST", f"/api/admin/identify/{RK}", auth="admin")
    def admin_identify(req):
        r = root_item(item_row(req.params["rk"]))
        tid = req.json().get("tmdb_id")
        if not isinstance(tid, int) or tid <= 0:
            raise HTTPError(400, "Identifiant TMDB invalide")
        db.run("UPDATE items SET locked=1, tmdb_id=? WHERE id=?", (tid, r["id"]))
        try:
            ctx.metadata.refresh(db.one("SELECT * FROM items WHERE id=?", (r["id"],)), tmdb_id=tid)
        except MetaError as e:
            raise HTTPError(502, str(e))
        return {"ok": True, "id": str(r["id"])}

    @app.route("POST", f"/api/admin/refresh/{RK}", auth="admin")
    def admin_refresh(req):
        r = root_item(item_row(req.params["rk"]))
        try:
            state = ctx.metadata.refresh(r)
        except MetaError as e:
            raise HTTPError(502, str(e))
        return {"ok": True, "state": state}

    @app.route("GET", "/api/admin/tmdb-img", auth="admin")
    def admin_tmdb_img(req):
        p = req.arg("p") or ""
        if not re.match(r"^/[A-Za-z0-9]{5,60}\.(jpg|png)$", p):
            raise HTTPError(400, "Image invalide")
        try:
            src = ctx.images._download(p, "poster")
            dest = os.path.join(ctx.images.cache, "tmdbsearch_" + hashlib.sha1(p.encode()).hexdigest() + ".jpg")
            if not os.path.isfile(dest):
                media.resize_image(src, dest, 140, 210)
        except Exception:
            raise HTTPError(404, "Image indisponible")
        with open(dest, "rb") as f:
            return Response(f.read(), 200, "image/jpeg", {"Cache-Control": "private, max-age=86400"})

