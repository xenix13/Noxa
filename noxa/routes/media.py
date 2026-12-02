"""Playback: preparation and subtitles, fonts, previews, chapters, video streams, progress."""
import hashlib
import json
import os
import re
import secrets
import threading
import time

from .. import i18n, media
from ..catalog import EXTERNAL_BASE, PREPARE_WINDOW_MS, RK, SID, WATCHED_RATIO, stream_lists
from ..keyframes import mkv_keyframes
from ..limits import LimitError, cap_quality
from ..subtitles import parse_subtitles
from ..downloads import DownloadError
from ..transcoder import Busy, QUALITIES, QUALITY, StreamError, auto_quality, plan, source_kbps
from ..web import HTTPError, Response


def register(app, ctx, x):
    db = ctx.db
    # tools of the shared catalogue (noxa/catalog.py)
    card, chapters_for, get_prefs, markers_for = x.card, x.chapters_for, x.get_prefs, x.markers_for
    next_episode, require_item, set_watched, upsert_meta = x.next_episode, x.require_item, x.set_watched, x.upsert_meta

    def sub_lock(key):
        with ctx.lock:
            return ctx.sub_locks.setdefault(key, threading.Lock())

    @app.route("GET", f"/api/items/{RK}/prepare")
    def item_prepare(req):
        """Before starting the playback: all the internal subtitle tracks must be extracted."""
        r = require_item(req.user, req.params["rk"])
        if r["type"] not in ("movie", "episode", "extra"):
            raise HTTPError(400, "Élément non lisible")
        job = ctx.subtitles.ensure_now(r)
        if not job:
            return {"ready": True, "progress": 1}
        if req.arg("wait"):
            db.release()
            ctx.subtitles.wait(job, min(25, max(1, req.int_arg("wait", 10))))
        if job.done.is_set():
            # on failure playback is not prevented: unreadable tracks will simply be missing
            return {"ready": True, "progress": 1, "warning": job.error}
        # progressive playback: starts as soon as the subtitles cover well the start of the viewing
        # (the extraction reads the file much faster than real time, it stays ahead)
        at = max(0, req.int_arg("at", 0))
        if job.until_ms >= at + PREPARE_WINDOW_MS or (r["duration_ms"] and job.until_ms >= r["duration_ms"] - 10000):
            return {"ready": True, "partial": True, "until": job.until_ms, "progress": round(job.progress, 3)}
        return {"ready": False, "progress": round(job.progress, 3), "until": job.until_ms}

    def fresh(req, data, ctype, etag):
        """Subtitles the browser checks again at each playback (ETag): the same address can hold another track
        after a subtitle is added to the folder, or a new version of the same .srt."""
        headers = {"Cache-Control": "private, no-cache", "ETag": etag}
        if req.headers.get("If-None-Match") == etag:
            return Response(b"", 304, ctype, headers)
        return Response(data, 200, ctype, headers)

    @app.route("GET", f"/api/items/{RK}/subtitles/(?P<sub>\\d{{1,6}})")
    def item_subtitles(req):
        r = require_item(req.user, req.params["rk"])
        sub = int(req.params["sub"])
        probe = json.loads(r["probe"] or "{}")
        json_type = "application/json; charset=utf-8"
        if sub < EXTERNAL_BASE:
            # internal track: prepared by the subtitle cache (a single read of the file)
            s = next((x for x in probe.get("subs", []) if x["index"] == sub), None)
            if not s or s["codec"] not in media.TEXT_SUB_CODECS:
                raise HTTPError(404, "Sous-titres introuvables")
            data = ctx.subtitles.read(r, sub)
            if data is None:
                job = ctx.subtitles.ensure_now(r)
                if job and req.arg("wait") == "1":
                    db.release()
                    ctx.subtitles.wait(job, 900)
                data = ctx.subtitles.read(r, sub)
                if data is None:
                    part = ctx.subtitles.partial(r, sub, "srt")
                    if part:
                        return Response(json.dumps({"cues": parse_subtitles(part[0]), "partial": True,
                                                    "until": part[1]}, ensure_ascii=False), 200, json_type,
                                        {"Cache-Control": "no-store"})
                    st = ctx.subtitles.status(r)
                    if job and job.done.is_set() and job.error:
                        raise HTTPError(502, f"Lecture des sous-titres impossible : {job.error}")
                    return Response(json.dumps({"pending": True, "progress": st.get("progress", 0)}), 202,
                                    json_type, {"Cache-Control": "no-store"})
            return fresh(req, data, json_type, f'"{r["id"]}-{r["file_mtime"]}-{r["file_size"]}-{sub}"')
        ext = probe.get("external", [])
        if sub - EXTERNAL_BASE >= len(ext):
            raise HTTPError(404, "Sous-titres introuvables")
        # key: the subtitle file itself, as it is now (a subtitle added to the folder shifts the numbers of the
        # next ones, and a .srt replaced by a better synced one keeps its name)
        path = ext[sub - EXTERNAL_BASE]["path"]
        try:
            st = os.stat(path)
            stamp = f"{st.st_mtime_ns}|{st.st_size}"
        except OSError:
            stamp = ""
        tag = hashlib.sha1(f"{path}|{stamp}|{r['file_mtime']}".encode()).hexdigest()[:16]
        cache = os.path.join(ctx.data_dir, "cache", "subs", f"ext_{r['id']}_{tag}.json")
        if os.path.isfile(cache):
            with open(cache, "rb") as f:
                return fresh(req, f.read(), json_type, f'"{tag}"')
        with sub_lock(cache):
            if os.path.isfile(cache):
                with open(cache, "rb") as f:
                    return fresh(req, f.read(), json_type, f'"{tag}"')
            e = ext[sub - EXTERNAL_BASE]
            try:
                if e["codec"] in ("subrip", "webvtt"):
                    with open(e["path"], "rb") as f:
                        raw = f.read(10 * 1024 * 1024)
                else:
                    raw = media.extract_subtitle(e["path"])
            except (OSError, media.MediaError) as ex:
                raise HTTPError(502, f"Lecture des sous-titres impossible : {ex}")
            data = json.dumps({"cues": parse_subtitles(raw)}, ensure_ascii=False).encode()
            with open(cache + ".tmp", "wb") as f:
                f.write(data)
            os.replace(cache + ".tmp", cache)
        return fresh(req, data, json_type, f'"{tag}"')

    @app.route("GET", f"/api/items/{RK}/subtitles/(?P<sub>\\d{{1,6}})\\.vtt")
    def item_subtitles_vtt(req):
        """Same track as WebVTT, for native players (Android TV app). An internal track not extracted yet
        is waited for (2 min at most), then served in part if needed."""
        req.query = {**req.query, "wait": ["1"]}
        resp = item_subtitles(req)
        if resp.status == 202:
            raise HTTPError(503, "Sous-titres en préparation")
        try:
            cues = json.loads(resp.body).get("cues") or []
        except (ValueError, AttributeError):
            cues = []

        def ts(ms):
            ms = max(0, int(ms))
            return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"
        out = ["WEBVTT", ""]
        for c in cues:
            text = str(c.get("t") or "").replace("-->", "→").strip()
            if text:
                out += [f"{ts(c.get('s', 0))} --> {ts(c.get('e', 0))}" + (" line:10%" if c.get("top") else ""), text, ""]
        return Response("\n".join(out).encode(), 200, "text/vtt; charset=utf-8", {"Cache-Control": "private, no-cache"})

    # -- original ASS (faithful rendering by libass in the browser) and fonts attached to the MKV
    ASS_FN = re.compile(rb"\\fn([^\\}]{1,100})")

    def ass_fonts(raw):
        names = set()
        in_styles = False
        fmt = None
        for line in raw.decode("utf-8-sig", "replace").splitlines():
            t = line.strip()
            if t.startswith("["):
                in_styles = "styles" in t.lower()
                fmt = None
                continue
            if in_styles and t.lower().startswith("format:"):
                fmt = [f.strip().lower() for f in t[7:].split(",")]
            elif in_styles and t.lower().startswith("style:") and fmt and "fontname" in fmt:
                parts = t[6:].split(",")
                if len(parts) > fmt.index("fontname"):
                    names.add(parts[fmt.index("fontname")].strip().lstrip("@").lower())
        for m in ASS_FN.finditer(raw):
            names.add(m.group(1).decode("utf-8", "replace").strip().lstrip("@").lower())
        return names

    def external_ass(r, sub):
        probe = json.loads(r["probe"] or "{}")
        ext = probe.get("external", [])
        if sub - EXTERNAL_BASE >= len(ext) or ext[sub - EXTERNAL_BASE]["codec"] not in ("ass", "ssa"):
            raise HTTPError(404, "Sous-titres introuvables")
        try:
            with open(ext[sub - EXTERNAL_BASE]["path"], "rb") as f:
                return f.read(30 * 1024 * 1024)
        except OSError as e:
            raise HTTPError(502, f"Lecture des sous-titres impossible : {e}")

    def raw_ass(req):
        r = require_item(req.user, req.params["rk"])
        sub = int(req.params["sub"])
        if sub >= EXTERNAL_BASE:
            return r, external_ass(r, sub), None
        data = ctx.subtitles.read_ass(r, sub)
        if data is None:
            part = ctx.subtitles.partial(r, sub, "ass")
            if part and part[0]:
                return r, part[0], part[1]
            raise HTTPError(404, "Script ASS indisponible")
        return r, data, None

    def until_headers(until):
        if until is None:
            return {"Cache-Control": "private, max-age=3600"}
        # X-Seance-Partial: former name, read by pages cached before 4.5
        return {"Cache-Control": "no-store", "X-Noxa-Partial": str(int(until)), "X-Seance-Partial": str(int(until))}

    @app.route("GET", f"/api/items/{RK}/subtitles/(?P<sub>\\d{{1,6}})/ass")
    def item_subtitles_ass(req):
        r, data, until = raw_ass(req)
        return Response(data, 200, "text/plain; charset=utf-8", until_headers(until))

    @app.route("GET", f"/api/items/{RK}/subtitles/(?P<sub>\\d{{1,6}})/fonts")
    def item_subtitles_fonts(req):
        r, data, _ = raw_ass(req)
        wanted = ass_fonts(data)
        index = ctx.subtitles.fonts_index(r) or []
        files = [f for f in index if wanted & set(f["names"])]
        return {"fonts": [f"/api/items/{r['id']}/fonts/{f['file']}" for f in files], "wanted": sorted(wanted)[:50],
                "embedded": len(index)}

    @app.route("GET", f"/api/items/{RK}/fonts/(?P<name>font_\\d{{1,5}}\\.(?:ttf|otf|ttc|otc|woff2?))")
    def item_font(req):
        r = require_item(req.user, req.params["rk"])
        names = {f["file"] for f in (ctx.subtitles.fonts_index(r) or [])}
        if req.params["name"] not in names:
            raise HTTPError(404, "Police introuvable")
        try:
            with open(ctx.subtitles.font_path(r, req.params["name"]), "rb") as f:
                data = f.read()
        except OSError:
            raise HTTPError(404, "Police introuvable")
        return Response(data, 200, "font/ttf", {"Cache-Control": "private, max-age=604800, immutable"})

    @app.route("GET", f"/api/items/{RK}/trickplay")
    def item_trickplay(req):
        r = require_item(req.user, req.params["rk"])
        index = ctx.subtitles.trick_index(r)
        if not index:
            if ctx.subtitles.needs_trick(r):
                ctx.subtitles.enqueue(r["id"], urgent=True)
            return {"ready": False}
        index["ready"] = True
        return index

    @app.route("GET", f"/api/items/{RK}/trickplay/(?P<n>\\d{{1,4}})\\.jpg")
    def item_trickplay_sheet(req):
        r = require_item(req.user, req.params["rk"])
        path = os.path.join(ctx.subtitles.trick_dir(r), f"{int(req.params['n'])}.jpg")
        try:
            with open(path, "rb") as f:
                return Response(f.read(), 200, "image/jpeg", {"Cache-Control": "private, max-age=604800"})
        except OSError:
            raise HTTPError(404, "Aperçu indisponible")

    @app.route("GET", f"/api/items/{RK}/chapters/(?P<n>\\d{{1,4}})\\.jpg")
    def item_chapter_image(req):
        r = require_item(req.user, req.params["rk"])
        db.release()  # making the picture can take a while (network share)
        path = ctx.chapter_images.get(r, int(req.params["n"]))
        if not path:
            raise HTTPError(404, "Image indisponible")
        with open(path, "rb") as f:
            return Response(f.read(), 200, "image/jpeg", {"Cache-Control": "private, max-age=604800"})

    # ----------------------------------------------------------- playback
    def stop_stream(sid, uid=None):
        row = db.one("SELECT id, user_id FROM streams WHERE id=?", (sid,))
        if row and (uid is None or row["user_id"] == uid):
            db.run("DELETE FROM streams WHERE id=?", (sid,))
            ctx.transcoder.stop(sid)
        elif uid is None:
            ctx.transcoder.stop(sid)

    # ----------------------------------------------------------- device bandwidth
    BW_CHUNK = os.urandom(256 * 1024)  # incompressible: a proxy does not skew the measurement
    BW_KEEP = 3600
    bandwidths = {}  # (account, IP address) -> (kbit/s, time): latest measurement of this device

    @app.route("GET", "/api/bandwidth")
    def bandwidth_probe(req):
        """Bytes to download: the device measures its bandwidth from the server (automatic quality)."""
        size = req.int_arg("size", 1 << 20, 1 << 16, 32 << 20)
        db.release()

        def gen():
            left = size
            while left > 0:
                n = min(len(BW_CHUNK), left)
                left -= n
                yield BW_CHUNK[:n]
        return Response(stream=gen(), content_type="application/octet-stream", length=size,
                        headers={"Cache-Control": "no-store", "Content-Encoding": "identity"})

    def measured_bandwidth(req, b):
        """Bandwidth (kbit/s) measured by the device, sent with the play request; otherwise the latest measurement
        of the same account from the same address (less than an hour old)."""
        key = (req.user["id"], req.client_ip)
        v = b.get("bandwidth")
        now = time.time()
        if isinstance(v, (int, float)) and 50 <= v <= 10_000_000:
            if b.get("capped"):
                return int(v)  # cap for this title (conversion too slow): not a measurement, nothing to remember
            bandwidths[key] = (int(v), now)
            if len(bandwidths) > 2000:
                for k in [k for k, (_, t) in bandwidths.items() if now - t > BW_KEEP]:
                    bandwidths.pop(k, None)
            return int(v)
        hit = bandwidths.get(key)
        return hit[0] if hit and now - hit[1] < BW_KEEP else None

    @app.route("POST", "/api/play")
    def play(req):
        b = req.json()
        rk = str(b.get("id") or "")
        if not rk.isdigit():
            raise HTTPError(400, "Identifiant invalide")
        uid = req.user["id"]
        r = require_item(req.user, rk)
        if r["type"] not in ("movie", "episode", "extra"):
            raise HTTPError(400, "Cet élément n'est pas lisible")
        if not media.available():
            raise HTTPError(503, "ffmpeg n'est pas installé sur le serveur")
        # the file, otherwise its copy on cold storage; "cold": an administrator tries the cold copy
        src, cold_probe = ctx.cold.resolve(r, prefer_cold=bool(b.get("cold")) and bool(req.user["is_admin"]))
        if not src:
            raise HTTPError(404, "Fichier introuvable : le partage est-il monté ?")
        # compressed copy (HEVC): its own tracks and codecs decide between direct play and conversion
        probe = json.loads(cold_probe or r["probe"] or "{}")
        audio, subs = stream_lists(probe)
        prefs = get_prefs(uid)
        quality = b.get("quality") or prefs["quality"]
        if quality not in QUALITIES:
            raise HTTPError(400, "Qualité invalide")
        try:
            ctx.account_limits.check_play(req.user, b.get("replace"))  # screen time, simultaneous streams of the account
        except LimitError as e:
            raise HTTPError(e.status, e.message.format(**e.values))
        requested, kbps = quality, measured_bandwidth(req, b)
        cap = ctx.account_limits.remote_cap(req.user, req)  # maximum bandwidth of this account outside the local network
        if cap:
            kbps = min(kbps, cap) if kbps else cap
        if quality == "auto":
            quality = auto_quality(probe, kbps, r["file_size"] or 0, r["duration_ms"] or 0)
        if cap:
            quality = cap_quality(quality, probe, cap, r["file_size"] or 0, r["duration_ms"] or 0)
        duration = int(r["duration_ms"] or 0)
        try:
            offset = max(0, int(b.get("offset") or 0))
        except (TypeError, ValueError):
            raise HTTPError(400, "Position invalide")
        if duration:
            offset = min(offset, max(0, duration - 5000))
        audio_id = b.get("audio")
        if audio_id is not None and audio_id not in {a["id"] for a in audio}:
            raise HTTPError(400, "Piste audio invalide")
        sub_id = b.get("subtitle")
        sub_map = {s["id"]: s for s in subs}
        if sub_id not in (None, 0) and sub_id not in sub_map:
            raise HTTPError(400, "Sous-titres invalides")
        sub = sub_map.get(sub_id) if sub_id else None
        caps = parse_caps(b.get("caps"))
        # PGS: rendered by the browser when it can, burnt in otherwise
        pgs_client = bool(sub and sub.get("pgs") and caps.get("pgs") and not b.get("burn"))
        burn = sub["id"] if sub and not sub["overlay"] and not pgs_client else None
        if b.get("replace"):
            stop_stream(str(b["replace"]), uid)
        # "night" sound chosen by the person (louder dialogue, softer effects), otherwise the server's mix
        algo = "nightmode" if prefs.get("night_audio") else db.setting("downmix_algo", "none")
        p = plan(probe, audio_id, burn, quality, caps, algo,
                 float(db.setting("downmix_boost", "2") or 2), db.setting("tonemap", "hable"))
        if cap and p["mode"] == "transcode" and quality != "original":
            p["reasons"].append(f"débit limité à {cap / 1000:.1f} Mbit/s hors de la maison")
        elif requested == "auto" and p["mode"] == "transcode" and quality != "original" and kbps:
            p["reasons"].append(f"connexion à {kbps / 1000:.1f} Mbit/s")
        if b.get("cast"):
            p["cast"] = True  # played by a TV (Chromecast, AirPlay): stream address usable without a session
        if p["mode"] == "direct" and (b.get("no_direct") or media.is_remote(src)):
            p["mode"] = "copy"  # the browser refused direct play, or remote stream (.strm, cold storage) relayed by Noxa
        if src != r["key"]:
            p["cold"] = True  # played from cold storage
            p["reasons"].append("lu depuis le stockage froid")
            if media.is_remote(src):
                ctx.cold.prefetch(r)  # brought back locally, with the next episodes: the next playbacks start right away
            if p["mode"] == "direct" and b.get("cold"):
                p["mode"] = "copy"  # trying the cold copy: direct play would read the library file
        sid = secrets.token_urlsafe(12)
        try:
            kf = keyframes_for(r) if p["mode"] == "copy" and src == r["key"] else None
            actual = ctx.transcoder.start(sid, src, p, offset, duration, kf)
        except Busy as e:
            raise HTTPError(503, str(e))
        except media.MediaError as e:
            raise HTTPError(502, f"Lecture impossible : {e}")
        now = int(time.time())
        c = card(r)
        title = c["title"] if c["type"] == "movie" else f"{c.get('show')} · S{c.get('season')}E{c.get('episode')}"
        db.run("INSERT INTO streams(id,user_id,plex_session,rating_key,params,title,quality,position_ms,created_at,last_seen) "
               "VALUES(?,?,?,?,?,?,?,?,?,?)", (sid, uid, sid, rk, json.dumps(p), title, quality, actual, now, now))
        if r["type"] != "extra":
            upsert_meta(uid, c)
        nxt = next_episode(r)
        if b.get("playlist"):
            nxt = x.playlist_next(req.user, b["playlist"], r["id"]) if str(b["playlist"]).isdigit() else None
        elif b.get("shuffle") and r["type"] == "episode" and str(b["shuffle"]) == str(r["show_id"]):
            # shuffle of a show: another random episode, preferably not watched yet
            pick = x.ITEM_SQL + "WHERE i.show_id=? AND i.type='episode' AND i.id<>? {} ORDER BY random() LIMIT 1"
            nxt = db.one(pick.format("AND NOT EXISTS (SELECT 1 FROM progress pr WHERE pr.user_id=? AND "
                                     "pr.rating_key=CAST(i.id AS TEXT) AND pr.watched=1)"), (r["show_id"], r["id"], uid)) \
                or db.one(pick.format(""), (r["show_id"], r["id"]))
        if ctx.subtitles.missing(r):
            ctx.subtitles.ensure_now(r)
        elif ctx.subtitles.needs_trick(r):
            ctx.subtitles.enqueue(r["id"])  # thumbnails: in the background, after the playback
        if nxt and ctx.subtitles.missing(nxt):
            ctx.subtitles.enqueue(nxt["id"], urgent=True)  # capped rate so as not to disturb this stream
        url = f"/api/stream/{sid}/file" if p["mode"] == "direct" else f"/api/stream/{sid}/main.m3u8"
        return {
            "stream": sid, "mode": p["mode"], "reasons": [i18n.tr(r) for r in p["reasons"]], "url": url, "offset": actual,
            "duration": duration, "quality": requested, "auto_quality": quality if requested == "auto" else None,
            "bandwidth": kbps, "source_kbps": source_kbps(probe, r["file_size"] or 0, r["duration_ms"] or 0), "item": c, "audio": audio, "subtitles": subs,
            "audio_selected": p["audio_index"], "subtitle_selected": sub["id"] if sub else 0,
            "subtitle_overlay": f"/api/items/{rk}/subtitles/{sub['id']}" if sub and sub["overlay"] else None,
            "subtitle_ass": f"/api/items/{rk}/subtitles/{sub['id']}/ass" if sub and sub.get("ass") else None,
            "subtitle_pgs": f"/api/items/{rk}/subtitles/{sub['id']}/sup" if pgs_client else None,
            "markers": markers_for(r), "chapters": chapters_for(r), "next": card(nxt) if nxt else None,
        }

    VIDEO_CAPS = {"h264", "hevc", "hevc10", "av1", "av1_10", "vp9", "mpeg2video", "vc1"}
    AUDIO_CAPS = {"aac", "mp3", "ac3", "eac3", "flac", "opus", "dts", "truehd", "vorbis"}
    CONTAINER_CAPS = {"mp4", "mov", "webm", "matroska", "mpegts"}

    def parse_caps(c):
        """Decoding profile declared by the browser."""
        if not isinstance(c, dict):
            return {"video": {"h264"}, "audio": {"aac", "mp3"}, "containers": {"mp4", "mov"}, "pgs": False}
        pick = lambda key, allowed: {x for x in (c.get(key) or []) if isinstance(x, str) and x in allowed}
        return {"video": pick("video", VIDEO_CAPS) or {"h264"}, "audio": pick("audio", AUDIO_CAPS) or {"aac"},
                "containers": pick("containers", CONTAINER_CAPS) or {"mp4"}, "pgs": bool(c.get("pgs")),
                # native app (Android TV): direct play of MKV, multichannel sound passed through as is
                "native": c.get("native") is True, "multichannel": c.get("multichannel") is True}

    kf_cache = {}

    def keyframes_for(r):
        key = (r["id"], r["file_mtime"])
        if key not in kf_cache:
            if len(kf_cache) > 200:
                kf_cache.clear()
            kf_cache[key] = mkv_keyframes(r["key"]) if (r["key"] or "").lower().endswith((".mkv", ".mk3d")) else None
        return kf_cache[key]

    def own_stream(req, sid):
        """Stream of the signed-in person; or, without a session, a stream started for a TV (Chromecast, AirPlay): the TV
        fetches the video itself, without the browser's cookie. Its address (random 96-bit id, valid for
        the duration of the playback) is then enough."""
        if req.user:
            st = db.one("SELECT * FROM streams WHERE id=? AND user_id=?", (sid, req.user["id"]))
        else:
            st = db.one("SELECT * FROM streams WHERE id=?", (sid,))
            if st and not json.loads(st["params"] or "{}").get("cast"):
                st = None
        if not st:
            raise HTTPError(404, "Flux expiré")
        now = int(time.time())
        if now - st["last_seen"] >= 15:
            db.run("UPDATE streams SET last_seen=? WHERE id=?", (now, sid))
        return st

    @app.route("GET", f"/api/stream/{SID}/main.m3u8", auth=None)
    def stream_playlist(req):
        sid = req.params["sid"]
        st = own_stream(req, sid)
        try:
            text = ctx.transcoder.playlist(sid)
        except StreamError as e:
            raise HTTPError(404, str(e))
        return cast_cors(st, Response(text, 200, "application/vnd.apple.mpegurl", {"Cache-Control": "no-store"}))

    def cast_cors(st, resp):
        """Stream started for a TV: the Chromecast's player reads it from a Google page (another origin)."""
        if json.loads(st["params"] or "{}").get("cast"):
            resp.headers["Access-Control-Allow-Origin"] = "*"
            resp.headers["Access-Control-Expose-Headers"] = "Content-Length, Content-Range"
        return resp

    def segment_response(path, ctype):
        with open(path, "rb") as f:
            data = f.read()
        return Response(data, 200, ctype, {"Cache-Control": "no-store"})

    @app.route("GET", f"/api/stream/{SID}/init.mp4", auth=None)
    def stream_init(req):
        sid = req.params["sid"]
        st = own_stream(req, sid)
        db.release()  # the wait can be long: the SQLite connection is not kept
        try:
            return cast_cors(st, segment_response(ctx.transcoder.init(sid), "video/mp4"))
        except StreamError as e:
            raise HTTPError(502, str(e))

    @app.route("GET", f"/api/stream/{SID}/(?P<seg>\\d{{1,6}}\\.m4s)", auth=None)
    def stream_segment(req):
        sid = req.params["sid"]
        st = own_stream(req, sid)
        db.release()
        try:
            return cast_cors(st, segment_response(ctx.transcoder.segment(sid, req.params["seg"]), "video/iso.segment"))
        except StreamError as e:
            raise HTTPError(404, str(e))

    @app.route("GET", f"/api/items/{RK}/subtitles/(?P<sub>\\d{{1,6}})/sup")
    def item_subtitles_sup(req):
        r = require_item(req.user, req.params["rk"])
        data, until = ctx.subtitles.read_sup(r, int(req.params["sub"])), None
        if data is None:
            part = ctx.subtitles.partial(r, int(req.params["sub"]), "sup")
            if not part:
                raise HTTPError(404, "Sous-titres PGS indisponibles")
            data, until = part
        return Response(data, 200, "application/octet-stream", until_headers(until))

    @app.route("GET", f"/api/stream/{SID}/file", auth=None)
    def stream_file(req):
        st = own_stream(req, req.params["sid"])
        r = db.one("SELECT id, key FROM items WHERE id=?", (int(st["rating_key"]),))
        src = ctx.cold.source(r) if r else None
        if not src or media.is_remote(src) or not os.path.isfile(src):
            raise HTTPError(404, "Fichier introuvable")
        return cast_cors(st, file_response(req, src, ctype=file_type(src)))

    def file_type(path):
        low = (path or "").lower()
        return ("video/mp4" if low.endswith((".mp4", ".m4v", ".mov")) else "video/x-matroska"
                if low.endswith((".mkv", ".mk3d")) else "video/mp2t" if low.endswith((".ts", ".m2ts")) else "video/webm")

    def file_response(req, path, ctype=None):
        size = os.path.getsize(path)
        start, end, status = 0, size - 1, 200
        rng = (req.headers.get("Range") or "").strip()
        if rng:
            m = re.match(r"^bytes=(\d*)-(\d*)$", rng)
            if not m or (not m.group(1) and not m.group(2)):
                raise HTTPError(416, "Plage invalide")
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                return Response(b"", 416, "text/plain", {"Content-Range": f"bytes */{size}"})
            status = 206
        length = end - start + 1
        f = open(path, "rb")
        f.seek(start)

        def gen():
            left = length
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        low = path.lower()
        ctype = ctype or ("video/mp4" if low.endswith((".mp4", ".m4v", ".mov")) else "video/x-matroska"
                          if low.endswith((".mkv", ".mk3d")) else "video/mp2t" if low.endswith((".ts", ".m2ts")) else "video/webm")
        return Response(stream=gen(), status=status, content_type=ctype, length=length, headers=headers,
                        on_close=f.close)

    def record_progress(user, r, pos, dur, state="playing", sid="", ended=False):
        """Playback position of a user (Noxa interface and apps). -> watched just now?"""
        uid = user["id"]
        rk = str(r["id"])
        if r["type"] == "extra":  # extras leave neither a resume point nor history
            if sid and state == "stopped":
                stop_stream(sid, uid)
            elif sid:
                ctx.transcoder.touch(sid)
                db.run("UPDATE streams SET last_seen=? WHERE id=? AND user_id=?", (int(time.time()), sid, uid))
            return False
        row = db.one("SELECT * FROM progress WHERE user_id=? AND rating_key=?", (uid, rk))
        if not row:
            upsert_meta(uid, card(r))
            row = db.one("SELECT * FROM progress WHERE user_id=? AND rating_key=?", (uid, rk))
        dur = dur or row["duration_ms"]
        finished = bool(ended) or (dur > 0 and pos >= dur * WATCHED_RATIO)
        watched_now = False
        now = int(time.time())
        if finished:
            if row["position_ms"] > 0 or not row["watched"]:
                c = json.loads(row["meta"])
                c["id"] = rk
                set_watched(uid, c, True)
                watched_now = True
        else:
            db.run("UPDATE progress SET position_ms=?, duration_ms=?, updated_at=? WHERE user_id=? AND rating_key=?",
                   (pos, dur, now, uid, rk))
        if sid and db.scalar("SELECT 1 FROM streams WHERE id=? AND user_id=?", (sid, uid)):
            if state == "stopped":
                stop_stream(sid, uid)
            else:
                db.run("UPDATE streams SET position_ms=?, state=?, last_seen=? WHERE id=?", (pos, state, now, sid))
                ctx.transcoder.touch(sid)
        return watched_now

    @app.route("POST", "/api/progress")
    def progress(req):
        b = req.json()
        rk = str(b.get("id") or "")
        if not rk.isdigit():
            raise HTTPError(400, "Identifiant invalide")
        try:
            pos = max(0, int(b.get("position") or 0))
            dur = max(0, int(b.get("duration") or 0))
        except (TypeError, ValueError):
            raise HTTPError(400, "Position invalide")
        state = b.get("state") if b.get("state") in ("playing", "paused", "stopped") else "playing"
        r = require_item(req.user, rk)
        watched = record_progress(req.user, r, pos, dur, state, str(b.get("stream") or ""), b.get("ended"))
        out = {"ok": True, "watched": watched}
        conv = ctx.transcoder.get(str(b.get("stream") or "")) if b.get("stream") else None
        if conv is not None and conv.speed is not None:
            # conversion speed (× real time): below ×1, stuttering comes from the server, not the connection
            out["speed"] = conv.speed
        screen = ctx.account_limits.count(req.user, str(b.get("stream") or ""), state)
        if screen:
            # screen time: the player warns a few minutes before, then stops
            out["screen"] = {"left": screen["left"], "blocked": screen["blocked"], "reason": screen["reason"],
                             "bedtime": screen["bedtime"]}
        return out

    # ------------------------------------------------------------ downloads (offline)
    JID = r"(?P<jid>[A-Za-z0-9_-]{8,20})"

    def own_job(req):
        job = ctx.downloads.get(req.params["jid"], req.user["id"])
        if not job:
            raise HTTPError(404, "Téléchargement introuvable : relancez-le")
        return job

    DL_QUALITIES = ("auto", "1080p", "720p", "480p")

    def download_plan(req, b, quality):
        """Preparation plan of a download for THIS device: only what it cannot play is converted."""
        if db.setting("downloads", "1") != "1":
            raise HTTPError(403, "Les téléchargements sont désactivés par l'administrateur")
        rk = str(b.get("id") or "")
        if not rk.isdigit():
            raise HTTPError(400, "Identifiant invalide")
        r = require_item(req.user, rk)
        if r["type"] not in ("movie", "episode"):
            raise HTTPError(400, "Seuls les films et les épisodes se téléchargent")
        src, cold_probe = ctx.cold.resolve(r)
        if not src:
            raise HTTPError(404, "Fichier introuvable : le partage est-il monté ?")
        r = {**dict(r), "key": src}  # prepared from the file, or from its cold copy
        if cold_probe:
            r["probe"] = cold_probe  # compressed copy: its tracks
            r["file_size"] = os.path.getsize(src) if not media.is_remote(src) else r["file_size"]
        probe = json.loads(r["probe"] or "{}")
        audio, subs = stream_lists(probe)
        if quality not in DL_QUALITIES and quality not in QUALITY:
            raise HTTPError(400, "Qualité invalide")
        audio_id = b.get("audio")
        if audio_id is not None and audio_id not in {a["id"] for a in audio}:
            raise HTTPError(400, "Piste audio invalide")
        burn = b.get("burn")  # picture subtitles (PGS, VobSub): burnt into the downloaded video
        if burn is not None and burn not in {s["id"] for s in subs if not s["overlay"]}:
            raise HTTPError(400, "Sous-titres à incruster invalides")
        caps = parse_caps(b.get("caps"))
        caps["containers"] = {"mp4"}  # the kept file is an MP4
        p = plan(probe, audio_id, burn, "original" if quality == "auto" else quality, caps,
                 db.setting("downmix_algo", "none"), float(db.setting("downmix_boost", "2") or 2),
                 db.setting("tonemap", "hable"))
        if p["mode"] == "direct" and media.is_remote(r["key"]):
            p["mode"] = "copy"  # remote stream (.strm, cold storage): turned into a file
        duration = probe.get("duration") or (r["duration_ms"] or 0) / 1000
        if p["mode"] == "direct":
            size = r["file_size"] or 0
        elif p["mode"] == "copy":  # video copied, sound in stereo AAC
            size = int((r["file_size"] or 0) * 0.95) if not media.is_strm(r["key"]) else 0  # cold copy: same size
        else:
            size = int((p["kbps"] + 192) * 1000 / 8 * duration)
        return r, p, duration, size

    @app.route("POST", "/api/downloads/options")
    def download_options(req):
        """For each quality: size and whether a conversion is needed (shown by the download dialog)."""
        b = req.json()
        out = []
        for q in DL_QUALITIES:
            r, p, _, size = download_plan(req, b, q)
            out.append({"quality": q, "convert": p["mode"] == "transcode", "size": size,
                        "height": p["height"] if p["mode"] == "transcode" else p["src_height"],
                        "reasons": [i18n.tr(r) for r in p["reasons"]]})
        return {"options": out}

    @app.route("POST", "/api/downloads")
    def download_request(req):
        b = req.json()
        r, p, duration, _ = download_plan(req, b, b.get("quality") or "auto")
        if p["mode"] == "transcode" and ctx.limits()[1] == 0:
            raise HTTPError(403, "Ce titre doit être converti pour être téléchargé, et la conversion est désactivée sur ce serveur")
        try:
            job = ctx.downloads.request(req.user["id"], r, p, duration, progressive=b.get("progressive") is True)
        except DownloadError as e:
            raise HTTPError(429, str(e))
        out = job.view()
        out["estimate"] = job.size or ctx.downloads._estimate(job)
        return out

    @app.route("GET", f"/api/downloads/{JID}")
    def download_status(req):
        return own_job(req).view()

    @app.route("GET", f"/api/downloads/{JID}/file")
    def download_file(req):
        job = own_job(req)
        path = job.path
        if job.state != "ready":
            # transfer during the preparation: only a part already written (range explicitly requested)
            m = re.match(r"^bytes=(\d+)-(\d+)$", (req.headers.get("Range") or "").strip())
            if not (job.progressive and job.state == "preparing" and job.part and m and int(m.group(2)) < job.ready):
                raise HTTPError(409, "Pas encore prêt")
            path = job.part
        db.release()  # long transfer: no database connection meanwhile
        try:
            resp = file_response(req, path)
        except FileNotFoundError:
            # preparation finished meanwhile: the file is renamed to its final name just before the job turns
            # "ready", so the state can still read "preparing" here
            final = os.path.join(os.path.dirname(path), "video.mp4")
            if path != job.part or not os.path.isfile(final):
                raise
            resp = file_response(req, final)
        resp.headers["Content-Type"] = "video/mp4"
        return resp

    @app.route("DELETE", f"/api/downloads/{JID}")
    def download_done(req):
        ctx.downloads.delete(req.params["jid"], req.user["id"])
        return {"ok": True}

    @app.route("POST", "/api/progress/offline")
    def progress_offline(req):
        """Positions saved offline, sent back when the connection returns (the most recent wins)."""
        items = req.json().get("items")
        if not isinstance(items, list) or len(items) > 500:
            raise HTTPError(400, "Liste invalide")
        done = 0
        for it in items:
            try:
                rk, pos, dur, at = str(int(it["id"])), max(0, int(it["position"])), max(0, int(it.get("duration") or 0)), int(it["at"])
                r = require_item(req.user, rk)
            except (KeyError, TypeError, ValueError, HTTPError):
                continue
            row = db.one("SELECT updated_at FROM progress WHERE user_id=? AND rating_key=?", (req.user["id"], rk))
            if row and row["updated_at"] > at:
                continue  # watched since on another device: no going back
            record_progress(req.user, r, pos, dur, "stopped", "", bool(it.get("ended")))
            done += 1
        return {"ok": True, "applied": done}

    @app.route("POST", "/api/stop")
    def stop(req):
        stop_stream(str(req.json().get("stream") or ""), req.user["id"])
        return {"ok": True}

    x.__dict__.update(stop_stream=stop_stream, record_progress=record_progress, file_response=file_response,
                      keyframes_for=keyframes_for)
