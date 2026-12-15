"""Exercise the role editor with synthetic accounts and no network."""
import json
import hashlib
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from app import core, ops_auth
from init_ops import SCHEMA
from test.ops_fastapi import Browser, ENV, SITE

BASE = "/api/permissions"
SEARCH = BASE + "/accounts/search"


class PermissionsTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "ops.db"
        self.enterContext(patch.object(core, "OPS_DB", self.db))
        self.env = self.enterContext(patch.dict("os.environ", {**ENV, "FULFILLMENT_HUB_SITE": "true"}, clear=True))
        with core.ops() as db:
            db.executescript(SCHEMA)
        self.admin_id = self.add_user("admin-a", "admin")
        self.viewer_id = self.add_user("viewer-v", "viewer")
        self.admin = self.login("admin-a")
        self.viewer = self.login("viewer-v")
        self.role_url = f"{BASE}/accounts/{self.viewer_id}/role"

    def add_user(self, username, role, active=True, provider="hub"):
        with core.ops() as db:
            ops_auth.init_tables(db)
            cursor = db.execute("""INSERT INTO users(username,role,password_hash,display_name,active,created_at)
                                   VALUES (?,?,?,?,?,?)""", (username, role, "synthetic-marker", "同名", active, core.now_iso()))
            if provider is not None:
                db.execute("INSERT INTO ops_oauth_identity VALUES (?,?,?)", (
                    ops_auth.provider_key() if provider == "hub" else provider, username + "-sub", username))
            return cursor.lastrowid

    def login(self, username, lifetime=120):
        browser = Browser()
        sid, _ = core.create_session(username, max_age=lifetime)
        browser.cookies[core.SESSION_COOKIE] = sid
        return browser

    def change(self, browser, path, role="admin", expected="viewer", headers=None):
        return browser.request(path, "PUT", {"role": role, "expected_role": expected}, headers)[0]

    def headers(self, browser):
        return {"origin": SITE, "x-csrf-token": core.csrf_token(browser.cookies[core.SESSION_COOKIE].value)}

    def search(self, query, browser=None):
        browser = browser or self.admin
        return browser.request(SEARCH, "POST", {"query": query}, self.headers(browser))

    def test_anonymous_and_viewer_cannot_manage(self):
        guest = Browser()
        status, headers, _ = guest.request("/permissions")
        location = urlsplit(headers[b"location"].decode())
        self.assertEqual((status, location.netloc, location.path), (303, "hub.example", "/authorize"))
        self.assertEqual(guest.request(BASE + "/me")[0], 401)
        self.assertEqual(guest.request(SEARCH, "POST", {"query": "同名"})[0], 401)
        self.assertEqual(self.change(guest, self.role_url), 401)
        self.assertEqual(self.viewer.request("/permissions")[0], 403)
        self.assertEqual(self.search("同名", self.viewer)[0], 403)
        self.assertEqual(self.change(self.viewer, self.role_url, headers=self.headers(self.viewer)), 403)
        self.assertEqual(self.viewer.request("/my-access")[0], 200)
        status, headers, body = self.viewer.request(BASE + "/me")
        self.assertEqual((status, headers[b"cache-control"]), (200, b"no-store"))
        payload = json.loads(body)
        self.assertEqual(payload["account"], {"id": str(self.viewer_id), "display_name": "同名", "role": "viewer", "self": True})
        self.assertFalse(payload["can_manage"])
        # A viewer may request access, but cannot read the matrix or decide requests.
        self.assertEqual(payload["csrf"], self.headers(self.viewer)["x-csrf-token"])
        self.assertNotIn("matrix", payload)
        path = BASE + "/requests"
        body = {"reason": "申请查看库存报表"}
        self.assertEqual(self.viewer.request(path, "POST", body)[0], 403)
        self.assertEqual(self.viewer.request(path, "POST", body, self.headers(self.viewer))[0], 200)
        self.assertEqual(self.viewer.request(path, "POST", body, self.headers(self.viewer))[0], 409)
        self.assertEqual(self.viewer.request(path)[0], 403)
        self.assertEqual(self.viewer.request(path + "/1", "PUT", {"decision": "reject"},
                                             self.headers(self.viewer))[0], 403)
        self.assertTrue(json.loads(self.viewer.request("/api/me")[2])["siteAccess"])

    def test_carrier_bundle_is_private_admin_only_and_hash_pinned(self):
        origin = "https://biz.htwig.com:18700"
        path = BASE + "/carrier-import"
        body = json.dumps("synthetic payload").encode()
        digest = hashlib.sha256(body).hexdigest()
        folder = self.db.parent / "carrier-import"
        with patch.dict("os.environ", {"OPS_SITE_ORIGIN": origin, "OPS_DATA_DIR": str(self.db.parent),
                                      "OPS_CARRIER_HISTORY_SHA256": digest}):
            headers = {**self.headers(self.admin), "origin": origin, "content-type": "application/zip"}
            self.assertEqual(Browser().request(path)[0], 401)
            self.assertEqual(self.viewer.request(path, "POST", "synthetic payload", headers)[0], 403)
            self.assertEqual(self.admin.request(path, "POST", "synthetic payload")[0], 403)
            self.assertEqual(self.admin.request(path, "POST", "synthetic payload",
                             {**headers, "origin": "https://untrusted.example"})[0], 403)
            self.assertEqual(self.admin.request(path, "POST", "other", headers)[0], 422)
            self.assertFalse((folder / "pending.zip").exists())
            for _ in range(2):
                status, _, result = self.admin.request(path, "POST", "synthetic payload", headers)
                self.assertEqual(status, 202)
                self.assertEqual(json.loads(result)["status"], "queued")
                self.assertEqual((folder / "pending.zip").read_bytes(), body)
            self.assertEqual(json.loads(self.admin.request(path)[2])["sha256"], digest)
            self.assertEqual([f.name for f in folder.iterdir()], ["pending.zip"])

    def test_only_eligible_hub_accounts_are_manageable(self):
        local = self.add_user("local-admin", "admin", provider=None)
        other = self.add_user("other-hub", "viewer", provider="foreign-provider")
        inactive = self.add_user("inactive", "admin", active=False)
        local_browser = self.login("local-admin")
        self.assertEqual(local_browser.request("/permissions")[0], 403)
        self.assertEqual(local_browser.request("/api/me")[0], 401)
        self.assertEqual(self.login("viewer-v", -60).request(BASE + "/me")[0], 401)
        for ident in (local, other, inactive):
            self.assertEqual(self.change(self.admin, f"{BASE}/accounts/{ident}/role", headers=self.headers(self.admin)), 404)
        self.env["FULFILLMENT_ONLINE_USERS"] = "admin-a"
        self.assertEqual(json.loads(self.search(f"#{self.viewer_id}")[2])["items"], [])
        self.assertEqual(self.change(self.admin, self.role_url, headers=self.headers(self.admin)), 404)
        self.env["FULFILLMENT_OPEN_TEST"] = "true"
        self.assertEqual(self.admin.request("/permissions")[0], 403)
        self.env["FULFILLMENT_HUB_SITE"] = "false"
        self.assertEqual(self.admin.request("/permissions")[0], 404)

    def test_minimal_exact_and_bounded_lookup(self):
        self.assertEqual(self.admin.request("/permissions")[0], 200)
        status, headers, body = self.search(f"#{self.viewer_id}")
        self.assertEqual((status, headers[b"cache-control"]), (200, b"no-store"))
        self.assertEqual(json.loads(body), {"items": [{"id": str(self.viewer_id), "display_name": "同名",
                                                      "role": "viewer", "self": False}], "refine": False})
        for ignored in ("%", "同", "viewer-v"):
            self.assertEqual(json.loads(self.search(ignored)[2])["items"], [])
        for bad in (" ", "#0", "#²", "#9223372036854775808"):
            self.assertEqual(self.search(bad)[0], 422)
        for n in range(23):
            self.add_user(f"fixture-{n}", "viewer")
        payload = json.loads(self.search("同名")[2])
        self.assertTrue(payload["refine"])
        self.assertEqual(len(payload["items"]), 20)

    def test_csrf_and_role_validation(self):
        self.assertEqual(self.admin.request(SEARCH, "POST", {"query": "同名"})[0], 403)
        self.assertEqual(self.change(self.admin, self.role_url), 403)
        wrong_origin = {**self.headers(self.admin), "origin": "https://other.example"}
        self.assertEqual(self.change(self.admin, self.role_url, headers=wrong_origin), 403)
        self.assertEqual(self.change(self.admin, self.role_url, role="root", headers=self.headers(self.admin)), 422)
        extra = {"role": "admin", "expected_role": "viewer", "active": False}
        self.assertEqual(self.admin.request(self.role_url, "PUT", extra, self.headers(self.admin))[0], 422)
        self.assertEqual(self.viewer.request("/permissions")[0], 403)

    def test_audited_change_is_immediate_and_uses_current_role(self):
        headers = self.headers(self.admin)
        self.assertEqual(self.change(self.admin, f"{BASE}/accounts/{self.admin_id}/role",
                                     role="viewer", expected="admin", headers=headers), 409)
        self.assertEqual(self.change(self.admin, self.role_url, headers=headers), 200)
        self.assertEqual(self.change(self.admin, self.role_url, role="cs", headers=headers), 409)
        self.assertEqual(self.viewer.request("/permissions")[0], 200)
        with core.ops() as db:
            rows = db.execute("SELECT actor, action, target, detail FROM audit_log").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(rows[0])[:3], ("admin-a", "site_role_changed", "viewer-v"))
        self.assertEqual(json.loads(rows[0]["detail"]), {"from": "viewer", "to": "admin"})
        self.assertEqual(self.change(self.viewer, f"{BASE}/accounts/{self.admin_id}/role", role="viewer",
                                     expected="admin", headers=self.headers(self.viewer)), 200)
        self.assertEqual(self.change(self.admin, self.role_url, role="viewer", expected="admin", headers=headers), 403)
        self.assertEqual(self.viewer.request("/permissions")[0], 200)

    def test_audit_failure_rolls_back_role_change(self):
        with patch.object(core, "audit", side_effect=sqlite3.IntegrityError("synthetic audit failure")):
            with self.assertRaises(sqlite3.IntegrityError):
                self.change(self.admin, self.role_url, headers=self.headers(self.admin))
        self.assertEqual(self.viewer.request("/permissions")[0], 403)

    def test_fresh_database_and_login_destinations(self):
        self.assertEqual(ops_auth.next_path("/my-access"), "/my-access")
        self.assertEqual(ops_auth.next_path("/permissions"), "/permissions")
        self.assertEqual(ops_auth.next_path("//other.example"), "/")
        with core.ops() as db:
            db.execute("DROP TABLE ops_oauth_identity")
        self.assertEqual(self.admin.request("/permissions")[0], 403)
        self.assertEqual(self.admin.request("/api/me")[0], 401)
