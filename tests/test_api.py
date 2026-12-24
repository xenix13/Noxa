"""End-to-end tests: real video files (ffmpeg), fake TMDB.

python3 -m unittest discover -s tests -t .
"""
import http.cookiejar
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.fixtures import FakeSeerr, FakeTMDB, make_media  # noqa: E402

TMDB = FakeTMDB()
os.environ["SEANCE_TMDB_API"] = TMDB.url
os.environ["SEANCE_TMDB_IMG"] = TMDB.url + "/img"

from noxa.api import Ctx, build_app  # noqa: E402
from noxa.subtitles import parse_subtitles  # noqa: E402
from noxa.transcoder import plan  # noqa: E402
from noxa.web import Server, make_handler  # noqa: E402

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
MEDIA_CACHE = os.path.join(tempfile.gettempdir(), "seance-test-media-v6")


def media_root():
    if not os.path.isfile(os.path.join(MEDIA_CACHE, "ok")):
        shutil.rmtree(MEDIA_CACHE, ignore_errors=True)
        make_media(MEDIA_CACHE)
        open(os.path.join(MEDIA_CACHE, "ok"), "w").close()
    return MEDIA_CACHE


class Client:
    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar),
                                                  urllib.request.ProxyHandler({}))

    def call(self, method, path, body=None, headers=None, csrf=True, raw=False, raw_body=None):
        h = {"Content-Type": "application/json"}
        if csrf:
            h["X-Noxa"] = "1"
        h.update(headers or {})
        data = json.dumps(body).encode() if body is not None else (b"" if method != "GET" else None)
        if raw_body is not None:
            data = raw_body
        req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with self.opener.open(req, timeout=120) as r:
                content, status, hdrs = r.read(), r.status, dict(r.headers)
        except urllib.error.HTTPError as e:
            content, status, hdrs = e.read(), e.code, dict(e.headers)
        if raw:
            return status, content, hdrs
        try:
            return status, json.loads(content)
        except json.JSONDecodeError:
            return status, content


def hls_segment(client, url, n=None, at=None):
    """VOD playlist + fMP4 init + segment n (or the one holding `at` seconds) -> (n, readable bytes)."""
    st, pl, _ = client.call("GET", url, raw=True)
    assert st == 200, pl
    durs = [float(l[8:].split(",")[0]) for l in pl.decode().splitlines() if l.startswith("#EXTINF:")]
    if n is None:
        t, n = 0.0, 0
        for i, d in enumerate(durs):
            if t <= at < t + d:
                n = i
                break
            t += d
    base = url.rsplit("/", 1)[0]
    st, init, _ = client.call("GET", base + "/init.mp4", raw=True)
    assert st == 200, init
    st, seg, _ = client.call("GET", f"{base}/{n}.m4s", raw=True)
    assert st == 200, seg
    return n, init + seg, durs


def first_pts(data, kind):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", kind, "-show_entries", "packet=pts_time",
                          "-of", "csv=p=0", "-read_intervals", "%+#1", "-i", "-"], input=data,
                         capture_output=True, timeout=30).stdout.decode().split()
    return float(out[0].strip(","))


def wait_scan(client, timeout=180):
    deadline = time.time() + timeout
    time.sleep(0.3)
    while time.time() < deadline:
        st, s = client.call("GET", "/api/admin/scan")
        if not s["running"]:
            return s
        time.sleep(0.3)
    raise AssertionError("scan trop long")


def ffprobe_codec(data):
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                        "-of", "csv=p=0", "-i", "-"], input=data, capture_output=True, timeout=30)
    return p.stdout.decode().split()[0] if p.stdout.strip() else ""


class SeanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = media_root()
        cls.work = tempfile.mkdtemp()
        cls.media = os.path.join(cls.work, "media")
        shutil.copytree(root, cls.media)
        from noxa import scanner
        scanner.RECENT_SECONDS = 0  # the test files were just created
        cls.ctx = Ctx(os.path.join(cls.work, "data"), STATIC)
        cls.server = Server(("127.0.0.1", 0), make_handler(build_app(cls.ctx)))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.admin = Client(cls.base)
        st, r = cls.admin.call("POST", "/api/setup", {"username": "alex", "password": "motdepasse1"},
                               headers={"X-Setup-Code": cls.ctx.setup_code})
        assert st == 200, r
        st, r = cls.admin.call("PUT", "/api/admin/settings", {"tmdb_key": TMDB.key})
        assert st == 200, r
        cls.libs = {}
        for name, kind, sub in (("Films", "movie", "films"), ("Séries", "show", "series"), ("Animes", "show", "animes")):
            wait_scan(cls.admin)
            st, lib = cls.admin.call("POST", "/api/admin/libraries",
                                     {"name": name, "kind": kind, "paths": [os.path.join(cls.media, sub)]})
            assert st == 200, lib
            cls.libs[name] = lib["id"]
        cls.scan = wait_scan(cls.admin)
        st, u = cls.admin.call("POST", "/api/admin/users", {
            "username": "lea", "password": "motdepasse2", "display_name": "Léa",
            "all_libraries": False, "libraries": [cls.libs["Films"], cls.libs["Animes"]]})
        assert st == 200, u
        cls.lea = Client(cls.base)
        assert cls.lea.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"})[0] == 200

    @classmethod
    def tearDownClass(cls):
        cls.ctx.transcoder.stop_all()
        cls.server.shutdown()
        shutil.rmtree(cls.work, ignore_errors=True)

    # helpers
    def items(self, lib, client=None):
        st, r = (client or self.admin).call("GET", f"/api/libraries/{self.libs[lib]}/items?size=100")
        self.assertEqual(st, 200, r)
        return {c["title"]: c for c in r["items"]}

    def movie(self, title):
        return self.items("Films")[title]

    def episodes(self, show_title, lib):
        show = self.items(lib)[show_title]
        st, d = self.admin.call("GET", f"/api/items/{show['id']}")
        out = []
        for s in d["seasons"]:
            st, eps = self.admin.call("GET", f"/api/items/{s['id']}/children")
            out += eps
        return show, d, out

    def test_sessions_last_while_used(self):
        db = self.ctx.db
        tv, web = Client(self.base), Client(self.base)
        tv.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"},
                headers={"User-Agent": "NoxaApp/4.5.3 (Android TV)"})
        web.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"}, headers={"User-Agent": "Firefox"})
        rows = {r["user_agent"]: r for r in db.all("SELECT * FROM sessions WHERE user_agent IN ('Firefox', ?)",
                                                    ("NoxaApp/4.5.3 (Android TV)",))}
        days = lambda r: round((r["expires_at"] - time.time()) / 86400)
        self.assertEqual(days(rows["NoxaApp/4.5.3 (Android TV)"]), 365)  # the apps: a year without use
        self.assertEqual(days(rows["Firefox"]), 30)
        # in use: the expiry moves back, and the cookie with it
        h = rows["Firefox"]["token_hash"]
        db.run("UPDATE sessions SET last_seen=last_seen-400, expires_at=? WHERE token_hash=?", (int(time.time()) + 86400, h))
        st, body, hdrs = web.call("GET", "/api/me", raw=True)
        self.assertEqual(st, 200)
        self.assertIn("Max-Age=2592000", hdrs.get("Set-Cookie", ""))
        self.assertEqual(days(db.one("SELECT expires_at FROM sessions WHERE token_hash=?", (h,))), 30)

    def test_admin_system_load(self):
        st, r = self.admin.call("GET", "/api/admin/system")
        self.assertEqual(st, 200, r)
        self.assertGreater(r["mem_total"], 0)
        self.assertIn("swap_used", r)
        self.assertGreaterEqual(r["ffmpeg"], 0)
        self.assertEqual(self.lea.call("GET", "/api/admin/system")[0], 403)

    def test_accented_usernames(self):
        import unicodedata
        st, u = self.admin.call("POST", "/api/admin/users", {"username": "Héloïse", "password": "M0t$de@passe!?%"})
        self.assertEqual(st, 200, u)
        # same account whatever the case or the form of the accents (é as one or two characters)
        self.assertEqual(self.admin.call("POST", "/api/admin/users", {"username": "HÉLOÏSE", "password": "motdepasse9"})[0], 409)
        for name in ("Héloïse", "héloïse", "HÉLOÏSE", unicodedata.normalize("NFD", "Héloïse")):
            c = Client(self.base)
            st, r = c.call("POST", "/api/login", {"username": name, "password": "M0t$de@passe!?%"})
            self.assertEqual(st, 200, (name, r))
        self.assertEqual(self.admin.call("POST", "/api/admin/users", {"username": "a b", "password": "motdepasse9"})[0], 400)
        self.assertEqual(self.admin.call("POST", "/api/admin/users", {"username": "x@y", "password": "motdepasse9"})[0], 400)
        self.admin.call("DELETE", f"/api/admin/users/{u['id']}")

    def test_public_api_v1(self):
        from tests.test_publicapi import check, response_schema
        st, k = self.lea.call("POST", "/api/me/apikeys", {"name": "Homepage"})
        self.assertEqual(st, 200, k)
        app = Client(self.base)
        key = {"Authorization": "Bearer " + k["key"]}

        def get(path, schema_path, headers=key):
            st, r = app.call("GET", path, headers=headers, csrf=False)
            self.assertEqual(st, 200, (path, r))
            self.assertEqual(check(r, response_schema(schema_path)), [], path)
            return r

        self.assertEqual(get("/api/v1/info", "/api/v1/info", {})["api_version"], "1")
        self.assertEqual(app.call("GET", "/api/v1/me", csrf=False)[0], 401)
        self.assertEqual(get("/api/v1/me", "/api/v1/me")["username"], "lea")
        libs = get("/api/v1/libraries", "/api/v1/libraries")
        self.assertEqual(sorted(l["title"] for l in libs), ["Animes", "Films"])  # only what Léa may see
        films = next(l for l in libs if l["title"] == "Films")
        self.assertGreater(films["item_count"], 0)
        page = get(f"/api/v1/libraries/{films['id']}/items?size=2&sort=added&dir=desc",
                   "/api/v1/libraries/{id}/items")
        self.assertEqual(len(page["items"]), 2)
        self.assertGreater(page["total"], 2)
        self.assertEqual(app.call("GET", f"/api/v1/libraries/{films['id']}/items?sort=nope", headers=key,
                                  csrf=False)[0], 400)
        self.assertEqual(app.call("GET", f"/api/v1/libraries/{self.libs['Séries']}/items", headers=key,
                                  csrf=False)[0], 404)  # a library Léa may not see does not exist for her
        detail = get(f"/api/v1/items/{page['items'][0]['id']}", "/api/v1/items/{id}")
        self.assertIn("summary", detail)
        anime = next(l for l in libs if l["title"] == "Animes")
        show = get(f"/api/v1/libraries/{anime['id']}/items", "/api/v1/libraries/{id}/items")["items"][0]
        self.assertEqual(show["type"], "show")
        seasons = get(f"/api/v1/items/{show['id']}/children", "/api/v1/items/{id}/children")
        eps = get(f"/api/v1/items/{seasons[0]['id']}/children", "/api/v1/items/{id}/children")
        self.assertEqual((eps[0]["type"], eps[0]["show_id"]), ("episode", show["id"]))
        found = get("/api/v1/search?q=" + urllib.parse.quote(page["items"][0]["title"][:4]), "/api/v1/search")
        self.assertTrue(found["movies"])
        get("/api/v1/continue", "/api/v1/continue")
        self.assertLessEqual(len(get("/api/v1/recent?limit=3", "/api/v1/recent")), 3)
        stats = get("/api/v1/stats", "/api/v1/stats")
        self.assertIsNone(stats["active_sessions"])  # not an administrator
        self.assertEqual(stats["libraries"], 2)
        self.assertEqual(app.call("GET", "/api/v1/sessions", headers=key, csrf=False)[0], 403)
        st, ak = self.admin.call("POST", "/api/me/apikeys", {"name": "Homepage"})
        admin_key = {"X-Api-Key": ak["key"]}
        get("/api/v1/sessions", "/api/v1/sessions", admin_key)
        self.assertIsInstance(get("/api/v1/stats", "/api/v1/stats", admin_key)["active_sessions"], int)
        # writing: the account's own state (watched, resume point, watchlist), with the key and no CSRF header
        from tests.test_publicapi import write_schema

        def write(method, path, schema_path, body=None, status=200):
            st, r = app.call(method, path, body, headers=key, csrf=False)
            self.assertEqual(st, status, (path, r))
            if status == 200:
                self.assertEqual(check(r, write_schema(method, schema_path)), [], path)
            return r

        movie = page["items"][0]
        r = write("PUT", f"/api/v1/items/{movie['id']}/watched", "/api/v1/items/{id}/watched", {"watched": True})
        self.assertTrue(r["watched"])
        self.assertFalse(write("PUT", f"/api/v1/items/{movie['id']}/watched", "/api/v1/items/{id}/watched",
                               {"watched": False})["watched"])
        write("PUT", f"/api/v1/items/{movie['id']}/watched", "", {"watched": "yes"}, 400)
        pos = movie["duration_ms"] // 3  # (test files last a few seconds)
        r = write("PUT", f"/api/v1/items/{movie['id']}/position", "/api/v1/items/{id}/position", {"position_ms": pos})
        self.assertEqual(r["position_ms"], pos)
        write("PUT", f"/api/v1/items/{show['id']}/position", "", {"position_ms": 5}, 400)  # a show has no position
        r = write("PUT", f"/api/v1/items/{seasons[0]['id']}/watched", "/api/v1/items/{id}/watched", {"watched": True})
        self.assertTrue(all(e["watched"] for e in get(f"/api/v1/items/{seasons[0]['id']}/children", "/api/v1/items/{id}/children")))
        self.assertTrue(write("PUT", f"/api/v1/watchlist/{eps[0]['id']}", "/api/v1/watchlist/{id}")["in_watchlist"])
        self.assertEqual([c["id"] for c in get("/api/v1/watchlist", "/api/v1/watchlist")], [show["id"]])  # its show
        self.assertFalse(write("DELETE", f"/api/v1/watchlist/{show['id']}", "/api/v1/watchlist/{id}")["in_watchlist"])
        self.assertEqual(get("/api/v1/watchlist", "/api/v1/watchlist"), [])
        write("PUT", f"/api/v1/watchlist/{self.libs['Séries']}0", "", None, 404)

    # ------------------------------------------------------------- scan / meta
    def test_scan_counts_and_unrecognized(self):
        st, r = self.admin.call("GET", "/api/admin/libraries")
        by = {l["name"]: l for l in r["libraries"]}
        self.assertEqual(by["Films"]["counts"].get("movie"), 3)
        self.assertEqual(by["Séries"]["counts"], {"show": 1, "season": 2, "episode": 4})
        self.assertEqual(by["Animes"]["counts"], {"show": 1, "season": 1, "episode": 2})
        st, s = self.admin.call("GET", "/api/admin/scan")
        self.assertFalse(s["errors"], s["errors"])

    def test_tmdb_metadata(self):
        m = self.items("Films")
        self.assertEqual(set(m), {"Le Grand Voyage", "Nuit polaire", "Brume"})
        st, d = self.admin.call("GET", f"/api/items/{m['Le Grand Voyage']['id']}")
        self.assertEqual(d["genres"], ["Aventure", "Drame"])
        self.assertEqual(d["tmdb_id"], 5001)
        self.assertEqual(d["cast"][0]["name"], "Actrice Une")
        self.assertEqual(d["content_rating"], "U")
        st, d = self.admin.call("GET", f"/api/items/{m['Nuit polaire']['id']}")
        self.assertEqual(d["summary"], "English overview.")  # English fallback
        self.assertEqual(d["year"], 2021)
        st, d = self.admin.call("GET", f"/api/items/{m['Brume']['id']}")
        self.assertEqual(d["tmdb_id"], 5003)  # from the .nfo
        show, d, eps = self.episodes("Les Veilleurs", "Séries")
        self.assertEqual([(e["season"], e["episode"], e["title"]) for e in eps],
                         [(1, 1, "Titre 1x1"), (1, 2, "Titre 1x2"), (1, 3, "Titre 1x3"), (2, 1, "Titre 2x1")])
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        self.assertEqual(d["genres"], ["Animation"])
        self.assertEqual([e["title"] for e in eps], ["Titre 1x1", "Titre 1x2"])

    def test_images(self):
        m = self.movie("Le Grand Voyage")
        row = self.ctx.db.one("SELECT poster, backdrop FROM items WHERE id=?", (int(m["id"]),))
        self.assertTrue(row["poster"].startswith("local:"))  # poster.jpg prioritaire
        self.assertEqual(row["backdrop"], "tmdb:/b5001.jpg")
        for path in (m["thumb"], m["art"]):
            st, body, h = self.admin.call("GET", f"/api/img?p={path}&w=200&h=300", raw=True)
            self.assertEqual(st, 200, path)
            self.assertEqual(body[:2], b"\xff\xd8")
        show, d, eps = self.episodes("Les Veilleurs", "Séries")
        st, body, h = self.admin.call("GET", f"/api/img?p={eps[0]['thumb']}&w=320&h=180", raw=True)
        self.assertEqual(st, 200)
        for bad in ("/etc/passwd", "/library/metadata/1/../../x", "/library/metadata/1/poster/1"):
            self.assertEqual(self.admin.call("GET", "/api/img?p=" + bad, raw=True)[0], 400, bad)

    def test_search_folds_accents(self):
        st, r = self.lea.call("GET", "/api/search?q=NUIT")
        self.assertEqual([c["title"] for c in r["movies"]], ["Nuit polaire"])
        st, r = self.lea.call("GET", "/api/search?q=veilleurs")
        self.assertEqual(r["shows"], [])  # Léa has no access to Séries
        st, r = self.admin.call("GET", "/api/search?q=veilleurs")
        self.assertEqual(len(r["shows"]), 1)
        st, r = self.admin.call("GET", "/api/search?q=100%")
        self.assertEqual(st, 200)

    def test_genre_filter(self):
        st, g = self.admin.call("GET", f"/api/libraries/{self.libs['Films']}/genres")
        self.assertIn("Drame", [x["id"] for x in g])
        st, r = self.admin.call("GET", f"/api/libraries/{self.libs['Films']}/items?genre=Thriller")
        self.assertEqual([c["title"] for c in r["items"]], ["Nuit polaire"])

    # --------------------------------------------------------------- lecture
    def test_plan_decisions(self):
        p = {"container": "matroska,webm", "bitrate": 3_000_000,
             "video": {"index": 0, "codec": "h264", "profile": "High 10", "pix_fmt": "yuv420p10le", "height": 1080},
             "audio": [{"index": 1, "codec": "flac", "channels": 2}]}
        r = plan(p)
        self.assertEqual(r["mode"], "transcode")
        self.assertIn("10 bits", " ".join(r["reasons"]))
        p["video"].update(profile="High", pix_fmt="yuv420p")
        self.assertEqual(plan(p)["mode"], "copy")
        self.assertEqual(plan(p, quality="720p")["mode"], "transcode")
        # sous-titres image (PGS) : incrustation par overlay, donc transcodage
        from noxa.transcoder import build_command
        p["subs"] = [{"index": 2, "codec": "hdmv_pgs_subtitle"}]
        p["video"]["width"] = 1920
        r = plan(p, burn_index=2)
        self.assertEqual(r["mode"], "transcode")
        self.assertIn("sous-titres incrustés", r["reasons"])
        cmd = build_command("/x.mkv", r, 12.5, "/tmp/out", 2)
        self.assertIn("[0:2]format=yuva420p[s];[0:0][s]overlay=eof_action=pass:repeatlast=0[o];[o]format=yuv420p[v]", cmd)
        self.assertEqual(cmd[cmd.index("-ss") + 1], "12.500")
        self.assertEqual(cmd[cmd.index("-canvas_size") + 1], "1920x1080")  # "unspecified size" avoided
        self.assertEqual(cmd[cmd.index("-start_number") + 1], "2")
        self.assertIn("-copyts", cmd)
        # remux: aim just after the keyframe
        cmd = build_command("/x.mkv", plan(dict(p, video=dict(p["video"], profile="High", pix_fmt="yuv420p"))), 12.0,
                            "/tmp/out")
        self.assertEqual(cmd[cmd.index("-ss") + 1], "12.250")
        # browser profile: HEVC played as is when it can, otherwise converted; 10-bit apart
        hevc = {"container": "matroska,webm", "bitrate": 0, "video": {"index": 0, "codec": "hevc", "profile": "Main 10",
                "pix_fmt": "yuv420p10le", "height": 1080}, "audio": [{"index": 1, "codec": "eac3", "channels": 6,
                                                                       "layout": "5.1(side)"}]}
        caps = {"video": {"h264", "hevc"}, "audio": {"aac", "eac3"}, "containers": {"mp4"}}
        self.assertEqual(plan(hevc, caps=caps)["mode"], "transcode")
        caps["video"].add("hevc10")
        r = plan(hevc, caps=caps, algo="dave750", boost=1.5)
        self.assertEqual((r["mode"], r["acopy"]), ("copy", False))  # 5.1: mixed to stereo by Noxa
        self.assertTrue(r["audio_filter"].startswith("pan=stereo|c0=0.5*c2+0.707*c0"), r["audio_filter"])
        self.assertIn("volume=1.5", r["audio_filter"])
        self.assertIn("hvc1", build_command("/x.mkv", r, 0, "/tmp/out"))
        # an H.264/AAC MP4 is played directly, unless the 2nd audio track is chosen
        mp4 = {"container": "mov,mp4,m4a,3gp,3g2,mj2", "bitrate": 0,
               "video": {"index": 0, "codec": "h264", "profile": "High", "pix_fmt": "yuv420p", "height": 720},
               "audio": [{"index": 1, "codec": "aac", "channels": 2}, {"index": 2, "codec": "aac", "channels": 2}]}
        self.assertEqual(plan(mp4)["mode"], "direct")
        self.assertEqual(plan(mp4, audio_index=2)["mode"], "copy")
        # native player (TV app): MKV played as is, 5.1 audio passed to the amplifier
        mkv = {"container": "matroska,webm", "bitrate": 0,
               "video": {"index": 0, "codec": "h264", "profile": "High", "pix_fmt": "yuv420p", "height": 1080},
               "audio": [{"index": 1, "codec": "dts", "channels": 6}, {"index": 2, "codec": "ac3", "channels": 6}]}
        native = {"video": {"h264", "hevc"}, "audio": {"aac", "ac3", "dts"}, "containers": {"matroska", "mp4"},
                  "native": True, "multichannel": True}
        self.assertEqual(plan(mkv, caps=native)["mode"], "direct")
        self.assertEqual(plan(mkv, caps=native, audio_index=2)["mode"], "direct")  # track chosen by the player
        browser = {"video": {"h264"}, "audio": {"aac", "ac3"}, "containers": {"mp4"}}
        self.assertEqual(plan(mkv, caps=browser)["mode"], "copy")
        r = plan(mkv, caps=dict(native, containers={"mp4"}), audio_index=2)
        self.assertEqual((r["mode"], r["acopy"]), ("copy", True))  # remux: AC3 5.1 kept
        # TV app: timestamps shifted so that no segment starts before zero; the browser keeps them as they are
        cmd = build_command("/x.mkv", r, 0, "/tmp/out")
        self.assertEqual(cmd[cmd.index("-output_ts_offset") + 1], "1")
        self.assertNotIn("-output_ts_offset", build_command("/x.mkv", plan(mkv, caps=browser), 0, "/tmp/out"))

    def test_tv_segments_never_start_before_zero(self):
        """DTS 5.1 converted to AAC for the TV app: the first audio segment started at -1024 and ExoPlayer
        stopped with "Top bit not zero: -1024" (real ffmpeg, start of the movie and after a seek)."""
        import struct, glob
        from noxa import media
        from noxa.transcoder import build_command, plan
        src = os.path.join(self.work, "dts51.mkv")
        subprocess.run([media.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
                        "-f", "lavfi", "-i", "sine=f=440:r=48000", "-filter_complex", "[1:a]pan=5.1|c0=c0|c1=c0|c2=c0|c3=c0|c4=c0|c5=c0[a]",
                        "-map", "0:v", "-map", "[a]", "-t", "14", "-c:v", "libx264", "-g", "48", "-c:a", "ac3", src], check=True)
        caps = {"video": {"h264"}, "audio": {"aac"}, "containers": {"mp4"}, "native": True, "multichannel": True}
        r = plan(media.probe(src), caps=caps)
        self.assertEqual((r["mode"], r["acopy"]), ("copy", False))

        def starts(path):
            b, out, track = open(path, "rb").read(), [], None
            def walk(off, end):
                nonlocal track
                while off + 8 <= end:
                    size, kind = struct.unpack(">I4s", b[off:off + 8])
                    if kind in (b"moof", b"traf"):
                        walk(off + 8, off + size)
                    elif kind == b"tfhd":
                        track = struct.unpack(">I", b[off + 12:off + 16])[0]
                    elif kind == b"tfdt":
                        v1 = b[off + 8] == 1
                        out.append((track, struct.unpack(">q" if v1 else ">i", b[off + 12:off + (20 if v1 else 16)])[0]))
                    off += size or end
            walk(0, len(b))
            return out
        for start in (0, 6):
            out = os.path.join(self.work, f"tvseg{start}")
            os.makedirs(out, exist_ok=True)
            subprocess.run(build_command(src, r, start, out), check=True, capture_output=True)
            first = os.path.join(out, "0.m4s")
            values = starts(first)
            self.assertEqual(len(values), 2, values)  # video and audio
            self.assertTrue(all(v >= 0 for _t, v in values), values)

    def test_hardware_transcoding(self):
        """NVIDIA / VAAPI commands, refusal of a missing engine, automatic fallback to the processor."""
        from noxa.transcoder import build_command, plan
        p = {"container": "matroska,webm", "bitrate": 3_000_000, "subs": [{"index": 2, "codec": "hdmv_pgs_subtitle"}],
             "video": {"index": 0, "codec": "hevc", "profile": "Main 10", "pix_fmt": "yuv420p10le", "height": 1080,
                       "width": 1920}, "audio": [{"index": 1, "codec": "aac", "channels": 2}]}
        r = plan(p, quality="720p")
        nv = build_command("/x.mkv", r, 0, "/tmp/out", hw={"engine": "nvenc", "device": ""})
        self.assertLess(nv.index("-hwaccel"), nv.index("-i"))  # decoding by the card: input option
        self.assertEqual(nv[nv.index("-codec:v:0") + 1], "h264_nvenc")
        self.assertIn("scale=-2:720:flags=bicubic,format=yuv420p", nv)
        va = build_command("/x.mkv", plan(p, burn_index=2), 0, "/tmp/out", hw={"engine": "vaapi", "device": "/dev/dri/renderD128"})
        self.assertIn("vaapi=va:/dev/dri/renderD128", va)
        self.assertEqual(va[va.index("-codec:v:0") + 1], "h264_vaapi")
        self.assertTrue(va[va.index("-filter_complex") + 1].endswith("[o]format=nv12,hwupload[v]"))  # burn-in then upload to the card
        cp = build_command("/x.mkv", plan(dict(p, video=dict(p["video"], codec="h264", profile="High", pix_fmt="yuv420p"))),
                           0, "/tmp/out", hw={"engine": "nvenc", "device": ""})
        self.assertNotIn("-hwaccel", cp)  # remux: the card is useless
        # setting: only an engine that passes a real test is saved (no card on the test machine)
        st, r = self.admin.call("PUT", "/api/admin/settings", {"hw_engine": "nvenc"})
        self.assertEqual(st, 400)
        self.assertIn("Test du transcodage matériel en échec", r["error"])
        self.assertEqual(self.admin.call("PUT", "/api/admin/settings", {"hw_engine": "quantum"})[0], 400)
        self.assertEqual(self.admin.call("PUT", "/api/admin/settings", {"hw_engine": "vaapi", "hw_device": "/etc/passwd"})[0], 400)
        st, r = self.admin.call("GET", "/api/admin/settings")
        self.assertEqual(r["hw_engine"], "none")
        # card that refuses in the middle of playback: back to the processor, playback goes on
        self.ctx.db.set_setting("hw_engine", "vaapi")
        self.ctx.db.set_setting("hw_device", "/dev/dri/renderD199")
        try:
            row = self.ctx.db.one("SELECT key, probe, duration_ms FROM items WHERE title='Le Grand Voyage'")
            tp = dict(plan(json.loads(row["probe"])), mode="transcode")  # test file too small to force it
            t = self.ctx.transcoder
            t.start("hwtest", row["key"], tp, 0, row["duration_ms"])
            self.assertEqual(t.get("hwtest").hw["engine"], "vaapi")
            seg = t.segment("hwtest", "0.m4s")
            with open(seg, "rb") as f:
                self.assertGreater(len(f.read()), 1000)
            self.assertIsNone(t.stats("hwtest")["hw"])  # back on the processor
            t.stop("hwtest")
        finally:
            self.ctx.db.set_setting("hw_engine", "none")

    def test_direct_play_with_range(self):
        m = self.movie("Le Grand Voyage")
        st, p = self.admin.call("POST", "/api/play", {"id": m["id"], "offset": 30000})
        self.assertEqual(st, 200, p)
        self.assertEqual(p["mode"], "direct")
        self.assertEqual(p["offset"], 30000)
        st, body, h = self.admin.call("GET", p["url"], headers={"Range": "bytes=0-99"}, raw=True)
        self.assertEqual(st, 206)
        self.assertEqual(len(body), 100)
        self.assertTrue(h["Content-Range"].startswith("bytes 0-99/"))
        self.assertEqual(body[4:8], b"ftyp")
        self.assertEqual(self.lea.call("GET", p["url"], raw=True)[0], 404)  # another user's stream
        self.admin.call("POST", "/api/stop", {"stream": p["stream"]})

    def test_remux_hls_with_seek(self):
        m = self.movie("Nuit polaire")
        st, d = self.admin.call("GET", f"/api/items/{m['id']}")
        self.assertEqual([a["lang"] for a in d["audio"]], ["fra", "jpn"])
        self.assertEqual([(s["lang"], s["external"]) for s in d["subtitles"]], [("fra", False), ("eng", True)])
        jpn = d["audio"][1]["id"]
        st, p = self.admin.call("POST", "/api/play", {"id": m["id"], "offset": 41000, "audio": jpn})
        self.assertEqual(st, 200, p)
        self.assertEqual(p["mode"], "copy")
        self.assertIn("audio AC3 converti", p["reasons"])
        self.assertEqual(p["offset"], 41000)  # complete timeline: the position is absolute
        self.assertTrue(p["url"].endswith("/main.m3u8"))
        n, data, durs = hls_segment(self.admin, p["url"], at=41.0)
        self.assertEqual(ffprobe_codec(data), "h264")
        # segments aligned on the MKV keyframes (2 s GOP -> 6 s), original timestamps
        self.assertTrue(all(abs(d - 6.0) < 0.01 for d in durs[:-1]), durs)
        start = sum(durs[:n])
        v, a = first_pts(data, "v"), first_pts(data, "a")
        self.assertLess(abs(v - start), 0.1, (v, start))
        self.assertLess(abs(a - v), 0.35, (a, v))  # the audio follows right away
        # jump far ahead: the server restarts ffmpeg at the right segment
        last = len(durs) - 2
        n2, data2, _ = hls_segment(self.admin, p["url"], n=last)
        self.assertLess(abs(first_pts(data2, "v") - sum(durs[:last])), 0.1)
        self.assertEqual(self.ctx.transcoder.get(p["stream"]).run_start, last)
        # jump: the old ffmpeg is stopped
        st, p2 = self.admin.call("POST", "/api/play", {"id": m["id"], "offset": 70000, "replace": p["stream"]})
        self.assertEqual(st, 200, p2)
        self.assertIsNone(self.ctx.transcoder.get(p["stream"]))
        self.assertEqual(self.admin.call("GET", p["url"], raw=True)[0], 404)
        # conversion speed returned with the position: the player tells a server that is too slow from a
        # connection that is too slow (and does not lower the quality of the next playbacks for nothing)
        self.ctx.transcoder.get(p2["stream"]).speed = 0.8
        st, r = self.admin.call("POST", "/api/progress", {"id": m["id"], "position": 72000, "duration": 600000,
                                                          "stream": p2["stream"], "state": "playing"})
        self.assertEqual((st, r.get("speed")), (200, 0.8), r)
        st, r = self.admin.call("POST", "/api/progress", {"id": m["id"], "position": 72000, "duration": 600000,
                                                          "stream": "inconnu", "state": "playing"})
        self.assertNotIn("speed", r)
        self.admin.call("POST", "/api/stop", {"stream": p2["stream"]})
        self.assertIsNone(self.ctx.transcoder.get(p2["stream"]))
        # bandwidth capped for one title (conversion too slow): not kept as the device's measurement
        st, a = self.admin.call("POST", "/api/play", {"id": m["id"], "quality": "auto", "bandwidth": 900000})
        st, b2 = self.admin.call("POST", "/api/play", {"id": m["id"], "quality": "auto", "bandwidth": 600, "capped": True,
                                                       "replace": a["stream"]})
        self.assertEqual(b2["auto_quality"], "480p", b2)
        st, c = self.admin.call("POST", "/api/play", {"id": m["id"], "quality": "auto", "replace": b2["stream"]})
        self.assertEqual(c["auto_quality"], "original", c)  # the last real measurement (900 Mbit/s) is still used
        self.admin.call("POST", "/api/stop", {"stream": c["stream"]})

    def test_transcode_hevc_and_limit(self):
        m = self.movie("Brume")
        self.admin.call("PUT", "/api/admin/settings", {"max_transcodes": 1})
        st, p = self.admin.call("POST", "/api/play", {"id": m["id"]})
        self.assertEqual(st, 200, p)
        self.assertEqual(p["mode"], "transcode")
        self.assertIn("vidéo HEVC", " ".join(p["reasons"]))
        st, p2 = self.admin.call("POST", "/api/play", {"id": m["id"]})
        self.assertEqual(st, 503)
        self.assertIn("transcodages simultanés", p2["error"])
        n, data, durs = hls_segment(self.admin, p["url"], n=0)
        self.assertEqual(ffprobe_codec(data), "h264")
        self.assertAlmostEqual(sum(durs), 20.0, delta=0.5)
        self.admin.call("POST", "/api/stop", {"stream": p["stream"]})
        self.admin.call("PUT", "/api/admin/settings", {"max_transcodes": 2})

    def test_conversion_resumes_after_a_pause(self):
        m = self.movie("Brume")
        st, p = self.admin.call("POST", "/api/play", {"id": m["id"]})
        self.assertEqual(p["mode"], "transcode")
        hls_segment(self.admin, p["url"], n=0)
        s = self.ctx.transcoder.get(p["stream"])
        # long pause: nobody asks for a segment, ffmpeg stops but the stream stays
        s.last_access -= 200
        self.assertIn(p["stream"], self.ctx.transcoder.idle(150))
        self.ctx.transcoder.sleep(p["stream"])
        self.assertIsNone(s.proc)
        self.assertEqual(self.ctx.transcoder.counts(), (0, 0))  # a paused stream holds no conversion slot
        # back from the pause: the next segment starts ffmpeg again, the header is the same
        base = p["url"].rsplit("/", 1)[0]
        st, init, _ = self.admin.call("GET", base + "/init.mp4", raw=True)
        self.assertEqual(st, 200)
        st, seg, _ = self.admin.call("GET", base + "/2.m4s", raw=True)
        self.assertEqual(st, 200)
        self.assertEqual(ffprobe_codec(init + seg), "h264")
        self.admin.call("POST", "/api/stop", {"stream": p["stream"]})

    def test_pgs_rendered_by_browser(self):
        m = self.movie("Brume")
        st, d = self.admin.call("GET", f"/api/items/{m['id']}")
        pgs = d["subtitles"][0]
        self.assertTrue(pgs["pgs"])
        self.assertFalse(pgs["overlay"])
        # capable browser: no burn-in, the .sup is sent as is
        caps = {"video": ["h264"], "audio": ["aac"], "containers": ["mp4"], "pgs": True}
        for _ in range(20):
            st, r = self.admin.call("GET", f"/api/items/{m['id']}/prepare?wait=5")
            if r["ready"]:
                break
        st, p = self.admin.call("POST", "/api/play", {"id": m["id"], "subtitle": pgs["id"], "caps": caps})
        self.assertEqual(st, 200, p)
        self.assertNotIn("sous-titres incrustés", p["reasons"])
        self.assertEqual(p["subtitle_pgs"], f"/api/items/{m['id']}/subtitles/{pgs['id']}/sup")
        st, sup, _ = self.admin.call("GET", p["subtitle_pgs"], raw=True)
        self.assertEqual((st, sup[:2]), (200, b"PG"))
        self.admin.call("POST", "/api/stop", {"stream": p["stream"]})
        # browser without PGS rendering: burn-in (with the canvas size, otherwise "unspecified size")
        st, p = self.admin.call("POST", "/api/play", {"id": m["id"], "subtitle": pgs["id"], "offset": 2000})
        self.assertIn("sous-titres incrustés", p["reasons"])
        self.assertIsNone(p["subtitle_pgs"])
        n, data, durs = hls_segment(self.admin, p["url"], n=0)
        self.assertEqual(ffprobe_codec(data), "h264")
        self.admin.call("POST", "/api/stop", {"stream": p["stream"]})

    def test_subtitles_overlay_and_burn(self):
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        st, e1 = self.admin.call("GET", f"/api/items/{eps[0]['id']}")
        ass = e1["subtitles"][0]
        self.assertTrue(ass["overlay"])
        st, p = self.admin.call("POST", "/api/play", {"id": e1["id"], "subtitle": ass["id"]})
        self.assertEqual(p["mode"], "copy")  # the ASS is shown by the browser: no transcoding
        st, cues = self.admin.call("GET", p["subtitle_overlay"] + "?wait=1")
        self.assertEqual(cues["cues"][0]["t"], "Le vent se lève\nsur la montagne")
        # fallback text version: the vector drawing is left out, the sign goes to the top
        self.assertEqual([(c["t"], c.get("top", False)) for c in cues["cues"]],
                         [("Le vent se lève\nsur la montagne", True), ("Guilde des aventuriers", True)])
        # original ASS script + fonts attached to the MKV, for faithful rendering (libass)
        self.assertEqual(p["subtitle_ass"], f"/api/items/{e1['id']}/subtitles/{ass['id']}/ass")
        st, raw, h = self.admin.call("GET", p["subtitle_ass"], raw=True)
        self.assertEqual(st, 200)
        self.assertIn(b"\\p1}m 0 0 l 60 0", raw)
        st, f = self.admin.call("GET", p["subtitle_ass"].replace("/ass", "/fonts"))
        self.assertIn("dejavu sans", f["wanted"])
        if f["embedded"]:
            self.assertEqual(len(f["fonts"]), 1)
            st, font, h = self.admin.call("GET", f["fonts"][0], raw=True)
            self.assertEqual((st, font[:4]), (200, b"\x00\x01\x00\x00"))
        self.assertEqual(self.admin.call("GET", f"/api/items/{e1['id']}/fonts/font_99.ttf")[0], 404)
        self.admin.call("POST", "/api/stop", {"stream": p["stream"]})
        st, e2 = self.admin.call("GET", f"/api/items/{eps[1]['id']}")
        self.assertTrue(e2["subtitles"][0]["overlay"])
        # internal SRT and external subtitles
        m = self.movie("Nuit polaire")
        st, d = self.admin.call("GET", f"/api/items/{m['id']}")
        st, c = self.admin.call("GET", f"/api/items/{m['id']}/subtitles/{d['subtitles'][0]['id']}?wait=1")
        self.assertEqual(c["cues"][0]["t"], "Bonjour tout le monde")
        self.assertAlmostEqual(c["cues"][0]["s"], 1000, delta=50)
        st, c = self.admin.call("GET", f"/api/items/{m['id']}/subtitles/{d['subtitles'][1]['id']}")
        self.assertEqual(c["cues"][0]["t"], "Hello everyone")
        # WebVTT version for the native player
        st, body, h = self.admin.call("GET", f"/api/items/{m['id']}/subtitles/{d['subtitles'][0]['id']}.vtt", raw=True)
        self.assertEqual(st, 200)
        self.assertTrue(h["Content-Type"].startswith("text/vtt"))
        body = body.decode()
        self.assertTrue(body.startswith("WEBVTT"))
        self.assertIn("00:00:01.", body)
        self.assertIn("Bonjour tout le monde", body)

    def test_progress_continue_next_up_per_user(self):
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"})
        st, p = c.call("POST", "/api/play", {"id": eps[0]["id"]})
        st, r = c.call("POST", "/api/progress", {"id": eps[0]["id"], "position": 40000, "duration": 90000,
                                                  "stream": p["stream"], "state": "playing"})
        st, home = c.call("GET", "/api/home")
        self.assertEqual(home["continue"][0]["id"], eps[0]["id"])
        self.assertEqual({r["library"]["title"] for r in home["rows"]}, {"Films", "Animes"})
        st, r = c.call("POST", "/api/progress", {"id": eps[0]["id"], "position": 88000, "duration": 90000,
                                                  "stream": p["stream"], "state": "stopped"})
        self.assertTrue(r["watched"])
        self.assertIsNone(self.ctx.transcoder.get(p["stream"]))
        st, home = c.call("GET", "/api/home")
        self.assertEqual(home["continue"][0]["id"], eps[1]["id"])
        self.assertTrue(home["continue"][0]["next_up"])
        st, h = c.call("GET", "/api/history")
        self.assertEqual(h["items"][0]["id"], eps[0]["id"])
        st, dd = self.admin.call("GET", f"/api/items/{eps[0]['id']}")
        self.assertFalse(dd["watched"])

    def test_sort_by_last_watched(self):
        """Issue #14: sort a library by last watched, both directions; never-watched titles always last."""
        movies = list(self.items("Films").values())
        self.assertGreaterEqual(len(movies), 3)
        old, recent = movies[0], movies[1]
        c, db = self.admin, self.ctx.db
        uid = db.scalar("SELECT id FROM users WHERE is_admin=1 ORDER BY id LIMIT 1")
        try:
            for m, when in ((old, 1_600_000_000), (recent, 1_700_000_000)):
                c.call("POST", f"/api/items/{m['id']}/watched", {"watched": True})
                db.run("UPDATE progress SET last_watched_at=? WHERE user_id=? AND rating_key=?", (when, uid, m["id"]))
            lib = self.libs["Films"]
            st, r = c.call("GET", f"/api/libraries/{lib}/items?sort=watched&size=100")
            ids = [x["id"] for x in r["items"]]
            self.assertEqual(ids[:2], [recent["id"], old["id"]])  # default: most recently watched first
            self.assertEqual(len(ids), len(movies))  # never-watched titles listed last
            st, r = c.call("GET", f"/api/libraries/{lib}/items?sort=watched&dir=asc&size=100")
            ids = [x["id"] for x in r["items"]]
            # ascending: never watched counts as the oldest date, then the oldest watch first
            self.assertEqual(ids[-2:], [old["id"], recent["id"]])
            self.assertEqual(len(ids), len(movies))
            st, r = c.call("GET", f"/api/libraries/{lib}/items?sort=title&dir=desc&size=100")
            titles = [x["title"].lower() for x in r["items"]]
            self.assertEqual(titles, sorted(titles, reverse=True))
            # the sort picked in a library is kept in the account
            st, p = c.call("PUT", "/api/me/prefs", {"lib_sorts": {str(lib): {"sort": "watched", "dir": "asc"}}})
            self.assertEqual(p["lib_sorts"][str(lib)], {"sort": "watched", "dir": "asc"})
            st, p = c.call("PUT", "/api/me/prefs", {"lib_sorts": {str(lib): {"sort": "drop table", "dir": "asc"}}})
            self.assertEqual(st, 400)  # unknown sort refused
            st, p = c.call("GET", "/api/me")
            self.assertEqual(p["prefs"]["lib_sorts"][str(lib)], {"sort": "watched", "dir": "asc"})
        finally:
            for m in (old, recent):
                c.call("POST", f"/api/items/{m['id']}/watched", {"watched": False})
            c.call("PUT", "/api/me/prefs", {"lib_sorts": {}})

    def test_library_added_during_a_scan_is_scanned(self):
        """A library added while another one is being scanned is scanned right after, not left empty."""
        sc = self.ctx.scanner
        with sc.lock:
            sc.state["running"] = True  # as if the first library were still being scanned
        try:
            st, lib = self.admin.call("POST", "/api/admin/libraries",
                                      {"name": "Later", "kind": "movie", "paths": [os.path.join(self.media, "films")]})
            self.assertEqual(st, 200)
            self.assertIn(int(lib["id"]), sc.queued)
        finally:
            with sc.lock:
                sc.state["running"] = False
        try:
            self.admin.call("POST", "/api/admin/scan", {"library": self.libs["Films"]})  # the running scan ends…
            wait_scan(self.admin)
            time.sleep(0.5)
            wait_scan(self.admin)  # … then the queued library is scanned
            n = self.ctx.db.scalar("SELECT COUNT(*) FROM items WHERE library_id=? AND type='movie'", (int(lib["id"]),))
            self.assertGreater(n, 0)
            self.assertEqual(sc.queued, set())
        finally:
            self.admin.call("DELETE", f"/api/admin/libraries/{lib['id']}")

    def test_library_permissions(self):
        show, d, eps = self.episodes("Les Veilleurs", "Séries")
        self.assertEqual(self.lea.call("GET", f"/api/libraries/{self.libs['Séries']}/items")[0], 404)
        self.assertEqual(self.lea.call("GET", f"/api/items/{show['id']}")[0], 404)
        self.assertEqual(self.lea.call("POST", "/api/play", {"id": eps[0]["id"]})[0], 404)
        self.assertEqual(self.lea.call("GET", f"/api/img?p={show['thumb']}", raw=True)[0], 404)
        st, me = self.lea.call("GET", "/api/me")
        self.assertEqual([l["title"] for l in me["libraries"]], ["Films", "Animes"])

    def test_mark_show_watched(self):
        show, d, eps = self.episodes("Les Veilleurs", "Séries")
        st, r = self.admin.call("POST", f"/api/items/{d['seasons'][0]['id']}/watched", {"watched": True})
        self.assertEqual(r["count"], 3)
        st, d2 = self.admin.call("GET", f"/api/items/{show['id']}")
        self.assertEqual(d2["watched_count"], 3)
        self.assertEqual(d2["play_target"]["season"], 2)
        self.admin.call("POST", f"/api/items/{show['id']}/watched", {"watched": False})

    def test_next_up_not_hidden_by_finished_shows(self):
        """15 series finished more recently (nothing left to watch) must not push a pending next episode out."""
        show, d, eps = self.episodes("Les Veilleurs", "Séries")
        c = self.admin
        c.call("POST", f"/api/items/{eps[0]['id']}/watched", {"watched": True})
        db = self.ctx.db
        uid = db.scalar("SELECT id FROM users WHERE is_admin=1 ORDER BY id LIMIT 1")
        t = int(time.time()) + 60
        for i in range(15):
            db.run("INSERT INTO progress(user_id,rating_key,updated_at,type,show_key,watched,last_watched_at,meta) "
                   "VALUES(?,?,?,?,?,1,?,'{}')", (uid, str(990000 + i), t + i, "episode", str(980000 + i), t + i))
        try:
            st, home = c.call("GET", "/api/home")
            self.assertIn(eps[1]["id"], [x["id"] for x in home["continue"] if x.get("next_up")])
        finally:
            db.run("DELETE FROM progress WHERE user_id=? AND CAST(rating_key AS INTEGER) >= 990000", (uid,))
            c.call("POST", f"/api/items/{show['id']}/watched", {"watched": False})

    def test_mark_watched_from_continue_and_undo(self):
        show, d, eps = self.episodes("Les Veilleurs", "Séries")
        c = self.admin
        st, p = c.call("POST", "/api/play", {"id": eps[0]["id"]})
        st, r = c.call("POST", "/api/progress", {"id": eps[0]["id"], "position": 40000, "duration": 90000,
                                                 "stream": p["stream"], "state": "playing"})
        c.call("POST", "/api/stop", {"stream": p["stream"]})
        st, home = c.call("GET", "/api/home")
        self.assertEqual(home["continue"][0]["id"], eps[0]["id"])
        c.call("POST", f"/api/items/{eps[0]['id']}/watched", {"watched": True})
        st, home = c.call("GET", "/api/home")
        self.assertEqual(home["continue"][0]["id"], eps[1]["id"])  # the next episode takes its place
        self.assertTrue(home["continue"][0]["next_up"])
        st, h = c.call("GET", "/api/history")
        self.assertEqual(h["items"][0]["id"], eps[0]["id"])
        # "Undo": resume point put back to 40 s, view removed from the history
        c.call("POST", f"/api/items/{eps[0]['id']}/watched", {"watched": False, "undo": True, "position": 40000})
        row = self.ctx.db.one("SELECT watched, position_ms FROM progress WHERE rating_key=?", (str(eps[0]["id"]),))
        self.assertEqual((row["watched"], row["position_ms"]), (0, 40000))  # (12 s test files: not on the home page)
        st, h = c.call("GET", "/api/history")
        self.assertNotIn(eps[0]["id"], [i["id"] for i in h["items"]])
        c.call("POST", f"/api/items/{show['id']}/watched", {"watched": False})

    def test_suggestions_from_recent_viewing(self):
        from noxa import suggest
        self.admin.call("POST", "/api/admin/users", {"username": "sugg", "password": "motdepasse9", "display_name": "Sugg"})
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "sugg", "password": "motdepasse9"})
        st, home = c.call("GET", "/api/home")
        self.assertEqual((home["suggestions"], home["because"]), ([], []))  # nothing watched: nothing to suggest
        show, d, eps = self.episodes("Les Veilleurs", "Séries")  # "Thriller" show
        c.call("POST", f"/api/items/{eps[0]['id']}/watched", {"watched": True})
        old = suggest.MIN_ROW
        suggest.MIN_ROW = 1  # tiny test library
        try:
            st, home = c.call("GET", "/api/home")
        finally:
            suggest.MIN_ROW = old
        titles = [i["title"] for i in home["suggestions"]]
        self.assertEqual(titles[0], "Nuit polaire", titles)  # same genre
        self.assertNotIn("Les Veilleurs", titles)  # already started: not suggested
        self.assertEqual(home["because"][0]["seed"]["title"], "Les Veilleurs")
        # title page: similar titles, without history
        voyage = self.movie("Le Grand Voyage")
        st, r = c.call("GET", f"/api/items/{voyage['id']}/similar")
        self.assertEqual([i["title"] for i in r["items"]][:1], ["Brume"])
        self.assertNotIn("Le Grand Voyage", [i["title"] for i in r["items"]])
        # rows hidden in the settings: no computing
        c.call("PUT", "/api/me/prefs", {"home_hidden": ["suggest", "because"]})
        st, home = c.call("GET", "/api/home")
        self.assertEqual(home["suggestions"], [])

    def test_personalisation_prefs(self):
        """Subtitle style, anti-spoiler, start page, pinned rows: validated on the server side."""
        c = self.lea
        st, p = c.call("PUT", "/api/me/prefs", {"sub_font": "serif", "sub_color": "#ffd23f", "sub_bg": "none",
                                                 "sub_edge": "outline", "sub_position": "high", "hide_spoilers": True,
                                                 "start_page": "lib:3"})
        self.assertEqual(st, 200, p)
        self.assertEqual((p["sub_font"], p["sub_edge"], p["hide_spoilers"], p["start_page"]), ("serif", "outline", True, "lib:3"))
        pins = [{"id": 0, "type": "collection", "ref": "12", "title": "Saga"},
                {"id": 1, "type": "genre", "ref": "Science-Fiction", "lib": "3", "title": "Science-Fiction · Films"}]
        st, p = c.call("PUT", "/api/me/prefs", {"home_pins": pins, "home_order": ["pin:1", "continue"]})
        self.assertEqual((st, p["home_pins"], p["home_order"]), (200, pins, ["pin:1", "continue"]))
        for bad in ({"sub_font": "comic"}, {"sub_color": "red"}, {"start_page": "admin"}, {"hide_spoilers": "oui"},
                    {"home_pins": [{"id": 0, "type": "collection", "ref": "x1", "title": "a"}]},
                    {"home_pins": [{"id": 0, "type": "user", "ref": "1", "title": "a"}]},
                    {"home_pins": [{"id": 0, "type": "playlist", "ref": "1", "title": "a", "extra": 1}]},
                    {"home_pins": [dict(pins[0], id=i) for i in range(21)]}):
            self.assertEqual(c.call("PUT", "/api/me/prefs", bad)[0], 400, bad)
        c.call("PUT", "/api/me/prefs", {"home_pins": [], "home_order": [], "hide_spoilers": False, "start_page": "home",
                                        "sub_font": "sans", "sub_color": "#ffffff", "sub_bg": "box", "sub_edge": "shadow",
                                        "sub_position": "bottom"})

    def test_guided_tour_once_per_account(self):
        """A new account sees the guided tour once; the accounts made before 5.0 do not (migration 36)."""
        from noxa import db as dbm
        import sqlite3, tempfile
        self.admin.call("POST", "/api/admin/users", {"username": "visite", "password": "motdepasse9", "display_name": "Visite"})
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "visite", "password": "motdepasse9"})
        st, me = c.call("GET", "/api/me")
        self.assertEqual((st, me["prefs"]["tour_seen"]), (200, False))
        self.assertTrue(c.call("PUT", "/api/me/prefs", {"tour_seen": True})[1]["tour_seen"])
        self.assertEqual(c.call("PUT", "/api/me/prefs", {"tour_seen": "oui"})[0], 400)
        # back to the default settings: the tour stays done
        self.assertTrue(c.call("POST", "/api/me/prefs/reset")[1]["tour_seen"])
        # migration on a database of the previous version: existing accounts count as having seen it
        with tempfile.TemporaryDirectory() as d:
            path = f"{d}/old.db"
            old = dbm.MIGRATIONS[:]
            try:
                dbm.MIGRATIONS[:] = old[:35]
                dbm.DB(path)
            finally:
                dbm.MIGRATIONS[:] = old
            con = sqlite3.connect(path)
            con.execute("INSERT INTO users(username, password_hash, display_name, created_at) VALUES('ancien', 'x', 'Ancien', 1)")
            con.execute("INSERT INTO users(username, password_hash, display_name, created_at) VALUES('reglages', 'x', 'Réglages', 1)")
            uid = con.execute("SELECT id FROM users WHERE username='reglages'").fetchone()[0]
            con.execute("INSERT INTO prefs(user_id, data) VALUES(?, ?)", (uid, '{"accent": "#ff0000"}'))
            con.commit()
            con.close()
            new = dbm.DB(path)
            rows = {r["username"]: json.loads(r["data"]) for r in new.all(
                "SELECT u.username, p.data FROM users u JOIN prefs p ON p.user_id=u.id")}
            self.assertEqual(rows, {"ancien": {"tour_seen": True}, "reglages": {"accent": "#ff0000", "tour_seen": True}})

    def test_opinions_steer_suggestions(self):
        """Like / dislike / do not suggest: remembered per title, excluded from or taken into account in the suggestions."""
        from noxa import suggest
        self.admin.call("POST", "/api/admin/users", {"username": "avis", "password": "motdepasse9", "display_name": "Avis"})
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "avis", "password": "motdepasse9"})
        show, d, eps = self.episodes("Les Veilleurs", "Séries")
        # opinion on an episode: saved for the show
        st, r = c.call("PUT", f"/api/items/{eps[0]['id']}/opinion", {"value": 1})
        self.assertEqual((st, r["value"]), (200, 1))
        self.assertEqual(c.call("GET", f"/api/items/{show['id']}")[1]["opinion"], 1)
        self.assertEqual(c.call("PUT", f"/api/items/{show['id']}/opinion", {"value": 5})[0], 400)
        self.assertEqual(c.call("PUT", f"/api/items/{show['id']}/opinion", {"value": True})[0], 400)
        old = suggest.MIN_ROW
        suggest.MIN_ROW = 1
        try:
            sugg = c.call("GET", "/api/home")[1]["suggestions"]
            titles = [i["title"] for i in sugg]
            self.assertIn("Nuit polaire", titles)  # one "like" is enough to start the suggestions
            polar = next(i for i in sugg if i["title"] == "Nuit polaire")
            c.call("PUT", f"/api/items/{polar['id']}/opinion", {"value": 0})  # do not suggest anymore
            titles = [i["title"] for i in c.call("GET", "/api/home")[1]["suggestions"]]
            self.assertNotIn("Nuit polaire", titles)
            similar = [i["title"] for i in c.call("GET", f"/api/items/{show['id']}/similar")[1]["items"]]
            self.assertNotIn("Nuit polaire", similar)
            c.call("PUT", f"/api/items/{polar['id']}/opinion", {"value": None})
            self.assertIsNone(c.call("GET", f"/api/items/{polar['id']}")[1]["opinion"])
        finally:
            suggest.MIN_ROW = old

    def test_new_episode_notifications_and_recap(self):
        """Followed show: its new unwatched episodes are flagged; viewing summary."""
        self.admin.call("POST", "/api/admin/users", {"username": "notif", "password": "motdepasse9", "display_name": "Notif"})
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "notif", "password": "motdepasse9"})
        self.assertEqual(c.call("GET", "/api/notifications")[1], {"items": [], "unread": 0})
        show, d, eps = self.episodes("Les Veilleurs", "Séries")
        c.call("POST", f"/api/items/{eps[0]['id']}/watched", {"watched": True})  # the show becomes followed
        st, r = c.call("GET", "/api/notifications")
        self.assertEqual(st, 200)
        mine = [n for n in r["items"] if n["show"]["id"] == show["id"]]
        self.assertTrue(mine and mine[0]["unread"] and mine[0]["count"] == len(eps) - 1, r)
        self.assertNotEqual(mine[0]["episode"]["id"], eps[0]["id"])  # the watched episode is not flagged
        self.assertEqual(c.call("GET", "/api/me")[1]["notifications"], r["unread"])
        c.call("POST", "/api/notifications/seen")
        self.assertEqual(c.call("GET", "/api/me")[1]["notifications"], 0)
        self.assertFalse(c.call("GET", "/api/notifications")[1]["items"][0]["unread"])
        # bilan
        years = c.call("GET", "/api/history/years")[1]
        self.assertEqual(len(years), 1)
        st, rc = c.call("GET", f"/api/history/recap?year={years[0]}")
        self.assertEqual((st, rc["empty"], rc["episodes"], len(rc["months"])), (200, False, 1, 12), rc)
        self.assertEqual(rc["top"][0]["title"], "Les Veilleurs")
        self.assertTrue(c.call("GET", "/api/history/recap?year=2001")[1]["empty"])

    def test_kids_interface_flag(self):
        st, u = self.admin.call("POST", "/api/admin/users", {"username": "petit", "display_name": "Petit", "managed": True,
                                                              "kids": True, "max_age": 7})
        self.assertEqual((st, u["kids"]), (200, True), u)
        st, u = self.admin.call("PUT", f"/api/admin/users/{u['id']}", {"kids": False})
        self.assertFalse(u["kids"])

    def test_identify(self):
        m = self.movie("Brume")
        st, r = self.admin.call("GET", f"/api/admin/identify/{m['id']}?q=voyage")
        self.assertEqual(r["results"][0]["tmdb_id"], 5001)
        st, body, h = self.admin.call("GET", r["results"][0]["poster"], raw=True)
        self.assertEqual(st, 200)
        st, r = self.admin.call("POST", f"/api/admin/identify/{m['id']}", {"tmdb_id": 5003})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.lea.call("GET", f"/api/admin/identify/{m['id']}")[0], 403)

    def test_rescan_removes_deleted_files(self):
        d = os.path.join(self.media, "series", "Les Veilleurs", "Season 02")
        moved = os.path.join(self.work, "S02")
        shutil.move(d, moved)
        try:
            self.admin.call("POST", "/api/admin/scan", {"library": self.libs["Séries"]})
            wait_scan(self.admin)
            st, r = self.admin.call("GET", "/api/admin/libraries")
            by = {l["name"]: l for l in r["libraries"]}
            self.assertEqual(by["Séries"]["counts"], {"show": 1, "season": 1, "episode": 3})
        finally:
            shutil.move(moved, d)
            self.admin.call("POST", "/api/admin/scan", {"library": self.libs["Séries"]})
            wait_scan(self.admin)

    def test_unmounted_share_keeps_items(self):
        st, lib = self.admin.call("GET", "/api/admin/libraries")
        root = os.path.join(self.media, "animes")
        hidden = root + "_off"
        os.rename(root, hidden)
        try:
            self.admin.call("POST", "/api/admin/scan", {"library": self.libs["Animes"]})
            s = wait_scan(self.admin)
            self.assertTrue(any("inaccessible" in e for e in s["errors"]))
            st, r = self.admin.call("GET", "/api/admin/libraries")
            by = {l["name"]: l for l in r["libraries"]}
            self.assertEqual(by["Animes"]["counts"].get("episode"), 2)
        finally:
            os.rename(hidden, root)

    def test_browse_and_library_validation(self):
        st, r = self.admin.call("GET", "/api/admin/browse?path=" + self.media)
        self.assertEqual([x for x in r["dirs"] if not x.startswith("_")], ["animes", "films", "series"])
        st, r = self.admin.call("POST", "/api/admin/libraries", {"name": "X", "kind": "movie", "paths": ["/nope"]})
        self.assertEqual(st, 400)
        self.assertEqual(self.lea.call("GET", "/api/admin/browse?path=/")[0], 403)

    # ------------------------------------------------- prepared subtitles
    def test_subtitles_prepared_in_background_and_on_demand(self):
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        row = self.ctx.db.one("SELECT * FROM items WHERE id=?", (int(eps[0]["id"]),))
        for _ in range(100):  # prepared in the background after the scan (no playback running)
            if not self.ctx.subtitles.missing(row):
                break
            time.sleep(0.2)
        self.assertEqual(self.ctx.subtitles.missing(row), [])
        # cache emptied: the first request answers 202 (being prepared) then 200
        m = self.movie("Nuit polaire")
        mrow = self.ctx.db.one("SELECT * FROM items WHERE id=?", (int(m["id"]),))
        shutil.rmtree(self.ctx.subtitles._dir(mrow), ignore_errors=True)
        st, d = self.admin.call("GET", f"/api/items/{m['id']}")
        url = f"/api/items/{m['id']}/subtitles/{d['subtitles'][0]['id']}"
        codes = []
        for _ in range(100):
            st, r = self.admin.call("GET", url)
            codes.append(st)
            if st == 200:
                break
            self.assertTrue(r["pending"])
            time.sleep(0.1)
        self.assertEqual(codes[-1], 200)
        self.assertEqual(r["cues"][0]["t"], "Bonjour tout le monde")

    def test_progressive_subtitles(self):
        """Big file: playback starts as soon as the first minutes are ready, the rest arrives on the way."""
        import noxa.routes.media as api_mod  # playback: subtitle preparation window
        from noxa import media, subcache
        if not media.readrate_ok():
            # the extraction is only slowed down (to observe it running) with -readrate, dropped since ffmpeg 7
            self.skipTest(f"lecture limitée non utilisée avec ffmpeg {media.ffmpeg_major()}")
        m = self.movie("Nuit polaire")
        row = self.ctx.db.one("SELECT * FROM items WHERE id=?", (int(m["id"]),))
        st, d = self.admin.call("GET", f"/api/items/{m['id']}")
        sub = d["subtitles"][0]["id"]
        sc = self.ctx.subtitles
        old = (subcache.SOON_READRATE, sc._streaming, api_mod.PREPARE_WINDOW_MS)
        subcache.SOON_READRATE, sc._streaming, api_mod.PREPARE_WINDOW_MS = 6, (lambda: True), 20000
        try:
            shutil.rmtree(sc._dir(row), ignore_errors=True)
            sc.enqueue(row["id"], urgent=True)  # as when the title page opens: capped rate (playback running)
            partial_seen, ready_partial = None, None
            for _ in range(300):
                st, r = self.admin.call("GET", f"/api/items/{m['id']}/subtitles/{sub}")
                if st == 200 and r.get("partial") and r["cues"] and partial_seen is None:
                    partial_seen = r
                if ready_partial is None:
                    st2, pr = self.admin.call("GET", f"/api/items/{m['id']}/prepare?at=0")
                    if pr.get("partial"):
                        ready_partial = pr
                if st == 200 and not r.get("partial"):
                    break
                time.sleep(0.1)
            self.assertIsNotNone(partial_seen, "sous-titres servis pendant l'extraction")
            self.assertLess(partial_seen["until"], 85000)
            self.assertEqual(partial_seen["cues"][0]["t"], "Bonjour tout le monde")
            self.assertTrue(ready_partial and ready_partial["ready"], ready_partial)  # playback started before the end
            self.assertFalse(r.get("partial"))  # then complete version, cached
        finally:
            subcache.SOON_READRATE, sc._streaming, api_mod.PREPARE_WINDOW_MS = old

    def test_replaced_external_subtitle_is_served_again(self):
        """An external .srt replaced under the same name (a better synced version) is read again, and the
        browser checks it again at each playback instead of keeping the old one (issue #24)."""
        m = self.movie("Nuit polaire")
        row = self.ctx.db.one("SELECT probe FROM items WHERE id=?", (int(m["id"]),))
        path = json.loads(row["probe"])["external"][0]["path"]
        url = f"/api/items/{m['id']}/subtitles/1000"
        st, body, hdrs = self.admin.call("GET", url, raw=True)
        self.assertEqual(st, 200)
        etag = hdrs.get("ETag")
        self.assertTrue(etag)
        self.assertIn("no-cache", hdrs.get("Cache-Control", ""))
        st, _, _ = self.admin.call("GET", url, raw=True, headers={"If-None-Match": etag})
        self.assertEqual(st, 304)  # unchanged: nothing to download again
        with open(path, encoding="utf-8") as f:
            original = f.read()
        st0 = os.stat(path)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("1\n00:00:02,500 --> 00:00:04,000\nShifted line\n")
            os.utime(path, ns=(st0.st_atime_ns, st0.st_mtime_ns + 5_000_000_000))
            st, d = self.admin.call("GET", url, headers={"If-None-Match": etag})
            self.assertEqual(st, 200)
            self.assertEqual([(c["s"], c["t"]) for c in d["cues"]], [(2500, "Shifted line")])
        finally:
            with open(path, "w", encoding="utf-8") as f:
                f.write(original)
            os.utime(path, ns=(st0.st_atime_ns, st0.st_mtime_ns))

    def test_renamed_file_keeps_exported_subtitles(self):
        """A renamed or re-indexed file finds its already exported subtitles: nothing is read again."""
        m = self.movie("Nuit polaire")
        for _ in range(50):
            st, r = self.admin.call("GET", f"/api/items/{m['id']}/prepare?wait=5")
            if r["ready"]:
                break
        row = self.ctx.db.one("SELECT * FROM items WHERE id=?", (int(m["id"]),))
        self.assertEqual(self.ctx.subtitles.missing(row), [])
        self.assertTrue(os.path.isfile(self.ctx.subtitles.path(row, 3)))  # internal SRT track exported
        old, new = row["key"], row["key"].replace(".x264.mkv", ".x264.REPACK.mkv")
        os.rename(old, new)
        try:
            self.admin.call("POST", "/api/admin/scan", {"library": self.libs["Films"]})
            wait_scan(self.admin)
            row2 = self.ctx.db.one("SELECT * FROM items WHERE key=?", (new,))
            self.assertEqual(row2["id"], row["id"])        # same item, moved to the new file…
            self.assertEqual(self.ctx.subtitles.missing(row2), [])  # … same subtitles, already exported
            # a second scan without changes writes nothing
            before = self.ctx.db.one("SELECT updated_at, probe FROM items WHERE id=?", (row2["id"],))
            time.sleep(1.1)
            self.admin.call("POST", "/api/admin/scan", {"library": self.libs["Films"]})
            wait_scan(self.admin)
            self.assertEqual(self.ctx.db.one("SELECT updated_at, probe FROM items WHERE id=?", (row2["id"],)), before)
        finally:
            os.rename(new, old)
            self.admin.call("POST", "/api/admin/scan", {"library": self.libs["Films"]})
            wait_scan(self.admin)

    def test_random_banner_changes_every_hour(self):
        """The "random title" banner must not stay on the same title hour after hour."""
        from unittest import mock
        from noxa.routes import library as lib_routes
        c = self.admin
        c.call("PUT", "/api/me/prefs", {"home_hero": "random"})
        try:
            picks = set()
            real = time.time()
            for hour in range(12):
                with mock.patch.object(lib_routes.time, "time", return_value=real + hour * 3600):
                    st, r = c.call("GET", "/api/home")
                self.assertEqual(st, 200)
                if r["hero"]:
                    picks.add(r["hero"]["id"])
            self.assertGreater(len(picks), 1, picks)
        finally:
            c.call("PUT", "/api/me/prefs", {"home_hero": "auto"})

    def test_upgraded_episode_keeps_watched_state(self):
        """A Radarr / Sonarr upgrade (new file name, old file deleted) is the same episode: still watched, not "new"."""
        lib = self.libs["Séries"]
        season = os.path.join(self.media, "series", "Les Veilleurs", "Season 01")
        old = os.path.join(season, "Les.Veilleurs.S01E02.720p.WEB.mkv")
        new = os.path.join(season, "Les.Veilleurs.S01E02.1080p.BluRay.mkv")
        db = self.ctx.db
        row = db.one("SELECT * FROM items WHERE key=?", (old,))
        self.assertIsNotNone(row)
        c = self.admin
        c.call("POST", f"/api/items/{row['id']}/watched", {"watched": True})
        from noxa import scanner
        old_recent = scanner.RECENT_SECONDS
        try:
            # 1. the new file is still being copied and the old one is already gone: nothing is deleted yet
            scanner.RECENT_SECONDS = 45
            os.rename(old, new)
            os.utime(new)
            c.call("POST", "/api/admin/scan", {"library": lib})
            wait_scan(c)
            self.assertIsNotNone(db.one("SELECT id FROM items WHERE id=?", (row["id"],)))
            # 2. copy finished: the item moves to the new file
            scanner.RECENT_SECONDS = 0
            c.call("POST", "/api/admin/scan", {"library": lib})
            wait_scan(c)
            row2 = db.one("SELECT * FROM items WHERE key=?", (new,))
            self.assertEqual(row2["id"], row["id"])
            self.assertEqual(row2["added_at"], row["added_at"])  # not announced as a new episode
            self.assertEqual(db.scalar("SELECT COUNT(*) FROM items WHERE parent_id=? AND idx=2", (row["parent_id"],)), 1)
            st, it = c.call("GET", f"/api/items/{row['id']}")
            self.assertTrue(it["watched"])
        finally:
            scanner.RECENT_SECONDS = old_recent
            c.call("POST", f"/api/items/{row['id']}/watched", {"watched": False})
            if os.path.exists(new):
                os.rename(new, old)
            c.call("POST", "/api/admin/scan", {"library": lib})
            wait_scan(c)

    def test_replaced_movie_needs_the_same_title(self):
        """An upgrade keeps the movie; another movie arriving in the same folder as one leaves is a new movie."""
        lib = self.libs["Films"]
        src = self.movie("Nuit polaire")
        src_path = self.ctx.db.scalar("SELECT key FROM items WHERE id=?", (int(src["id"]),))
        coll = os.path.join(self.media, "films", "Collection")
        own = os.path.join(self.media, "films", "Gamma (2003)")
        os.makedirs(coll)
        os.makedirs(own)
        alpha, beta = os.path.join(coll, "Alpha (2001).mkv"), os.path.join(coll, "Beta (2002).mkv")
        gamma1, gamma2 = os.path.join(own, "Gamma (2003) WEBDL-1080p.mkv"), os.path.join(own, "Gamma (2003) Bluray-1080p.mkv")
        shutil.copy(src_path, alpha)
        shutil.copy(src_path, gamma1)
        db, c = self.ctx.db, self.admin
        try:
            c.call("POST", "/api/admin/scan", {"library": lib})
            wait_scan(c)
            a_id = db.scalar("SELECT id FROM items WHERE key=?", (alpha,))
            g_id = db.scalar("SELECT id FROM items WHERE key=?", (gamma1,))
            c.call("POST", f"/api/items/{a_id}/watched", {"watched": True})
            os.rename(alpha, beta)    # Alpha removed, Beta added: two different movies
            os.rename(gamma1, gamma2)  # Radarr upgrade of the same movie
            c.call("POST", "/api/admin/scan", {"library": lib})
            wait_scan(c)
            b_id = db.scalar("SELECT id FROM items WHERE key=?", (beta,))
            self.assertIsNotNone(b_id)
            self.assertNotEqual(b_id, a_id)
            self.assertIsNone(db.scalar("SELECT id FROM items WHERE id=?", (a_id,)))  # Alpha is gone
            st, it = c.call("GET", f"/api/items/{b_id}")
            self.assertFalse(it["watched"])
            self.assertEqual(db.scalar("SELECT id FROM items WHERE key=?", (gamma2,)), g_id)  # upgrade: same movie
        finally:
            shutil.rmtree(coll, ignore_errors=True)
            shutil.rmtree(own, ignore_errors=True)
            c.call("POST", "/api/admin/scan", {"library": lib})
            wait_scan(c)

    def test_prepare_waits_for_all_subtitles(self):
        m = self.movie("Nuit polaire")
        mrow = self.ctx.db.one("SELECT * FROM items WHERE id=?", (int(m["id"]),))
        shutil.rmtree(self.ctx.subtitles._dir(mrow), ignore_errors=True)
        self.assertTrue(self.ctx.subtitles.missing(mrow))
        for _ in range(20):
            st, r = self.admin.call("GET", f"/api/items/{m['id']}/prepare?wait=5")
            self.assertEqual(st, 200)
            if r["ready"]:
                break
        self.assertTrue(r["ready"])
        self.assertEqual(self.ctx.subtitles.missing(mrow), [])  # all the tracks, not only the chosen one
        st, r = self.admin.call("GET", f"/api/items/{m['id']}/prepare")
        self.assertEqual(r, {"ready": True, "progress": 1})
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        self.assertEqual(self.lea.call("GET", f"/api/items/{show['id']}/prepare")[0], 400)

    def test_chapters_markers_and_trickplay(self):
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        st, e1 = self.admin.call("GET", f"/api/items/{eps[0]['id']}")
        self.assertEqual([c["title"] for c in e1["chapters"]], ["Prologue", "Opening", "Partie A", "Ending", "Preview"])
        self.assertEqual(e1["markers"]["intro"], {"start": 10000, "end": 40000, "source": "chapters"})
        self.assertEqual(e1["markers"]["credits"]["start"], 70000)
        row = self.ctx.db.one("SELECT * FROM items WHERE id=?", (int(eps[0]["id"]),))
        for _ in range(150):
            st, t = self.admin.call("GET", f"/api/items/{eps[0]['id']}/trickplay")
            if t.get("ready"):
                break
            time.sleep(0.2)
        self.assertTrue(t["ready"], t)
        self.assertEqual((t["interval"], t["w"], t["h"], t["sheets"]), (10, 240, 136, 1))
        self.assertIn(t["count"], (9, 10))
        st, body, h = self.admin.call("GET", f"/api/items/{eps[0]['id']}/trickplay/1.jpg", raw=True)
        self.assertEqual(st, 200)
        self.assertEqual(body[:2], b"\xff\xd8")
        self.assertEqual(self.lea.call("GET", f"/api/items/{eps[0]['id']}/trickplay/1.jpg", raw=True)[0], 200)
        self.assertEqual(self.ctx.subtitles.missing(row), [])  # same playback: subtitles ready too

    def test_track_prefs_per_show(self):
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        st, r = self.lea.call("PUT", f"/api/items/{eps[1]['id']}/tracks", {"audio_lang": "jpn", "sub_lang": "off"})
        self.assertEqual(st, 200, r)
        st, sh = self.lea.call("GET", f"/api/items/{show['id']}")
        self.assertEqual(sh["track_prefs"], {"audio_lang": "jpn", "sub_lang": "off", "sub_forced": False})
        self.assertTrue(sh["audio"])  # tracks of the episode to play, for the choice on the show page
        st, e1 = self.lea.call("GET", f"/api/items/{eps[0]['id']}")
        self.assertEqual(e1["track_prefs"]["sub_lang"], "off")
        st, e1a = self.admin.call("GET", f"/api/items/{eps[0]['id']}")
        self.assertIsNone(e1a["track_prefs"])  # specific to each user
        self.assertEqual(self.lea.call("PUT", f"/api/items/{eps[0]['id']}/tracks", {"audio_lang": "x;y"})[0], 400)
        self.lea.call("PUT", f"/api/items/{eps[0]['id']}/tracks", {"reset": True})

    def test_downmix_51_without_clipping(self):
        from noxa.transcoder import DOWNMIX, build_command
        work = tempfile.mkdtemp()
        try:
            src = os.path.join(work, "in.mkv")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=24:d=6", "-f", "lavfi",
                            "-i", "anoisesrc=d=6:a=0.5:c=pink:seed=20261107", "-f", "lavfi", "-i", "sine=f=180:d=6", "-filter_complex",
                            # very loud dialogue + ambience, identical on the 6 channels (the most demanding real case)
                            "[1][2]amix=inputs=2:normalize=0,volume=1.6,asplit=6[a][b][c][d][e][f];"
                            "[a][b][c][d][e][f]join=inputs=6:channel_layout=5.1[o]",
                            "-map", "0:v", "-map", "[o]", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", src],
                           check=True, timeout=60)
            from noxa import media
            info = media.probe(src)
            p = plan(info)
            self.assertEqual(p["mode"], "copy")
            self.assertFalse(p["acopy"])
            self.assertIn("audio AC3 6 canaux mixé en stéréo", p["reasons"])
            out = os.path.join(work, "out")
            os.makedirs(out)
            cmd = build_command(src, p, 0, out)
            self.assertTrue(any(DOWNMIX in c for c in cmd), cmd)
            subprocess.run(cmd, check=True, timeout=60)
            with open(os.path.join(out, "all.mp4"), "wb") as f:
                for name in ["init.mp4"] + sorted((x for x in os.listdir(out) if x.endswith(".m4s")),
                                                  key=lambda x: int(x.split(".")[0])):
                    with open(os.path.join(out, name), "rb") as g:
                        f.write(g.read())
            st = subprocess.run(["ffmpeg", "-hide_banner", "-i", os.path.join(out, "all.mp4"), "-map", "0:a",
                                 "-af", "astats", "-f", "null", "-"], capture_output=True, timeout=60).stderr.decode()
            overall = st.split("Overall")[-1]
            peak = float(overall.split("Peak level dB:")[1].split()[0])
            # without protection, this 5.1 goes well beyond 0 dB (clipping); margin for AAC encoding
            self.assertLess(peak, 0.5)
            # even a 5.1 AAC track is no longer copied as is
            info["audio"][0].update(codec="aac", channels=6)
            self.assertFalse(plan(info)["acopy"])
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ---------------------------------------------------- detection of new files
    def test_watcher_detects_new_episode_and_waits_for_copy(self):
        from noxa import scanner
        lib = self.libs["Séries"]
        season = os.path.join(self.media, "series", "Les Veilleurs", "Season 01")
        src = os.path.join(season, "Les.Veilleurs.S01E01.720p.WEB.mkv")
        new = os.path.join(season, "Les.Veilleurs.S01E04.720p.WEB.mkv")
        w = self.ctx.watcher
        self.ctx.db.set_setting("watch_interval", 1)
        old_recent = scanner.RECENT_SECONDS
        w.prints.clear(); w.last_check.clear(); w.pending.clear()
        try:
            t = time.time()
            w.tick(t)                       # reference
            scanner.RECENT_SECONDS = 45
            shutil.copy(src, new)           # "copy in progress": very recent file
            w.tick(t + 2)                   # change detected
            self.assertIn(int(lib), w.pending)
            self.assertEqual(w.pending[int(lib)]["dirs"], {season})  # only the season folder moved
            w.tick(t + 4)                   # dossiers stables : scan
            st, sc = self.admin.call("GET", "/api/admin/scan")
            self.assertTrue(sc.get("partial"), sc)  # scan partiel : uniquement ce dossier
            wait_scan(self.admin)
            st, r = self.admin.call("GET", "/api/admin/libraries")
            by = {l["name"]: l for l in r["libraries"]}
            self.assertEqual(by["Séries"]["counts"]["episode"], 4)  # file too recent: skipped
            self.assertIn(int(lib), w.pending)                   # … but a new pass is planned
            os.utime(new, (t - 600, t - 600))                     # copy finished
            w.tick(t + 6)
            wait_scan(self.admin)
            st, r = self.admin.call("GET", "/api/admin/libraries")
            by = {l["name"]: l for l in r["libraries"]}
            self.assertEqual(by["Séries"]["counts"]["episode"], 5)
        finally:
            scanner.RECENT_SECONDS = old_recent
            self.ctx.db.set_setting("watch_interval", 0)
            os.remove(new)
            self.admin.call("POST", "/api/admin/scan", {"library": lib})
            wait_scan(self.admin)

    def test_watcher_show_moved_between_libraries(self):
        """A show moved from "Séries" to "Animes": partial scan on both sides, without touching the rest."""
        src = os.path.join(self.media, "series", "Les Veilleurs")
        dst = os.path.join(self.media, "animes", "Les Veilleurs")
        w = self.ctx.watcher
        self.ctx.db.set_setting("watch_interval", 1)

        def counts():
            st, r = self.admin.call("GET", "/api/admin/libraries")
            return {l["name"]: l["counts"] for l in r["libraries"]}

        w.prints.clear(); w.last_check.clear(); w.pending.clear()
        try:
            t = time.time()
            w.tick(t)                       # reference
            shutil.move(src, dst)
            w.tick(t + 2)                   # change detected in both libraries
            self.assertIn(int(self.libs["Séries"]), w.pending)
            self.assertIn(int(self.libs["Animes"]), w.pending)
            w.tick(t + 4)                   # stable : scan partiel
            st, sc = self.admin.call("GET", "/api/admin/scan")
            self.assertTrue(sc.get("partial"), sc)
            wait_scan(self.admin)
            for k in range(3):              # in case a library was waiting for the end of the previous scan
                w.tick(t + 6 + 2 * k)
                wait_scan(self.admin)
            c = counts()
            self.assertEqual(c["Animes"].get("show"), 2, c)       # Kaze no Michi still there + Les Veilleurs
            self.assertEqual(c["Animes"].get("episode"), 6, c)
            self.assertEqual(c["Séries"].get("episode", 0), 0, c)  # nothing left on the Séries side
            self.assertEqual(c["Séries"].get("show", 0), 0, c)
        finally:
            self.ctx.db.set_setting("watch_interval", 0)
            if os.path.isdir(dst):
                shutil.move(dst, src)
            for name in ("Séries", "Animes"):
                self.admin.call("POST", "/api/admin/scan", {"library": self.libs[name]})
                wait_scan(self.admin)

    def test_watcher_cleans_origin_library_even_if_it_saw_nothing(self):
        """"Silent" source of the move (SMB cache…): the arrival in Animes makes Séries get checked."""
        from noxa import watcher as wmod
        src = os.path.join(self.media, "series", "Les Veilleurs")
        dst = os.path.join(self.media, "animes", "Les Veilleurs")
        w = self.ctx.watcher
        self.ctx.db.set_setting("watch_interval", 1)
        series, animes = int(self.libs["Séries"]), int(self.libs["Animes"])
        w.prints.clear(); w.last_check.clear(); w.pending.clear()
        try:
            t = time.time()
            w.tick(t)
            shutil.move(src, dst)
            w.prints[series] = wmod.snapshot([os.path.join(self.media, "series")])  # Séries "sees" nothing
            w.last_check[series] = t + 2
            w.tick(t + 2)
            self.assertIn(animes, w.pending)
            self.assertIn(series, w.pending)            # vanished indexed folder spotted
            self.assertIn(src, w.pending[series]["dirs"])
            for k in range(4):
                w.tick(t + 4 + 2 * k)
                wait_scan(self.admin)
            st, r = self.admin.call("GET", "/api/admin/libraries")
            c = {l["name"]: l["counts"] for l in r["libraries"]}
            self.assertEqual(c["Séries"].get("episode", 0), 0, c)
            self.assertEqual(c["Animes"].get("show"), 2, c)
        finally:
            self.ctx.db.set_setting("watch_interval", 0)
            if os.path.isdir(dst):
                shutil.move(dst, src)
            for name in ("Séries", "Animes"):
                self.admin.call("POST", "/api/admin/scan", {"library": self.libs[name]})
                wait_scan(self.admin)

    def test_webhook(self):
        c = Client(self.base)
        self.assertEqual(c.call("POST", "/api/hooks/scan?token=faux", {"eventType": "Download"}, csrf=False)[0], 403)
        st, s = self.admin.call("GET", "/api/admin/settings")
        path = s["webhook_path"]
        st, r = c.call("POST", path, {"eventType": "Test"}, csrf=False)
        self.assertEqual(st, 200)
        self.assertIn("test", r["message"])
        self.ctx.watcher.force_at = None
        st, r = c.call("POST", path, {"eventType": "Download", "movie": {"title": "X"}}, csrf=False)
        self.assertEqual(st, 200)
        self.assertIsNotNone(self.ctx.watcher.force_at)
        self.assertIsNone(self.ctx.watcher.force_scope)  # dossier inconnu : scan complet
        self.ctx.watcher.force_at = None
        # Sonarr names its own paths (/tv/…): Noxa finds the local folder and only checks it
        st, r = c.call("POST", path, {"eventType": "Download", "series": {"title": "Les Veilleurs", "path": "/tv/Les Veilleurs"},
                                      "episodeFile": {"path": "/tv/Les Veilleurs/Season 01/Les.Veilleurs.S01E01.mkv"}},
                       csrf=False)
        self.assertTrue(r["partial"])
        show_dir = os.path.join(self.media, "series", "Les Veilleurs")
        self.assertEqual(self.ctx.watcher.force_scope[int(self.libs["Séries"])] >= {show_dir, os.path.join(show_dir, "Season 01")},
                         True)
        self.ctx.watcher.force_at, self.ctx.watcher.force_scope = None, None
        st, s2 = self.admin.call("POST", "/api/admin/webhook/regenerate")
        self.assertNotEqual(s2["webhook_path"], path)
        self.assertEqual(c.call("POST", path, {}, csrf=False)[0], 403)

    # ------------------------------------------------ collections, bonus, listes
    def test_collections_extras_trailer(self):
        st, cols = self.admin.call("GET", f"/api/libraries/{self.libs['Films']}/collections")
        self.assertEqual([(c["title"], c["leaves"], c["kind"]) for c in cols], [("Saga Démo", 2, "auto")])
        st, c = self.admin.call("GET", f"/api/collections/{cols[0]['id']}")
        self.assertEqual([x["title"] for x in c["items"]], ["Le Grand Voyage", "Brume"])
        self.assertEqual(c["summary"], "Deux films de démonstration.")
        st, body, h = self.admin.call("GET", f"/api/img?p={cols[0]['thumb']}&w=200&h=300", raw=True)
        self.assertEqual(st, 200)
        m = self.movie("Le Grand Voyage")
        st, d = self.admin.call("GET", f"/api/items/{m['id']}")
        self.assertEqual(d["trailer"], "abcDEF12345")
        self.assertEqual([c["title"] for c in d["collections"]], ["Saga Démo"])
        self.assertEqual(sorted((e["extra_kind"], e["title"]) for e in d["extras"]),
                         [("featurette", "Le Grand Voyage"), ("trailer", "Bande annonce officielle")])
        self.assertEqual(len(self.items("Films")), 3)  # extras are not movies
        trailer = next(e for e in d["extras"] if e["extra_kind"] == "trailer")
        st, p = self.admin.call("POST", "/api/play", {"id": trailer["id"]})
        self.assertEqual(st, 200, p)
        self.admin.call("POST", "/api/progress", {"id": trailer["id"], "position": 7000, "duration": 8000,
                                                   "stream": p["stream"], "state": "stopped"})
        self.assertIsNone(self.ctx.db.one("SELECT 1 FROM progress WHERE rating_key=?", (trailer["id"],)))
        # collection manuelle (admin)
        self.assertEqual(self.lea.call("POST", "/api/admin/collections", {"title": "X", "item_id": m["id"]})[0], 403)
        st, r = self.admin.call("POST", "/api/admin/collections", {"title": "Mes favoris", "item_id": m["id"]})
        cid = r["id"]
        n = self.movie("Nuit polaire")
        self.assertEqual(self.admin.call("POST", f"/api/admin/collections/{cid}/items", {"item_id": n["id"]})[0], 200)
        st, c = self.lea.call("GET", f"/api/collections/{cid}")
        self.assertEqual(len(c["items"]), 2)
        self.admin.call("DELETE", f"/api/admin/collections/{cid}/items/{n['id']}")
        self.admin.call("DELETE", f"/api/admin/collections/{cid}")
        self.assertEqual(self.lea.call("GET", f"/api/collections/{cid}")[0], 404)

    def test_finished_show_leaves_watchlist(self):
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"})
        c.call("POST", f"/api/items/{show['id']}/watchlist", {"on": True})
        try:
            for ep in eps[:-1]:
                c.call("POST", f"/api/items/{ep['id']}/watched", {"watched": True})
            st, wl = c.call("GET", "/api/watchlist")
            self.assertIn("Kaze no Michi", [x["title"] for x in wl])  # one episode left: still to watch
            c.call("POST", f"/api/items/{eps[-1]['id']}/watched", {"watched": True})
            st, wl = c.call("GET", "/api/watchlist")
            self.assertNotIn("Kaze no Michi", [x["title"] for x in wl])  # last episode watched: removed
        finally:
            c.call("POST", f"/api/items/{show['id']}/watched", {"watched": False})
            c.call("POST", f"/api/items/{show['id']}/watchlist", {"on": False})

    def test_watchlist_and_playlists(self):
        m = self.movie("Nuit polaire")
        show, d, eps = self.episodes("Kaze no Michi", "Animes")
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"})
        c.call("POST", f"/api/items/{m['id']}/watchlist", {"on": True})
        c.call("POST", f"/api/items/{eps[1]['id']}/watchlist", {"on": True})  # an episode -> its show
        st, wl = c.call("GET", "/api/watchlist")
        self.assertEqual({x["title"] for x in wl}, {"Nuit polaire", "Kaze no Michi"})
        st, home = c.call("GET", "/api/home")
        self.assertEqual(len(home["watchlist"]), 2)
        st, di = c.call("GET", f"/api/items/{m['id']}")
        self.assertTrue(di["in_watchlist"])
        c.call("POST", f"/api/items/{m['id']}/watched", {"watched": True})  # watched: removed from the list
        st, wl = c.call("GET", "/api/watchlist")
        self.assertEqual([x["title"] for x in wl], ["Kaze no Michi"])
        c.call("POST", f"/api/items/{m['id']}/watched", {"watched": False})
        # playlists
        st, r = c.call("POST", "/api/playlists", {"title": "Soirée", "item_id": show["id"]})
        pid = r["id"]
        c.call("POST", f"/api/playlists/{pid}/items", {"item_id": m["id"]})
        st, pl = c.call("GET", f"/api/playlists/{pid}")
        self.assertEqual([x["title"] for x in pl["items"]], ["Titre 1x1", "Titre 1x2", "Nuit polaire"])
        st, r = c.call("POST", "/api/play", {"id": eps[1]["id"], "playlist": pid})
        self.assertEqual(r["next"]["title"], "Nuit polaire")  # next = playlist, not the show
        c.call("POST", "/api/stop", {"stream": r["stream"]})
        order = [pl["items"][2]["entry_id"], pl["items"][0]["entry_id"], pl["items"][1]["entry_id"]]
        c.call("PUT", f"/api/playlists/{pid}", {"order": order, "title": "Soirée ciné"})
        st, pl = c.call("GET", f"/api/playlists/{pid}")
        self.assertEqual((pl["title"], pl["items"][0]["title"]), ("Soirée ciné", "Nuit polaire"))
        self.assertEqual(self.admin.call("GET", f"/api/playlists/{pid}")[0], 404)  # specific to the user
        c.call("DELETE", f"/api/playlists/{pid}/items/{pl['items'][0]['entry_id']}")
        st, lists = c.call("GET", "/api/playlists")
        self.assertEqual(lists[0]["count"], 2)
        c.call("DELETE", f"/api/playlists/{pid}")
        c.call("POST", f"/api/items/{show['id']}/watchlist", {"on": False})

    # ------------------------------------------------ Discover and requests (Seerr)
    def test_person_and_random(self):
        """A person's page (cast, directing); a random title; episodes in any order."""
        st, r = self.lea.call("GET", "/api/person?name=" + urllib.parse.quote("Actrice Une"))
        self.assertEqual(st, 200, r)
        self.assertTrue(r["items"], r)
        self.assertTrue(all(c["type"] in ("movie", "show") for c in r["items"]))
        self.assertTrue(any(c.get("role") == "Héroïne" for c in r["items"]), r["items"])
        st, r = self.lea.call("GET", "/api/person?name=R%C3%A9alisatrice")
        self.assertTrue(r["items"] and all(c.get("director") for c in r["items"]), r)
        self.assertEqual(self.lea.call("GET", "/api/person?name=Personne%20Inconnue")[1]["items"], [])
        self.assertEqual(self.lea.call("GET", "/api/person?name=")[0], 400)
        # random: a movie of the library, a show, an episode of a show
        st, c = self.lea.call("GET", f"/api/random?library={self.libs['Films']}")
        self.assertEqual((st, c["type"], c["section"]), (200, "movie", self.libs["Films"]))
        self.assertEqual(self.lea.call("GET", f"/api/random?library={self.libs['Séries']}")[0], 404)  # without access
        st, c = self.admin.call("GET", f"/api/random?library={self.libs['Séries']}")
        self.assertEqual((st, c["type"]), (200, "show"))
        st, ep = self.admin.call("GET", f"/api/random?show={c['id']}")
        self.assertEqual((st, ep["type"], ep["show_id"]), (200, "episode", c["id"]))
        self.assertEqual(self.lea.call("GET", f"/api/random?library={self.libs['Films']}&genre=Inexistant")[0], 404)
        # shuffle: the next episode is another episode of the show
        st, p = self.admin.call("POST", "/api/play", {"id": ep["id"], "shuffle": c["id"]})
        self.assertEqual(st, 200, p)
        self.assertTrue(p["next"] and p["next"]["show_id"] == c["id"] and p["next"]["id"] != ep["id"], p["next"])
        self.admin.call("POST", "/api/stop", {"stream": p["stream"]})

    def test_library_filters_and_search(self):
        """Library filters (watched, decade, duration, resolution, languages), pinned filter row,
        search by person, by year and with a typo."""
        lib = self.libs["Films"]

        def titles(q):
            st, r = self.admin.call("GET", f"/api/libraries/{lib}/items?size=100&{q}")
            self.assertEqual(st, 200, r)
            return sorted(c["title"] for c in r["items"])
        everything = titles("")
        self.assertIn("Nuit polaire", everything)
        self.assertEqual(titles("decade=2010"), ["Le Grand Voyage"])
        self.assertEqual(titles("decade=2020"), [t for t in everything if t in ("Nuit polaire", "Brume")])
        self.assertEqual(titles("duration=short"), everything)  # test movies: a few seconds
        self.assertEqual(titles("duration=long"), [])
        self.assertEqual(titles("res=sd"), everything)          # 320x180
        self.assertEqual(titles("res=4k"), [])
        self.assertIn("Nuit polaire", titles("audio=jpn"))
        self.assertNotIn("Le Grand Voyage", titles("audio=jpn"))
        self.assertIn("Nuit polaire", titles("subs=fra"))
        self.assertEqual(self.admin.call("GET", f"/api/libraries/{lib}/items?audio=x%27")[0], 400)
        polar = self.movie("Nuit polaire")
        self.admin.call("POST", f"/api/items/{polar['id']}/watched", {"watched": True})
        try:
            self.assertEqual(titles("watched=watched"), ["Nuit polaire"])
            self.assertNotIn("Nuit polaire", titles("watched=unwatched"))
        finally:  # "undo": the view added to the history is removed too
            self.admin.call("POST", f"/api/items/{polar['id']}/watched", {"watched": False, "undo": True, "position": 0})
        st, f = self.admin.call("GET", f"/api/libraries/{lib}/facets")
        self.assertIn(2020, f["decades"])
        self.assertIn("jpn", [l["id"] for l in f["audio"]])
        # shows: "finished" = all the episodes watched
        st, r = self.admin.call("GET", f"/api/libraries/{self.libs['Séries']}/items?watched=watched")
        self.assertEqual((st, r["items"]), (200, []))
        # pinned row of a combination of filters; an unknown key is refused
        pin = {"id": 1, "type": "filter", "ref": "decade=2020&audio=jpn", "lib": lib, "title": "Années 2020 · Japonais"}
        st, r = self.admin.call("PUT", "/api/me/prefs", {"home_pins": [pin]})
        self.assertEqual(st, 200, r)
        bad = dict(pin, ref="decade=2020&sql=1")
        self.assertEqual(self.admin.call("PUT", "/api/me/prefs", {"home_pins": [bad]})[0], 400)
        self.admin.call("PUT", "/api/me/prefs", {"home_pins": []})
        # search: a person, a year, a typo
        st, r = self.admin.call("GET", "/api/search?q=actrice")
        self.assertIn("Actrice Une", r["people"])
        st, r = self.admin.call("GET", "/api/search?q=2019")
        self.assertIn("Le Grand Voyage", [c["title"] for c in r["movies"]])
        st, r = self.admin.call("GET", "/api/search?q=nuit%20polair")  # prefix: exact match
        self.assertIn("Nuit polaire", [c["title"] for c in r["movies"]])
        st, r = self.admin.call("GET", "/api/search?q=nuitt%20polaira")
        self.assertTrue(r.get("approximate"), r)
        self.assertIn("Nuit polaire", [c["title"] for c in r["movies"]])
        # home: new rows
        st, home = self.admin.call("GET", "/api/home")
        self.assertIn("short", home)
        self.assertIn("unfinished", home)

    def test_appearance_prefs(self):
        """Themes, text size, density, cards, wallpapers (colour, gradient, of the day, uploaded picture)."""
        c = self.lea
        st, r = c.call("PUT", "/api/me/prefs", {"theme": "midnight", "text_size": "l", "density": "compact", "accent": "#123abc",
                                                "card_rating": True, "card_titles": False, "wallpaper_mode": "gradient",
                                                "wallpaper_gradient": "ocean", "wallpaper_color": "#203040"})
        self.assertEqual(st, 200, r)
        self.assertEqual((r["theme"], r["text_size"], r["density"], r["card_rating"], r["card_titles"], r["card_quality"]),
                         ("midnight", "l", "compact", True, False, True))  # the essentials stay shown by default
        for bad in ({"theme": "rose"}, {"text_size": "xxl"}, {"density": 3}, {"card_new": "oui"}, {"wallpaper_mode": "video"},
                    {"wallpaper_gradient": "plaid"}, {"wallpaper_color": "bleu"}):
            self.assertEqual(c.call("PUT", "/api/me/prefs", bad)[0], 400, bad)
        # movie resolution for the 4K / HDR badges
        st, items = c.call("GET", f"/api/libraries/{self.libs['Films']}/items")
        self.assertTrue(all(i.get("res") in ("4K", "1080p", "720p", "SD") for i in items["items"] if i["type"] == "movie"))
        # background of the day: a title from the person's watchlist, the same all day
        polar = self.movie("Nuit polaire")
        self.ctx.db.run("UPDATE items SET backdrop='fanart.jpg' WHERE id=?", (int(polar["id"]),))
        st, r = c.call("POST", f"/api/items/{polar['id']}/watchlist", {"on": True})
        self.assertEqual(st, 200, r)
        st, d1 = c.call("GET", "/api/me/wallpaper/daily")
        st, d2 = c.call("GET", "/api/me/wallpaper/daily")
        self.assertEqual(d1, d2)
        # the title of the day depends on the date: it is one of the person's own titles (list, rated, started)
        uid = self.ctx.db.scalar("SELECT id FROM users WHERE username='lea'")
        mine = {r["id"] for r in self.ctx.db.all(
            "SELECT i.id FROM items i WHERE i.backdrop IS NOT NULL AND i.backdrop<>'' AND (i.id IN (SELECT item_id FROM watchlist "
            "WHERE user_id=?) OR i.id IN (SELECT item_id FROM stars WHERE user_id=? AND stars>=4) OR CAST(i.id AS TEXT) IN "
            "(SELECT COALESCE(show_key, rating_key) FROM progress WHERE user_id=?))", (uid, uid, uid))}
        self.assertIn(int(polar["id"]), mine)
        self.assertIn(int(re.match(r"^/library/metadata/(\d+)/art/", d1["path"]).group(1)), mine, d1)
        # uploaded picture: re-encoded as JPEG, served to its owner only
        png = os.path.join(tempfile.mkdtemp(), "fond.png")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=teal:s=2400x1350", "-frames:v", "1", png], check=True)
        with open(png, "rb") as f:
            data = f.read()
        st, r = c.call("POST", "/api/me/wallpaper", raw_body=data, headers={"Content-Type": "image/png"})
        self.assertEqual((st, r.get("wallpaper_mode")), (200, "upload"), r)
        st, img_data, h = c.call("GET", "/api/me/wallpaper/image", raw=True)
        self.assertEqual((st, img_data[:2], h["Content-Type"]), (200, b"\xff\xd8", "image/jpeg"))
        self.assertEqual(self.admin.call("GET", "/api/me/wallpaper/image")[0], 404)  # not someone else's
        self.assertEqual(c.call("POST", "/api/me/wallpaper", raw_body=b"pas une image" * 20)[0], 400)
        c.call("DELETE", "/api/me/wallpaper")
        c.call("POST", "/api/me/prefs/reset")

    def test_home_and_player_prefs(self):
        """Home banner, personal row (number of titles), per-library languages, player, night sound."""
        c, lib = self.lea, self.libs["Films"]
        st, r = c.call("PUT", "/api/me/prefs", {"home_hero": "none", "skip_back": 15, "skip_forward": 60, "default_speed": 1.25,
                                                "remember_volume": False, "lib_langs": {str(lib): {"audio_lang": "jpn", "sub_mode": "always"}},
                                                "home_pins": [{"id": 1, "type": "filter", "ref": "watched=unwatched", "lib": str(lib),
                                                               "title": "Pas vus", "count": 12}]})
        self.assertEqual(st, 200, r)
        self.assertEqual((r["home_hero"], r["skip_forward"], r["lib_langs"][str(lib)]["audio_lang"]), ("none", 60, "jpn"))
        self.assertEqual(c.call("GET", "/api/home")[1]["hero_mode"], "none")
        c.call("PUT", "/api/me/prefs", {"home_hero": "random"})
        st, home = c.call("GET", "/api/home")
        self.assertEqual(home["hero_mode"], "random")
        for bad in ({"home_hero": "film"}, {"skip_back": 7}, {"default_speed": 3}, {"lib_langs": {"x": {}}},
                    {"lib_langs": {str(lib): {"audio_lang": "japonais"}}}, {"lib_langs": {str(lib): {"sub_mode": "parfois"}}},
                    {"home_pins": [{"id": 1, "type": "filter", "ref": "watched=unwatched", "lib": str(lib), "title": "x", "count": 500}]}):
            self.assertEqual(c.call("PUT", "/api/me/prefs", bad)[0], 400, bad)
        # "night" sound: the night mix is requested for this account, whatever the server's
        c.call("PUT", "/api/me/prefs", {"night_audio": True})
        m = next(x for x in c.call("GET", f"/api/libraries/{lib}/items")[1]["items"] if x["title"] == "Brume")
        st, r = c.call("POST", "/api/play", {"id": m["id"], "caps": {"video": ["h264"], "audio": ["aac"], "containers": ["mp4"]}})
        self.assertEqual(st, 200, r)
        params = json.loads(self.ctx.db.scalar("SELECT params FROM streams WHERE id=?", (r["stream"],)))
        if params.get("audio_channels", 2) > 2 and not params.get("acopy"):
            self.assertIn("pan=", params.get("audio_filter") or "")
        c.call("POST", "/api/stop", {"stream": r["stream"]})
        c.call("POST", "/api/me/prefs/reset")

    def test_frame_standing_in_for_a_poster_is_not_kept(self):
        """TMDB slow or unreachable when a poster is first asked for: a frame of the movie stands in, but the browser
        must not keep it a week (regression: some movies showed a frame of the video instead of their poster)."""
        db, images = self.ctx.db, self.ctx.images
        m = self.movie("Brume")
        old = db.one("SELECT poster, img_version FROM items WHERE id=?", (int(m["id"]),))
        db.run("UPDATE items SET poster='tmdb:/injoignable.jpg', img_version=img_version+1 WHERE id=?", (int(m["id"]),))
        path = f"/library/metadata/{m['id']}/thumb/{old['img_version'] + 1}"
        saved = images._download
        images._download = lambda *a: (_ for _ in ()).throw(OSError("TMDB injoignable"))
        try:
            st, body, hdrs = self.lea.call("GET", f"/api/img?p={path}&w=200&h=300", raw=True)
            self.assertEqual(st, 200)
            self.assertEqual(body[:2], b"\xff\xd8")  # the frame
            self.assertEqual(hdrs.get("Cache-Control"), "private, max-age=600")
        finally:
            images._download = saved
            db.run("UPDATE items SET poster=?, img_version=? WHERE id=?", (old["poster"], old["img_version"], int(m["id"])))
        # a movie with no poster at all: its frame is its picture, kept as usual
        self.assertEqual(images.resolve({**dict(db.one("SELECT * FROM items WHERE id=?", (int(m["id"]),))), "poster": None},
                                        "thumb")[3], False)

    def test_missing_images_are_not_retried(self):
        """Picture not found: not looked for again at each display, 404 kept by the browser;
        TMDB unreachable: no more tries for a while (regression: very slow home page on return)."""
        db, images = self.ctx.db, self.ctx.images
        lib = int(self.libs["Films"])
        now = int(time.time())
        iid = db.run("INSERT INTO items(library_id,type,key,title,sort_title,added_at,updated_at,meta_state) "
                     "VALUES(?,?,?,?,?,?,?,'done')", (lib, "movie", "/nulle/part.mkv", "Sans image", "sans image", now, now)).lastrowid
        calls = []
        real = images._get
        images._get = lambda *a: calls.append(a) or real(*a)
        try:
            url = f"/api/img?p=/library/metadata/{iid}/thumb/1&w=200&h=300"
            for _ in range(3):
                st, body, hdrs = self.lea.call("GET", url, raw=True)
                self.assertEqual(st, 404)
                self.assertIn("max-age=600", hdrs.get("Cache-Control", ""))
            self.assertEqual(len(calls), 1)  # looked for only once
            # a poster arrives (metadata): the name changes, the picture is looked for again
            db.run("UPDATE items SET poster='local:/nulle/part.jpg', img_version=img_version+1 WHERE id=?", (iid,))
            self.lea.call("GET", url, raw=True)
            self.assertEqual(len(calls), 2)
            # TMDB unreachable: a single network try, the next ones fail right away
            import urllib.request as ur
            tries = []

            def down(*a, **k):
                tries.append(1)
                raise OSError("réseau coupé")
            old_open, images._tmdb_down_until = ur.urlopen, 0
            ur.urlopen = down
            try:
                for n in range(3):
                    with self.assertRaises(OSError):
                        images._download(f"/absente{n}.jpg", "poster")
            finally:
                ur.urlopen, images._tmdb_down_until = old_open, 0
            self.assertEqual(len(tries), 1)
        finally:
            images._get = real
            images.forget_missing()
            db.run("DELETE FROM items WHERE id=?", (iid,))

    def test_admin_stats(self):
        """Playback log (end of each playback longer than 30 s), statistics, never-watched titles;
        a playback in private mode counts without being named."""
        db = self.ctx.db
        polar, voyage = self.movie("Nuit polaire"), self.movie("Le Grand Voyage")
        db.run("DELETE FROM play_log")
        caps = {"video": ["h264"], "audio": ["aac"], "containers": ["mp4"]}

        def watch(client, item, seconds):
            st, r = client.call("POST", "/api/play", {"id": item["id"], "caps": caps})
            self.assertEqual(st, 200, r)
            db.run("UPDATE streams SET created_at=created_at-? WHERE id=?", (seconds, r["stream"]))
            client.call("POST", "/api/stop", {"stream": r["stream"]})
        watch(self.lea, polar, 600)
        watch(self.lea, voyage, 10)  # under 30 s: not counted
        self.lea.call("PUT", "/api/me/prefs", {"private_mode": True})
        watch(self.lea, voyage, 300)
        self.lea.call("PUT", "/api/me/prefs", {"private_mode": False})
        rows = db.all("SELECT rating_key, title, seconds, kbps FROM play_log ORDER BY id")
        self.assertEqual([r["rating_key"] for r in rows], [str(polar["id"]), "private"])
        self.assertIsNone(rows[1]["title"])
        self.assertGreater(rows[0]["kbps"] or 0, 0)
        st, r = self.admin.call("GET", "/api/admin/stats?days=7")
        self.assertEqual(st, 200, r)
        self.assertEqual((r["totals"]["plays"], r["totals"]["users"]), (2, 1))
        self.assertGreaterEqual(r["totals"]["seconds"], 900)
        self.assertGreater(r["totals"]["bytes"], 0)
        self.assertEqual([u["name"] for u in r["users"]], ["Léa"])
        self.assertEqual([t["title"] for t in r["top"]], ["Nuit polaire"])  # the private playback is not named
        self.assertEqual(len(r["per_day"]), 7)
        # never watched: added long ago, nobody started it
        brume = self.movie("Brume")
        old = db.scalar("SELECT added_at FROM items WHERE id=?", (brume["id"],))
        db.run("UPDATE items SET added_at=? WHERE id=?", (int(time.time()) - 200 * 86400, brume["id"]))
        try:
            seen = {p["rating_key"] for p in db.all("SELECT rating_key FROM progress")}
            never = [x["title"] for x in self.admin.call("GET", "/api/admin/stats")[1]["never"]["items"]]
            if str(brume["id"]) not in seen:
                self.assertIn("Brume", never)
            self.assertNotIn("Nuit polaire", never)
        finally:
            db.run("UPDATE items SET added_at=? WHERE id=?", (old, brume["id"]))
        self.assertEqual(self.lea.call("GET", "/api/admin/stats")[0], 403)

    def test_ui_style(self):
        """Interface style (layout): "classic" by default, known values only."""
        c = self.lea
        self.assertEqual(c.call("GET", "/api/me")[1]["prefs"]["ui_style"], "classic")
        for v in ("glass", "sidebar", "minimal", "cinema", "rounded", "classic"):
            st, r = c.call("PUT", "/api/me/prefs", {"ui_style": v})
            self.assertEqual((st, r["ui_style"]), (200, v))
        for bad in ("ElegantFin", "", 3, None):
            self.assertEqual(c.call("PUT", "/api/me/prefs", {"ui_style": bad})[0], 400, bad)
        st, r = c.call("PUT", "/api/me/prefs", {"ui_style": "sidebar", "theme": "light"})
        self.assertEqual((r["ui_style"], r["theme"]), ("sidebar", "light"))  # style and theme combine
        c.call("POST", "/api/me/prefs/reset")

    def test_content_privacy_notifications(self):
        """Hidden genres, private mode (no history, title hidden from admins), notification choices, quiet hours."""
        from noxa import push as pushmod
        c, lib, db = self.lea, self.libs["Films"], self.ctx.db
        brume, polar = self.movie("Brume"), self.movie("Nuit polaire")
        old = {r["id"]: r["genres"] for r in db.all("SELECT id, genres FROM items WHERE id IN (?,?)", (brume["id"], polar["id"]))}
        db.run("UPDATE items SET genres=? WHERE id=?", (json.dumps(["Horreur", "Thriller"]), brume["id"]))
        db.run("UPDATE items SET genres=? WHERE id=?", (json.dumps(["Drame"]), polar["id"]))
        try:
            p = c.call("GET", "/api/me")[1]["prefs"]
            self.assertEqual((p["hidden_genres"], p["private_mode"], p["notify_episodes"], p["quiet_hours"]), ([], False, True, ""))
            self.assertNotIn("notify_podcasts", p)
            self.assertNotIn("notify_podcasts", c.call("PUT", "/api/me/prefs", {"notify_podcasts": False})[1])  # podcasts removed
            self.assertEqual(c.call("GET", "/api/podcasts")[0], 404)
            self.assertIsNone(db.scalar("SELECT name FROM sqlite_master WHERE name='podcasts'"))
            self.assertIn("Horreur", [g["name"] for g in c.call("GET", "/api/me/genres")[1]])
            st, r = c.call("PUT", "/api/me/prefs", {"hidden_genres": ["Horreur"]})
            self.assertEqual(st, 200, r)
            titles = [x["title"] for x in c.call("GET", f"/api/libraries/{lib}/items")[1]["items"]]
            self.assertNotIn("Brume", titles)
            self.assertIn("Nuit polaire", titles)
            self.assertNotIn("Horreur", [g["id"] for g in c.call("GET", f"/api/libraries/{lib}/genres")[1]])
            self.assertIn("Horreur", [g["name"] for g in c.call("GET", "/api/me/genres")[1]])  # to be able to show it again
            self.assertEqual(c.call("GET", f"/api/items/{brume['id']}")[0], 200)  # the title page stays reachable
            self.assertIn("Brume", [x["title"] for x in self.admin.call("GET", f"/api/libraries/{lib}/items")[1]["items"]])
            for bad in ({"hidden_genres": "Horreur"}, {"hidden_genres": [""]}, {"private_mode": "oui"}, {"quiet_hours": "22:00"},
                        {"quiet_hours": "25:00-07:00"}, {"quiet_hours": "07:00-07:00"}, {"muted_shows": ["abc"]}):
                self.assertEqual(c.call("PUT", "/api/me/prefs", bad)[0], 400, bad)
            # private mode: progress is kept, history is not; admins do not see the title
            uid = c.call("GET", "/api/me")[1]["user"]["id"]
            before = db.scalar("SELECT COUNT(*) FROM history WHERE user_id=?", (uid,))
            c.call("PUT", "/api/me/prefs", {"private_mode": True})
            self.assertEqual(c.call("POST", f"/api/items/{polar['id']}/watched", {"watched": True})[0], 200)
            self.assertEqual(db.scalar("SELECT COUNT(*) FROM history WHERE user_id=?", (uid,)), before)
            self.assertTrue(c.call("GET", f"/api/items/{polar['id']}")[1]["watched"])
            st, r = c.call("POST", "/api/play", {"id": polar["id"], "caps": {"video": ["h264"], "audio": ["aac"], "containers": ["mp4"]}})
            self.assertEqual(st, 200, r)
            row = next(s for s in self.admin.call("GET", "/api/admin/streams")[1] if s["id"] == r["stream"])
            self.assertTrue(row["private"])
            self.assertNotEqual(row["title"], "Nuit polaire")
            c.call("POST", "/api/stop", {"stream": r["stream"]})
            c.call("POST", f"/api/items/{polar['id']}/watched", {"watched": False})
            c.call("PUT", "/api/me/prefs", {"private_mode": False})
            c.call("POST", f"/api/items/{polar['id']}/watched", {"watched": True})
            self.assertEqual(db.scalar("SELECT COUNT(*) FROM history WHERE user_id=?", (uid,)), before + 1)
            c.call("POST", f"/api/items/{polar['id']}/watched", {"watched": False})
            # notifications: refused per type, quiet hours (in the bell, without ringing), muted shows
            show = self.items("Séries")["Les Veilleurs"]
            st, r = c.call("PUT", "/api/me/prefs", {"notify_episodes": False, "muted_shows": [str(show["id"])]})
            self.assertEqual(st, 200, r)
            self.assertEqual([m["title"] for m in c.call("GET", "/api/me/muted")[1]], ["Les Veilleurs"])
            push = self.ctx.push
            push.messages.pop(uid, None)
            push.notify(uid, "Épisode", "x", kind="episodes")
            push.notify(uid, "Alerte", "x")
            self.assertEqual([m["title"] for m in push.pending(uid, 0)], ["Alerte"])  # episodes refused, alerts always
            c.call("PUT", "/api/me/prefs", {"notify_episodes": True})
            push.notify(uid, "Épisode", "x", kind="episodes")
            self.assertEqual([m["title"] for m in push.pending(uid, 0)], ["Alerte", "Épisode"])
            self.assertTrue(pushmod.in_quiet_hours("00:00-23:59", time.mktime((2026, 1, 1, 12, 0, 0, 0, 0, -1))))
            self.assertTrue(pushmod.in_quiet_hours("22:00-07:00", time.mktime((2026, 1, 1, 23, 30, 0, 0, 0, -1))))
            self.assertTrue(pushmod.in_quiet_hours("22:00-07:00", time.mktime((2026, 1, 1, 6, 59, 0, 0, 0, -1))))
            self.assertFalse(pushmod.in_quiet_hours("22:00-07:00", time.mktime((2026, 1, 1, 7, 0, 0, 0, 0, -1))))
            self.assertFalse(pushmod.in_quiet_hours("", None))
            ep = self.episodes("Les Veilleurs", "Séries")[2][0]
            c.call("POST", f"/api/items/{ep['id']}/watched", {"watched": True})  # followed show
            c.call("POST", f"/api/items/{ep['id']}/watched", {"watched": False})
            user = db.one("SELECT * FROM users WHERE id=?", (uid,))
            self.assertNotIn(show["id"], [sh["id"] for sh, _ in self.ctx.x.new_episodes(user)])
        finally:
            for iid, g in old.items():
                db.run("UPDATE items SET genres=? WHERE id=?", (g, iid))
            c.call("POST", "/api/me/prefs/reset")

    def test_wallpaper_and_recap_marker(self):
        """Profile wallpaper (a title's backdrop) and recap marker set by hand."""
        polar = self.movie("Nuit polaire")
        art = f"/library/metadata/{polar['id']}/art/1"
        st, r = self.lea.call("PUT", "/api/me/prefs", {"wallpaper": art})
        self.assertEqual((st, r["wallpaper"]), (200, art))
        for bad in (f"/library/metadata/{polar['id']}/thumb/1", "https://exemple.org/a.jpg", 3):
            self.assertEqual(self.lea.call("PUT", "/api/me/prefs", {"wallpaper": bad})[0], 400)
        self.assertEqual(self.lea.call("GET", "/api/me")[1]["prefs"]["wallpaper"], art)
        self.assertEqual(self.lea.call("PUT", "/api/me/prefs", {"wallpaper": ""})[1]["wallpaper"], "")
        st, r = self.admin.call("PUT", f"/api/admin/markers/{polar['id']}", {"kind": "recap", "start": 0, "end": 45000})
        self.assertEqual(st, 200, r)
        st, d = self.admin.call("GET", f"/api/items/{polar['id']}")
        self.assertEqual(d["markers"]["recap"], {"start": 0, "end": 45000, "source": "manual"})
        self.admin.call("PUT", f"/api/admin/markers/{polar['id']}", {"kind": "recap", "clear": True})
        self.assertNotIn("recap", self.admin.call("GET", f"/api/items/{polar['id']}")[1]["markers"])
        self.assertEqual(self.admin.call("PUT", f"/api/admin/markers/{polar['id']}", {"kind": "outro", "start": 0, "end": 5})[0], 400)

    def test_stars_hidden_and_shared_playlists(self):
        """Star rating (and the opinion that follows), title hidden for oneself, playlist shared with the household."""
        polar, voyage = self.movie("Nuit polaire"), self.movie("Le Grand Voyage")
        lib = self.libs["Films"]
        st, r = self.lea.call("PUT", f"/api/items/{polar['id']}/stars", {"stars": 5})
        self.assertEqual((st, r["stars"], r["opinion"]), (200, 5, 1))
        st, r = self.lea.call("PUT", f"/api/items/{polar['id']}/stars", {"stars": 2})
        self.assertEqual(r["opinion"], -1)
        self.assertEqual(self.lea.call("PUT", f"/api/items/{polar['id']}/stars", {"stars": 9})[0], 400)
        st, d = self.lea.call("GET", f"/api/items/{polar['id']}")
        self.assertEqual((d["stars"], d["hidden"]), (2, False))
        st, r = self.lea.call("GET", f"/api/libraries/{lib}/items?sort=mine")
        self.assertEqual(r["items"][0]["id"], polar["id"])  # rated titles first
        self.lea.call("PUT", f"/api/items/{polar['id']}/stars", {"stars": None})
        self.lea.call("PUT", f"/api/items/{polar['id']}/opinion", {"value": None})
        # hidden for Léa only: missing from her library and her search, title page still open
        st, r = self.lea.call("PUT", f"/api/items/{voyage['id']}/hidden", {"hidden": True})
        self.assertEqual((st, r["hidden"]), (200, True))
        try:
            st, r = self.lea.call("GET", f"/api/libraries/{lib}/items?size=100")
            self.assertNotIn(voyage["id"], [c["id"] for c in r["items"]])
            st, r = self.lea.call("GET", "/api/search?q=grand%20voyage")
            self.assertNotIn(voyage["id"], [c["id"] for c in r["movies"]])
            self.assertEqual(self.lea.call("GET", f"/api/items/{voyage['id']}")[1]["hidden"], True)
            self.assertEqual([c["id"] for c in self.lea.call("GET", "/api/me/hidden")[1]], [voyage["id"]])
            st, r = self.admin.call("GET", f"/api/libraries/{lib}/items?size=100")
            self.assertIn(voyage["id"], [c["id"] for c in r["items"]])  # not for the others
        finally:
            self.lea.call("PUT", f"/api/items/{voyage['id']}/hidden", {"hidden": False})
        # shared playlist: visible to and filled by Léa, renamed only by its creator
        st, pl = self.admin.call("POST", "/api/playlists", {"title": "Soirées en famille", "item_id": voyage["id"]})
        pid = pl["id"]
        try:
            self.assertEqual(self.lea.call("GET", f"/api/playlists/{pid}")[0], 404)  # not shared yet
            self.assertEqual(self.admin.call("PUT", f"/api/playlists/{pid}", {"shared": True})[0], 200)
            st, lists = self.lea.call("GET", "/api/playlists")
            mine = next(p for p in lists if p["id"] == pid)
            self.assertEqual((mine["shared"], mine["mine"]), (True, False))
            st, r = self.lea.call("POST", f"/api/playlists/{pid}/items", {"item_id": polar["id"]})
            self.assertEqual(st, 200, r)
            st, p = self.admin.call("GET", f"/api/playlists/{pid}")
            self.assertEqual(sorted(c["id"] for c in p["items"]), sorted([voyage["id"], polar["id"]]))
            self.assertEqual(self.lea.call("PUT", f"/api/playlists/{pid}", {"title": "À moi"})[0], 403)
            self.assertEqual(self.lea.call("DELETE", f"/api/playlists/{pid}")[0], 403)
            self.assertEqual(self.lea.call("PUT", f"/api/playlists/{pid}", {"shared": False})[0], 403)
        finally:
            self.admin.call("DELETE", f"/api/playlists/{pid}")

    def test_discover_and_requests_through_seerr(self):
        seerr = FakeSeerr()
        try:
            # without Seerr: catalogue visible, no request possible
            st, home = self.lea.call("GET", "/api/discover/home")
            self.assertEqual(st, 200, home)
            self.assertFalse(home["seerr"])
            self.assertEqual([p["name"] for p in home["providers"]], ["Netflix", "Prime Video"])
            nf = home["providers"][0]["items"]
            self.assertEqual([(c["title"], c["status"]) for c in nf],
                             [("Série Netflix", None), ("Film Netflix", None),
                              ("Kaze no Michi", "available"), ("Le Grand Voyage", "available")])
            self.assertEqual(nf[3]["item_id"], self.movie("Le Grand Voyage")["id"])
            self.assertEqual(len(home["trending"]), 4)  # people are left out
            # "upcoming" and "popular" rows (movies, shows), and full list sorted by upcoming release
            self.assertEqual([x["key"] for x in home["sections"]],
                             ["upcoming_movie", "upcoming_tv", "new_seasons", "anime", "upcoming_anime",
                              "popular_movie", "popular_tv"])
            st, up = self.lea.call("GET", "/api/discover/browse?type=tv&sort=upcoming")
            self.assertEqual((st, up["seerr"], bool(up["results"])), (200, False, True), up)
            call = next(q for p_, q in reversed(TMDB.calls) if p_ == "/discover/tv" and "first_air_date.gte" in q
                        and q.get("sort_by") == "popularity.desc")
            self.assertGreater(call["first_air_date.gte"], time.strftime("%Y-%m-%d"))
            self.assertNotIn("with_watch_providers", call)
            self.assertEqual(self.lea.call("GET", "/api/discover/browse?sort=nimporte")[0], 400)
            # new seasons: shows already running whose next episode starts a season
            st, ns = self.lea.call("GET", "/api/discover/browse?type=tv&sort=new_seasons")
            self.assertEqual(st, 200, ns)
            self.assertEqual([(c["tmdb_id"], c["season"], c["date"]) for c in ns["results"]], [(9201, 3, "2099-01-15")])
            call = next(q for p_, q in reversed(TMDB.calls) if p_ == "/discover/tv" and "air_date.gte" in q)
            self.assertIn("first_air_date.lte", call)
            self.lea.call("GET", "/api/discover/browse?type=tv&sort=new_seasons&provider=8")
            self.assertTrue(any(p_ == "/discover/tv" and "air_date.gte" in q and q.get("with_watch_providers") == "8"
                                for p_, q in TMDB.calls))  # the chosen service is kept
            # anime: Japanese animation; popular is no longer this week's trend
            self.assertEqual(self.lea.call("GET", "/api/discover/browse?type=tv&sort=upcoming&anime=1")[0], 200)
            call = next(q for p_, q in reversed(TMDB.calls) if p_ == "/discover/tv" and "with_original_language" in q)
            self.assertEqual((call["with_original_language"], call["with_genres"]), ("ja", "16"))
            self.assertEqual(self.lea.call("GET", "/api/discover/browse?type=movie&sort=popular")[0], 200)
            self.assertTrue(any(p_ == "/discover/movie" and q.get("sort_by") == "vote_count.desc"
                                and "primary_release_date.gte" in q for p_, q in TMDB.calls))
            self.assertTrue(next(s_ for s_ in home["sections"] if s_["key"] == "anime")["anime"])
            self.assertEqual(self.lea.call("POST", "/api/discover/request", {"type": "movie", "tmdb_id": 9101})[0], 409)
            st, body, h = self.lea.call("GET", "/api/discover/img?p=/p9101.jpg&k=poster", raw=True)
            self.assertEqual((st, body[:2]), (200, b"\xff\xd8"))
            self.assertEqual(self.lea.call("GET", "/api/discover/img?p=../etc/passwd")[0], 400)
            # configuration (admin)
            self.assertEqual(self.lea.call("PUT", "/api/admin/requests", {"seerr_url": seerr.url})[0], 403)
            st, cfg = self.admin.call("PUT", "/api/admin/requests", {"seerr_url": seerr.url + "/api/v1",
                                                                     "seerr_key": seerr.key})
            self.assertEqual((st, cfg["enabled"], cfg["seerr_url"]), (200, True, seerr.url))
            self.assertNotIn("seerr_key", cfg)
            st, t = self.admin.call("POST", "/api/admin/requests/test")
            self.assertEqual((st, t["media_server"]), (200, "Jellyfin"), t)
            # page of a catalogue title, then request on behalf of Léa (same name in Seerr)
            st, title = self.lea.call("GET", "/api/discover/title/tv/9201")
            self.assertEqual([x["number"] for x in title["seasons"]], [1, 2])
            self.assertEqual((title["trailer"], title["streams"][0]["name"], title["can_request"]),
                             ("trailer9999", "Netflix", True))
            st, r = self.lea.call("POST", "/api/discover/request", {"type": "tv", "tmdb_id": 9201, "seasons": [1]})
            self.assertEqual((st, r["status"], r["as_user"]), (200, "pending", True), r)
            lea_seerr = next(u for u in seerr.users if u.get("username") == "lea")
            self.assertEqual(seerr.requests[-1], {"user": lea_seerr["id"], "mediaType": "tv", "mediaId": 9201,
                                                  "seasons": [1]})
            st, title = self.lea.call("GET", "/api/discover/title/tv/9201")
            self.assertEqual((title["status"], title["can_request"]), ("pending", False))
            self.assertEqual(self.lea.call("POST", "/api/discover/request", {"type": "tv", "tmdb_id": 9201})[0], 502)
            # watchlist of a missing title: requested automatically
            st, r = self.lea.call("POST", "/api/wishlist", {"type": "movie", "tmdb_id": 9101, "on": True})
            self.assertEqual((st, r["requested"]), (200, True), r)
            self.assertEqual(seerr.requests[-1]["mediaId"], 9101)
            st, wl = self.lea.call("GET", "/api/wishlist")
            self.assertEqual([(c["title"], c["status"], c["wished"]) for c in wl], [("Film Netflix", "pending", True)])
            # a title already present joins the usual watchlist directly
            st, r = self.lea.call("POST", "/api/wishlist", {"type": "movie", "tmdb_id": 5001, "on": True})
            self.assertEqual(r["item_id"], self.movie("Le Grand Voyage")["id"])
            st, wl2 = self.lea.call("GET", "/api/watchlist")
            self.assertIn("Le Grand Voyage", [c["title"] for c in wl2])
            # recherche
            st, sr = self.lea.call("GET", "/api/discover/search?q=netflix")
            self.assertEqual({c["title"] for c in sr["results"]}, {"Film Netflix", "Série Netflix"})
            # a title only known in Japanese is shown with its English name
            st, sr = self.lea.call("GET", "/api/discover/search?q=mera")
            self.assertEqual([c["title"] for c in sr["results"]], ["Mera x Death"])
            # the movie arrives in the library: it moves from wish to the real list
            row = self.ctx.db.one("SELECT * FROM items WHERE title='Nuit polaire'")
            self.ctx.db.run("INSERT INTO wishlist(user_id,media_type,tmdb_id,title,added_at) "
                            "SELECT id,'movie',5002,'Nuit polaire',1 FROM users WHERE username='lea'")
            self.ctx.metadata.refresh(row, tmdb_id=5002)
            st, wl2 = self.lea.call("GET", "/api/watchlist")
            self.assertIn("Nuit polaire", [c["title"] for c in wl2])
            self.assertEqual(self.ctx.db.scalar("SELECT COUNT(*) FROM wishlist WHERE tmdb_id=5002"), 0)
            for c in wl2:
                self.lea.call("POST", f"/api/items/{c['id']}/watchlist", {"on": False})
            self.lea.call("POST", "/api/wishlist", {"type": "movie", "tmdb_id": 9101, "on": False})
        finally:
            self.admin.call("PUT", "/api/admin/requests", {"seerr_url": "", "seerr_key": ""})
            seerr.httpd.shutdown()

    # ------------------------------------------------- profiles and parental control
    def test_family_of_its_own(self):
        """An account outside the household creates profiles of its own: only its family sees them in "Who's
        watching?", they see at most its libraries, and they go with it."""
        st, sis = self.admin.call("POST", "/api/admin/users", {"username": "sarah", "password": "motdepasse7",
                                                                "home": False, "all_libraries": False,
                                                                "libraries": [self.libs["Films"]]})
        self.assertEqual(st, 200, sis)
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "sarah", "password": "motdepasse7"})
        me = c.call("GET", "/api/me")[1]["user"]
        self.assertTrue(me["can_family"])
        self.assertFalse(me["family"])
        self.assertEqual(c.call("GET", "/api/profiles")[1], [])
        # household members (lea) and the administrator do not create families: the household is theirs
        self.assertEqual(self.lea.call("POST", "/api/me/family", {"display_name": "X"})[0], 403)
        st, kid = c.call("POST", "/api/me/family", {"display_name": "Noé", "max_age": 7, "kids": True, "pin": "4321"})
        self.assertEqual(st, 200, kid)
        self.assertTrue(kid["managed"] and kid["has_pin"] and kid["kids"] and kid["family"])
        self.assertEqual(kid["max_age"], 7)
        self.assertEqual(c.call("POST", "/api/me/family", {"display_name": ""})[0], 400)
        names = {p["display_name"] for p in c.call("GET", "/api/profiles")[1]}
        self.assertEqual(names, {"sarah", "Noé"})
        # not in the household's "Who's watching?"
        self.assertNotIn("Noé", {p["display_name"] for p in self.lea.call("GET", "/api/profiles")[1]})
        self.assertEqual(self.lea.call("POST", f"/api/profiles/{kid['id']}/switch", {"pin": "4321"})[0], 404)
        # the child sees the libraries of its parent account, no more
        uid = c.call("GET", "/api/me")[1]["user"]["id"]
        self.assertEqual(c.call("POST", f"/api/profiles/{kid['id']}/switch", {"pin": "0000"})[0], 400)
        self.assertEqual(c.call("POST", f"/api/profiles/{kid['id']}/switch", {"pin": "4321"})[0], 200)
        libs = {l["id"] for l in c.call("GET", "/api/me")[1]["libraries"]}
        self.assertEqual(libs, {self.libs["Films"]})
        self.assertEqual(c.call("GET", "/api/me/family")[0], 403)  # a child does not manage the family
        self.assertEqual({p["display_name"] for p in c.call("GET", "/api/profiles")[1]}, {"sarah", "Noé"})
        self.assertEqual(c.call("POST", f"/api/profiles/{uid}/switch", {"password": "motdepasse7"})[0], 200)
        # the administrator widens the account: the family follows
        self.admin.call("PUT", f"/api/admin/users/{uid}", {"libraries": [self.libs["Films"], self.libs["Animes"]]})
        row = [u for u in self.admin.call("GET", "/api/admin/users")[1] if u["id"] == kid["id"]][0]
        self.assertEqual(set(row["libraries"]), {self.libs["Films"], self.libs["Animes"]})
        self.assertEqual(row["family_of"], "sarah")
        # edit, then deletion with the account
        st, k2 = c.call("PUT", f"/api/me/family/{kid['id']}", {"display_name": "Noé B", "pin": ""})
        self.assertEqual((st, k2["display_name"], k2["has_pin"]), (200, "Noé B", False))
        self.assertEqual(self.lea.call("PUT", f"/api/me/family/{kid['id']}", {"display_name": "Z"})[0], 403)
        st, r = self.admin.call("DELETE", f"/api/admin/users/{uid}")
        self.assertEqual((st, r["deleted"]), (200, 2))
        self.assertFalse([u for u in self.admin.call("GET", "/api/admin/users")[1] if u["id"] == kid["id"]])

    def test_profiles_pin_and_parental_control(self):
        st, kid = self.admin.call("POST", "/api/admin/users", {
            "username": "tom", "display_name": "Tom", "managed": True, "pin": "1234", "max_age": 10,
            "allow_unrated": False})
        self.assertEqual(st, 200, kid)
        self.assertTrue(kid["managed"] and kid["has_pin"])
        self.assertEqual(self.admin.call("POST", "/api/admin/users", {"username": "x1", "managed": True, "is_admin": True})[0], 400)
        try:
            # a managed profile does not sign in with a password
            c = Client(self.base)
            self.assertEqual(c.call("POST", "/api/login", {"username": "tom", "password": ""})[0], 401)
            # from the admin's session: "Who's watching?"
            dev = Client(self.base)
            dev.call("POST", "/api/login", {"username": "alex", "password": "motdepasse1"})
            st, profiles = dev.call("GET", "/api/profiles")
            by = {p["display_name"]: p for p in profiles}
            self.assertEqual(by["Tom"]["needs"], "pin")
            self.assertEqual(by["alex"]["needs"], "password")
            self.assertTrue(by["alex"]["current"])
            self.assertEqual(dev.call("POST", f"/api/profiles/{kid['id']}/switch", {"pin": "0000"})[0], 400)
            st, r = dev.call("POST", f"/api/profiles/{kid['id']}/switch", {"pin": "1234"})
            self.assertEqual(st, 200, r)
            st, me = dev.call("GET", "/api/me")
            self.assertEqual(me["user"]["display_name"], "Tom")
            # parental control: "U" movies visible, shows rated 12 hidden everywhere
            st, r = dev.call("GET", f"/api/libraries/{self.libs['Films']}/items")
            self.assertEqual(r["total"], 3)
            st, r = dev.call("GET", f"/api/libraries/{self.libs['Animes']}/items")
            self.assertEqual(r["total"], 0)
            show, d, eps = self.episodes("Kaze no Michi", "Animes")
            self.assertEqual(dev.call("GET", f"/api/items/{show['id']}")[0], 404)
            self.assertEqual(dev.call("GET", f"/api/items/{eps[0]['id']}")[0], 404)
            self.assertEqual(dev.call("POST", "/api/play", {"id": eps[0]["id"]})[0], 404)
            st, r = dev.call("GET", "/api/search?q=kaze")
            self.assertEqual(r["shows"] + r["episodes"], [])
            st, home = dev.call("GET", "/api/home")
            self.assertNotIn("Animes", [row["library"]["title"] for row in home["rows"]])
            # public API: the counts follow the same parental control
            st, k = dev.call("POST", "/api/me/apikeys", {"name": "Tom"})
            self.assertEqual(st, 200, k)
            st, stats = Client(self.base).call("GET", "/api/v1/stats", headers={"X-Api-Key": k["key"]})
            self.assertEqual((st, stats["movies"], stats["shows"], stats["episodes"]), (200, 3, 0, 0), stats)
            st, libs = Client(self.base).call("GET", "/api/v1/libraries", headers={"X-Api-Key": k["key"]})
            self.assertEqual({l["title"]: l["item_count"] for l in libs}["Animes"], 0)
            dev.call("DELETE", f"/api/me/apikeys/{k['id']}")
            # an app that sends its token in a header gets the new profile's token back
            token = next(c.value for c in dev.jar if c.name == "seance_session")
            app = Client(self.base)
            bearer = {"Authorization": "Bearer " + token}
            st, r = app.call("POST", f"/api/profiles/{by['alex']['id']}/switch", {"password": "motdepasse1"},
                             csrf=False, headers=bearer)
            self.assertEqual(st, 200, r)
            self.assertEqual(app.call("GET", "/api/me", headers=bearer)[0], 401)  # the old token is gone
            st, me = app.call("GET", "/api/me", headers={"Authorization": "Bearer " + r["token"]})
            self.assertEqual((st, me["user"]["username"]), (200, "alex"))
            dev.jar.clear()
            dev.call("POST", "/api/login", {"username": "alex", "password": "motdepasse1"})
            dev.call("POST", f"/api/profiles/{kid['id']}/switch", {"pin": "1234"})
            # back to the admin account: password required (no PIN)
            self.assertEqual(dev.call("POST", f"/api/profiles/{by['alex']['id']}/switch", {"password": "faux"})[0], 400)
            st, r = dev.call("POST", f"/api/profiles/{by['alex']['id']}/switch", {"password": "motdepasse1"})
            self.assertEqual(st, 200)
            st, me = dev.call("GET", "/api/me")
            self.assertEqual(me["user"]["username"], "alex")
            # PIN personnel
            self.assertEqual(dev.call("PUT", "/api/me/pin", {"pin": "12", "password": "motdepasse1"})[0], 400)
            self.assertEqual(dev.call("PUT", "/api/me/pin", {"pin": "4321", "password": "faux"})[0], 400)
            self.assertEqual(dev.call("PUT", "/api/me/pin", {"pin": "4321", "password": "motdepasse1"})[0], 200)
            st, profiles = dev.call("GET", "/api/profiles")
            self.assertEqual({p["display_name"]: p for p in profiles}["alex"]["needs"], "pin")
            dev.call("PUT", "/api/me/pin", {"pin": "", "password": "motdepasse1"})
        finally:
            self.ctx.throttle.fails.clear()
            self.admin.call("DELETE", f"/api/admin/users/{kid['id']}")

    # ------------------------------------------------------------- auth / admin
    def test_setup_locked_and_csrf(self):
        c = Client(self.base)
        st, r = c.call("POST", "/api/setup", {"username": "evil", "password": "xxxxxxxxxx"},
                       headers={"X-Setup-Code": "WHATEVER"})
        self.assertEqual(st, 403)
        self.assertEqual(c.call("GET", "/api/home")[0], 401)
        self.assertEqual(c.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"}, csrf=False)[0], 403)

    def test_throttle(self):
        c = Client(self.base)
        codes = [c.call("POST", "/api/login", {"username": "bob", "password": "nope"})[0] for _ in range(9)]
        self.assertEqual(codes[:8], [401] * 8)
        self.assertEqual(codes[8], 429)
        self.ctx.throttle.fails.clear()

    def test_prefs_and_admin_guards(self):
        st, p = self.lea.call("PUT", "/api/me/prefs", {"accent": "#ff0055"})
        self.assertEqual(p["accent"], "#ff0055")
        self.assertEqual(self.lea.call("PUT", "/api/me/prefs", {"accent": "red;}"})[0], 400)
        # order of the home page and of the top bar
        st, p = self.lea.call("PUT", "/api/me/prefs", {"home_order": ["lib:3", "continue", "together"],
                                                        "nav_order": ["live", "home"], "nav_hidden": ["watchlist"]})
        self.assertEqual((st, p["home_order"], p["nav_hidden"]), (200, ["lib:3", "continue", "together"], ["watchlist"]))
        for bad in ({"home_order": ["<script>"]}, {"nav_order": ["home", "home"]}, {"nav_hidden": "live"},
                    {"home_hidden": [3]}):
            self.assertEqual(self.lea.call("PUT", "/api/me/prefs", bad)[0], 400, bad)
        self.lea.call("PUT", "/api/me/prefs", {"home_order": [], "nav_order": [], "nav_hidden": []})
        self.assertEqual(self.lea.call("GET", "/api/admin/users")[0], 403)
        st, users = self.admin.call("GET", "/api/admin/users")
        me = [u for u in users if u["username"] == "alex"][0]
        self.assertEqual(self.admin.call("DELETE", f"/api/admin/users/{me['id']}")[0], 400)

    def test_admin_update_check(self):
        from unittest import mock
        from noxa import __version__, update
        with mock.patch.object(update, "check_latest", lambda: {"latest": "99.0.0", "changes": [{"title": "Nouveau"}], "source": "x/y (main)"}):
            st, u = self.admin.call("GET", "/api/admin/update")
        self.assertEqual((st, u["current"], u["available"]), (200, __version__, True))
        self.assertFalse(u["can_update"])  # no root service in the tests
        self.assertEqual(self.lea.call("GET", "/api/admin/update")[0], 403)
        self.assertEqual(self.lea.call("POST", "/api/admin/update")[0], 403)

    def test_offline_downloads(self):
        """Offline downloads: MP4 playable as is sent directly, MKV prepared as MP4, resume by ranges,
        offline positions sent back when the network returns."""
        voyage, polar = self.movie("Le Grand Voyage"), self.movie("Nuit polaire")
        st, j = self.admin.call("POST", "/api/downloads", {"id": voyage["id"], "quality": "original"})
        self.assertEqual((st, j["state"], j["mode"]), (200, "ready", "original"), j)
        st, part, h = self.admin.call("GET", f"/api/downloads/{j['id']}/file", raw=True, headers={"Range": "bytes=0-99"})
        self.assertEqual((st, len(part), h["Content-Type"]), (206, 100, "video/mp4"))
        self.assertEqual(self.lea.call("GET", f"/api/downloads/{j['id']}")[0], 404)  # someone else's download
        # MKV: prepared as MP4 (AC3 audio converted), one step at a time
        st, j = self.admin.call("POST", "/api/downloads", {"id": polar["id"], "quality": "original"})
        self.assertIn(j["state"], ("queued", "preparing", "ready"))
        for _ in range(120):
            st, j = self.admin.call("GET", f"/api/downloads/{j['id']}")
            if j["state"] in ("ready", "error"):
                break
            time.sleep(0.5)
        self.assertEqual(j["state"], "ready", j)
        st, data, h = self.admin.call("GET", f"/api/downloads/{j['id']}/file", raw=True)
        self.assertEqual(len(data), j["size"])
        self.assertEqual(ffprobe_codec(data), "h264")
        self.admin.call("DELETE", f"/api/downloads/{j['id']}")
        self.assertEqual(self.admin.call("GET", f"/api/downloads/{j['id']}")[0], 404)
        # transfer during the preparation (fragmented MP4): bytes already written are readable right away, those
        # not written yet are refused, and the final file starts with what was read
        st, j = self.admin.call("POST", "/api/downloads", {"id": polar["id"], "quality": "original", "progressive": True})
        self.assertTrue(j["progressive"], j)
        early = b""
        for _ in range(240):
            st, j = self.admin.call("GET", f"/api/downloads/{j['id']}")
            if j["state"] == "preparing" and j["ready"] > 4096 and not early:
                st, early, h = self.admin.call("GET", f"/api/downloads/{j['id']}/file", raw=True, headers={"Range": f"bytes=0-{j['ready'] - 1}"})
                self.assertEqual((st, len(early)), (206, j["ready"]))
                st, _, _ = self.admin.call("GET", f"/api/downloads/{j['id']}/file", raw=True, headers={"Range": f"bytes={j['ready'] + 10 ** 9}-{j['ready'] + 10 ** 9 + 99}"})
                if st != 409:  # preparation finished meanwhile: range outside the final file
                    self.assertEqual((st, self.admin.call("GET", f"/api/downloads/{j['id']}")[1]["state"]), (416, "ready"))
            if j["state"] in ("ready", "error"):
                break
            time.sleep(0.05)
        self.assertEqual(j["state"], "ready", j)
        self.assertEqual(j["ready"], j["size"])
        st, data, h = self.admin.call("GET", f"/api/downloads/{j['id']}/file", raw=True)
        self.assertEqual(len(data), j["size"])
        if early:
            self.assertEqual(data[:len(early)], early)  # nothing rewritten afterwards
        # the instant between the rename to the final name and the "ready" state: the part is still served
        job = self.ctx.downloads.jobs[j["id"]]
        saved = (job.state, job.part)
        job.state, job.part = "preparing", os.path.join(os.path.dirname(job.path), "video.part.mp4")
        try:
            st, part, _ = self.admin.call("GET", f"/api/downloads/{j['id']}/file", raw=True, headers={"Range": "bytes=0-99"})
        finally:
            job.state, job.part = saved
        self.assertEqual((st, part), (206, data[:100]))
        self.assertEqual(ffprobe_codec(data), "h264")
        self.admin.call("DELETE", f"/api/downloads/{j['id']}")
        # the dialog says what each quality costs: here, "auto" makes do with a copy
        st, o = self.admin.call("POST", "/api/downloads/options", {"id": polar["id"]})
        auto = next(x for x in o["options"] if x["quality"] == "auto")
        self.assertEqual((st, auto["convert"]), (200, False), o)
        self.assertGreater(auto["size"], 0)
        self.assertEqual(self.admin.call("POST", "/api/downloads", {"id": polar["id"], "burn": 999})[0], 400)
        # positions saved offline: applied, unless it was watched elsewhere since
        now = int(time.time())
        st, r = self.admin.call("POST", "/api/progress/offline", {"items": [
            {"id": polar["id"], "position": 40000, "duration": 90000, "at": now},
            {"id": voyage["id"], "position": 30000, "duration": 90000, "at": now - 10 ** 6}]})
        self.assertEqual(st, 200)
        row = self.ctx.db.one("SELECT position_ms FROM progress WHERE user_id=1 AND rating_key=?", (str(polar["id"]),))
        self.assertEqual(row["position_ms"], 40000)
        # turned off by the administrator
        self.ctx.db.set_setting("downloads", "0")
        try:
            self.assertEqual(self.admin.call("POST", "/api/downloads", {"id": voyage["id"]})[0], 403)
        finally:
            self.ctx.db.set_setting("downloads", "1")

    def test_web_app_install(self):
        """Installable web app: manifest, icons at the right sizes, generated and versioned service worker."""
        import io
        from PIL import Image
        st, body, h = self.admin.call("GET", "/manifest.webmanifest", raw=True)
        self.assertEqual((st, h["Content-Type"]), (200, "application/manifest+json"))
        m = json.loads(body)
        self.assertEqual((m["display"], m["start_url"], m["scope"]), ("standalone", "/", "/"))
        purposes = {i["purpose"] for i in m["icons"]}
        self.assertEqual(purposes, {"any", "maskable"})
        for icon in m["icons"]:
            st, data, _ = self.admin.call("GET", icon["src"], raw=True)
            self.assertEqual(st, 200, icon["src"])
            w, hgt = Image.open(io.BytesIO(data)).size
            self.assertEqual(f"{w}x{hgt}", icon["sizes"], icon["src"])
        st, sw, h = self.admin.call("GET", "/sw.js", raw=True)
        code = sw.decode()
        self.assertEqual((st, h["Cache-Control"]), (200, "no-cache"))
        self.assertNotIn("const VERSION = 'dev'", code)
        shell = json.loads(re.search(r"^const SHELL = (.*);$", code, re.M).group(1))
        self.assertTrue(any(re.fullmatch(r"/v/[0-9a-f]{12}/js/app\.js", u) for u in shell), shell)
        self.assertTrue(any(u.endswith("/js/views/home.js") for u in shell))
        self.assertFalse([u for u in shell if u.startswith(("/api/", "/vendor/"))])
        for u in shell:  # everything that is cached exists (otherwise the service worker installation fails)
            self.assertEqual(self.admin.call("GET", u, raw=True)[0], 200, u)
        self.assertEqual(self.admin.call("GET", "/sw.js", raw=True, headers={"If-None-Match": h["ETag"]})[0], 304)
        # interface always revalidated: after an update, never the old version kept by the browser
        for u in ("/js/app.js", "/js/views/settings.js", "/css/app.css"):
            self.assertEqual(self.admin.call("GET", u, raw=True)[2]["Cache-Control"], "no-cache", u)

    def test_ui_code_versioned_urls(self):
        """The interface code is loaded from /v/<hash>/: a new version changes the addresses,
        no cache (browser, "Cache Assets" proxy) can serve the old code again."""
        from noxa import web
        st, page, h = self.admin.call("GET", "/", raw=True)
        html = page.decode()
        self.assertEqual(h["Cache-Control"], "no-cache")
        m = re.search(r'src="/v/([0-9a-f]{12})/js/app\.js"', html)
        self.assertTrue(m, html)
        self.assertIn(f'href="/v/{m.group(1)}/css/app.css"', html)
        # start-up: inline script allowed by its hash (CSP), list of code to preload
        import base64, hashlib
        boot = re.search(r"<script>(.*?)</script\s*>", html, re.I | re.S).group(1)
        digest = base64.b64encode(hashlib.sha256(boot.encode()).digest()).decode()
        self.assertIn(f"'sha256-{digest}'", h["Content-Security-Policy"])
        self.assertIn("/api/me", boot)
        mods = re.search(r'name="noxa-modules" data-base="/v/[0-9a-f]{12}/js/" content="([^"]+)"', html).group(1).split(",")
        self.assertIn("api.js", mods)
        self.assertIn("views/home.js", mods)
        self.assertTrue(all(os.path.isfile(os.path.join(STATIC, "js", x)) for x in mods), mods)
        st, body, h2 = self.admin.call("GET", f"/v/{m.group(1)}/js/views/home.js", raw=True)
        self.assertEqual((st, h2["Cache-Control"]), (200, "public, max-age=31536000, immutable"))
        self.assertIn(b"renderHome", body)
        # app page (SPA address): same thing
        self.assertIn(f"/v/{m.group(1)}/js/app.js", self.admin.call("GET", "/settings/x", raw=True)[1].decode())
        # another hash (old page): the current file, but without keeping it
        st, _, h3 = self.admin.call("GET", "/v/000000000000/js/app.js", raw=True)
        self.assertEqual((st, h3["Cache-Control"]), (200, "no-cache"))
        self.assertEqual(self.admin.call("GET", f"/v/{m.group(1)}/../../seance/api.py", raw=True)[0], 404)
        # new interface version (file changed): new hash, so new addresses
        target = os.path.join(STATIC, "js", "caps.js")
        st0 = os.stat(target)
        try:
            os.utime(target, ns=(st0.st_atime_ns, st0.st_mtime_ns + 1_000_000_000))
            web._ui["at"] = 0
            html2 = self.admin.call("GET", "/", raw=True)[1].decode()
            self.assertNotIn(m.group(1), html2)
        finally:
            os.utime(target, ns=(st0.st_atime_ns, st0.st_mtime_ns))
            web._ui["at"] = 0

    def test_update_indicator_admin_only(self):
        # top bar indicator: administrators only
        self.ctx.note_latest({"latest": "999.0"})
        try:
            self.assertEqual(self.admin.call("GET", "/api/me")[1]["update"], "999.0")
            self.assertIsNone(self.lea.call("GET", "/api/me")[1]["update"])
        finally:
            self.ctx.note_latest({})
        self.assertIsNone(self.ctx.update_latest)

    def test_avatar_image(self):
        """Profile picture: re-encoded as 256 × 256 JPEG without metadata, visible to others, deletable."""
        import base64
        work = tempfile.mkdtemp()
        try:
            png = os.path.join(work, "a.png")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=400x300", "-frames:v", "1",
                            "-metadata", "comment=secret-gps", png], check=True)
            with open(png, "rb") as f:
                data = f.read()
        finally:
            shutil.rmtree(work, ignore_errors=True)
        b64 = "data:image/png;base64," + base64.b64encode(data).decode()
        self.assertEqual(self.lea.call("PUT", "/api/me/avatar", {"image": base64.b64encode(b"GIF89a" + b"x" * 200).decode()})[0], 400)
        self.assertEqual(self.lea.call("PUT", "/api/me/avatar", {"image": base64.b64encode(b"\x89PNG" + b"x" * 300).decode()})[0], 400)
        self.assertEqual(self.lea.call("PUT", "/api/me/avatar", {"image": "!!pas du base64!!"})[0], 400)
        st, r = self.lea.call("PUT", "/api/me/avatar", {"image": b64})
        self.assertEqual(st, 200, r)
        me = self.lea.call("GET", "/api/me")[1]["user"]
        self.assertEqual(me["avatar"], r["avatar"])
        # visible from another account (profiles, groups), as a square JPEG, without the original comment
        st, img, h = self.admin.call("GET", r["avatar"], raw=True)
        self.assertEqual((st, h["Content-Type"], img[:3]), (200, "image/jpeg", b"\xff\xd8\xff"))
        self.assertNotIn(b"secret-gps", img)
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", "-"],
                               input=img, capture_output=True).stdout.decode().strip()
        self.assertEqual(probe, "256,256")
        lea_row = next(u for u in self.admin.call("GET", "/api/admin/users")[1] if u["username"] == "lea")
        self.assertEqual(lea_row["avatar"], r["avatar"])
        self.assertEqual(self.lea.call("DELETE", "/api/me/avatar")[0], 200)
        self.assertIsNone(self.lea.call("GET", "/api/me")[1]["user"]["avatar"])
        self.assertEqual(self.admin.call("GET", r["avatar"], raw=True)[0], 404)

    def test_two_factor(self):
        """Two-factor authentication: activation, two-step sign-in, recovery codes, profile switch,
        managed profiles excluded, reset by the administrator and from the console."""
        import time as _t
        from noxa import twofa
        from noxa.__main__ import admin_command
        self.admin.call("POST", "/api/admin/users", {"username": "secu", "password": "motdepasse9", "display_name": "Sécu"})
        c = Client(self.base)
        c.call("POST", "/api/login", {"username": "secu", "password": "motdepasse9"})
        self.assertEqual(c.call("GET", "/api/me/2fa")[1], {"available": True, "enabled": False, "recovery_left": 0})
        self.assertEqual(c.call("POST", "/api/me/2fa/setup", {"password": "faux"})[0], 400)
        st, setup = c.call("POST", "/api/me/2fa/setup", {"password": "motdepasse9"})
        self.assertEqual(st, 200)
        self.assertTrue(setup["uri"].startswith("otpauth://totp/Noxa:secu?secret=" + setup["secret"]))
        self.assertEqual(c.call("POST", "/api/me/2fa/enable", {"code": "000000"})[0], 400)
        now_step = int(_t.time() // 30)
        st, en = c.call("POST", "/api/me/2fa/enable", {"code": twofa.code_at(setup["secret"], now_step)})
        self.assertEqual((st, len(en["recovery_codes"])), (200, 10))
        self.assertTrue(c.call("GET", "/api/me")[1]["user"]["two_factor"])
        # the secret appears nowhere in the answers
        self.assertNotIn(setup["secret"], json.dumps(self.admin.call("GET", "/api/admin/users")[1]))
        # sign-in: password, then code
        d = Client(self.base)
        st, r = d.call("POST", "/api/login", {"username": "secu", "password": "motdepasse9"})
        self.assertTrue(r["two_factor"] and r["ticket"])
        self.assertEqual(d.call("GET", "/api/me")[0], 401)  # no session yet
        self.assertEqual(d.call("POST", "/api/login/2fa", {"ticket": r["ticket"], "code": "123456"})[0], 401)
        self.assertEqual(d.call("POST", "/api/login/2fa", {"ticket": "inventé", "code": "123456"})[0], 401)
        # the code already used at activation is refused (replay); the next one passes
        self.assertEqual(d.call("POST", "/api/login/2fa", {"ticket": r["ticket"], "code": twofa.code_at(setup["secret"], now_step)})[0], 401)
        st, ok = d.call("POST", "/api/login/2fa", {"ticket": r["ticket"], "code": twofa.code_at(setup["secret"], now_step + 1)})
        self.assertEqual((st, ok["recovery_used"]), (200, False))
        self.assertEqual(d.call("GET", "/api/me")[1]["user"]["username"], "secu")
        # recovery code: only once
        e = Client(self.base)
        t = e.call("POST", "/api/login", {"username": "secu", "password": "motdepasse9"})[1]["ticket"]
        st, ok = e.call("POST", "/api/login/2fa", {"ticket": t, "code": en["recovery_codes"][0].upper()})
        self.assertEqual((st, ok["recovery_used"], ok["recovery_left"]), (200, True, 9))
        t = e.call("POST", "/api/login", {"username": "secu", "password": "motdepasse9"})[1]["ticket"]
        self.assertEqual(e.call("POST", "/api/login/2fa", {"ticket": t, "code": en["recovery_codes"][0]})[0], 401)
        # switching profile to this account: its password (or PIN) is enough, the code only guards the sign-in page
        prof = [p for p in self.lea.call("GET", "/api/profiles")[1] if p["username"] == "secu"]
        if prof:
            self.assertFalse(prof[0]["needs_code"])
            lea2 = Client(self.base)
            lea2.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"})
            self.assertEqual(lea2.call("POST", f"/api/profiles/{prof[0]['id']}/switch", {"password": "nope"})[0], 400)
            self.assertEqual(lea2.call("POST", f"/api/profiles/{prof[0]['id']}/switch", {"password": "motdepasse9"})[0], 200)
        # managed profile: no two-factor authentication
        st, kid = self.admin.call("POST", "/api/admin/users", {"username": "geré", "display_name": "Géré", "managed": True})
        self.assertFalse(kid["two_factor"])
        # reset by an administrator
        uid = c.call("GET", "/api/me")[1]["user"]["id"]
        self.assertEqual(self.lea.call("POST", f"/api/admin/users/{uid}/2fa/reset")[0], 403)
        st, u = self.admin.call("POST", f"/api/admin/users/{uid}/2fa/reset")
        self.assertEqual((st, u["two_factor"]), (200, False))
        self.assertTrue(Client(self.base).call("POST", "/api/login", {"username": "secu", "password": "motdepasse9"})[1]["ok"])
        # re-activation then deactivation by the user (password + code)
        sec2 = c.call("POST", "/api/me/2fa/setup", {"password": "motdepasse9"})[1]["secret"]
        c.call("POST", "/api/me/2fa/enable", {"code": twofa.code_at(sec2, int(_t.time() // 30))})
        self.assertEqual(c.call("POST", "/api/me/2fa/disable", {"password": "motdepasse9", "code": "000000"})[0], 400)
        st, r = c.call("POST", "/api/me/2fa/disable", {"password": "motdepasse9", "code": twofa.code_at(sec2, int(_t.time() // 30) + 1)})
        self.assertEqual((st, r["enabled"]), (200, False))
        # console escape hatch: noxa reset-2fa <username>
        sec3 = c.call("POST", "/api/me/2fa/setup", {"password": "motdepasse9"})[1]["secret"]
        c.call("POST", "/api/me/2fa/enable", {"code": twofa.code_at(sec3, int(_t.time() // 30))})
        self.assertTrue(c.call("GET", "/api/me")[1]["user"]["two_factor"])
        self.assertEqual(admin_command(["--data", os.path.dirname(self.ctx.db.path), "reset-2fa", "SECU"]), 0)
        self.assertFalse(c.call("GET", "/api/me")[1]["user"]["two_factor"])
        self.assertEqual(admin_command(["--data", os.path.dirname(self.ctx.db.path), "reset-2fa", "personne"]), 1)

    def test_tv_app_short_link(self):
        """Short address for the TV's Downloader app: redirects to the latest APK, without sign-in."""
        import urllib.request
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        try:
            r = opener.open(self.base + "/tv")
            code, loc = r.status, r.headers["Location"]
        except urllib.error.HTTPError as e:
            code, loc = e.code, e.headers["Location"]
        self.assertEqual(code, 302)
        self.assertTrue(loc.endswith("/releases/latest/download/noxa-tv.apk"), loc)

    def test_static(self):
        st, body, h = self.admin.call("GET", "/", raw=True)
        self.assertIn(b"<!doctype html>", body.lower())
        self.assertEqual(self.admin.call("GET", "/../seance/api.py", raw=True)[0], 404)
        # compression and revalidation: the revisit downloads nothing again
        st, body, h = self.admin.call("GET", "/js/player.js", raw=True, headers={"Accept-Encoding": "gzip"})
        self.assertEqual((st, h.get("Content-Encoding")), (200, "gzip"))
        import gzip as gz
        self.assertIn(b"renderPlayer", gz.decompress(body))
        self.assertEqual(self.admin.call("GET", "/js/player.js", raw=True,
                                         headers={"If-None-Match": h["ETag"]})[0], 304)
        st, body, h2 = self.admin.call("GET", "/js/player.js", raw=True)
        self.assertNotIn("Content-Encoding", h2)  # client without gzip: file as is
        self.assertEqual(self.admin.call("GET", "/img/noxa-logo.webp", raw=True)[2].get("Content-Encoding"), None)


class UnitTests(unittest.TestCase):
    def test_totp_rfc6238_vectors(self):
        from noxa import twofa
        secret = base64.b32encode(b"12345678901234567890").decode()
        for t, expected in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (2000000000, "279037")):
            self.assertEqual(twofa.code_at(secret, t // 30), expected, t)
        self.assertEqual(twofa.check_code(secret, "287 082", 0, now=59), 1)
        self.assertEqual(twofa.check_code(secret, "287082", 1, now=59), None)  # already used
        self.assertIsNone(twofa.check_code(secret, "287082", 0, now=59 + 120))  # trop vieux
        codes, stored = twofa.new_recovery_codes()
        left = twofa.use_recovery_code(stored, codes[3].upper())
        self.assertEqual(twofa.recovery_left(left), 9)
        self.assertIsNone(twofa.use_recovery_code(left, codes[3]))

    def test_download_prep_yields_to_viewers(self):
        """Discreet priority: the preparation pauses while someone watches. Normal: a copy goes on,
        a conversion only stops when a viewer has something converted themselves."""
        from noxa import downloads as dl
        viewing = {"v": True}
        transcodes = {"n": 0}
        mgr = dl.Downloads.__new__(dl.Downloads)
        mgr.ctx = types.SimpleNamespace(viewing=lambda: viewing["v"],
                                        transcoder=types.SimpleNamespace(counts=lambda: (1, transcodes["n"])))
        def state(pid):
            with open(f"/proc/{pid}/stat") as f:
                return f.read().split(") ")[1][0]
        for mode, n in (("copy", 0), ("transcode", 0)):
            job = types.SimpleNamespace(waiting=False, mode=mode)
            proc = subprocess.Popen(["sleep", "30"])
            try:
                threading.Thread(target=mgr._yield_to_viewers, args=(job, proc, "normal", 10), daemon=True).start()
                time.sleep(0.6)
                self.assertNotEqual(state(proc.pid), "T", mode)  # normal: no pause without a viewer's conversion
                self.assertEqual(os.getpriority(os.PRIO_PROCESS, proc.pid), 19)  # but low priority during playback
            finally:
                proc.kill()
                proc.wait()
        transcodes["n"] = 1
        job = types.SimpleNamespace(waiting=False, mode="transcode")
        proc = subprocess.Popen(["sleep", "30"])
        try:
            threading.Thread(target=mgr._yield_to_viewers, args=(job, proc, "normal", 10), daemon=True).start()
            for _ in range(50):
                if state(proc.pid) == "T":
                    break
                time.sleep(0.1)
            self.assertEqual((state(proc.pid), job.waiting), ("T", True))  # gives the processor to the viewer
        finally:
            proc.kill()
            proc.wait()
        viewing["v"] = True
        job = types.SimpleNamespace(waiting=False, mode="copy")
        proc = subprocess.Popen(["sleep", "30"])
        try:
            t = threading.Thread(target=mgr._yield_to_viewers, args=(job, proc, "low", 19), daemon=True)
            t.start()
            for _ in range(50):
                if state(proc.pid) == "T":
                    break
                time.sleep(0.1)
            self.assertEqual((state(proc.pid), job.waiting), ("T", True))  # stopped during playback
            viewing["v"] = False
            for _ in range(60):
                if state(proc.pid) != "T":
                    break
                time.sleep(0.1)
            self.assertNotEqual(state(proc.pid), "T")  # reprend ensuite
            self.assertFalse(job.waiting)
        finally:
            proc.kill()
            proc.wait()

    def test_update_source_and_command(self):
        """Update from the interface: source validated, command started with nothing coming from Noxa."""
        from unittest import mock
        from noxa import update
        work = tempfile.mkdtemp()
        src = os.path.join(work, "source")
        with mock.patch.object(update, "SOURCE", src):
            self.assertEqual(update.read_source(), ("xenix13", "Noxa", "main"))  # old installation: default
            with open(src, "w") as f:
                f.write("SEANCE_REPO=https://github.com/xenix13/Noxa.git\nSEANCE_BRANCH=test\n")
            self.assertEqual(update.read_source(), ("xenix13", "Noxa", "test"))
            for repo, branch in (("https://evil.example/x/y.git", "main"), ("https://github.com/a/b", "main; rm -rf /"),
                                 ("https://github.com/a/b", "../../etc")):
                with open(src, "w") as f:
                    f.write(f"SEANCE_REPO={repo}\nSEANCE_BRANCH={branch}\n")
                with self.assertRaises(update.UpdateError):
                    update.read_source()
            with open(src, "w") as f:
                f.write("SEANCE_REPO=https://github.com/xenix13/Noxa\nSEANCE_BRANCH=main\n")
            calls = []

            def fake_run(cmd, **kw):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 3 if cmd[0] == "systemctl" else 0, b"", b"")
            with mock.patch.object(update.subprocess, "run", fake_run):
                self.assertEqual(update.start(), {"started": True})
            run = calls[-1]
            self.assertEqual(run[:2], ["systemd-run", "--unit=seance-update"])
            self.assertIn("https://raw.githubusercontent.com/xenix13/Noxa/main/deploy/install.sh", run[-1])
            self.assertIn("SEANCE_BRANCH=main", run[-1])
            self.assertIn("--no-block", run)  # otherwise the request waits for the end of the installation and times out
        # update channel: only known branches, same repository
        with mock.patch.object(update, "SOURCE", src):
            self.assertEqual(update.set_channel("test"), {"branch": "test"})
            self.assertEqual(update.read_source(), ("xenix13", "Noxa", "test"))
            with self.assertRaises(update.UpdateError):
                update.set_channel("main; rm -rf /")
            update.set_channel("main")
            self.assertEqual(update.read_source()[2], "main")
        # progress read from the installation log
        self.assertEqual(update.progress(["lun.", "==> Paquets système"])[:3], (10, "Mise à jour des paquets système", False))
        log = ["==> Paquets système", "==> Récupération du code (x)", "==> Copie de l'application dans /opt/seance",
               "==> Utilisateur système 'seance'", "==> Service systemd"]
        self.assertEqual(update.progress(log)[:2], (80, "Redémarrage de Noxa"))
        self.assertEqual(update.progress(log + ["[terminé, code 0]"]), (100, "Terminé", True, True))
        self.assertEqual(update.progress(log[:2] + ["[terminé, code 1]"]), (25, "Échec", True, False))
        # install scripts print English since 4.1.3: both languages are recognised
        log_en = ["==> System packages", "==> Fetching the code (x)", "==> Copying the application to /opt/seance",
                  "==> System user 'seance'", "==> systemd service"]
        self.assertEqual(update.progress(log_en)[:2], (80, "Redémarrage de Noxa"))
        self.assertTrue(update.newer("3.10.0", "3.9.2"))
        self.assertFalse(update.newer("3.6.1", "3.6.1"))
        # a test version sorts after the stable one and before its own release
        self.assertTrue(update.newer("5.0.0-beta.1", "4.5.4"))
        self.assertTrue(update.newer("5.0.0-beta.2", "5.0.0-beta.1"))
        self.assertTrue(update.newer("5.0.0", "5.0.0-beta.2"))
        self.assertFalse(update.newer("5.0.0-beta.1", "5.0.0"))
        self.assertTrue(update.newer("5.0.1", "5.0.0"))
        # Correctifs channel: a new commit with the same version number is an update
        with mock.patch.object(update, "SOURCE", src):
            self.assertEqual(update.set_channel("fixes"), {"branch": "fixes"})
        commit = os.path.join(work, "COMMIT")
        a, b = "a" * 40, "b" * 40
        fix = {"latest": "4.5.3", "branch": "fixes", "commit": b}
        with mock.patch.object(update, "COMMIT_FILE", commit):
            self.assertFalse(update.available(fix, "4.5.3"))  # installed commit unknown (.deb): version only
            with open(commit, "w") as f:
                f.write(a + "\n")
            self.assertTrue(update.available(fix, "4.5.3"))
            self.assertFalse(update.available(dict(fix, commit=a), "4.5.3"))
            self.assertFalse(update.available(dict(fix, branch="main"), "4.5.3"))  # stable: versions only
            self.assertFalse(update.available(fix, "4.5.4"))  # never back to an older version by itself
            self.assertTrue(update.available(dict(fix, latest="4.5.4", commit=a), "4.5.3"))
        shutil.rmtree(work, ignore_errors=True)

    def test_throttle_pauses_ffmpeg_ahead(self):
        from noxa import transcoder as tr
        work = tempfile.mkdtemp()
        t = tr.Transcoder(os.path.join(work, "t"), lambda: (4, 2))
        old = (tr.AHEAD_PAUSE, tr.AHEAD_RESUME, tr.KEEP_BEHIND)
        tr.AHEAD_PAUSE, tr.AHEAD_RESUME, tr.KEEP_BEHIND = 5, 3, 2
        try:
            s = tr.Session("abcdefgh", "/x", {"mode": "copy"}, [(i * 6.0, 6.0) for i in range(20)],
                           os.path.join(work, "t", "abcdefgh"))
            os.makedirs(s.dir)
            for i in range(12):
                open(os.path.join(s.dir, f"{i}.m4s"), "wb").close()
            s.proc = subprocess.Popen(["sleep", "30"])
            t.sessions[s.sid] = s
            state = lambda: open(f"/proc/{s.proc.pid}/stat").read().split()[2]
            for _ in range(30):
                if s.paused:
                    break
                time.sleep(0.2)
            self.assertTrue(s.paused)
            self.assertEqual(state(), "T")  # processus suspendu
            t.segment(s.sid, "10.m4s")   # the player catches up: resume
            self.assertFalse(s.paused)
            time.sleep(2.5)
            self.assertFalse(os.path.exists(os.path.join(s.dir, "2.m4s")))  # old segments purged
            t.stop(s.sid)
            self.assertIsNotNone(s.proc.poll())
            self.assertFalse(os.path.exists(s.dir))
        finally:
            tr.AHEAD_PAUSE, tr.AHEAD_RESUME, tr.KEEP_BEHIND = old
            t.stop_all()
            shutil.rmtree(work, ignore_errors=True)

    def test_subtitle_parser(self):
        vtt = b"WEBVTT\n\n00:01.000 --> 00:02.500 align:start\n<b>Salut</b>\n"
        self.assertEqual(parse_subtitles(vtt), [{"s": 1000, "e": 2500, "t": "Salut"}])
        self.assertEqual(parse_subtitles(b"\x00\xff garbage"), [])

    def test_names(self):
        from noxa.names import parse_episode, parse_movie
        self.assertEqual(parse_movie("/m/Inception.2010.1080p.BluRay.x264-GRP.mkv", "/m"), ("Inception", 2010))
        e = parse_episode("/s/Frieren/[SubsPlease] Sousou no Frieren - 12 (1080p).mkv", "/s")
        self.assertEqual((e["show"], e["season"], e["episode"]), ("Frieren", 1, 12))
        e = parse_episode("/s/Les Revenants (2012)/Saison 2/Les Revenants - 2x03.mkv", "/s")
        self.assertEqual((e["show"], e["year"], e["season"], e["episode"]), ("Les Revenants", 2012, 2, 3))
        self.assertIsNone(parse_episode("/s/Show/bonus making-of.mkv", "/s"))


if __name__ == "__main__":
    unittest.main()
