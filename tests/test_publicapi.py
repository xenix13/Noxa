"""Public API v1: the contract that scripts and apps rely on.

The addresses and the required fields frozen below may never disappear within v1. Adding one is fine (add it here
too); removing or renaming one breaks the promise made in docs/api.md and must wait for a v2.

python3 -m unittest tests.test_publicapi
"""
import os
import tempfile
import unittest

from noxa import publicapi
from noxa.api import Ctx, build_app
from tests.test_api import STATIC

FROZEN = {
    "/api/v1/info": {"name", "version", "api_version", "setup_done"},
    "/api/v1/openapi.json": set(),
    "/api/v1/me": {"id", "username", "display_name", "is_admin"},
    "/api/v1/libraries": {"id", "title", "type", "item_count", "server"},
    "/api/v1/libraries/{id}/items": {"total", "items"},
    "/api/v1/items/{id}": set(),
    "/api/v1/items/{id}/children": set(),
    "/api/v1/search": {"movies", "shows", "episodes"},
    "/api/v1/continue": set(),
    "/api/v1/recent": set(),
    "/api/v1/sessions": {"id", "user", "title", "state", "position_ms", "mode", "quality", "started_at"},
    "/api/v1/stats": {"movies", "shows", "episodes", "libraries", "active_sessions"},
    "/api/v1/watchlist": set(),
}
# addresses that change the account's own state (5.0): method, path
FROZEN_WRITES = {("PUT", "/api/v1/items/{id}/watched"), ("PUT", "/api/v1/items/{id}/position"),
                 ("PUT", "/api/v1/watchlist/{id}"), ("DELETE", "/api/v1/watchlist/{id}")}
FROZEN_ITEM = {"id", "type", "title", "year", "library_id", "duration_ms", "rating", "content_rating", "added_at",
               "poster", "backdrop", "watched", "position_ms"}


def resolve(schema):
    ref = schema.get("$ref")
    if ref:
        return publicapi.OPENAPI["components"]["schemas"][ref.rsplit("/", 1)[1]]
    return schema


def check(value, schema, where="$"):
    """Small OpenAPI schema check (the subset the v1 contract uses) -> list of problems."""
    schema = resolve(schema)
    if "allOf" in schema:
        return [p for s in schema["allOf"] for p in check(value, s, where)]
    if value is None:
        return [] if schema.get("nullable") else [f"{where}: null"]
    t = schema.get("type")
    kinds = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}
    if t and (not isinstance(value, kinds[t]) or (t in ("integer", "number") and isinstance(value, bool))):
        return [f"{where}: {type(value).__name__} instead of {t}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{where}: {value!r} not in {schema['enum']}"]
    out = []
    if t == "array":
        for i, v in enumerate(value):
            out += check(v, schema.get("items", {}), f"{where}[{i}]")
    if t == "object":
        out += [f"{where}.{k}: missing" for k in schema.get("required", []) if k not in value]
        for k, s in schema.get("properties", {}).items():
            if k in value:
                out += check(value[k], s, f"{where}.{k}")
    return out


def response_schema(path):
    return publicapi.OPENAPI["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]


def write_schema(method, path):
    return publicapi.OPENAPI["paths"][path][method.lower()]["responses"]["200"]["content"]["application/json"]["schema"]


def required_of(schema):
    schema = resolve(schema)
    if schema.get("type") == "array":
        schema = resolve(schema["items"])
    return set(schema.get("required", []))


class ContractTest(unittest.TestCase):
    def test_frozen_addresses_and_fields_are_still_there(self):
        paths = publicapi.OPENAPI["paths"]
        for path, fields in FROZEN.items():
            self.assertIn(path, paths, f"{path} was removed from the v1 contract")
            self.assertLessEqual(fields, required_of(response_schema(path)), path)
        self.assertLessEqual(FROZEN_ITEM, set(publicapi.ITEM["required"]))
        documented = {(m.upper(), p) for p, ops in paths.items() for m in ops}
        self.assertLessEqual(FROZEN_WRITES, documented, "a v1 write address was removed")
        self.assertEqual(documented, {("GET", p) for p in FROZEN} | FROZEN_WRITES,
                         "new v1 address: add it to FROZEN or FROZEN_WRITES in this test")

    def test_every_documented_address_is_served_and_every_served_one_documented(self):
        work = tempfile.mkdtemp()
        app = build_app(Ctx(os.path.join(work, "data"), STATIC))
        served = set()
        for method, regex, _fn, _opts in app.routes:
            p = regex.pattern.strip("^$")
            if p.startswith("/api/v1/"):
                served.add((method, p.replace(r"(?P<lid>\d{1,6})", "{id}").replace(r"(?P<rk>\d{1,12})", "{id}")))
        self.assertEqual(served, {(m.upper(), p) for p, ops in publicapi.OPENAPI["paths"].items() for m in ops})
        # writing only touches the account's own state: no write address under an admin-only path
        self.assertFalse([w for w in served if w[0] != "GET" and "admin" in w[1]])


if __name__ == "__main__":
    unittest.main()
