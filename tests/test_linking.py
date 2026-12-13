"""Connecting a device with a code, devices of the account and API keys.

python3 -m unittest tests.test_linking
"""
import http.client
import os
import shutil
import tempfile
import threading
import time
import unittest

from tests.test_api import STATIC, Client

from noxa import linking
from noxa.api import Ctx, build_app
from noxa.web import Server, make_handler


class LinkingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.mkdtemp()
        cls.ctx = Ctx(os.path.join(cls.work, "data"), STATIC)
        cls.server = Server(("127.0.0.1", 0), make_handler(build_app(cls.ctx)))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.admin = Client(cls.base)
        st, r = cls.admin.call("POST", "/api/setup", {"username": "alex", "password": "motdepasse1"},
                               headers={"X-Setup-Code": cls.ctx.setup_code})
        assert st == 200, r
        st, r = cls.admin.call("POST", "/api/admin/users", {"username": "lea", "password": "motdepasse2"})
        assert st == 200, r

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        shutil.rmtree(cls.work, ignore_errors=True)

    def login(self, username, password):
        c = Client(self.base)
        st, r = c.call("POST", "/api/login", {"username": username, "password": password, "device_name": "Firefox du salon"})
        self.assertEqual(st, 200, r)
        return c

    def start(self, device, kind="device", name="Salon TV"):
        st, r = device.call("POST", "/api/link/start", {"name": name, "kind": kind})
        self.assertEqual(st, 200, r)
        return r

    def test_device_connects_with_a_code(self):
        tv = Client(self.base)
        r = self.start(tv)
        self.assertEqual(len(r["code"]), linking.CODE_LEN)
        self.assertTrue(set(r["code"]) <= set(linking.ALPHABET))
        self.assertEqual(r["display"], r["code"][:4] + "-" + r["code"][4:])
        self.assertEqual(r["path"], "/link?code=" + r["code"])
        st, p = tv.call("POST", "/api/link/poll", {"secret": r["secret"]})
        self.assertEqual((st, p["status"]), (200, "pending"))
        self.assertEqual(tv.call("GET", "/api/me")[0], 401)

        # the code typed by hand, with its dash and in lower case, is found
        st, info = self.admin.call("GET", "/api/link/" + r["code"][:4].lower() + "-" + r["code"][4:])
        self.assertEqual(st, 200, info)
        self.assertEqual((info["name"], info["kind"]), ("Salon TV", "device"))
        st, a = self.admin.call("POST", f"/api/link/{r['code']}/approve")
        self.assertEqual(st, 200, a)
        # the code is used up: nobody else can accept it
        self.assertEqual(self.admin.call("POST", f"/api/link/{r['code']}/approve")[0], 404)

        st, p = tv.call("POST", "/api/link/poll", {"secret": r["secret"]})
        self.assertEqual((st, p["status"], p["kind"]), (200, "approved", "device"))
        self.assertEqual(p["user"]["username"], "alex")
        st, me = tv.call("GET", "/api/me")
        self.assertEqual((st, me["user"]["username"]), (200, "alex"))
        # single use: asked again, the code no longer exists
        self.assertEqual(tv.call("POST", "/api/link/poll", {"secret": r["secret"]})[0], 410)

        # an app without cookies uses the token in a header, without the anti-CSRF header
        app = Client(self.base)
        st, me = app.call("GET", "/api/me", headers={"Authorization": "Bearer " + p["token"]})
        self.assertEqual((st, me["user"]["username"]), (200, "alex"))
        st, _ = app.call("PUT", "/api/me/language", {"language": "en"}, csrf=False,
                         headers={"Authorization": "Bearer " + p["token"]})
        self.assertEqual(st, 200)

        # listed in the devices of the account, with its name, then disconnected
        st, d = self.admin.call("GET", "/api/me/devices")
        self.assertEqual(st, 200, d)
        tv_row = next(s for s in d["sessions"] if s["name"] == "Salon TV")
        self.assertEqual(tv_row["via"], "code")
        self.assertGreater(tv_row["expires_at"] - time.time(), 300 * 86400)
        self.assertTrue(any(s["current"] for s in d["sessions"]))
        self.assertFalse(tv_row["current"])
        self.assertNotIn("token_hash", tv_row)
        self.assertEqual(self.admin.call("DELETE", f"/api/me/sessions/{tv_row['id']}")[0], 200)
        self.assertEqual(tv.call("GET", "/api/me")[0], 401)

    def test_denied_unknown_and_other_accounts(self):
        tv = Client(self.base)
        r = self.start(tv)
        lea = self.login("lea", "motdepasse2")
        st, _ = lea.call("POST", f"/api/link/{r['code']}/deny")
        self.assertEqual(st, 200)
        st, p = tv.call("POST", "/api/link/poll", {"secret": r["secret"]})
        self.assertEqual(p["status"], "denied")
        self.assertEqual(tv.call("GET", "/api/me")[0], 401)
        # a session of Léa's cannot be disconnected from Alex's account
        st, d = lea.call("GET", "/api/me/devices")
        mine = d["sessions"][0]
        self.assertEqual(mine["name"], "Firefox du salon")
        self.assertEqual(self.admin.call("DELETE", f"/api/me/sessions/{mine['id']}")[0], 404)
        # wrong codes: refused, then attempts limited
        bad = Client(self.base)
        bad.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"})
        codes = [bad.call("GET", "/api/link/AAAA2222")[0] for _ in range(10)]
        self.assertEqual(codes[0], 404)
        self.assertEqual(codes[-1], 429)
        self.ctx.throttle.fails.clear()
        # without the anti-CSRF header, a site cannot start or accept a connection through the browser
        self.assertEqual(self.admin.call("POST", "/api/link/start", {"name": "x"}, csrf=False)[0], 403)
        r2 = self.start(tv)
        self.assertEqual(self.admin.call("POST", f"/api/link/{r2['code']}/approve", csrf=False)[0], 403)
        # not signed in: cannot look at a code
        self.assertEqual(Client(self.base).call("GET", f"/api/link/{r2['code']}")[0], 401)

    def test_expired_code(self):
        tv = Client(self.base)
        r = self.start(tv)
        e = self.ctx.links.by_code[r["code"]]
        e["expires"] = time.time() - 1
        self.assertEqual(self.admin.call("GET", f"/api/link/{r['code']}")[0], 404)
        self.assertEqual(tv.call("POST", "/api/link/poll", {"secret": r["secret"]})[0], 410)
        self.ctx.throttle.fails.clear()

    def test_service_gets_an_api_key(self):
        ha = Client(self.base)
        r = self.start(ha, kind="api", name="Home Assistant")
        self.assertEqual(self.admin.call("POST", f"/api/link/{r['code']}/approve")[0], 200)
        st, p = ha.call("POST", "/api/link/poll", {"secret": r["secret"]})
        self.assertEqual((p["status"], p["kind"]), ("approved", "api"))
        key = p["token"]
        self.assertTrue(key.startswith("nxk_"))
        st, d = self.admin.call("GET", "/api/me/devices")
        row = next(k for k in d["api_keys"] if k["name"] == "Home Assistant")
        self.assertEqual(row["hint"], key[-4:])
        self.assertNotIn("token_hash", row)
        ha.call("DELETE", f"/api/me/apikeys/{row['id']}")

    def test_api_keys(self):
        st, k = self.admin.call("POST", "/api/me/apikeys", {"name": "  Mon   script "})
        self.assertEqual(st, 200, k)
        self.assertEqual(k["name"], "Mon script")
        self.assertEqual(self.admin.call("POST", "/api/me/apikeys", {"name": " "})[0], 400)
        script = Client(self.base)
        for headers in ({"Authorization": "Bearer " + k["key"]}, {"X-Api-Key": k["key"]}):
            st, me = script.call("GET", "/api/me", headers=headers)
            self.assertEqual((st, me["user"]["username"]), (200, "alex"))
            self.assertNotIn("password_hash", me["user"])
        auth = {"X-Api-Key": k["key"]}
        # changes without the anti-CSRF header: the key is not sent by a browser on its own
        self.assertEqual(script.call("PUT", "/api/me/language", {"language": "fr"}, csrf=False, headers=auth)[0], 200)
        # the account's security stays with a person signed in
        for method, path, body in (("PUT", "/api/me/password", {"current": "motdepasse1", "new": "autremotdepasse"}),
                                   ("POST", "/api/me/apikeys", {"name": "autre"}),
                                   ("POST", "/api/me/2fa/setup", {}),
                                   ("DELETE", "/api/me/sessions/1", None),
                                   ("POST", "/api/link/ABCD2345/approve", {}),
                                   ("POST", "/api/logout", {}),
                                   # nor the other accounts' (an administrator's key): password, PIN, 2FA reset
                                   ("PUT", "/api/admin/users/2", {"password": "volemoncompte"}),
                                   ("POST", "/api/admin/users/1/2fa/reset", {})):
            st, err = script.call(method, path, body, csrf=False, headers=auth)
            self.assertEqual(st, 403, (path, err))
        # a header with a wrong key does not fall back on the cookie of the same client
        fake = "nxk_" + "A" * 43
        st, _ = self.admin.call("GET", "/api/me", headers={"Authorization": "Bearer " + fake})
        self.assertEqual(st, 401)
        st, _ = self.admin.call("PUT", "/api/me/language", {"language": "fr"}, csrf=False,
                                headers={"Authorization": "Bearer " + fake})
        self.assertEqual(st, 401)  # "sign in again", not "missing header": the app must know its key is gone
        # what a proxy in front of Noxa puts in Authorization (basic auth, its own token) is not Noxa's:
        # the cookie keeps working, and the anti-CSRF header is still required
        for other in ("Basic YWxleDpzZWNyZXQ=", "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGV4In0.c2lnbmF0dXJl"):
            st, me = self.admin.call("GET", "/api/me", headers={"Authorization": other})
            self.assertEqual((st, me["user"]["username"]), (200, "alex"))
            st, _ = self.admin.call("PUT", "/api/me/language", {"language": "fr"}, csrf=False, headers={"Authorization": other})
            self.assertEqual(st, 403)
        # deleted: refused
        self.assertEqual(self.admin.call("DELETE", f"/api/me/apikeys/{k['id']}")[0], 200)
        self.assertEqual(script.call("GET", "/api/me", headers=auth)[0], 401)
        self.assertEqual(self.admin.call("DELETE", f"/api/me/apikeys/{k['id']}")[0], 404)

    def test_new_password_or_2fa_removes_the_keys(self):
        st, u = self.admin.call("POST", "/api/admin/users", {"username": "zoe", "password": "motdepasse3"})
        self.assertEqual(st, 200, u)
        zoe = self.login("zoe", "motdepasse3")
        st, k = zoe.call("POST", "/api/me/apikeys", {"name": "script"})
        auth = {"X-Api-Key": k["key"]}
        self.assertEqual(Client(self.base).call("GET", "/api/me", headers=auth)[0], 200)
        st, r = zoe.call("PUT", "/api/me/password", {"current": "motdepasse3", "new": "motdepasse4"})
        self.assertEqual((st, r["api_keys_deleted"]), (200, 1))
        self.assertEqual(Client(self.base).call("GET", "/api/me", headers=auth)[0], 401)
        self.assertEqual(zoe.call("GET", "/api/me")[0], 200)  # the session that changed it stays
        self.admin.call("DELETE", f"/api/admin/users/{u['id']}")

    def test_key_limit_also_for_keys_given_by_code(self):
        from noxa import auth
        uid = self.ctx.db.scalar("SELECT id FROM users WHERE username='alex'")
        n = self.ctx.db.scalar("SELECT COUNT(*) FROM api_keys WHERE user_id=?", (uid,))
        made = [auth.new_api_key(self.ctx.db, uid, "k")[0] for _ in range(auth.MAX_API_KEYS - n)]
        try:
            with self.assertRaises(Exception):
                auth.new_api_key(self.ctx.db, uid, "one too many")
        finally:
            for kid in made:
                self.ctx.db.run("DELETE FROM api_keys WHERE id=?", (kid,))

    def test_disabled_account_key_refused(self):
        lea = self.login("lea", "motdepasse2")
        st, k = lea.call("POST", "/api/me/apikeys", {"name": "Léa"})
        self.assertEqual(st, 200)
        st, users = self.admin.call("GET", "/api/admin/users")
        uid = next(u["id"] for u in users if u["username"] == "lea")
        self.assertEqual(self.admin.call("PUT", f"/api/admin/users/{uid}", {"disabled": True})[0], 200)
        try:
            self.assertEqual(Client(self.base).call("GET", "/api/me", headers={"X-Api-Key": k["key"]})[0], 401)
        finally:
            self.admin.call("PUT", f"/api/admin/users/{uid}", {"disabled": False})

    def test_link_page_redirects(self):
        for query, target in (("?code=abcd-2345", "/#/link/ABCD2345"), ("", "/#/link"), ("?code=<x>", "/#/link")):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            c.request("GET", "/link" + query)
            r = c.getresponse()
            self.assertEqual((r.status, r.getheader("Location")), (302, target))
            c.close()


if __name__ == "__main__":
    unittest.main()
