"""Coming from Jellyfin or Plex: history brought over (fake Jellyfin and Plex servers).
python3 -m unittest tests.test_migrate
"""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from noxa.api import Ctx, build_app
from noxa.web import Server, make_handler
from tests.test_api import STATIC, Client, media_root, wait_scan

TOKEN = "k" * 32


class FakeOld(BaseHTTPRequestHandler):
    """Answers like Jellyfin (/System, /Users) and Plex (/library, /myplex) at once."""
    routes = {}

    def log_message(self, *a):
        pass

    def do_GET(self):
        auth = self.headers.get("Authorization") or ""
        if f'Token="{TOKEN}"' not in auth and self.headers.get("X-Plex-Token") != TOKEN:
            self.send_response(401)
            self.end_headers()
            return
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        body = FakeOld.routes.get(u.path)
        if callable(body):
            body = body(q)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def paged(items, q):
    start, size = int(q.get("StartIndex") or 0), int(q.get("Limit") or 500)
    return {"Items": items[start:start + size], "TotalRecordCount": len(items)}


class MigrateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeOld)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()
        cls.old = f"http://127.0.0.1:{cls.fake.server_address[1]}"
        cls.work = tempfile.mkdtemp()
        cls.ctx = Ctx(os.path.join(cls.work, "data"), STATIC)
        cls.srv = Server(("127.0.0.1", 0), make_handler(build_app(cls.ctx)))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.admin = Client(cls.base)
        st, r = cls.admin.call("POST", "/api/setup", {"username": "admin", "password": "motdepasse1"},
                               headers={"X-Setup-Code": cls.ctx.setup_code})
        assert st == 200, r
        root = media_root()
        cls.admin.call("POST", "/api/admin/libraries", {"name": "Films", "kind": "movie", "paths": [os.path.join(root, "films")]})
        cls.admin.call("POST", "/api/admin/libraries", {"name": "Séries", "kind": "show", "paths": [os.path.join(root, "series")]})
        wait_scan(cls.admin)
        db = cls.ctx.db
        cls.movies = {r["title"]: r["id"] for r in db.all("SELECT id, title FROM items WHERE type='movie'")}
        for n, (title, mid) in enumerate(sorted(cls.movies.items()), 1):
            db.run("UPDATE items SET tmdb_id=?, imdb_id=?, year=? WHERE id=?", (1000 + n, f"tt{1000 + n:07d}", 2000 + n, mid))
        cls.tmdb = {title: 1000 + n for n, title in enumerate(sorted(cls.movies), 1)}
        cls.show = db.scalar("SELECT id FROM items WHERE type='show'")
        db.run("UPDATE items SET tmdb_id=500 WHERE id=?", (cls.show,))
        cls.ep = {(r["s"], r["e"]): r["id"] for r in db.all(
            "SELECT e.id, s.idx AS s, e.idx AS e FROM items e JOIN items s ON s.id=e.parent_id WHERE e.type='episode'")}
        db.release()
        for name in ("lea", "marc"):
            cls.admin.call("POST", "/api/admin/users", {"username": name, "password": "motdepasse2"})
        cls.uid = {r["username"]: r["id"] for r in db.all("SELECT id, username FROM users")}
        db.release()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.fake.shutdown()
        shutil.rmtree(cls.work, ignore_errors=True)

    def run_import(self, body):
        st, r = self.admin.call("POST", "/api/admin/migrate/run", body)
        self.assertEqual(st, 200, r)
        for _ in range(100):
            st, r = self.admin.call("GET", "/api/admin/migrate")
            if not r["running"]:
                return r
            time.sleep(0.1)
        self.fail("import still running")

    def progress(self, user, item_id):
        return self.ctx.db.one("SELECT watched, position_ms, last_watched_at FROM progress WHERE user_id=? AND rating_key=?",
                               (self.uid[user], str(item_id))) or {}

    def test_jellyfin(self):
        titles = sorted(self.movies)
        lea_movies = [
            # watched (matched by TMDB id), with its date
            {"Id": "m1", "Type": "Movie", "Name": "x", "ProviderIds": {"Tmdb": str(self.tmdb[titles[0]])},
             "UserData": {"Played": True, "LastPlayedDate": "2024-02-03T20:00:00.0000000Z"}},
            # started (matched by IMDb id), a favorite
            {"Id": "m2", "Type": "Movie", "Name": "y", "ProviderIds": {"Imdb": "tt%07d" % self.tmdb[titles[1]]},
             "UserData": {"Played": False, "PlaybackPositionTicks": 754000 * 10000, "IsFavorite": True}},
            {"Id": "m3", "Type": "Movie", "Name": "Absent", "ProductionYear": 1980, "ProviderIds": {"Tmdb": "9"},
             "UserData": {"Played": True}},
        ]
        series = [{"Id": "s1", "Type": "Series", "Name": "Les Veilleurs", "ProviderIds": {"Tmdb": "500"},
                   "UserData": {"IsFavorite": True}}]
        episodes = [{"Id": f"e{n}", "Type": "Episode", "SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": n,
                     "UserData": {"Played": True, "LastPlayedDate": "2024-01-0%dT10:00:00Z" % n}} for n in (1, 2)]

        def items(uid):
            def answer(q):
                types, f = q.get("IncludeItemTypes"), q.get("Filters")
                if uid != "J-LEA":
                    return paged([], q)
                if types == "Series":
                    return paged(series, q)
                pool = lea_movies + series + episodes
                keep = {"IsPlayed": lambda i: i["UserData"].get("Played"),
                        "IsResumable": lambda i: i["UserData"].get("PlaybackPositionTicks"),
                        "IsFavorite": lambda i: i["UserData"].get("IsFavorite")}[f]
                return paged([i for i in pool if keep(i)], q)
            return answer
        FakeOld.routes = {"/System/Info": {"ServerName": "Vieux Jellyfin", "Version": "10.11.0"},
                          "/Users": [{"Id": "J-LEA", "Name": "Lea"}, {"Id": "J-INCONNU", "Name": "Quelqu'un"}],
                          "/Users/J-LEA/Items": items("J-LEA"), "/Users/J-INCONNU/Items": items("J-INCONNU")}
        st, r = self.admin.call("POST", "/api/admin/migrate/connect", {"kind": "jellyfin", "url": self.old, "token": "faux"})
        self.assertEqual(st, 400, r)  # key refused
        st, r = self.admin.call("POST", "/api/admin/migrate/connect", {"kind": "jellyfin", "url": self.old, "token": TOKEN})
        self.assertEqual(st, 200, r)
        self.assertEqual(r["server"], "Vieux Jellyfin")
        self.assertEqual([(u["name"], u["suggested"]) for u in r["users"]], [("Lea", self.uid["lea"]), ("Quelqu'un", None)])
        out = self.run_import({"kind": "jellyfin", "url": self.old, "token": TOKEN,
                               "mapping": [{"from": "J-LEA", "name": "Lea", "account": self.uid["lea"]}]})
        self.assertIsNone(out["error"])
        res = out["results"][0]
        self.assertEqual((res["watched"], res["resumed"], res["liked"], res["unmatched"]), (3, 1, 2, 1), res)
        watched = self.progress("lea", self.movies[titles[0]])
        self.assertEqual(watched["watched"], 1)
        self.assertEqual(time.strftime("%Y-%m-%d", time.gmtime(watched["last_watched_at"])), "2024-02-03")
        self.assertEqual(self.progress("lea", self.movies[titles[1]])["position_ms"], 754000)
        self.assertEqual(self.progress("lea", self.ep[(1, 1)])["watched"], 1)
        self.assertEqual(self.progress("lea", self.ep[(1, 3)]), {})
        liked = {r["item_id"] for r in self.ctx.db.all("SELECT item_id FROM ratings WHERE user_id=? AND value=1", (self.uid["lea"],))}
        self.assertEqual(liked, {self.movies[titles[1]], self.show})
        self.assertEqual(self.progress("marc", self.movies[titles[0]]), {})  # nobody else touched
        # a second run changes nothing (already there)
        res = self.run_import({"kind": "jellyfin", "url": self.old, "token": TOKEN,
                               "mapping": [{"from": "J-LEA", "name": "Lea", "account": self.uid["lea"]}]})["results"][0]
        self.assertEqual((res["watched"], res["resumed"], res["liked"]), (0, 0, 0))

    def test_plex(self):
        titles = sorted(self.movies)

        def section(items):
            return lambda q: {"MediaContainer": {"size": len(items), "totalSize": len(items),
                                                 "Metadata": items if int(q.get("X-Plex-Container-Start") or 0) == 0 else []}}
        movies = [{"ratingKey": "1", "title": "z", "year": 2003, "Guid": [{"id": f"tmdb://{self.tmdb[titles[2]]}"}],
                   "viewCount": 2, "lastViewedAt": 1700000000, "userRating": 8.0}]
        shows = [{"ratingKey": "50", "title": "Les Veilleurs", "Guid": [{"id": "tmdb://500"}]}]
        eps = [{"ratingKey": "51", "grandparentRatingKey": "50", "parentIndex": 2, "index": 1, "viewOffset": 45000}]

        def all_items(q):
            return {"1": movies, "2": shows, "4": eps}[q["type"]]
        FakeOld.routes = {"/": {"MediaContainer": {"friendlyName": "Vieux Plex"}},
                          "/myplex/account": {"MyPlex": {"username": "marc_plex"}},
                          "/library/sections": {"MediaContainer": {"Directory": [{"key": "1", "type": "movie"},
                                                                                 {"key": "2", "type": "show"}]}},
                          "/library/sections/1/all": lambda q: section(all_items(q) if q["type"] == "1" else [])(q),
                          "/library/sections/2/all": lambda q: section(all_items(q) if q["type"] != "1" else [])(q)}
        st, r = self.admin.call("POST", "/api/admin/migrate/connect", {"kind": "plex", "url": self.old, "token": TOKEN})
        self.assertEqual(st, 200, r)
        self.assertEqual((r["server"], r["users"][0]["name"]), ("Vieux Plex", "marc_plex"))
        out = self.run_import({"kind": "plex", "url": self.old, "token": TOKEN,
                               "mapping": [{"from": "plex", "name": "marc_plex", "account": self.uid["marc"]}]})
        res = out["results"][0]
        self.assertEqual((res["watched"], res["resumed"], res["rated"]), (1, 1, 1), res)
        self.assertEqual(self.progress("marc", self.movies[titles[2]])["watched"], 1)
        self.assertEqual(self.progress("marc", self.ep[(2, 1)])["position_ms"], 45000)
        self.assertEqual(self.ctx.db.scalar("SELECT stars FROM stars WHERE user_id=? AND item_id=?",
                                            (self.uid["marc"], self.movies[titles[2]])), 4)

    def test_bad_input(self):
        for body in ({"kind": "emby", "url": self.old, "token": TOKEN}, {"kind": "plex", "url": "ftp://x", "token": TOKEN},
                     {"kind": "plex", "url": self.old, "token": ""}):
            self.assertEqual(self.admin.call("POST", "/api/admin/migrate/connect", body)[0], 400, body)
        self.assertEqual(self.admin.call("POST", "/api/admin/migrate/run",
                                         {"kind": "plex", "url": self.old, "token": TOKEN, "mapping": []})[0], 400)
        lea = Client(self.base)
        lea.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"})
        self.assertEqual(lea.call("GET", "/api/admin/migrate")[0], 403)


if __name__ == "__main__":
    unittest.main()
