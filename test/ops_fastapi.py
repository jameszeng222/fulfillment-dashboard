"""Exercise the FastAPI OPS integration without network access or production data."""
import asyncio
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from email.message import Message
from hashlib import sha256
from http.cookies import SimpleCookie
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import duckdb
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from app import alert_history, cloud_login, core, ops_auth, ops_gateway, pages_api
from app.main import app
from init_ops import SCHEMA, hash_pw

SITE = "https://site.example"
HUB = "https://hub.example"
SKILL = b"# Warehouse\nUse warehouse processing data."
ENV = {
    "OPS_SITE_ORIGIN": SITE, "OPS_CLIENT_ID": "mock-client", "OPS_CLIENT_SECRET": "mock-oauth-key",
    "OPS_REDIRECT_URI": SITE + "/ops/auth/callback", "OPS_AUTHORIZE_URL": HUB + "/authorize",
    "OPS_TOKEN_URL": HUB + "/token", "OPS_USERINFO_URL": HUB + "/userinfo",
    "OPS_LOCAL_LOGIN": "false", "OPS_ALLOW_VIEWER_SIGNUP": "false",
    "OPS_SITE_AI_URL": HUB + "/ai", "OPS_SITE_AI_KEY": "mock-ai-key", "OPS_AI_PROTOCOL": "",
    "OPS_ASSISTANT_ROLES": "admin", "OPS_SITE_SKILLS_URL": HUB + "/skills",
    "FULFILLMENT_PUBLIC_PREVIEW": "false", "FULFILLMENT_OPEN_TEST": "false",
}


class Response(BytesIO):
    def __init__(self, payload=b"", status=200, content_type="application/json"):
        super().__init__(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = content_type


class Browser:
    def __init__(self):
        self.cookies = SimpleCookie()

    def request(self, url, method="GET", data=None, headers=None):
        parsed = urlsplit(url)
        body = json.dumps(data).encode() if data is not None else b""
        headers = {
            "host": "site.example", "content-type": "application/json",
            "cookie": "; ".join(f"{key}={item.value}" for key, item in self.cookies.items()),
            **(headers or {}),
        }
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                 "method": method, "scheme": "https", "path": parsed.path, "root_path": "",
                 "query_string": parsed.query.encode(), "client": ("127.0.0.1", 12345),
                 "server": ("site.example", 443), "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
        events = []

        delivered = False

        async def receive():
            nonlocal delivered
            if delivered:
                # Streaming responses wait for the client to go away; report the
                # body once so FileResponse does not wait for a real connection.
                return {"type": "http.disconnect"}
            delivered = True
            return {"type": "http.request", "body": body}

        async def send(message):
            events.append(message)

        asyncio.run(app(scope, receive, send))
        head = events[0]
        for key, value in head["headers"]:
            if key == b"set-cookie":
                self.cookies.load(value.decode())
        return head["status"], dict(head["headers"]), b"".join(e.get("body", b"") for e in events[1:])


class OpsTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        db = Path(temp) / "ops.db"
        self.enterContext(patch.object(core, "OPS_DB", db))
        self.enterContext(patch.dict("os.environ", ENV))
        self.enterContext(patch("app.ops_gateway.opener", self))
        self.enterContext(patch("app.api._with_transport_times"))
        self.browser = Browser()
        self.token_calls = 0
        self.usage = []
        self.bad_hash = False
        self.quota = False
        self.ai_status = 200
        with closing(sqlite3.connect(db)) as con:
            con.executescript(SCHEMA)
            con.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES (?,?,?,?)",
                        ("operator", hash_pw("test-password"), "admin", core.now_iso()))
            ops_auth.init_tables(con)
            con.execute("INSERT INTO ops_oauth_identity VALUES (?,?,?)",
                        (ops_auth.provider_key(), "stable-subject", "operator"))
            con.commit()

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        self.assertEqual(url.netloc, "hub.example")
        authorization = request.get_header("Authorization")
        if url.path == "/token":
            self.token_calls += 1
            self.assertEqual(parse_qs(request.data.decode()), {
                "grant_type": ["authorization_code"], "client_id": ["mock-client"],
                "client_secret": ["mock-oauth-key"], "code": ["mock-code"],
                "redirect_uri": [ENV["OPS_REDIRECT_URI"]],
            })
            return Response({"access_token": "mock-access", "expires_in": 120})
        if url.path == "/userinfo":
            self.assertEqual(authorization, "Bearer mock-access")
            return Response({"sub": "stable-subject", "preferred_username": "display-only"})
        self.assertEqual(authorization, "Bearer mock-ai-key")
        if url.path == "/ai/models":
            if self.ai_status != 200:
                return Response({"error": "private upstream response"}, self.ai_status)
            return Response({"data": [{"id": "chat"}, {"id": "claude"},
                                      {"id": "response", "protocol": "responses"}]})
        if url.path.startswith("/ai/"):
            if self.quota:
                return Response({"error": "quota"}, 402)
            if url.path == "/ai/responses":
                self.assertIn(SKILL.decode(), json.loads(request.data)["instructions"])
                return Response({"output_text": "response reply"})
            if url.path == "/ai/messages":
                return Response({"content": [{"type": "text", "text": "messages reply"}]})
            self.assertEqual(url.path, "/ai/chat/completions")
            return Response({"choices": [{"message": {"content": "chat reply"}}]})
        if url.path == "/skills":
            checksum = "0" * 64 if self.bad_hash else sha256(SKILL).hexdigest()
            return Response({"skills": [{"id": "sample", "downloadPath": "/package", "sha256": checksum}]})
        if url.path == "/package":
            return Response(SKILL)
        self.assertEqual(url.path, "/skills/usage")
        self.usage.append(json.loads(request.data))
        return Response({"ok": True})

    def begin(self, target="/"):
        status, headers, _ = self.browser.request("/ops/auth/login?" + urlencode({"next": target}))
        self.assertEqual(status, 303)
        params = parse_qs(urlsplit(headers[b"location"].decode()).query)
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["scope"], ["openid profile"])
        self.assertEqual(params["redirect_uri"], [ENV["OPS_REDIRECT_URI"]])
        self.assertIn(b"Secure", headers[b"set-cookie"])
        return "/ops/auth/callback?" + urlencode({"state": params["state"][0], "code": "mock-code"})

    def login(self):
        status, headers, _ = self.browser.request(self.begin("/assistant.html"))
        self.assertEqual((status, headers[b"location"]), (303, b"/assistant.html"))
        for item in (b"HttpOnly", b"Secure", b"SameSite=lax", b"Max-Age=120"):
            self.assertIn(item, headers[b"set-cookie"])
        status, _, body = self.browser.request("/api/me")
        self.assertEqual(status, 200)
        profile = json.loads(body)
        self.assertEqual(profile["username"], "operator")
        return {"x-csrf-token": profile["csrf"], "origin": SITE}

    def test_state_and_session(self):
        callback = self.begin("//outside.example")
        self.assertIn(b"error=state", Browser().request(callback)[1][b"location"])
        self.assertEqual(self.token_calls, 0)
        self.assertEqual(self.browser.request(callback)[1][b"location"], b"/")
        self.assertIn(b"error=state", self.browser.request(callback)[1][b"location"])
        callback = self.begin()
        with core.ops() as db:
            db.execute("UPDATE ops_oauth_state SET expires=0")
        self.assertIn(b"error=state", self.browser.request(callback)[1][b"location"])
        self.assertIn(b"error=denied", self.browser.request(self.begin() + "&error=access_denied")[1][b"location"])
        self.assertEqual(self.token_calls, 1)
        csrf = self.login()
        self.assertEqual(self.browser.request("/api/logout", "POST")[0], 403)
        self.assertEqual(self.browser.request("/api/logout", "POST", headers={**csrf, "origin": HUB})[0], 403)
        self.assertEqual(self.browser.request("/api/logout", "POST", headers=csrf)[0], 200)
        self.assertEqual(self.browser.request("/api/me")[0], 401)

    def test_managed_hub_pages_skip_the_local_login_screen_and_return_to_destination(self):
        with patch.dict("os.environ", {"FULFILLMENT_HUB_SITE": "true"}):
            for path, target in (("/", "/"), ("/my-access", "/my-access"),
                                 ("/permissions", "/permissions"), ("/assistant.html", "/assistant.html"),
                                 ("/login?next=%2Fpermissions", "/permissions"),
                                 ("/login?next=https%3A%2F%2Foutside.example", "/")):
                with self.subTest(path=path):
                    self.browser = Browser()
                    status, headers, _ = self.browser.request(path)
                    location = headers[b"location"].decode()
                    auth = urlsplit(location)
                    self.assertEqual((status, auth.netloc, auth.path), (303, "hub.example", "/authorize"))
                    self.assertTrue(location.endswith("#"))
                    self.assertEqual(headers[b"cache-control"], b"no-store")
                    self.assertIn(b"Secure", headers[b"set-cookie"])
                    query = parse_qs(auth.query)
                    self.assertEqual(query["redirect_uri"], [ENV["OPS_REDIRECT_URI"]])
                    callback = "/ops/auth/callback?" + urlencode({"state": query["state"][0], "code": "mock-code"})
                    status, headers, _ = self.browser.request(callback)
                    self.assertEqual((status, headers[b"location"].decode()), (303, target))
                    self.assertEqual(self.browser.request(target)[0], 200)
                    status, headers, _ = self.browser.request("/ops/auth/login?next=%2Fmy-access")
                    self.assertEqual((status, headers[b"location"]), (303, b"/my-access"))
                    self.assertNotIn(b"set-cookie", headers)

    def test_managed_hub_failures_and_explicit_logout_stay_on_site(self):
        with patch.dict("os.environ", {"FULFILLMENT_HUB_SITE": "true"}):
            status, headers, _ = self.browser.request("/ops/auth/callback?state=bad&code=bad")
            status, headers, body = self.browser.request(headers[b"location"].decode())
            self.assertEqual(status, 200)
            self.assertNotIn(b"location", headers)
            self.assertIn(ops_auth.ERRORS["state"], body.decode())
            self.assertIn("使用智能中枢登录", body.decode())
            self.assertEqual(self.token_calls, 0)
            self.browser.request(self.begin())
            profile = json.loads(self.browser.request("/api/me")[2])
            self.assertEqual(self.browser.request("/api/logout", "POST", headers={
                "origin": SITE, "x-csrf-token": profile["csrf"],
            })[0], 200)
            status, headers, body = self.browser.request("/login?signed_out=1")
            self.assertEqual(status, 200)
            self.assertNotIn(b"location", headers)
            self.assertIn("已退出本站", body.decode())
            self.assertEqual(self.browser.request("/api/me")[0], 401)
            with patch.dict("os.environ", {"OPS_AUTHORIZE_URL": ""}):
                status, headers, _ = self.browser.request("/")
                self.assertEqual(status, 303)
                status, headers, body = self.browser.request(headers[b"location"].decode())
                self.assertEqual(status, 200)
                self.assertNotIn(b"location", headers)
                self.assertIn(ops_auth.ERRORS["unavailable"], body.decode())

    def test_non_hub_keeps_the_local_login_page(self):
        with patch.dict("os.environ", {"FULFILLMENT_HUB_SITE": "false"}):
            status, headers, _ = self.browser.request("/")
            self.assertEqual((status, headers[b"location"]), (302, b"/login"))
            self.assertEqual(self.browser.request("/login")[0], 200)

    def test_managed_hub_session_outlives_access_token_but_has_a_fixed_end(self):
        with patch.dict("os.environ", {"FULFILLMENT_HUB_SITE": "true", "SESSION_TTL_SEC": ""}):
            status, headers, _ = self.browser.request(self.begin("/my-access"))
            self.assertEqual((status, headers[b"location"]), (303, b"/my-access"))
            for option in (b"Max-Age=2592000", b"Secure", b"HttpOnly", b"SameSite=lax"):
                self.assertIn(option, headers[b"set-cookie"])
            self.assertEqual(self.token_calls, 1)
            started = datetime.now(timezone.utc)
            with patch.object(core, "datetime", wraps=datetime) as clock:
                clock.now.return_value = started + timedelta(hours=1)
                status, headers, body = self.browser.request("/api/me")
                self.assertEqual(status, 200)
                self.assertNotIn(b"set-cookie", headers)
                self.assertEqual(json.loads(body)["role"], "admin")
                self.assertEqual(self.token_calls, 1)
                clock.now.return_value = started + timedelta(days=29, hours=23)
                self.assertEqual(self.browser.request("/api/me")[0], 200)
                clock.now.return_value = started + timedelta(days=30, seconds=1)
                self.assertEqual(self.browser.request("/api/me")[0], 401)

    def test_managed_hub_session_still_checks_role_activation_binding_and_logout(self):
        with patch.dict("os.environ", {"FULFILLMENT_HUB_SITE": "true", "SESSION_TTL_SEC": "28800"}):
            status, headers, _ = self.browser.request(self.begin("/my-access"))
            self.assertEqual(status, 303)
            self.assertIn(b"Max-Age=28800", headers[b"set-cookie"])
            with core.ops() as db:
                db.execute("UPDATE users SET role='viewer' WHERE username='operator'")
            self.assertEqual(self.browser.request("/permissions")[0], 403)
            profile = json.loads(self.browser.request("/api/me")[2])
            self.assertEqual(profile["role"], "viewer")
            with core.ops() as db:
                db.execute("UPDATE users SET active=0 WHERE username='operator'")
            self.assertEqual(self.browser.request("/api/me")[0], 401)
            with core.ops() as db:
                db.execute("UPDATE users SET active=1 WHERE username='operator'")
                db.execute("DELETE FROM ops_oauth_identity WHERE username='operator'")
            self.assertEqual(self.browser.request("/api/me")[0], 401)
            with core.ops() as db:
                db.execute("INSERT INTO ops_oauth_identity VALUES (?, ?, 'operator')",
                           (ops_auth.provider_key(), "stable-subject"))
            csrf = {"x-csrf-token": profile["csrf"], "origin": SITE}
            stale_cookie = self.browser.cookies[core.SESSION_COOKIE].value
            self.assertEqual(self.browser.request("/api/logout", "POST", headers=csrf)[0], 200)
            self.assertEqual(self.browser.request("/api/me", headers={
                "cookie": f"{core.SESSION_COOKIE}={stale_cookie}",
            })[0], 401)

    def test_account_modes(self):
        with core.ops() as db:
            db.execute("DELETE FROM ops_oauth_identity")
        self.assertIn(b"error=access", self.browser.request(self.begin())[1][b"location"])
        credentials = {"username": "operator", "password": "test-password"}
        self.assertEqual(self.browser.request("/api/login", "POST", credentials)[0], 403)
        with patch.dict("os.environ", {"OPS_LOCAL_LOGIN": "true"}):
            self.assertEqual(self.browser.request("/api/login", "POST", credentials)[0], 200)

    def prepare_test_cloud_account(self):
        with core.ops() as db:
            db.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES (?,?,?,?)",
                       (cloud_login.USERNAME, cloud_login.LOCAL_ACCOUNT_MARKER, "admin", core.now_iso()))

    def test_cloud_ticket_is_local_scope_single_use_and_expires(self):

        with patch.dict("os.environ", {"FULFILLMENT_CLOUD_TICKETS": "true",
                                      "FULFILLMENT_ONLINE_USERS": cloud_login.USERNAME}):
            self.prepare_test_cloud_account()
            body = {"ticket": cloud_login.issue_ticket()}
            path = "/api/cloud/session"
            self.assertEqual(self.browser.request(path, "POST", body, {"origin": HUB})[0], 403)
            self.assertEqual(self.browser.request(path, "POST", body, {"origin": SITE})[0], 200)
            self.assertEqual(self.browser.request(path, "POST", body, {"origin": SITE})[0], 401)
            profile = json.loads(self.browser.request("/api/me")[2])
            self.assertEqual(profile["username"], cloud_login.USERNAME)
            expired = {"ticket": cloud_login.issue_ticket()}
            with core.ops() as db:
                db.execute("UPDATE cloud_login_ticket SET expires=0")
            self.assertEqual(self.browser.request(path, "POST", expired, {"origin": SITE})[0], 401)

    def test_cloud_invites_create_viewers_and_revoke_all_viewer_sessions(self):
        manage = "/api/cloud/invites"
        accept = "/api/cloud/invite/session"
        with patch.dict("os.environ", {"FULFILLMENT_CLOUD_TICKETS": "true",
                                      "FULFILLMENT_ONLINE_USERS": cloud_login.USERNAME}):
            self.prepare_test_cloud_account()
            origin = {"origin": SITE}
            self.assertEqual(Browser().request(manage, "POST", {"name": "Demo"}, origin)[0], 401)
            self.assertEqual(self.browser.request("/api/cloud/session", "POST",
                                                   {"ticket": cloud_login.issue_ticket()}, origin)[0], 200)
            _, _, identity = self.browser.request("/api/me")
            admin = {**origin, "x-csrf-token": json.loads(identity)["csrf"]}
            self.assertEqual(self.browser.request(manage, "POST", {"name": "Demo"}, origin)[0], 403)
            status, _, new_invite = self.browser.request(manage, "POST", {"name": "Demo"}, admin)
            self.assertEqual(status, 201)
            link = urlsplit(json.loads(new_invite)["link"])
            self.assertEqual(link.path, "/login")
            ticket = {"ticket": parse_qs(link.fragment)["invite"][0]}
            viewer = Browser()
            self.assertEqual(viewer.request(accept, "POST", ticket, {"origin": HUB})[0], 403)
            status, headers, _ = viewer.request(accept, "POST", ticket, origin)
            self.assertEqual(status, 200)
            self.assertIn(b"Max-Age=604800", headers[b"set-cookie"])
            self.assertIn(b"Secure", headers[b"set-cookie"])
            self.assertEqual(Browser().request(accept, "POST", ticket, origin)[0], 401)
            profile = json.loads(viewer.request("/api/me")[2])
            self.assertEqual(profile["role"], "viewer")
            self.assertFalse(profile["can_edit"])
            self.assertFalse(profile["cloudSharing"])
            self.assertEqual(viewer.request(manage)[0], 403)
            with patch.dict("os.environ", {"FULFILLMENT_PUBLIC_PREVIEW": "true"}):
                profile_after_toggle = json.loads(viewer.request("/api/me")[2])
                self.assertTrue(profile_after_toggle["preview"])
                self.assertEqual(self.browser.request(manage)[0], 404)
                self.assertEqual(viewer.request(accept, "POST", ticket, origin)[0], 404)
                self.assertEqual(viewer.request("/api/orders")[0], 401)
            path = manage + "/" + profile["username"]
            replacement = self.browser.request(path + "/renew", "POST", headers=admin)
            self.assertEqual(replacement[0], 200)
            self.assertEqual(self.browser.request(path, "DELETE", headers=admin)[0], 200)
            self.assertEqual(viewer.request("/api/me")[0], 401)
            renewed = {"ticket": parse_qs(urlsplit(json.loads(replacement[2])["link"]).fragment)["invite"][0]}
            self.assertEqual(Browser().request(accept, "POST", renewed, origin)[0], 401)

    def test_public_preview_without_cookie_preserves_management_permissions(self):
        with patch.dict("os.environ", {"FULFILLMENT_PUBLIC_PREVIEW": "true"}):
            visitor = Browser()
            self.assertEqual(visitor.request("/")[0], 200)
            status, headers, body = visitor.request("/api/me")
            self.assertEqual(status, 200)
            self.assertNotIn(b"set-cookie", headers)
            identity = json.loads(body)
            self.assertTrue(identity["preview"])
            self.assertFalse(identity["can_edit"])
            self.assertNotIn("csrf", identity)
            for query in ("", "?q=%25", "?q=%23"):
                self.assertEqual(json.loads(visitor.request("/api/track" + query)[2])["rows"], [])
            self.assertEqual(visitor.request("/api/orders/TEST123")[0], 404)
            for path in ("/api/orders", "/api/alerts", "/api/health", "/api/rules"):
                self.assertEqual(visitor.request(path)[0], 401)
            self.assertEqual(visitor.request("/sharing")[0], 404)
            self.assertEqual(visitor.request("/api/orders/TEST123/notes", "POST",
                                             {"body": "blocked"}, {"origin": SITE})[0], 401)
            self.login()
            admin = json.loads(self.browser.request("/api/me")[2])
            self.assertTrue(admin["can_edit"])
            self.assertFalse(admin["preview"])
            self.assertFalse(admin["cloudSharing"])

    def test_open_test_has_full_access_without_login_or_cookies(self):
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true", "FULFILLMENT_CLOUD_TICKETS": "true"}):
            visitor = Browser()
            self.assertEqual(visitor.request("/")[0], 200)
            for path in ("/login", "/ops/auth/login"):
                status, headers, _ = visitor.request(path)
                self.assertEqual((status, headers[b"location"]), (303, b"/"))
                self.assertNotIn(b"set-cookie", headers)
            status, headers, result = visitor.request("/api/me")
            self.assertEqual(status, 200)
            self.assertNotIn(b"set-cookie", headers)
            identity = json.loads(result)
            self.assertTrue(identity["openTest"])
            self.assertTrue(identity["can_edit"])
            self.assertFalse(identity["preview"])
            self.assertNotIn("csrf", identity)
            self.assertEqual(visitor.request("/api/cloud/session", "POST", {"ticket": "A" * 43})[0], 404)
            self.assertEqual(visitor.request("/sharing")[0], 404)
            with core.ops() as db:
                db.execute("INSERT INTO alerts(order_no,rule) VALUES ('TEST123','sample')")
            change = {"order_no": "TEST123", "rule": "sample", "action": "resolve"}
            path = "/api/alerts/action"
            self.assertEqual(visitor.request(path, "POST", change, {"origin": HUB})[0], 403)
            status, _, result = visitor.request(path, "POST", change, {"origin": SITE, "cookie": "fd_session=old"})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(result)["status"], "resolved")
            with core.ops() as db:
                action = db.execute("SELECT status, updated_by, handler_name FROM alert_state").fetchone()
                self.assertEqual(tuple(action), ("resolved", "open-test", "开放测试"))

    def test_alert_lifecycle_persists_closed_incidents_and_reopens_recurrence(self):
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true"}):
            with core.ops() as db:
                db.executemany("""INSERT INTO alerts(order_no,rule,rule_cn,first_seen_at,synced_at)
                                  VALUES (?,'sample','测试预警','2026-11-15','2026-11-22')""",
                               [("A",), ("B",), ("C",)])
            path = "/api/alerts/action"
            def post(order, action):
                return self.browser.request(path, "POST", {"order_no": order, "rule": "sample",
                    "action": action, "first_seen_at": "2026-11-15"}, {"origin": SITE})[0]
            def listing(suffix=""):
                status, _, result = self.browser.request("/api/alerts" + suffix)
                self.assertEqual(status, 200, result)
                return json.loads(result)["rows"]

            self.assertEqual(post("A", "archive"), 200)
            self.assertEqual(post("B", "resolve"), 200)
            self.assertEqual(post("B", "archive"), 409)
            self.assertEqual([row["order_no"] for row in listing()], ["C"])
            self.assertEqual([(r["order_no"], r["handled_by"]) for r in listing("?view=archive")],
                             [("A", "开放测试")])
            with core.ops() as db:
                db.execute("CREATE TEMP TABLE next_alerts AS SELECT * FROM alerts WHERE 0")
                alert_history.carry_history(db, "2026-11-23")
                db.execute("DELETE FROM alerts")
                history = alert_history.resolved_for_orders(db, ["A", "B", "C"])
                self.assertNotIn("A", history)
                self.assertEqual((history["B"]["state"], history["B"]["handled_by"]), ("resolved", "开放测试"))
                self.assertEqual((history["C"]["state"], history["C"]["handled_by"]), ("recovered", None))
                self.assertEqual(list(alert_history.resolved_for_orders(db, manual_only=True)), ["B"])
                db.execute("""INSERT INTO alerts(order_no,rule,rule_cn,first_seen_at) VALUES
                              ('A','sample','测试预警','2026-11-24')""")
            self.assertEqual([r["order_no"] for r in listing()], ["A"])
            self.assertEqual([r["order_no"] for r in listing("?view=archive")], ["A"])
            self.assertEqual(post("A", "resolve"), 409)

    def test_alert_undo_restores_active_and_preserves_cleared_history(self):
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true"}):
            with core.ops() as db:
                db.executemany("""INSERT INTO alerts(order_no,rule,first_seen_at,evidence)
                                  VALUES (?,'sample','2026-11-15','原始证据')""", [("A",), ("B",)])
            def post(order, action, **details):
                status, _, result = self.browser.request("/api/alerts/action", "POST", {
                    "order_no": order, "rule": "sample", "action": action, "first_seen_at": "2026-11-15",
                    **details,
                }, {"origin": SITE})
                return status, json.loads(result)

            status, archive = post("A", "archive")
            self.assertEqual((status, archive["handled_by"]), (200, "开放测试"))
            self.assertEqual(post("A", "undo_archive", handle_at=archive["handle_at"])[1]["restored"], 1)
            self.assertEqual(post("A", "undo_archive", handle_at=archive["handle_at"])[0], 409)
            self.assertEqual(post("B", "resolve")[0], 200)
            with core.ops() as db:
                db.execute("CREATE TEMP TABLE next_alerts AS SELECT * FROM alerts WHERE order_no='A'")
                alert_history.carry_history(db, "2026-11-23")
                db.execute("DELETE FROM alerts WHERE order_no='B'")
                old = db.execute("SELECT rowid,handle_at FROM alert_history WHERE order_no='B'").fetchone()
                db.execute("""INSERT INTO alerts(order_no,rule,first_seen_at)
                              VALUES ('B','sample','2026-11-24')""")
            self.assertEqual(post("B", "undo_resolve", history_id=old[0], handle_at=old[1])[1]["restored"], 0)
            with core.ops() as db:
                self.assertEqual(tuple(db.execute("SELECT state,evidence FROM alert_history").fetchone()),
                                 ("recovered", "原始证据"))
                self.assertEqual(alert_history.resolved_for_orders(db, manual_only=True), {})
                self.assertEqual(db.execute("SELECT count(*) FROM alert_state").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM audit_log WHERE action LIKE 'alert_undo_%'").fetchone()[0], 2)

    def test_channel_groups_keep_a_single_membership_and_reject_stale_writes(self):
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true"}):
            path = "/api/overview/channel-groups"
            self.assertEqual(json.loads(self.browser.request(path)[2])["revision"], 0)
            group = {"name": "特快", "channels": ["A", "B"]}
            def save(groups, revision):
                return self.browser.request(path, "PUT", {"revision": revision, "groups": groups},
                                            {"origin": SITE})[0]

            self.assertEqual(save([group, {"name": "其他", "channels": ["B"]}], 0), 422)
            self.assertEqual(save([group], 0), 200)
            self.assertEqual(save([{"name": "__ungrouped__", "channels": ["A"]}], 1), 422)
            self.assertEqual(save([], 0), 409)
            self.assertEqual(json.loads(self.browser.request(path)[2]), {"revision": 1, "groups": [group]})

            with core.ops() as db:
                db.executemany("INSERT INTO alerts(order_no,rule,current_channel) VALUES (?,'sample',?)",
                               [("A", "A"), ("B", " B "), ("C", None), ("D", "D"), ("E", "B")])
                db.execute("""INSERT INTO alert_state(order_no,rule,status,updated_at)
                              VALUES ('E','sample','archived','2026-11-23')""")
            def orders(*names, **extra):
                status, _, result = self.browser.request("/api/alerts?" + urlencode({
                    "channel_group": json.dumps(names), **extra,
                }))
                self.assertEqual(status, 200, result)
                return {row["order_no"] for row in json.loads(result)["rows"]}
            self.assertEqual(orders("特快"), {"A", "B"})
            self.assertEqual(orders("__ungrouped__"), {"C", "D"})
            self.assertEqual(orders("特快", "__ungrouped__"), {"A", "B", "C", "D"})
            self.assertEqual(orders("特快", channel="D"), set())
            self.assertEqual(orders("特快", view="archive"), {"E"})
            self.assertEqual(orders("已删除分组"), set())

    def test_alerts_show_newest_dispatch_and_include_postnet(self):
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true"}):
            with core.ops() as db:
                db.executemany(
                    "INSERT INTO alerts(order_no,rule,carrier,shipped_date,shipped_at,current_channel) "
                    "VALUES (?,'sample',?,?,?,?)",
                    [("A", "UPS", "2026-11-18", "2026-11-18 09:00:00", "Route A"),
                     ("B", "FedEx", "2026-11-18", "2026-11-18 18:00:00", "Route B"),
                     ("C", " POSTNET ", "2026-11-19", "2026-11-19 09:00:00", "Route A"),
                     ("D", "Posnet", "2026-11-20", "2026-11-20 09:00:00", "Route B"),
                     ("E", None, None, None, None)]
                )
            for page, order_no in enumerate(("D", "C", "B", "A", "E"), 1):
                status, _, result = self.browser.request(f"/api/alerts?page={page}&size=1")
                self.assertEqual(status, 200)
                data = json.loads(result)
                self.assertEqual(data["total"], 5)
                self.assertEqual(data["rows"][0]["order_no"], order_no)
                self.assertEqual(sum(row["n"] for row in data["summary"]), 5)
            status, _, result = self.browser.request("/api/alerts?cr=Posnet")
            self.assertEqual(status, 200)
            self.assertEqual([r["order_no"] for r in json.loads(result)["rows"]], ["D"])
            filters = urlencode({"channel": json.dumps(["Route A", "__empty__"])})
            status, _, result = self.browser.request("/api/alerts?" + filters)
            self.assertEqual(status, 200)
            data = json.loads(result)
            self.assertEqual([row["current_channel"] for row in data["rows"]], ["Route A", "Route A", None])
            self.assertEqual(sum(row["n"] for row in data["summary"]), 3)
            with core.ops() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM alerts").fetchone()[0], 5)

    def test_alerts_filter_shared_dimensions_and_inclusive_minutes(self):
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true"}):
            with core.ops() as db:
                db.executemany("""
                    INSERT INTO alerts(order_no,rule,platform_code,platform_order_no,last_mile,track_status,track_sub,
                                       created_date,created_at,shipped_date,shipped_at,paid_at)
                    VALUES (?,'sample',?,'#P-123','GOFO','InTransit','InTransit_Other',
                            '2026-11-23',?,'2026-11-24',?,?)
                """, [
                    ("A", "S1", "2026-11-23 09:20:59.999", "2026-11-24 12:11:00", "2026-11-22T06:02:59"),
                    ("B", "S1", "2026-11-23 09:21:00", "2026-11-24 12:10:00", "2026-11-22 06:03:00"),
                    ("C", "S2", "2026-11-23 09:20:00", "2026-11-24 12:10:59", None),
                ])

            def query(**filters):
                status, _, body = self.browser.request("/api/alerts?" + urlencode(filters))
                self.assertEqual(status, 200, body)
                return [row["order_no"] for row in json.loads(body)["rows"]]

            shared = dict(pf="S1", lastmile="GOFO", tstat="InTransit", sub="InTransit_Other", q="#P-123")
            self.assertEqual(query(**shared, date_basis="created", start="2026-11-23T09:20",
                                   end="2026-11-23T09:20"), ["A"])
            self.assertEqual(query(**shared, start="2026-11-24T12:10", end="2026-11-24T12:10"), ["B"])
            self.assertEqual(query(date_basis="paid", start="2026-11-22T06:02", end="2026-11-22T06:02"), ["A"])
            self.assertEqual(set(query(start="2026-11-24", end="2026-11-24")), {"A", "B", "C"})
            self.assertEqual(set(query(week="W48", date_basis="created", start="2026-11-23T00:00",
                                       end="2026-11-23T23:59")), {"A", "B", "C"})
            self.assertEqual(query(week="W47"), [])
            with core.ops() as db:
                db.execute("CREATE TEMP TABLE next_alerts AS SELECT * FROM alerts WHERE 0")
                db.execute("""INSERT INTO alert_state(order_no,rule,status,updated_at)
                              VALUES ('A','sample','archived','2026-11-24')""")
                alert_history.carry_history(db, "2026-11-24")
                db.execute("DELETE FROM alerts")
            self.assertEqual(query(view="archive", date_basis="paid", month="2026-11"), ["A"])
            status, _, _ = self.browser.request("/api/alerts?" + urlencode({
                "start": "2026-11-23T11:00", "end": "2026-11-23T10:59"}))
            self.assertEqual(status, 422)

    def test_alerts_business_weeks_use_selected_date_basis(self):
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true"}):
            with core.ops() as db:
                db.executemany("""
                    INSERT INTO alerts(order_no,rule,created_date,created_at,shipped_date)
                    VALUES (?,'sample',?,?,?)
                """, [
                    ("A", "2025-12-28", None, "2026-01-04"),
                    ("B", None, "2026-01-03T23:59:59", "2026-01-10"),
                    ("C", "2026-01-04", None, "2026-01-11"),
                    ("D", "2027-01-02", None, "2027-01-03"),
                    ("E", "2027-01-03", None, None),
                ])

            for params, expected in (("week=W1,W53&date_basis=created", {"A", "B", "D"}),
                                     ("week=W2", {"A", "B"}),
                                     ("week=W1&month=2026-01&date_basis=created", {"B"}),
                                     ("", {"A", "B", "C", "D", "E"})):
                status, _, result = self.browser.request("/api/alerts?" + params)
                self.assertEqual(status, 200, result)
                self.assertEqual({row["order_no"] for row in json.loads(result)["rows"]}, expected)
            status, _, _ = self.browser.request("/api/alerts?week=W54")
            self.assertEqual(status, 422)

    def test_alerts_canonical_3pe_filter_matches_legacy_names(self):
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true"}):
            with core.ops() as db:
                db.executemany("INSERT INTO alerts(order_no,rule,last_mile) VALUES (?,'sample',?)",
                               [("A", "3pe"), ("B", " 3PE express "), ("C", "GOFO")])
            for value in ("3PE Express", "3pe"):
                status, _, result = self.browser.request("/api/alerts?" + urlencode({"lastmile": value}))
                self.assertEqual(status, 200, result)
                self.assertEqual({row["order_no"] for row in json.loads(result)["rows"]}, {"A", "B"})

    def test_removed_mcp_routes_remain_unavailable(self):
        for headers in (None, self.login()):
            if headers is None:
                browser = Browser()
            else:
                browser = self.browser
            self.assertEqual(browser.request("/api/mcp/tools")[0], 404)
            self.assertEqual(browser.request("/api/mcp/call", "POST", {}, headers)[0], 404)
        schema = app.openapi()
        self.assertNotIn("/api/mcp/call", schema["paths"])
        self.assertIn("/api/ai/chat", schema["paths"])
        self.assertIn("/api/track-analysis", schema["paths"])
        self.assertNotIn("mcp", json.loads(self.browser.request("/api/ops/assistant")[2])["features"])

    def test_site_inventory_lookup_requires_session_role_and_csrf(self):
        path = "/api/ops/inventory-lookup"
        body = {"platform": "PC1", "sku": "stock-1"}
        self.assertEqual(self.browser.request(path, "POST", body)[0], 401)
        csrf = self.login()
        with patch.dict("os.environ", {"FULFILLMENT_HUB_SITE": "true", "OPS_ASSISTANT_ROLES": "admin,viewer"}), \
             patch("app.ops_inventory_mcp.query_stock", return_value={"available": 4}) as query:
            self.assertEqual(self.browser.request(path, "POST", body)[0], 403)
            status, _, payload = self.browser.request(path, "POST", body, csrf)
            self.assertEqual((status, json.loads(payload)), (200, {"result": {"available": 4}}))
            with core.ops() as db:
                db.execute("UPDATE users SET role='viewer' WHERE username='operator'")
            self.assertEqual(self.browser.request(path, "POST", body, csrf)[0], 403)
            query.assert_awaited_once_with("PC1", "stock-1")

    def test_origin_is_derived_when_only_oauth_env_is_injected(self):
        with patch.dict("os.environ", {"OPS_SITE_ORIGIN": ""}):
            self.assertEqual(ops_gateway.site_origin(), SITE)
            self.assertTrue(ops_auth.enabled())
            csrf = self.login()
            self.assertEqual(self.browser.request("/api/ops/assistant")[0], 200)
            self.assertIn("x-csrf-token", csrf)

    def test_track_analysis_requires_login_and_business_scope(self):
        path = "/api/track-analysis"
        self.assertEqual(self.browser.request(path, "POST", {})[0], 401)
        csrf = self.login()
        for scope in ({}, {"month": "[]"}, {"start": "2026-11-01"}):
            self.assertEqual(self.browser.request(path, "POST", scope, csrf)[0], 422)

    def test_track_analysis_bounds_rows_and_honors_rule(self):
        csrf = self.login()
        with core.ops() as db:
            db.execute("INSERT INTO alerts(order_no, rule, rule_cn) VALUES ('A', 'sample', '测试')")
        con = duckdb.connect()
        self.addCleanup(con.close)
        con.execute("""CREATE TABLE facts AS SELECT
            id AS 履约单号,id AS 单号归一,timestamp '2026-11-15' AS 签出时间,date '2026-11-15' AS 创建日期,
            'sample' AS C端承运商,'sample' AS 物流商,'W' AS 仓库,'C' AS 当前渠道,
            0 AS 已签收 FROM (VALUES ('A'), ('B')) s(id)""")
        con.execute("""CREATE TABLE tracking AS SELECT
            履约单号,NULL::INTEGER AS carrier,NULL::INTEGER AS 回补运输商代码,
            NULL::VARCHAR AS 状态,NULL::VARCHAR AS 子状态,NULL::TIMESTAMP AS 查询时间 FROM facts""")
        def report(connection):
            ids = connection.execute("SELECT id FROM analysis_orders").fetchall()
            self.assertEqual(ids, [("A",)])
            return {"summary": {"tracked": 0}}
        with patch.object(core, "duck", return_value=nullcontext(con)), patch.object(core, "order_facts", return_value="facts"), patch.object(
            core, "active_facts", return_value="facts"
        ), patch.object(pages_api, "delivery_facts", return_value="facts"), patch.object(
            pages_api.track_lookup, "source", return_value="tracking"
        ), patch.object(pages_api.track_analysis, "report", side_effect=report) as calculate:
            path = "/api/track-analysis"
            scope = {"start": "2026-11-01", "end": "2026-11-30", "rule": "sample"}
            with patch.object(pages_api, "TRACK_ANALYSIS_MAX_ORDERS", 1):
                self.assertEqual(self.browser.request(path, "POST", scope, csrf)[0], 422)
                calculate.assert_not_called()
            con.execute("DROP TABLE analysis_orders")
            status, _, body = self.browser.request(path, "POST", scope, csrf)
            self.assertEqual(status, 200, body)
            calculate.assert_called_once()

    def test_hub_does_not_queue_external_windows_pulls(self):
        csrf = self.login()
        with patch.dict("os.environ", {"FULFILLMENT_HUB_SITE": "true"}):
            self.assertEqual(self.browser.request("/api/17track/full-pull", "POST", {}, csrf)[0], 503)
            status, _, data = self.browser.request("/api/17track/sync-status")
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(data)["fullPullAvailable"])
            with core.ops() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM job_runs").fetchone()[0], 0)

    def test_first_login_signup_uses_configured_role(self):
        with core.ops() as db:
            db.execute("DELETE FROM ops_oauth_identity")
        with patch.dict("os.environ", {"OPS_ALLOW_VIEWER_SIGNUP": "true",
                                       "OPS_SIGNUP_ROLE": "logistics"}):
            status, headers, _ = self.browser.request(self.begin("/"))
            self.assertEqual((status, headers[b"location"]), (303, b"/"))
            profile = json.loads(self.browser.request("/api/me")[2])
            self.assertTrue(profile["username"].startswith("ops:"))
            self.assertEqual((profile["role"], profile["can_edit"]), ("logistics", True))

    def test_assistant_without_session_or_valid_upstream_config(self):
        path = "/api/ai/models"
        self.assertEqual(self.browser.request(path)[0], 401)
        with patch.dict("os.environ", {"FULFILLMENT_OPEN_TEST": "true"}):
            self.assertEqual(self.browser.request(path)[0], 401)
        self.login()
        self.ai_status = 401
        status, _, data = self.browser.request(path)
        self.assertEqual((status, json.loads(data)["error"]), (502, "AI_UNAUTHORIZED"))
        self.assertNotIn(b"private upstream response", data)

    def test_models_and_skill(self):

        csrf = self.login()
        self.assertEqual(len(json.loads(self.browser.request("/api/ai/models")[2])["models"]), 3)
        self.assertEqual(self.browser.request("/api/skills/sample/instructions")[0], 200)
        self.assertEqual(self.usage, [])
        message = {"messages": [{"role": "user", "content": "hello"}]}
        skill = {**message, "model": "response", "skill_id": "sample"}
        path = "/api/ai/chat"
        self.bad_hash = True
        result = self.browser.request(path, "POST", skill, csrf)
        self.assertEqual((result[0], json.loads(result[2])["error"]), (502, "SKILL_HASH_MISMATCH"))
        self.bad_hash, self.quota = False, True
        result = self.browser.request(path, "POST", skill, csrf)
        self.assertEqual((result[0], json.loads(result[2])["error"]), (402, "AI_QUOTA"))
        self.assertFalse(self.usage)
        self.quota = False
        for model, reply in (("chat", "chat reply"), ("claude", "messages reply")):
            result = self.browser.request(path, "POST", {**message, "model": model}, csrf)
            self.assertEqual((result[0], json.loads(result[2])["text"]), (200, reply))
        status, _, body = self.browser.request(path, "POST", skill, csrf)
        self.assertEqual((status, json.loads(body)["usageReported"]), (200, True))
        self.assertEqual(self.usage[0]["ids"], ["sample"])
        self.assertEqual(self.usage[0]["engine"], "logistics-dashboard")
        self.assertTrue(self.usage[0]["eventKey"])


if __name__ == "__main__":
    unittest.main()
