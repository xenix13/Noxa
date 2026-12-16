"""Coming from Jellyfin or Plex: each person's history, brought over once.

The administrator gives the address of the old server and a key (Jellyfin: an API key from its dashboard; Plex:
an account's token), picks which Noxa account receives each person's history, and Noxa reads, without changing
anything on the old server:
- the movies and episodes watched (with their date),
- the resume points of titles started,
- Jellyfin favorites (a "like" here, which steers the suggestions) and Plex ratings (stars here).
Titles are matched by TMDB id, then IMDb id, then (movies) by title and year. Nothing already set on Noxa is
overwritten: a title watched here stays watched, a resume point here is kept. The key is never stored.

Plex keeps each person's history under their own account: its token gives that account's history only (an
administrator's token: the administrator's). Import the others with their own token.
"""
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from . import __version__
from .catalog import CARD_SQL, MIN_RESUME_MS
from .tracking import Library
from .web import HTTPError

KINDS = ("jellyfin", "plex")
PAGE = 500

log = logging.getLogger("noxa.migrate")


class SourceError(Exception):
    pass


def _ts(v):
    """ISO date (Jellyfin) or Unix time (Plex) -> Unix time, or now."""
    if isinstance(v, (int, float)) and v > 0:
        return int(v)
    if isinstance(v, str) and v:
        try:
            return int(datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", v.replace("Z", "+00:00"))).timestamp())
        except ValueError:
            pass
    return int(time.time())


class Source:
    def __init__(self, kind, url, token):
        if kind not in KINDS:
            raise SourceError("Serveur inconnu : Jellyfin ou Plex")
        url = str(url or "").strip().rstrip("/")
        if not re.match(r"^https?://[^\s/]+", url):
            raise SourceError("Adresse invalide : http://… ou https://…")
        token = str(token or "").strip()
        if not token or len(token) > 200:
            raise SourceError("Clé manquante")
        self.kind, self.url, self.token = kind, url, token

    def get(self, path, **params):
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        headers = {"Accept": "application/json", "User-Agent": f"Noxa/{__version__}"}
        if self.kind == "jellyfin":
            headers["Authorization"] = f'MediaBrowser Client="Noxa", Version="{__version__}", Token="{self.token}"'
        else:
            headers["X-Plex-Token"] = self.token
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{self.url}{path}{'?' + q if q else ''}", headers=headers),
                                        timeout=60) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise SourceError("Clé refusée par le serveur")
            raise SourceError(f"Le serveur a répondu {e.code}")
        except (urllib.error.URLError, OSError) as e:
            raise SourceError(f"Serveur injoignable ({getattr(e, 'reason', e)})")
        except ValueError:
            raise SourceError("Réponse inattendue : est-ce bien un serveur Jellyfin ou Plex ?")

    # ------------------------------------------------------------ who
    def describe(self):
        """-> {"server": name, "users": [{"id", "name"}]}"""
        if self.kind == "jellyfin":
            info = self.get("/System/Info") or {}
            users = self.get("/Users") or []
            return {"server": str(info.get("ServerName") or "Jellyfin"),
                    "users": [{"id": str(u["Id"]), "name": str(u.get("Name") or "")} for u in users if u.get("Id")]}
        root = (self.get("/") or {}).get("MediaContainer") or {}
        account = (self.get("/myplex/account") or {}).get("MyPlex") or {}
        return {"server": str(root.get("friendlyName") or "Plex"),
                "users": [{"id": "plex", "name": str(account.get("username") or "Plex")}]}

    # ------------------------------------------------------------ what
    def entries(self, user_id):
        """-> [{"kind": movie|show|episode, "tmdb", "imdb", "title", "year", "season", "episode", "show_tmdb",
        "show_imdb", "watched", "at", "position", "liked", "stars"}] for one person of the old server."""
        return self._jellyfin(user_id) if self.kind == "jellyfin" else self._plex()

    def _jf_items(self, uid, types, filters=None):
        out, start = [], 0
        while True:
            page = self.get(f"/Users/{uid}/Items", Recursive="true", IncludeItemTypes=types, Filters=filters,
                            Fields="ProviderIds", EnableUserData="true", StartIndex=start, Limit=PAGE) or {}
            items = page.get("Items") or []
            out += items
            start += len(items)
            if not items or start >= int(page.get("TotalRecordCount") or 0):
                return out

    def _jellyfin(self, uid):
        def ids(it):
            p = {k.lower(): v for k, v in (it.get("ProviderIds") or {}).items()}
            tmdb = str(p.get("tmdb") or "")
            return (int(tmdb) if tmdb.isdigit() else None), (p.get("imdb") or None)

        series = {}
        for s in self._jf_items(uid, "Series"):
            series[s["Id"]] = ids(s)
        out = []
        seen = set()
        for f in ("IsPlayed", "IsResumable", "IsFavorite"):
            for it in self._jf_items(uid, "Movie,Episode,Series", f):
                if it["Id"] in seen:
                    continue
                seen.add(it["Id"])
                ud = it.get("UserData") or {}
                tmdb, imdb = ids(it)
                e = {"kind": {"Movie": "movie", "Series": "show", "Episode": "episode"}.get(it.get("Type")),
                     "tmdb": tmdb, "imdb": imdb, "title": it.get("Name"), "year": it.get("ProductionYear"),
                     "watched": bool(ud.get("Played")), "at": _ts(ud.get("LastPlayedDate")),
                     "position": int((ud.get("PlaybackPositionTicks") or 0) / 10000), "liked": bool(ud.get("IsFavorite")),
                     "stars": None}
                if e["kind"] == "episode":
                    e.update(season=it.get("ParentIndexNumber"), episode=it.get("IndexNumber"))
                    e["show_tmdb"], e["show_imdb"] = series.get(it.get("SeriesId"), (None, None))
                if e["kind"]:
                    out.append(e)
        return out

    def _plex_items(self, key, kind):
        out, start = [], 0
        while True:
            page = (self.get(f"/library/sections/{key}/all", type=kind, includeGuids=1,
                             **{"X-Plex-Container-Start": start, "X-Plex-Container-Size": PAGE}) or {}).get("MediaContainer") or {}
            items = page.get("Metadata") or []
            out += items
            start += len(items)
            if not items or start >= int(page.get("totalSize") or page.get("size") or 0):
                return out

    def _plex(self):
        def ids(it):
            tmdb = imdb = None
            for g in it.get("Guid") or []:
                v = str(g.get("id") or "")
                if v.startswith("tmdb://") and v[7:].isdigit():
                    tmdb = int(v[7:])
                elif v.startswith("imdb://"):
                    imdb = v[7:]
            return tmdb, imdb

        sections = ((self.get("/library/sections") or {}).get("MediaContainer") or {}).get("Directory") or []
        out = []
        for sec in sections:
            if sec.get("type") == "movie":
                for it in self._plex_items(sec["key"], 1):
                    tmdb, imdb = ids(it)
                    out.append({"kind": "movie", "tmdb": tmdb, "imdb": imdb, "title": it.get("title"), "year": it.get("year"),
                                "watched": bool(it.get("viewCount")), "at": _ts(it.get("lastViewedAt")),
                                "position": int(it.get("viewOffset") or 0), "liked": False,
                                "stars": it.get("userRating")})
            elif sec.get("type") == "show":
                shows = {}
                for it in self._plex_items(sec["key"], 2):
                    shows[str(it.get("ratingKey"))] = ids(it)
                    if it.get("userRating"):
                        tmdb, imdb = ids(it)
                        out.append({"kind": "show", "tmdb": tmdb, "imdb": imdb, "title": it.get("title"),
                                    "year": it.get("year"), "watched": False, "at": 0, "position": 0, "liked": False,
                                    "stars": it.get("userRating")})
                for it in self._plex_items(sec["key"], 4):
                    if not (it.get("viewCount") or it.get("viewOffset")):
                        continue
                    show_tmdb, show_imdb = shows.get(str(it.get("grandparentRatingKey")), (None, None))
                    out.append({"kind": "episode", "tmdb": None, "imdb": None, "title": it.get("title"), "year": None,
                                "season": it.get("parentIndex"), "episode": it.get("index"),
                                "show_tmdb": show_tmdb, "show_imdb": show_imdb,
                                "watched": bool(it.get("viewCount")), "at": _ts(it.get("lastViewedAt")),
                                "position": int(it.get("viewOffset") or 0), "liked": False, "stars": None})
        return out


def apply(ctx, user, entries):
    """History of one person of the old server -> Noxa account `user`. -> counts."""
    x, db, tk = ctx.x, ctx.db, ctx.tracking
    lib = Library(ctx, x, user)
    uid = user["id"]
    by_imdb_show = {r["imdb_id"]: r for r in lib.by_imdb.values() if r["type"] == "show"}
    progress = {r["rating_key"]: r for r in db.all(
        "SELECT rating_key, watched, position_ms FROM progress WHERE user_id=?", (uid,))}
    stars = {r["item_id"] for r in db.all("SELECT item_id FROM stars WHERE user_id=?", (uid,))}
    out = {"watched": 0, "resumed": 0, "liked": 0, "rated": 0, "unmatched": 0}
    for e in entries:
        m = None
        if e["kind"] == "movie":
            m = lib.movies.get(e["tmdb"]) or lib.by_imdb.get(e["imdb"])
            if not m and e.get("title"):
                try:
                    m = lib.movie_by_title(e["title"], int(e["year"]) if e.get("year") else None)
                except (TypeError, ValueError):
                    m = None
        elif e["kind"] == "show":
            m = lib.shows.get(e["tmdb"]) or by_imdb_show.get(e["imdb"])
        elif e["kind"] == "episode":
            show_tmdb = e.get("show_tmdb")
            if not show_tmdb and e.get("show_imdb") in by_imdb_show:
                show_tmdb = lib.tmdb_of_show.get(by_imdb_show[e["show_imdb"]]["id"])
            m = lib.episodes.get((show_tmdb, e.get("season"), e.get("episode"))) if show_tmdb else None
        if not m:
            if e["watched"] or e["position"] or e["liked"] or e["stars"]:
                out["unmatched"] += 1
            continue
        key = str(m["id"])
        here = progress.get(key) or {}
        if m["type"] in ("movie", "episode"):
            if e["watched"] and not here.get("watched"):
                tk.mark_watched(uid, m["id"], e["at"])
                progress[key] = {"watched": 1, "position_ms": 0}
                out["watched"] += 1
            elif not e["watched"] and e["position"] >= MIN_RESUME_MS and not here.get("watched") and not here.get("position_ms"):
                row = db.one(CARD_SQL + "WHERE i.id=?", (m["id"],))
                if row:
                    with db.tx():
                        x.upsert_meta(uid, x.card(row))
                        db.run("UPDATE progress SET position_ms=?, updated_at=? WHERE user_id=? AND rating_key=?",
                               (e["position"], e["at"], uid, key))
                    out["resumed"] += 1
        title_id = m["id"] if m["type"] in ("movie", "show") else None
        if title_id and e["liked"]:
            if db.run("INSERT OR IGNORE INTO ratings(user_id,item_id,value,updated_at) VALUES(?,?,1,?)",
                      (uid, title_id, int(time.time()))).rowcount:
                out["liked"] += 1
        if title_id and e["stars"] and title_id not in stars:
            try:
                x.set_stars(uid, title_id, max(1, min(5, round(float(e["stars"]) / 2))))  # 1-10 on Plex
                stars.add(title_id)
                out["rated"] += 1
            except (TypeError, ValueError):
                pass
    return out


class Migration:
    """One import at a time, in the background; the administration page follows it."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = threading.Lock()
        self.state = {"running": False}

    def start(self, src, mapping, by):
        with self.lock:
            if self.state.get("running"):
                raise HTTPError(409, "Un import est déjà en cours")
            self.state = {"running": True, "kind": src.kind, "done": 0, "total": len(mapping), "message": "",
                          "results": [], "error": None, "started_at": int(time.time())}
        threading.Thread(target=self._run, args=(src, mapping, by), daemon=True, name="migrate").start()

    def _run(self, src, mapping, by):
        db = self.ctx.db
        try:
            for source_id, (source_name, uid) in mapping.items():
                user = db.one("SELECT * FROM users WHERE id=?", (uid,))
                if not user:
                    continue
                self.state["message"] = source_name
                try:
                    counts = apply(self.ctx, user, src.entries(source_id))
                    self.state["results"].append({"from": source_name, "to": user["display_name"], **counts})
                except SourceError as e:
                    self.state["results"].append({"from": source_name, "to": user["display_name"], "error": str(e)})
                finally:
                    db.release()
                self.state["done"] += 1
            log.warning("Historique importé depuis %s (%s) par %s", "Jellyfin" if src.kind == "jellyfin" else "Plex",
                        src.url, by["username"])
        except Exception as e:  # noqa: BLE001 (shown on the page, the server keeps running)
            self.state["error"] = str(e) or e.__class__.__name__
        finally:
            self.state["running"] = False
            self.state["message"] = ""
            db.release()


def register(app, ctx, x):
    db = ctx.db
    mig = ctx.migration = Migration(ctx)

    def source(b):
        try:
            return Source(b.get("kind"), b.get("url"), b.get("token"))
        except SourceError as e:
            raise HTTPError(400, str(e))

    @app.route("POST", "/api/admin/migrate/connect", auth="admin")
    def migrate_connect(req):
        """Checks the old server and lists its people, each with the Noxa account of the same name (if any)."""
        try:
            d = source(req.json()).describe()
        except SourceError as e:
            raise HTTPError(400, str(e))
        accounts = db.all("SELECT id, username, display_name FROM users ORDER BY display_name COLLATE NOCASE")
        by_name = {}
        for a in accounts:
            for n in (a["username"], a["display_name"]):
                if n:
                    by_name.setdefault(n.casefold(), a["id"])
        for u in d["users"]:
            u["suggested"] = by_name.get(u["name"].casefold())
        d["accounts"] = [{"id": a["id"], "name": a["display_name"] or a["username"], "username": a["username"]} for a in accounts]
        return d

    @app.route("POST", "/api/admin/migrate/run", auth="admin")
    def migrate_run(req):
        b = req.json()
        src = source(b)
        pairs = b.get("mapping") if isinstance(b.get("mapping"), list) else []
        mapping = {}
        for p in pairs[:500]:
            if not isinstance(p, dict) or not str(p.get("account") or "").isdigit():
                continue
            mapping[str(p.get("from") or "")[:64]] = (str(p.get("name") or "")[:60], int(p["account"]))
        if not mapping:
            raise HTTPError(400, "Choisissez au moins un compte Noxa")
        mig.start(src, mapping, req.user)
        return mig.state

    @app.route("GET", "/api/admin/migrate", auth="admin")
    def migrate_status(req):
        return mig.state
