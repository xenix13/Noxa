"""Public API v1: a small, stable set of addresses for scripts, dashboards and other apps.

The interface's own addresses (/api/...) change with Noxa. The addresses under /api/v1/ and the fields they return
do not: within v1, a field or an address can be added but never renamed, removed or given another meaning. The
contract is written down in OPENAPI below (served at /api/v1/openapi.json) and checked by tests/test_publicapi.py.

Sign in with an API key (Settings -> Devices -> API keys) sent as "Authorization: Bearer nxk_..." or "X-Api-Key".
The answers only show what the key's account may see. The handlers reuse the interface's: a v1 answer is a
reshaped interface answer, so both always agree.
"""
import json
import time

from . import __version__
from .web import HTTPError

API_VERSION = "1"


def register(app, ctx, x):
    db = ctx.db

    def internal(req, path, method="GET", body=None, **args):
        """Answer of the interface's address `path` for the same account (its handler, called directly)."""
        for verb, regex, fn, _opts in app.routes:
            m = regex.match(path)
            if m and verb == method:
                saved = req.params, req.query, req._body
                req.params = m.groupdict()
                req.query = {k: [str(v)] for k, v in args.items() if v is not None}
                if body is not None:
                    req._body = json.dumps(body).encode()
                try:
                    return fn(req)
                finally:
                    req.params, req.query, req._body = saved
        raise HTTPError(404, "Introuvable")

    def detail(req, rk):
        c = internal(req, f"/api/items/{rk}")
        out = item(c)
        out.update(summary=c.get("summary"), original_title=c.get("original_title"), genres=c.get("genres") or [],
                   tmdb_id=c.get("tmdb_id"), released=c.get("released"), imdb_id=c.get("imdb_id"),
                   imdb_rating=c.get("imdb_rating"), in_watchlist=bool(c.get("in_watchlist")))
        return out

    def item(c):
        """Interface card -> v1 item (only the documented fields, always present, null when unknown)."""
        out = {"id": c["id"], "type": c["type"], "title": c.get("title"), "year": c.get("year"),
               "library_id": c.get("section"), "duration_ms": c.get("duration"), "rating": c.get("rating"),
               "content_rating": c.get("content_rating"), "added_at": c.get("added"),
               "poster": c.get("thumb"), "backdrop": c.get("art"), "watched": bool(c.get("watched")),
               "position_ms": c.get("position") or 0}
        if c["type"] in ("episode", "season"):
            out.update(show_id=c.get("show_id"), show_title=c.get("show"),
                       season=c.get("season") if c["type"] == "episode" else c.get("index"),
                       episode=c.get("episode") if c["type"] == "episode" else None)
        if c["type"] in ("show", "season"):
            out.update(episode_count=c.get("leaves"), watched_count=c.get("watched_count") or 0)
        return out

    @app.route("GET", "/api/v1/info", auth=None)
    def info(req):
        return {"name": "Noxa", "version": __version__, "api_version": API_VERSION,
                "setup_done": db.scalar("SELECT COUNT(*) FROM users") > 0}

    @app.route("GET", "/api/v1/openapi.json", auth=None)
    def openapi(req):
        return {**OPENAPI, "info": {**OPENAPI["info"], "x-noxa-version": __version__}}

    @app.route("GET", "/api/v1/me")
    def me(req):
        u = req.user
        return {"id": str(u["id"]), "username": u["username"], "display_name": u.get("display_name") or u["username"],
                "is_admin": bool(u["is_admin"])}

    @app.route("GET", "/api/v1/libraries")
    def libraries(req):
        libs = internal(req, "/api/libraries")
        af, aa = x.age_filter(req.user)
        # what /libraries/{id}/items lists: movies or shows (photo, audiobook… libraries count 0 here)
        counts = {str(r["library_id"]): r["n"] for r in db.all(
            "SELECT i.library_id, COUNT(*) AS n FROM items i LEFT JOIN items sh ON sh.id=i.show_id "
            "WHERE i.type IN ('movie','show')" + af +
            " GROUP BY i.library_id", aa)}
        return [{"id": l["id"], "title": l["title"], "type": l["type"], "item_count": counts.get(l["id"], 0),
                 "server": l.get("server")} for l in libs]

    @app.route("GET", r"/api/v1/libraries/(?P<lid>\d{1,6})/items")
    def library_items(req):
        sort = req.arg("sort", "title")
        if sort not in ("title", "added", "year", "rating"):
            raise HTTPError(400, "Tri invalide")
        r = internal(req, f"/api/libraries/{req.params['lid']}/items", start=req.int_arg("start", 0, 0),
                     size=req.int_arg("size", 50, 1, 200), sort=sort,
                     dir=req.arg("dir") if req.arg("dir") in ("asc", "desc") else None)
        return {"total": r["total"], "items": [item(c) for c in r["items"]]}

    @app.route("GET", r"/api/v1/items/(?P<rk>\d{1,12})")
    def item_detail(req):
        return detail(req, req.params["rk"])

    @app.route("GET", r"/api/v1/items/(?P<rk>\d{1,12})/children")
    def item_children(req):
        return [item(c) for c in internal(req, f"/api/items/{req.params['rk']}/children")]

    @app.route("GET", "/api/v1/search")
    def search(req):
        q = (req.arg("q") or "").strip()
        r = internal(req, "/api/search", q=q) if len(q) >= 2 else {}
        return {"movies": [item(c) for c in r.get("movies", [])], "shows": [item(c) for c in r.get("shows", [])],
                "episodes": [item(c) for c in r.get("episodes", [])]}

    @app.route("GET", "/api/v1/continue")
    def continue_watching(req):
        return [item(c) for c in internal(req, "/api/home").get("continue", [])]

    @app.route("GET", "/api/v1/recent")
    def recent(req):
        limit = req.int_arg("limit", 20, 1, 100)
        cards = [c for row in internal(req, "/api/home").get("rows", []) for c in row["items"]]
        cards.sort(key=lambda c: c.get("added") or 0, reverse=True)
        return [item(c) for c in cards[:limit]]

    @app.route("GET", "/api/v1/sessions", auth="admin")
    def sessions(req):
        return [{"id": s["id"], "user": s["user"], "title": s["title"], "state": s.get("state"),
                 "position_ms": s.get("position_ms") or 0, "mode": s.get("mode"), "quality": s.get("quality"),
                 "started_at": s.get("created_at")} for s in internal(req, "/api/admin/streams")]

    # ------------------------------------------------------------ writing (the account's own state only)
    def flag(req, name):
        v = req.json().get(name)
        if not isinstance(v, bool):
            raise HTTPError(400, f"Paramètre invalide : {name}")
        return v

    @app.route("PUT", r"/api/v1/items/(?P<rk>\d{1,12})/watched")
    def set_watched(req):
        """Watched or not; on a show or a season, all its episodes."""
        rk = req.params["rk"]
        internal(req, f"/api/items/{rk}/watched", "POST", {"watched": flag(req, "watched")})
        return detail(req, rk)

    @app.route("PUT", r"/api/v1/items/(?P<rk>\d{1,12})/position")
    def set_position(req):
        """Resume point of a movie or an episode (near the end, it counts as watched, as in the players)."""
        rk = req.params["rk"]
        pos = req.json().get("position_ms")
        if not isinstance(pos, int) or isinstance(pos, bool) or pos < 0:
            raise HTTPError(400, "Paramètre invalide : position_ms")
        if x.require_item(req.user, rk)["type"] not in ("movie", "episode"):
            raise HTTPError(400, "Seuls les films et les épisodes ont une position de lecture")
        internal(req, "/api/progress", "POST", {"id": rk, "position": pos, "state": "stopped"})
        return detail(req, rk)

    @app.route("GET", "/api/v1/watchlist")
    def watchlist(req):
        return [item(c) for c in internal(req, "/api/watchlist")]

    @app.route("PUT", r"/api/v1/watchlist/(?P<rk>\d{1,12})")
    def watchlist_add(req):
        """Adds a movie or a show (for a season or an episode: its show)."""
        internal(req, f"/api/items/{req.params['rk']}/watchlist", "POST", {"on": True})
        return detail(req, req.params["rk"])

    @app.route("DELETE", r"/api/v1/watchlist/(?P<rk>\d{1,12})")
    def watchlist_remove(req):
        internal(req, f"/api/items/{req.params['rk']}/watchlist", "POST", {"on": False})
        return detail(req, req.params["rk"])

    @app.route("GET", "/api/v1/stats")
    def stats(req):
        """Counts for a dashboard widget (Homepage, Homarr...): what the account can see."""
        allowed = sorted(int(i) for i in x.allowed_set(req.user))
        marks = ",".join("?" * len(allowed)) or "NULL"
        af, aa = x.age_filter(req.user)
        # episodes follow their show's age rating: counted through the show (sh), as the interface does
        n = {r["type"]: r["n"] for r in db.all(
            f"SELECT i.type, COUNT(*) AS n FROM items i LEFT JOIN items sh ON sh.id=i.show_id "
            f"WHERE i.library_id IN ({marks}) AND i.type IN ('movie','show','episode')" + af + " GROUP BY i.type",
            [*allowed, *aa])}
        out = {"movies": n.get("movie", 0), "shows": n.get("show", 0), "episodes": n.get("episode", 0),
               "libraries": len(allowed), "active_sessions": None}
        if req.user["is_admin"]:
            out["active_sessions"] = db.scalar("SELECT COUNT(*) FROM streams WHERE last_seen > ?",
                                               (int(time.time()) - 180,))
        return out


# ------------------------------------------------------------------ contract
def _obj(props, required=None):
    return {"type": "object", "properties": props, "required": required or list(props)}


S, I, B, N = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}, {"type": "number"}


def _null(t):
    return {**t, "nullable": True}


ITEM = _obj({
    "id": S, "type": {"type": "string", "enum": ["movie", "show", "season", "episode", "extra", "photo", "book", "track"]},
    "title": _null(S), "year": _null(I), "library_id": _null(S), "duration_ms": _null(I), "rating": _null(N),
    "content_rating": _null(S), "added_at": _null(I), "poster": _null(S), "backdrop": _null(S), "watched": B,
    "position_ms": I, "show_id": S, "show_title": _null(S), "season": _null(I), "episode": _null(I),
    "episode_count": _null(I), "watched_count": I,
}, ["id", "type", "title", "year", "library_id", "duration_ms", "rating", "content_rating", "added_at", "poster",
    "backdrop", "watched", "position_ms"])
ITEM_DETAIL = {"allOf": [{"$ref": "#/components/schemas/Item"}, _obj({
    "summary": _null(S), "original_title": _null(S), "genres": {"type": "array", "items": S}, "tmdb_id": _null(I),
    "released": _null(S), "imdb_id": _null(S), "imdb_rating": _null(N), "in_watchlist": B})]}
ITEMS = {"type": "array", "items": {"$ref": "#/components/schemas/Item"}}


def _get(summary, schema, params=(), public=False, admin=False):
    op = {"summary": summary, "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": schema}}}}}
    if params:
        op["parameters"] = list(params)
    if public:
        op["security"] = []
    else:
        op["responses"]["401"] = {"description": "Missing or invalid API key"}
    if admin:
        op["responses"]["403"] = {"description": "The key's account is not an administrator"}
        op["description"] = "Administrators only."
    return {"get": op}


def _param(name, where="query", schema=S, required=False, desc=""):
    return {"name": name, "in": where, "required": required or where == "path", "schema": schema, "description": desc}


ID = _param("id", "path", {"type": "string", "pattern": r"^\d+$"})
DETAIL = {"$ref": "#/components/schemas/ItemDetail"}


def _write(summary, body=None, description=None):
    """A v1 address that changes the account's own state (never another account's, never the server's)."""
    op = {"summary": summary, "parameters": [ID],
          "responses": {"200": {"description": "The title, as it is now", "content": {"application/json": {"schema": DETAIL}}},
                        "400": {"description": "Invalid value"}, "401": {"description": "Missing or invalid API key"},
                        "404": {"description": "No such title, or not visible to the account"}}}
    if body:
        op["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    if description:
        op["description"] = description
    return op
OPENAPI = {
    "openapi": "3.0.3",
    "info": {"title": "Noxa public API", "version": API_VERSION,
             "description": "Stable addresses for scripts, dashboards and apps. Within v1 a field or an address may be "
                            "added, never renamed, removed or given another meaning. Guide: docs/api.md."},
    "components": {
        "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer", "description": "API key (nxk_...)"},
                            "apiKey": {"type": "apiKey", "in": "header", "name": "X-Api-Key"}},
        "schemas": {"Item": ITEM, "ItemDetail": ITEM_DETAIL},
    },
    "security": [{"bearer": []}, {"apiKey": []}],
    "paths": {
        "/api/v1/info": _get("Server name, version and API version", _obj(
            {"name": S, "version": S, "api_version": S, "setup_done": B}), public=True),
        "/api/v1/openapi.json": _get("This document", {"type": "object"}, public=True),
        "/api/v1/me": _get("The key's account", _obj({"id": S, "username": S, "display_name": S, "is_admin": B})),
        "/api/v1/libraries": _get("Libraries the account can see", {"type": "array", "items": _obj(
            {"id": S, "title": S, "type": S, "item_count": I, "server": _null(S)})}),
        "/api/v1/libraries/{id}/items": _get("Movies or shows of a library", _obj({"total": I, "items": ITEMS}), [
            ID, _param("start", schema={"type": "integer", "minimum": 0, "default": 0}),
            _param("size", schema={"type": "integer", "minimum": 1, "maximum": 200, "default": 50}),
            _param("sort", schema={"type": "string", "enum": ["title", "added", "year", "rating"], "default": "title"}),
            _param("dir", schema={"type": "string", "enum": ["asc", "desc"]})]),
        "/api/v1/items/{id}": _get("A movie, show, season or episode", DETAIL, [ID]),
        "/api/v1/items/{id}/watched": {"put": _write("Mark watched or not watched", _obj({"watched": B}),
                                                     "On a show or a season: all its episodes.")},
        "/api/v1/items/{id}/position": {"put": _write("Set the resume point of a movie or an episode",
                                                      _obj({"position_ms": {"type": "integer", "minimum": 0}}),
                                                      "Near the end, the title counts as watched, as in the players.")},
        "/api/v1/watchlist": _get("The account's watchlist", ITEMS),
        "/api/v1/watchlist/{id}": {
            "put": _write("Add to the watchlist", description="For a season or an episode: its show."),
            "delete": _write("Remove from the watchlist", description="For a season or an episode: its show.")},
        "/api/v1/items/{id}/children": _get("Seasons of a show, episodes of a season", ITEMS, [ID]),
        "/api/v1/search": _get("Titles matching a text (2 characters or more)", _obj(
            {"movies": ITEMS, "shows": ITEMS, "episodes": ITEMS}), [_param("q", required=True)]),
        "/api/v1/continue": _get("Continue watching", ITEMS),
        "/api/v1/recent": _get("Recently added", ITEMS, [
            _param("limit", schema={"type": "integer", "minimum": 1, "maximum": 100, "default": 20})]),
        "/api/v1/sessions": _get("Playback in progress", {"type": "array", "items": _obj({
            "id": S, "user": S, "title": S, "state": _null(S), "position_ms": I, "mode": _null(S), "quality": _null(S),
            "started_at": I})}, admin=True),
        "/api/v1/stats": _get("Counts for a dashboard widget", _obj({
            "movies": I, "shows": I, "episodes": I, "libraries": I,
            "active_sessions": {**_null(I), "description": "null unless the account is an administrator"}})),
    },
}
