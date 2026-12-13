"""The local dashboard server, its secret, harness route, lifecycle and wake handling."""
import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib import parse

import dashboard
import flow
import harness
import health
import homes
import places
import watcher

CODE = Path(__file__).resolve().parent.parent


def raw_request(port, method, path, headers=None, body=None):
    """One HTTP request directly to 127.0.0.1:port with full control over Host, Origin, Cookie and raw path."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        hdrs = dict(headers or {})
        if "Host" not in hdrs and "host" not in hdrs:
            hdrs["Host"] = f"127.0.0.1:{port}"
        conn.putrequest(method, path, skip_host=True)
        for k, v in hdrs.items():
            conn.putheader(k, v)
        if body is not None:
            raw = body.encode("utf-8") if isinstance(body, str) else body
            if "Content-Length" not in hdrs:
                conn.putheader("Content-Length", str(len(raw)))
            conn.endheaders(raw)
        else:
            conn.endheaders()
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


class SecretTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"

    def test_the_secret_is_made_once_and_kept_with_the_port_and_never_logged(self):
        self.assertIsNone(dashboard.read_secret(self.state))
        first = dashboard.ensure_state(self.state)
        second = dashboard.ensure_state(self.state)
        self.assertEqual(first, second)
        self.assertEqual(first["port"], dashboard.DEFAULT_PORT)
        self.assertGreaterEqual(len(first["key"]), 32)
        self.assertEqual(dashboard.read_secret(self.state), first["key"])
        # Saving a new port keeps the exact same secret.
        updated = dashboard.save_port(self.state, 51234)
        self.assertEqual(updated, {"key": first["key"], "port": 51234})
        self.assertEqual(dashboard.read_state(self.state), updated)
        # Logging scrubs the secret if anything ever passes it through.
        dashboard.log(self.state, f"something failed with {first['key']}", first["key"])
        logged = (self.state / dashboard.LOG_FILE).read_text(encoding="utf-8")
        self.assertNotIn(first["key"], logged)
        self.assertIn("[redacted]", logged)

    def test_an_opening_address_carries_a_ticket_that_only_the_secret_makes_and_that_lasts_two_minutes(self):
        secret = dashboard.ensure_state(self.state)["key"]
        url = dashboard.unlock_url(51234, secret)
        self.assertTrue(url.startswith("http://127.0.0.1:51234/unlock?ticket="), "an address, with a ticket")
        self.assertNotIn(secret, url)
        ticket = dashboard.ticket(secret, now=1000)
        self.assertEqual(dashboard.ticket_stamp(secret, ticket, now=1000 + dashboard.TICKET_SECONDS), ticket.rsplit(".", 1)[0])
        self.assertIsNone(dashboard.ticket_stamp(secret, ticket, now=1001 + dashboard.TICKET_SECONDS), "too old")
        self.assertIsNone(dashboard.ticket_stamp("0" * 64, ticket, now=1000), "another secret's ticket")
        stamp, mac = ticket.rsplit(".", 1)
        for bad in (None, "", secret, f"{stamp}.{'0' * 64}", f"2000.{stamp.split('.')[1]}.{mac}", f"{stamp}.caf\u00e9", "\u00b2.a.b"):
            self.assertIsNone(dashboard.ticket_stamp(secret, bad, now=1000), bad)

    def test_the_hooks_and_the_harness_never_load_the_http_server(self):
        code = "import sys, t3_hooks, harness, dashboard; sys.exit(1 if 'http.server' in sys.modules else 0)"
        done = subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(__file__).resolve().parent, capture_output=True)
        self.assertEqual(done.returncode, 0, "the hooks run on every tool call, and http.server is slow to import")

    def test_model_defaults_file_reads_writes_and_tolerates_missing_or_broken(self):
        self.assertEqual(dashboard.read_model_defaults(self.state), {})
        written = dashboard.write_model_defaults(
            {"reviewer": {"model": "claude-sonnet-5-5", "provider": "claudeAgent", "effort": "high"}},
            self.state,
        )
        self.assertEqual(dashboard.read_model_defaults(self.state), written)
        updated = dashboard.update_model_defaults(
            {"orchestrator": {"model": "claude-opus-5-5", "provider": "claudeAgent"}, "reviewer": {}},
            self.state,
        )
        self.assertEqual(list(updated.keys()), ["orchestrator"])
        (self.state / dashboard.MODEL_DEFAULTS_FILE).write_text("{not valid json", encoding="utf-8")
        self.assertEqual(dashboard.read_model_defaults(self.state), {})
        (self.state / dashboard.MODEL_DEFAULTS_FILE).write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(dashboard.read_model_defaults(self.state), {})


class HarnessDashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.shared = self.root / "shared"
        self.state = self.shared / "state"
        self.db = self.state / "harness.sqlite3"
        self.homes = self.state / "homes"
        self.workspace = self.root / "work" / "alpha"
        (self.workspace / ".git").mkdir(parents=True)
        for name, value in (("T3CODE_HOME", str(self.root / "t3")), ("TYPESAFE_API_KEY", ""), ("T3_WORKFLOW_NO_WATCHER", "1")):
            patcher = patch.dict(os.environ, {name: value})
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, attr, value in ((places, "SHARED", self.shared), (flow, "T3_CACHES", self.root / "t3" / "caches")):
            patcher = patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.secret = dashboard.ensure_state(self.state)["key"]
        # Create a bound project in its own copy (home).
        self.home = homes.create("proj-alpha", self.workspace, self.homes, CODE, self.shared)
        init = harness.run(["--db", str(homes.database(self.home))], json.dumps({
            "op": "init", "projectId": "proj-alpha", "threadId": "orch-alpha", "workspace": str(self.workspace),
            "repo": "owner/alpha", "requiredChecks": ["acceptance"], "noChecksReason": "Test"}),
            hub=lambda repo: None, jev=lambda config, context, role: {})
        self.assertTrue(init["ok"], init)

    def call(self, payload, argv=None, homes_root=None):
        return harness.run([*(argv or []), "--db", str(self.db), "dashboard"],
                           json.dumps(payload), homes_root=homes_root)

    def test_missing_and_wrong_key_return_the_exact_same_refusal_and_never_leak_the_secret(self):
        missing = self.call({"do": "catalog"})
        wrong = self.call({"key": "0" * 64, "do": "catalog"})
        self.assertFalse(missing["ok"])
        self.assertEqual(missing, wrong)
        self.assertEqual(self.call({"key": "caf\u00e9", "do": "catalog"}), wrong, "a key that is not ASCII")
        self.assertEqual(self.call({"key": 7, "do": "catalog"}), wrong)
        self.assertNotIn(self.secret, json.dumps(missing))
        # Key must travel on stdin, never in argv flags.
        flag_refused = harness.run(["--db", str(self.db), "--op-base64", "e30=", "dashboard"],
                                   json.dumps({"key": self.secret, "do": "catalog"}))
        self.assertFalse(flag_refused["ok"])

    def test_right_key_reads_catalog_and_forwards_settings_and_apply_to_the_projects_copy(self):
        cat = self.call({"key": self.secret, "do": "catalog"}, homes_root=self.homes)
        self.assertTrue(cat["ok"], cat)
        self.assertIn("models", cat)
        # Settings forwarded to the copy (which verifies the secret via places.SHARED).
        snap = self.call({"key": self.secret, "do": "settings", "projectId": "proj-alpha"}, homes_root=self.homes)
        self.assertTrue(snap["ok"], snap)
        self.assertEqual(snap["projectId"], "proj-alpha")
        self.assertEqual(snap["control"], "paused")
        # Dry-run apply does not change state.
        dry = self.call({"key": self.secret, "do": "apply", "projectId": "proj-alpha",
                         "changes": [{"op": "quiet", "minutes": 45}, {"op": "control", "action": "activate"}],
                         "dryRun": True}, homes_root=self.homes)
        self.assertTrue(dry["ok"], dry)
        self.assertTrue(dry["wake"])
        self.assertNotIn("orchestrator", dry)
        self.assertEqual(self.call({"key": self.secret, "do": "settings", "projectId": "proj-alpha"},
                                   homes_root=self.homes)["control"], "paused")
        # Real apply updates the copy's DB and returns orchestrator for the wake.
        applied = self.call({"key": self.secret, "do": "apply", "projectId": "proj-alpha",
                             "changes": [{"op": "quiet", "minutes": 45}, {"op": "control", "action": "activate"}],
                             "dryRun": False}, homes_root=self.homes)
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(applied["wake"])
        self.assertEqual(applied["orchestrator"], "orch-alpha")
        after = self.call({"key": self.secret, "do": "settings", "projectId": "proj-alpha"}, homes_root=self.homes)
        self.assertEqual(after["control"], "active")
        self.assertEqual(after["quietMinutes"], 45)

    def test_copy_subprocess_rejects_wrong_key_and_never_receives_key_in_argv(self):
        seen = []
        real_run = homes.run

        def spy(home, argv, stdin_text=None, timeout=None):
            seen.append((argv, stdin_text))
            return real_run(home, argv, stdin_text=stdin_text, timeout=timeout)

        with patch.object(homes, "run", side_effect=spy):
            res = self.call({"key": self.secret, "do": "settings", "projectId": "proj-alpha"}, homes_root=self.homes)
        self.assertTrue(res["ok"], res)
        (argv, stdin_text), = seen
        self.assertEqual(argv, ["dashboard"])
        self.assertNotIn(self.secret, " ".join(argv))
        self.assertIn(self.secret, stdin_text)
        # Calling the copy directly with a wrong key fails with the same refusal.
        direct_wrong = homes.run(self.home, ["dashboard"], stdin_text=json.dumps({
            "key": "bad", "do": "settings", "projectId": "proj-alpha"}))
        direct_missing = homes.run(self.home, ["dashboard"], stdin_text=json.dumps({
            "do": "settings", "projectId": "proj-alpha"}))
        self.assertFalse(direct_wrong["ok"])
        self.assertEqual(direct_wrong, direct_missing)

    def test_init_and_status_return_plain_dashboard_address_from_shared_state_or_default(self):
        # Without a saved port in shared state, init and status return the default port address.
        (self.state / dashboard.STATE_FILE).unlink()
        workspace_b = self.root / "work" / "beta"
        (workspace_b / ".git").mkdir(parents=True)
        init_default = harness.run(
            ["--db", str(self.db)],
            json.dumps({"op": "init", "projectId": "proj-beta", "threadId": "orch-beta",
                        "workspace": str(workspace_b), "repo": "owner/beta",
                        "requiredChecks": ["acceptance"], "noChecksReason": "Test"}),
            hub=lambda repo: None, jev=lambda config, context, role: {},
        )
        self.assertTrue(init_default["ok"], init_default)
        self.assertEqual(init_default["dashboard"], f"http://127.0.0.1:{dashboard.DEFAULT_PORT}/")
        status_default = harness.run(
            ["--db", str(self.db)],
            json.dumps({"op": "status", "projectId": "proj-beta", "threadId": "orch-beta"}),
            hub=lambda repo: None, jev=lambda config, context, role: {},
        )
        self.assertTrue(status_default["ok"], status_default)
        self.assertEqual(status_default["dashboard"], f"http://127.0.0.1:{dashboard.DEFAULT_PORT}/")

        # Once a port is saved in the shared state folder, both init and status (including in a project's own copy)
        # return that plain address and never the secret or a ticket.
        saved = dashboard.save_port(self.state, 51999)
        workspace_c = self.root / "work" / "gamma"
        (workspace_c / ".git").mkdir(parents=True)
        init_saved = harness.run(
            ["--db", str(self.db)],
            json.dumps({"op": "init", "projectId": "proj-gamma", "threadId": "orch-gamma",
                        "workspace": str(workspace_c), "repo": "owner/gamma",
                        "requiredChecks": ["acceptance"], "noChecksReason": "Test"}),
            hub=lambda repo: None, jev=lambda config, context, role: {},
        )
        self.assertTrue(init_saved["ok"], init_saved)
        self.assertEqual(init_saved["dashboard"], "http://127.0.0.1:51999/")
        self.assertNotIn(saved["key"], json.dumps(init_saved))
        self.assertNotIn("ticket", json.dumps(init_saved))

        status_copy = homes.run(
            self.home, [],
            stdin_text=json.dumps({"op": "status", "projectId": "proj-alpha", "threadId": "orch-alpha"}),
        )
        self.assertTrue(status_copy["ok"], status_copy)
        self.assertEqual(status_copy["dashboard"], "http://127.0.0.1:51999/")
        self.assertNotIn(saved["key"], json.dumps(status_copy))
        self.assertNotIn("ticket", json.dumps(status_copy))


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.shared = self.root / "shared"
        self.state = self.shared / "state"
        self.homes = self.state / "homes"
        self.static = self.root / "dashboard"
        self.static.mkdir()
        (self.static / "index.html").write_text("<h1>Dashboard Home</h1>\n", encoding="utf-8")
        (self.static / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
        (self.static / "style.css").write_text("body { color: #111; }\n", encoding="utf-8")
        (self.static / "sub").mkdir()
        (self.static / "sub" / "icon.svg").write_text("<svg></svg>", encoding="utf-8")
        (self.root / "outside.txt").write_text("top secret outside\n", encoding="utf-8")
        for name, value in (("T3CODE_HOME", str(self.root / "t3")), ("TYPESAFE_API_KEY", ""), ("T3_WORKFLOW_NO_WATCHER", "1")):
            patcher = patch.dict(os.environ, {name: value})
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, attr, value in ((places, "SHARED", self.shared), (flow, "T3_CACHES", self.root / "t3" / "caches")):
            patcher = patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.secret = dashboard.ensure_state(self.state)["key"]
        self.home_a = self.bind_copy("proj-a", "orch-a", self.root / "work" / "alpha-app")
        self.home_b = self.bind_copy("mcp:beta-2", "orch-b", self.root / "work" / "beta-app")
        self.t3_up = True
        self.wakes = []
        self.wake_error = None
        self.server = self.start_server()

    def bind_copy(self, project_id, orchestrator, workspace):
        (workspace / ".git").mkdir(parents=True)
        home = homes.create(project_id, workspace, self.homes, CODE, self.shared)
        init = harness.run(["--db", str(homes.database(home))], json.dumps({
            "op": "init", "projectId": project_id, "threadId": orchestrator, "workspace": str(workspace),
            "repo": f"owner/{workspace.name}", "requiredChecks": ["acceptance"], "noChecksReason": "Test"}),
            hub=lambda repo: None, jev=lambda config, context, role: {})
        self.assertTrue(init["ok"], init)
        return home

    def start_server(self, port=0):
        def send_wake(thread_id, text):
            if self.wake_error:
                raise self.wake_error
            self.wakes.append((thread_id, text))
            return {"ok": True}

        srv = dashboard.create_server(
            state_dir=self.state, homes_root=self.homes, static_dir=self.static, port=port,
            t3_running_fn=lambda: self.t3_up, send_wake_fn=send_wake,
            catalog_fn=lambda: {"known": True, "providers": {"Claude": "ready"},
                                "models": [{"model": "claude-opus-4", "provider": "Claude", "efforts": ["high"],
                                            "approved": True, "roles": ["implementer"]}]},
        )
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(self._stop_server, srv, thread)
        return srv

    @staticmethod
    def _stop_server(srv, thread):
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)

    def unlock_path(self, now=None):
        return f"/unlock?ticket={dashboard.ticket(self.secret, now)}"

    def unlock(self, port=None):
        port = port or self.server.server_address[1]
        status, headers, _ = raw_request(port, "GET", self.unlock_path())
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("Location"), "/")
        set_cookie = headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertNotIn(self.secret, set_cookie, "cookie must be derived, never the raw secret")
        return set_cookie.split(";", 1)[0]

    def test_unlock_cookie_403s_and_cookie_survives_server_restart(self):
        port = self.server.server_address[1]
        expected_csp = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        self.assertFalse(hasattr(dashboard, "LOCKED_HTML"))

        # Without cookie: static files under dashboard/ are served (public, no data), while every /api/ route returns 403 JSON.
        for static_path, snippet in (("/", b"Dashboard Home"), ("/app.js", b"console.log"), ("/sub/icon.svg", b"<svg>")):
            status, headers, body = raw_request(port, "GET", static_path)
            self.assertEqual(status, 200, static_path)
            self.assertEqual(headers.get("Content-Security-Policy"), expected_csp, static_path)
            self.assertIn(snippet, body, static_path)

        for api_path in ("/api/state", "/api/catalog", "/api/projects/proj-a/settings"):
            status, headers, body = raw_request(port, "GET", api_path)
            self.assertEqual(status, 403, api_path)
            self.assertIn("application/json", headers["Content-Type"], api_path)
            self.assertEqual(headers.get("Content-Security-Policy"), expected_csp, api_path)
            self.assertFalse(json.loads(body)["ok"], api_path)
            self.assertNotIn(self.secret, body.decode("utf-8"), api_path)

        status, headers, body = raw_request(
            port, "POST", "/api/apply",
            headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
            body=json.dumps({"requests": [], "dryRun": True}),
        )
        self.assertEqual(status, 403)
        self.assertEqual(headers.get("Content-Security-Policy"), expected_csp)
        self.assertFalse(json.loads(body)["ok"])

        # A missing, wrong or old ticket, or the secret itself, on /unlock sets no cookie and goes to the page.
        old = self.unlock_path(time.time() - dashboard.TICKET_SECONDS - 5)
        for bad in ("/unlock", "/unlock?ticket=wrong", f"/unlock?key={self.secret}", f"/unlock?ticket={self.secret}", old,
                    "/unlock?ticket=1.2.caf%C3%A9"):
            status, headers, body = raw_request(port, "GET", bad)
            self.assertEqual((status, headers.get("Location")), (303, "/"), bad)
            self.assertEqual(headers.get("Content-Security-Policy"), expected_csp, bad)
            self.assertNotIn("Set-Cookie", headers)
            self.assertNotIn(self.secret, body.decode("utf-8"))
        status, _, _ = raw_request(port, "GET", "/api/state", headers={"Cookie": f"{dashboard.COOKIE_NAME}=caf\u00e9".encode("utf-8").decode("latin-1")})
        self.assertEqual(status, 403, "a cookie that is not ASCII")

        # A ticket sets the derived cookie, and works once: the address a browser keeps opens nothing later.
        path = self.unlock_path()
        status, headers, _ = raw_request(port, "GET", path)
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("Content-Security-Policy"), expected_csp)
        status, headers, _ = raw_request(port, "GET", path)
        self.assertEqual(status, 303, "the same ticket again goes to the page")
        self.assertNotIn("Set-Cookie", headers)

        # The cookie works now and across a server restart.
        cookie = self.unlock(port)
        status, headers, body = raw_request(port, "GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Security-Policy"), expected_csp)
        self.assertTrue(json.loads(body)["ok"])

        # Restart a fresh server on a new ephemeral port using the same state folder: same cookie stays valid.
        restarted = self.start_server(port=0)
        new_port = restarted.server_address[1]
        status, _, body = raw_request(new_port, "GET", "/api/catalog", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_host_origin_and_json_body_checks(self):
        port = self.server.server_address[1]
        cookie = self.unlock(port)
        # Host check (DNS rebinding): refuse wrong host or wrong port even with valid cookie or unlock key.
        for bad_host in ("evil.example:" + str(port), "127.0.0.1:9999", "localhost", "127.0.0.1.nip.io:" + str(port)):
            status, _, _ = raw_request(port, "GET", "/api/state", headers={"Host": bad_host, "Cookie": cookie})
            self.assertEqual(status, 403, bad_host)
            status, _, _ = raw_request(port, "GET", self.unlock_path(), headers={"Host": bad_host})
            self.assertEqual(status, 403, bad_host)
        # Both 127.0.0.1:<port> and localhost:<port> are accepted.
        status, _, _ = raw_request(port, "GET", "/api/catalog", headers={"Host": f"localhost:{port}", "Cookie": cookie})
        self.assertEqual(status, 200)

        # POST requires Origin matching Host exactly.
        payload = json.dumps({"requests": [], "dryRun": True})
        for bad_origin in (None, "http://evil.example", f"http://localhost:{port}", f"https://127.0.0.1:{port}"):
            hdrs = {"Host": f"127.0.0.1:{port}", "Cookie": cookie, "Content-Type": "application/json"}
            if bad_origin is not None:
                hdrs["Origin"] = bad_origin
            status, _, _ = raw_request(port, "POST", "/api/apply", headers=hdrs, body=payload)
            self.assertEqual(status, 403, bad_origin)

        # Matching localhost Host + Origin works.
        status, _, body = raw_request(
            port, "POST", "/api/apply",
            headers={"Host": f"localhost:{port}", "Origin": f"http://localhost:{port}",
                     "Cookie": cookie, "Content-Type": "application/json"},
            body=payload,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["results"], [])

        # POST refuses non-JSON Content-Type and invalid JSON body.
        good_origin = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}", "Cookie": cookie}
        status, _, _ = raw_request(port, "POST", "/api/apply",
                                   headers={**good_origin, "Content-Type": "text/plain"}, body=payload)
        self.assertEqual(status, 415)
        status, _, _ = raw_request(port, "POST", "/api/apply",
                                   headers={**good_origin, "Content-Type": "application/json"}, body="{not json")
        self.assertEqual(status, 400)
        status, _, _ = raw_request(port, "POST", "/api/apply",
                                   headers={**good_origin, "Content-Type": "application/json"}, body="[1, 2]")
        self.assertEqual(status, 400)

    def test_flow_requires_unlock_and_exactly_one_known_project(self):
        port = self.server.server_address[1]
        path = "/api/flow?project=proj-a"
        self.assertEqual(raw_request(port, "GET", path)[0], 403)
        headers = {"Cookie": self.unlock()}
        for query, expected in (("", 400), ("?project=a&project=b", 400), ("?project=missing", 404)):
            status, _, body = raw_request(port, "GET", "/api/flow" + query, headers)
            self.assertEqual(status, expected)
            self.assertTrue(json.loads(body)["error"])
        self.server.call_copy_fn = lambda home, payload: {"ok": False, "error": str(self.root) + self.secret}
        status, _, body = raw_request(port, "GET", path, headers)
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["error"], "Project flow is unavailable")

    def test_flow_events_require_unlock_and_push_the_build_at_once_and_after_each_change_to_the_database(self):
        port = self.server.server_address[1]
        path = "/api/flow/events?project=proj-a"
        self.assertEqual(raw_request(port, "GET", path)[0], 403)
        headers = {"Cookie": self.unlock()}
        for query, expected in (("", 400), ("?project=a&project=b", 400), ("?project=missing", 404)):
            self.assertEqual(raw_request(port, "GET", "/api/flow/events" + query, headers)[0], expected)
        self.server.call_copy_fn = lambda home, payload: self.fail("a stream never runs the project's copy")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        event = f"data: {self.server.build}\n".encode()
        self.assertEqual(resp.readline(), event, "the build arrives as soon as the stream opens")
        self.assertEqual(resp.readline(), b"\n")
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)

        def seed(config, state):
            state["tasks"]["t9"] = {"id": "t9", "task": "New task", "plan": "Guide", "state": "waiting", "history": []}
        engine.transact("proj-a", seed, "seed")
        self.assertEqual(resp.readline(), event, "a change to the project is pushed")
        self.server.closing.set()
        rest = resp.read()  # Returns only because the stream ends when the server stops.
        self.assertLessEqual(set(rest.split(b"\n")), {event.strip(), b""}, "only build events, no stray lines")

    def test_flow_round_trips_a_long_project_id(self):
        project = "a" * 48
        self.bind_copy(project, "orch-long", self.root / "work" / "long-id")
        status, _, body = raw_request(self.server.server_address[1], "GET", f"/api/flow?project={project}",
                                      {"Cookie": self.unlock()})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["projectId"], project)

    def test_flow_labels_keep_ordinary_words_routes_and_identifiers(self):
        for label in ("Add token refresh", "Fix password reset", "Set cookie on unlock", "Never log secret values",
                      "Add GET /api/flow route", "GET /api/users/list", "a" * 64, "Verify task-level picks"):
            self.assertEqual(flow.flow_label(label), label)
        self.assertEqual(flow.flow_label("a" * 200), "a" * 159 + "…")
        self.assertEqual(flow.flow_label("a" * 160), "a" * 160)
        lesson = "Blank names passed. Rule: reject blank names. Enforced by: " + "the empty name test " * 15
        self.assertEqual(flow.flow_label(lesson.strip(), limit=flow.LESSON_CHARS), lesson.strip())
        for label in ("ghp_demo", "github_pat_demo", "sk-demo", "eyJdemo.demo", "Bearer demo", "token=test",
                      "secret: test", "password = test", "api_key:demo", r"Z:\demo\app", "X:/demo/app",
                      r"Open \\host\share\demo", "/Users/demo", "/home/demo"):
            self.assertEqual(flow.flow_label(label), "[redacted]", label)

    def test_flow_hides_known_machine_roots_independently_of_the_host_temp_directory(self):
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)
        config, state = engine.load("proj-a")
        home = Path("/root/demo")
        temp = "/tmp/../private/var/folders/demo"
        roots = [temp, str(Path(temp).resolve()), str(home), config["workspace"], str(engine.path.parent)]
        for i, root in enumerate(roots):
            key = f"t{i}"
            state["tasks"][key] = {"id": key, "task": f"Open {root.upper()}/file", "plan": "A", "state": "waiting"}
        with patch.object(engine, "load", return_value=(config, state)), \
                patch.object(Path, "home", return_value=home), \
                patch.object(tempfile, "gettempdir", return_value=temp):
            rows = engine.flow_status("proj-a")["queue"]
        self.assertEqual([r["title"] for r in rows], ["[redacted]"] * len(roots))
        for root in ("/tmp", "/private/var/folders/demo", "/var", "/opt", "/root", "/Volumes"):
            self.assertEqual(flow.flow_label(f"Open {root}/demo", [root]), "[redacted]")

    def test_flow_matches_private_values_inside_other_text_regardless_of_case(self):
        for private in (self.secret, dashboard.cookie_value(self.secret), "Worker-AbC_123"):
            self.assertEqual(flow.flow_label(f"prefix{private.swapcase()}suffix", [private]), "[redacted]")

    def test_flow_spec_ids_keep_the_full_plan_key_even_when_display_labels_match(self):
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)
        names = ["A" * 160 + suffix for suffix in ("1", "2")]

        def seed(config, state):
            state["specs"] = {name: {"kind": "spec", "plan": name, "state": "writing", "fix": "Revise"}
                              for name in names}

        engine.transact("proj-a", seed, "seed")
        rows = engine.flow_status("proj-a")["running"]
        self.assertEqual([r["id"] for r in rows], ["spec:" + name for name in names])
        self.assertEqual(rows[0]["plan"], rows[1]["plan"])

    def test_flow_reads_only_the_selected_copy_and_only_display_fields(self):
        port = self.server.server_address[1]
        cookie = self.unlock()
        headers = {"Cookie": cookie}
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)
        at = "2026-01-01T01:02:03+00:00"

        def seed(config, state):
            state["workers"]["w1"] = {"role": "docs", "state": "working", "model": "demo",
                                      "token": "worker-private", "path": str(self.root)}
            for i, status in enumerate(("waiting", "implementing", "asking", "ci_failed", "blocked", "dropped")):
                key = f"t{i}"
                state["tasks"][key] = {"id": key, "task": "Update guide", "plan": "Guide", "state": status,
                                       "history": [{"to": status, "at": at, "note": "private detail"}]}
            state["tasks"]["t1"].update(kind="docs", implementer="w1")
            state["tasks"]["t2"].update(pr=7, url="https://example.invalid/?token=private")
            state["tasks"]["t4"]["task"] = str(self.root)
            state["specs"] = {"Draft": {"id": "Draft", "kind": "spec", "plan": "Draft", "state": "asking",
                                        "request": "private request"}}

        engine.transact("proj-a", seed, "seed")
        before = engine.load("proj-a")
        status, response, body = raw_request(port, "GET", "/api/flow?project=proj-a", headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(response["Content-Security-Policy"], dashboard.CSP)
        self.assertEqual(response["Cache-Control"], "no-store")
        data = json.loads(body)
        self.assertEqual(data["projectId"], "proj-a")
        self.assertEqual(data["queue"], [{"id": "t0", "title": "Update guide", "type": "task", "plan": "Guide"}])
        self.assertEqual(data["running"][0], {**data["queue"][0], "id": "t1", "state": "implementing",
                                             "step": "docs", "role": "docs", "model": "demo", "startedAt": at})
        self.assertEqual([a["kind"] for a in data["alerts"]], ["ci", "blocked"])
        self.assertEqual([(a["kind"], a["link"]) for a in data["waitingOnUser"]],
                         [("pr", "https://github.com/owner/alpha-app/pull/7"), ("plan", None)])
        for hidden in (self.secret, dashboard.cookie_value(self.secret), "private", self.root.name, "t5", "beta-app"):
            self.assertNotIn(hidden, body.decode())
        self.assertEqual(engine.load("proj-a"), before)
        status, _, body = raw_request(port, "GET", "/api/flow?project=mcp%3Abeta-2", headers)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "projectId": "mcp:beta-2", "queue": [], "running": [],
                                           "waitingOnUser": [], "alerts": [], "shipped": {"daily": {}, "total": 0},
                                           "lessons": {"count": 0, "latest": []}})

    def test_flow_maps_current_steps_and_keeps_the_active_model(self):
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)

        def seed(config, state):
            state["specs"] = {"Plan": {"kind": "spec", "plan": "Plan", "state": "writing", "lead": "w4"}}
            for i, role in enumerate(("implementer", "reviewer", "devops", "lead"), 1):
                worker = f"w{i}"
                state["workers"][worker] = {"state": "working", "role": role, "model": f"demo-{i}"}
                if role != "lead":
                    key = f"t{i}"
                    status = ("implementing", "reviewing", "merging")[i - 1]
                    state["tasks"][key] = {"id": key, "task": "Design", "plan": "A", "type": "ask",
                                           "state": status, role: worker, "head": "abc"}

        engine.transact("proj-a", seed, "seed")
        rows = engine.flow_status("proj-a")["running"]
        self.assertEqual([(r["step"], r["model"], r["type"]) for r in rows],
                         [("implementer", "demo-1", "ask"), ("reviewerChecks", "demo-2", "ask"),
                          ("devops", "demo-3", "ask"), ("leadNote", "demo-4", "task")])

    def test_flow_only_shows_devops_on_the_task_it_holds(self):
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)

        def seed(config, state):
            state["devops"]["A"] = {"worker": "w3", "state": "working"}
            state["workers"]["w3"] = {"state": "working", "role": "devops", "model": "demo"}
            for i, status in enumerate(("pipeline_wait", "confirmed", "ci_failed", "pipeline_wait", "merging")):
                key = f"t{i}"
                state["tasks"][key] = {"id": key, "task": key, "plan": "A", "state": status}
            state["tasks"]["t3"].update(waitingOn="t5", devops="w3")
            state["tasks"]["t4"]["devops"] = "w3"

        def models():
            return {t["id"]: t["model"] for t in engine.flow_status("proj-a")["running"]}

        engine.transact("proj-a", seed, "seed")
        self.assertEqual(models(), {"t0": None, "t1": None, "t2": None, "t3": None, "t4": "demo"})

        engine.transact("proj-a", lambda c, s: s["tasks"]["t4"].update(state="merged"), "merge")
        self.assertEqual(models(), {"t0": None, "t1": None, "t2": None, "t3": None})
        engine.transact("proj-a", lambda c, s: s["workers"]["w3"].update(job={"reported": True}), "take")
        self.assertEqual(models(), {"t0": None, "t1": None, "t2": None, "t3": None})

    def test_flow_pipeline_fix_sent_back_to_its_author_is_devops(self):
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)

        def seed(config, state):
            state["workers"]["w3"] = {"state": "working", "role": "devops", "model": "demo"}
            state["tasks"]["t1"] = {"id": "t1", "task": "Fix pipeline", "kind": "pipeline", "plan": "A",
                                    "state": "implementing", "implementer": "w3"}

        engine.transact("proj-a", seed, "seed")
        (row,) = engine.flow_status("proj-a")["running"]
        self.assertEqual((row["role"], row["step"], row["model"]), ("devops", "devops", "demo"))
        engine.transact("proj-a", lambda c, s: s["workers"]["w3"].update(job={"reported": True}), "report")
        self.assertIsNone(engine.flow_status("proj-a")["running"][0]["model"])

    def test_flow_alerts_only_for_current_ci_failures_and_tolerates_old_state(self):
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)

        def seed(config, state):
            state["specs"] = None
            state["workers"]["w1"] = {"state": "working"}
            for i, status in enumerate(("merging", "implementing", "ci_failed", "pipeline_wait", "waiting",
                                        "implementing", "merged")):
                key = f"t{i}"
                state["tasks"][key] = {"id": key, "task": key, "plan": "A", "state": status, "history": None}
            state["tasks"]["t0"].update(job="triage", merger="harness")
            state["tasks"]["t1"].update(returned="CI failed earlier", type=None, implementer="w1",
                                         history=[{}, {"to": "implementing", "note": "CI failed"}])
            state["tasks"]["t4"]["ciFailure"] = True
            state["tasks"]["t5"].update(fix={"kind": "ci"}, returned=None)
            state["tasks"]["t6"]["history"] = [{"to": "merged"}]

        engine.transact("proj-a", seed, "seed")
        data = engine.flow_status("proj-a")
        self.assertEqual([a["id"] for a in data["alerts"]], ["t2", "t3", "t4", "t5"])
        self.assertEqual(data["shipped"], {"total": 1, "daily": {}})
        row = data["running"][1]
        self.assertEqual((row["model"], row["startedAt"], row["type"]), (None, None, "task"))

    def test_flow_counts_merge_moves_in_utc_and_reads_latest_lessons(self):
        engine = flow.Flow(homes.database(self.home_a))
        self.addCleanup(engine.close)
        today = flow.datetime.now(flow.timezone.utc).date()

        def seed(config, state):
            for i, age in enumerate((0, 0, 29, 30)):
                key = f"t{i}"
                day = today - flow.timedelta(days=age)
                state["tasks"][key] = {"id": key, "state": "merged", "history": [
                    {"to": "approved", "at": flow.now()}, {"to": "merged", "at": f"{day}T12:00:00Z"}]}

        engine.transact("proj-a", seed, "seed")
        path = Path(homes.info(self.home_a)["workspace"]) / "docs" / "lessons.md"
        path.parent.mkdir()
        path.write_text("# Lessons\n- First\n  - detail\n* Second\n1. Third\n- Verify task-level picks\n", encoding="utf-8")
        data = engine.flow_status("proj-a")
        self.assertEqual(data["shipped"], {"daily": {str(today): 2, str(today - flow.timedelta(days=29)): 1},
                                           "total": 4})
        self.assertEqual(data["lessons"], {"count": 4, "latest": ["Verify task-level picks", "Third", "Second"]})
        path.write_text(f"- {self.secret}\n- {dashboard.cookie_value(self.secret)}\n- token=private\n", encoding="utf-8")
        self.assertEqual(engine.flow_status("proj-a")["lessons"]["latest"], ["[redacted]"] * 3)
        path.unlink()
        self.assertEqual(engine.flow_status("proj-a")["lessons"], {"count": 0, "latest": []})

    def test_api_state_settings_and_catalog(self):
        port = self.server.server_address[1]
        cookie = self.unlock(port)
        # GET /api/state when T3 is running.
        status, _, body = raw_request(port, "GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertTrue(data["t3Running"])
        by_id = {p["id"]: p for p in data["projects"]}
        self.assertEqual(by_id["proj-a"], {"id": "proj-a", "name": "alpha-app", "answered": True, "control": "paused"})
        self.assertEqual(by_id["mcp:beta-2"], {"id": "mcp:beta-2", "name": "beta-app", "answered": True, "control": "paused"})

        # GET /api/state when T3 is not running and one copy fails to answer.
        self.t3_up = False
        (self.home_b / "scripts" / "harness.py").write_text("import sys; sys.exit(2)\n", encoding="utf-8")
        status, _, body = raw_request(port, "GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertFalse(data["t3Running"])
        by_id = {p["id"]: p for p in data["projects"]}
        self.assertTrue(by_id["proj-a"]["answered"])
        self.assertFalse(by_id["mcp:beta-2"]["answered"])
        self.assertIsNone(by_id["mcp:beta-2"]["control"])

        # GET /api/projects/<id>/settings (valid, URL-encoded failing copy, unknown id).
        status, _, body = raw_request(port, "GET", "/api/projects/proj-a/settings", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        snap = json.loads(body)
        self.assertEqual((snap["projectId"], snap["control"]), ("proj-a", "paused"))
        self.assertIn("switches", snap)

        encoded_beta = parse.quote("mcp:beta-2", safe="")
        status, _, _ = raw_request(port, "GET", f"/api/projects/{encoded_beta}/settings", headers={"Cookie": cookie})
        self.assertEqual(status, 502)

        status, _, _ = raw_request(port, "GET", "/api/projects/does-not-exist/settings", headers={"Cookie": cookie})
        self.assertEqual(status, 404)

        # GET /api/catalog.
        status, _, body = raw_request(port, "GET", "/api/catalog", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        cat = json.loads(body)
        self.assertTrue(cat["known"])
        self.assertEqual(cat["models"][0]["model"], "claude-opus-4")

    def test_apply_across_two_projects_with_one_failing_unknown_id_and_wakes(self):
        port = self.server.server_address[1]
        cookie = self.unlock(port)
        hdrs = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}",
                "Cookie": cookie, "Content-Type": "application/json"}

        # Dry run reports wake=True but sends no wake and leaves state unchanged.
        status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
            "dryRun": True,
            "requests": [
                {"projectId": "proj-a", "changes": [{"op": "control", "action": "activate"}]},
                {"projectId": "unknown-proj", "changes": [{"op": "quiet", "minutes": 20}]},
            ],
        }))
        self.assertEqual(status, 200)
        res = json.loads(body)
        self.assertTrue(res["dryRun"])
        self.assertEqual(self.wakes, [], "dryRun sends no wake")
        self.assertTrue(res["results"][0]["ok"])
        self.assertTrue(res["results"][0]["wake"])
        self.assertFalse(res["results"][1]["ok"])
        self.assertIn("Unknown project", res["results"][1]["error"])

        # Real apply across two projects + unknown: one project has a failing change, the other succeeds and wakes.
        status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
            "dryRun": False,
            "requests": [
                {"projectId": "proj-a", "changes": [{"op": "quiet", "minutes": 40},
                                                    {"op": "control", "action": "activate"}]},
                {"projectId": "mcp:beta-2", "changes": [{"op": "quiet", "minutes": 0}]},  # Invalid minutes.
                {"projectId": "ghost", "changes": [{"op": "quiet", "minutes": 20}]},
            ],
        }))
        self.assertEqual(status, 200)
        entries = json.loads(body)["results"]
        self.assertEqual(len(entries), 3)
        self.assertTrue(entries[0]["ok"])
        self.assertTrue(entries[0]["wake"])
        self.assertTrue(entries[0]["woken"])
        self.assertFalse(entries[1]["ok"])
        self.assertFalse(entries[1]["results"][0]["ok"])
        self.assertFalse(entries[2]["ok"])
        self.assertIn("Unknown project", entries[2]["error"])
        # Wake was sent to proj-a's orchestrator worded like the watcher's wakes.
        ((thread_id, text),) = self.wakes
        self.assertEqual(thread_id, "orch-a")
        self.assertIn("use t3 workflow", text)
        self.assertIn('{"op":"next"}', text)

        # A failing wake is reported in the project's entry and to health, and does NOT undo the change.
        self.wake_error = OSError("T3 CLI unreachable")
        for _ in range(3):
            status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
                "dryRun": False,
                "requests": [{"projectId": "mcp:beta-2", "changes": [{"op": "control", "action": "activate"}]}],
            }))
            self.assertEqual(status, 200)
            entry = json.loads(body)["results"][0]
            self.assertTrue(entry["ok"], "change itself succeeded")
            self.assertTrue(entry["wake"])
            self.assertFalse(entry["woken"])
            self.assertIn("T3 CLI unreachable", entry["wakeError"])
            # Reset to paused before next iteration so activate triggers wake again, after checking it stayed active.
            snap = json.loads(raw_request(port, "GET", f"/api/projects/{parse.quote('mcp:beta-2', safe='')}/settings",
                                          headers={"Cookie": cookie})[2])
            self.assertEqual(snap["control"], "active", "a failed wake does not undo the change")
            raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
                "dryRun": False,
                "requests": [{"projectId": "mcp:beta-2", "changes": [{"op": "control", "action": "pause"}]}],
            }))
        (problem,) = health.problems(self.state)
        self.assertEqual(problem["part"], "dashboard")
        self.assertEqual(problem["failures"], 3)
        self.assertIn("T3 CLI unreachable", problem["lastError"])
        # Even if a wake error somehow embeds the secret, it is scrubbed from the response, log and health file.
        self.wake_error = OSError(f"boom {self.secret}")
        status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
            "dryRun": False,
            "requests": [{"projectId": "mcp:beta-2", "changes": [{"op": "control", "action": "activate"}]}],
        }))
        self.assertEqual(status, 200)
        self.assertNotIn(self.secret, body.decode("utf-8"))
        self.assertNotIn(self.secret, (self.state / "health" / "dashboard.json").read_text(encoding="utf-8"))
        self.assertNotIn(self.secret, (self.state / dashboard.LOG_FILE).read_text(encoding="utf-8"))

    def test_api_answers_carry_the_page_files_build_and_a_restart_with_new_files_changes_it(self):
        import dashboard_http
        port = self.server.server_address[1]
        build = dashboard_http.static_build(self.static)
        self.assertRegex(build, r"^[0-9a-f]{16}$")
        _, headers, _ = raw_request(port, "GET", "/api/state")
        self.assertEqual(headers.get("X-Dashboard-Build"), build, "sent even before the browser is unlocked")
        (self.static / "app.js").write_text("console.log('new');\n")
        self.assertNotEqual(dashboard_http.static_build(self.static), build)
        self.assertEqual(self.start_server().build, dashboard_http.static_build(self.static))

    def test_static_files_content_types_no_directory_listing_and_no_path_escaping(self):
        port = self.server.server_address[1]
        expected_csp = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        # Static files and path-escape guards work without a cookie, and every answer sends CSP.
        for path, ctype, snippet in (
            ("/", "text/html", b"Dashboard Home"),
            ("/app.js", "application/javascript", b"console.log"),
            ("/style.css", "text/css", b"color: #111"),
            ("/sub/icon.svg", "image/svg+xml", b"<svg>"),
        ):
            status, headers, body = raw_request(port, "GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(ctype, headers["Content-Type"], path)
            self.assertEqual(headers.get("Content-Security-Policy"), expected_csp, path)
            self.assertIn(snippet, body, path)
        # No directory listing.
        status, headers, _ = raw_request(port, "GET", "/sub")
        self.assertEqual(status, 404)
        self.assertEqual(headers.get("Content-Security-Policy"), expected_csp)
        status, _, _ = raw_request(port, "GET", "/sub/")
        self.assertEqual(status, 404)
        # Path escaping attempts are refused (even without a cookie).
        for escape in ("/../outside.txt", "/%2e%2e/outside.txt", "/sub/../../outside.txt", "/..\\outside.txt"):
            status, headers, body = raw_request(port, "GET", escape)
            self.assertEqual(status, 403, escape)
            self.assertEqual(headers.get("Content-Security-Policy"), expected_csp, escape)
            self.assertNotIn(b"top secret", body, escape)
        # Wrong Host on static path is still refused with 403 and CSP.
        status, headers, _ = raw_request(port, "GET", "/", headers={"Host": f"evil.example:{port}"})
        self.assertEqual(status, 403)
        self.assertEqual(headers.get("Content-Security-Policy"), expected_csp)

    def test_apply_all_projects_fans_out_writes_model_defaults_and_seeds_new_project(self):
        caches = self.root / "t3" / "caches"
        caches.mkdir(parents=True, exist_ok=True)
        efforts = [{"id": e, "label": e.title()} for e in ("low", "medium", "high", "xhigh", "max")]
        (caches / "claudeAgent.json").write_text(json.dumps({
            "enabled": True, "installed": True, "status": "ready", "auth": {"status": "authenticated"},
            "models": [
                {"slug": "claude-opus-5-5", "capabilities": {"optionDescriptors": [{"id": "effort", "options": efforts}]}},
                {"slug": "claude-sonnet-5-5", "capabilities": {"optionDescriptors": [{"id": "effort", "options": efforts}]}},
            ],
        }), encoding="utf-8")

        port = self.server.server_address[1]
        cookie = self.unlock(port)
        hdrs = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}",
                "Cookie": cookie, "Content-Type": "application/json"}

        # Dry run fans out to every bound project without saving, waking, or writing model-defaults.json.
        req_body = {
            "dryRun": True,
            "requests": [
                {"projectId": "proj-a", "changes": [{"op": "quiet", "minutes": 45}]},
                {"allProjects": True, "changes": [
                    {"op": "pick", "role": "reviewer", "model": "claude-sonnet-5-5", "effort": "high"},
                    {"op": "pick", "role": "orchestrator", "model": "claude-opus-5-5", "effort": "xhigh"},
                ]},
            ],
        }
        status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps(req_body))
        self.assertEqual(status, 200)
        dry = json.loads(body)
        self.assertTrue(dry["dryRun"])
        dry_by_id = {e["projectId"]: e for e in dry["results"]}
        self.assertEqual(set(dry_by_id.keys()), {"proj-a", "mcp:beta-2"})
        self.assertEqual(len(dry_by_id["proj-a"]["results"]), 3)
        self.assertEqual(len(dry_by_id["mcp:beta-2"]["results"]), 2)
        self.assertTrue(all(e["ok"] for e in dry["results"]))
        self.assertEqual(self.wakes, [])
        self.assertFalse((self.state / dashboard.MODEL_DEFAULTS_FILE).exists())

        # Real apply updates every bound project through its own copy, wakes orchestrators, and writes model-defaults.json.
        req_body["dryRun"] = False
        status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps(req_body))
        self.assertEqual(status, 200)
        applied = json.loads(body)
        self.assertNotIn("settledPick", body.decode("utf-8"))
        app_by_id = {e["projectId"]: e for e in applied["results"]}
        self.assertTrue(app_by_id["proj-a"]["ok"])
        self.assertTrue(app_by_id["mcp:beta-2"]["ok"])
        self.assertTrue(app_by_id["proj-a"]["woken"])
        self.assertTrue(app_by_id["mcp:beta-2"]["woken"])
        self.assertEqual({t for t, _ in self.wakes}, {"orch-a", "orch-b"})

        # Both existing projects now reflect the picks.
        for pid in ("proj-a", "mcp:beta-2"):
            encoded = parse.quote(pid, safe="")
            snap = json.loads(raw_request(port, "GET", f"/api/projects/{encoded}/settings", headers={"Cookie": cookie})[2])
            self.assertEqual(snap["models"]["reviewer"]["model"], "claude-sonnet-5-5")
            self.assertEqual(snap["models"]["reviewer"]["effort"], "high")
            self.assertEqual(snap["models"]["orchestrator"]["model"], "claude-opus-5-5")
            self.assertEqual(snap["models"]["orchestrator"]["effort"], "xhigh")

        defaults = dashboard.read_model_defaults(self.state)
        self.assertEqual(defaults["reviewer"]["model"], "claude-sonnet-5-5")
        self.assertEqual(defaults["orchestrator"]["model"], "claude-opus-5-5")
        self.assertEqual(defaults["orchestrator"]["effort"], "xhigh")

        # A brand-new project bound later via its own copy starts seeded with model-defaults.json.
        ws_c = self.root / "work" / "gamma-app"
        (ws_c / ".git").mkdir(parents=True)
        home_c = homes.create("proj-c", ws_c, self.homes, CODE, self.shared)
        init_c = homes.run(home_c, [], stdin_text=json.dumps({
            "op": "init", "projectId": "proj-c", "threadId": "orch-c", "workspace": str(ws_c),
            "repo": "owner/gamma-app", "requiredChecks": ["acceptance"], "noChecksReason": "Test", "docs": False,
        }))
        self.assertTrue(init_c["ok"], init_c)
        snap_c = json.loads(raw_request(port, "GET", "/api/projects/proj-c/settings", headers={"Cookie": cookie})[2])
        self.assertEqual(snap_c["models"]["reviewer"]["model"], "claude-sonnet-5-5")
        self.assertEqual(snap_c["models"]["orchestrator"]["model"], "claude-opus-5-5")
        next_c = homes.run(home_c, [], stdin_text=json.dumps({"op": "next", "projectId": "proj-c", "threadId": "orch-c"}))
        self.assertEqual([c["tool"] for c in next_c["calls"]], ["t3_thread_configure"])

        # Clearing orchestrator with allProjects clears every project, sends no wake, and removes it from model-defaults.json.
        self.wakes.clear()
        status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
            "dryRun": False,
            "requests": [{"allProjects": True, "changes": [{"op": "pick", "role": "orchestrator", "model": "default"}]}],
        }))
        self.assertEqual(status, 200)
        cleared = json.loads(body)
        self.assertEqual(len(cleared["results"]), 3)
        self.assertTrue(all(e["ok"] and not e["wake"] for e in cleared["results"]))
        self.assertEqual(self.wakes, [])
        defaults_after = dashboard.read_model_defaults(self.state)
        self.assertNotIn("orchestrator", defaults_after)
        self.assertIn("reviewer", defaults_after)

    def test_dashboard_dry_run_and_save_report_restarting_workers_and_wake_orchestrator(self):
        caches = self.root / "t3" / "caches"
        caches.mkdir(parents=True, exist_ok=True)
        efforts = [{"id": e, "label": e.title()} for e in ("low", "medium", "high", "xhigh", "max")]
        (caches / "claudeAgent.json").write_text(json.dumps({
            "enabled": True, "installed": True, "status": "ready", "auth": {"status": "authenticated"},
            "models": [
                {"slug": "claude-opus-5-5", "capabilities": {"optionDescriptors": [{"id": "effort", "options": efforts}]}},
                {"slug": "claude-sonnet-5-5", "capabilities": {"optionDescriptors": [{"id": "effort", "options": efforts}]}},
            ],
        }), encoding="utf-8")

        # Activate proj-a, queue a task, and mark its implementer working (proj-b stays paused).
        for req in (
            {"op": "control", "action": "activate", "authorization": "Go.", "projectId": "proj-a", "threadId": "orch-a"},
            {"op": "queue_set", "projectId": "proj-a", "threadId": "orch-a",
             "plans": [{"plan": "M1", "owns": ["src/"], "dependsOn": [], "tasks": [{"task": "Build widget"}]}]},
        ):
            self.assertTrue(homes.run(self.home_a, [], stdin_text=json.dumps(req))["ok"])
        (call,) = homes.run(self.home_a, [], stdin_text=json.dumps({"op": "next", "projectId": "proj-a", "threadId": "orch-a"}))["calls"]
        self.assertTrue(homes.run(self.home_a, [], stdin_text=json.dumps({
            "op": "done", "projectId": "proj-a", "threadId": "orch-a",
            "results": [{"call": call["call"], "taskId": "run-1", "childThreadId": "child-1"}],
        }))["ok"])

        port = self.server.server_address[1]
        cookie = self.unlock(port)
        hdrs = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}",
                "Cookie": cookie, "Content-Type": "application/json"}

        # Dry run via allProjects reports 1 restarting worker on active proj-a and 0 on paused mcp:beta-2, without waking.
        status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
            "dryRun": True,
            "requests": [{"allProjects": True, "changes": [
                {"op": "pick", "role": "implementer", "model": "claude-sonnet-5-5", "effort": "high"},
            ]}],
        }))
        self.assertEqual(status, 200)
        dry = {e["projectId"]: e for e in json.loads(body)["results"]}
        self.assertTrue(dry["proj-a"]["ok"])
        self.assertTrue(dry["proj-a"]["wake"])
        self.assertEqual(len(dry["proj-a"]["results"][0]["restarting"]), 1)
        self.assertEqual(dry["proj-a"]["results"][0]["restarting"][0]["newModel"], "claude-sonnet-5-5")
        self.assertEqual(dry["mcp:beta-2"]["results"][0]["restarting"], [])
        self.assertFalse(dry["mcp:beta-2"]["wake"])
        self.assertEqual(self.wakes, [], "dryRun never wakes")

        # Real save queues the save message on proj-a and wakes orch-a (not orch-b).
        status, _, body = raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
            "dryRun": False,
            "requests": [{"allProjects": True, "changes": [
                {"op": "pick", "role": "implementer", "model": "claude-sonnet-5-5", "effort": "high"},
            ]}],
        }))
        self.assertEqual(status, 200)
        applied = {e["projectId"]: e for e in json.loads(body)["results"]}
        self.assertTrue(applied["proj-a"]["woken"])
        self.assertEqual([t for t, _ in self.wakes], ["orch-a"])
        nxt = homes.run(self.home_a, [], stdin_text=json.dumps({"op": "next", "projectId": "proj-a", "threadId": "orch-a"}))
        self.assertEqual([(c["tool"], c["arguments"]["mode"]) for c in nxt["calls"]], [("t3_thread_send", "restart")])


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        self.homes = self.state / "homes"
        self.static = Path(self.tmp.name) / "dashboard"
        self.static.mkdir()
        (self.static / "index.html").write_text("ok", encoding="utf-8")

    def test_port_fallback_picks_a_free_port_and_reuses_it_on_restart(self):
        # Occupy an ephemeral port and configure it as the saved/default port.
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        taken_port = blocker.getsockname()[1]
        secret = dashboard.ensure_state(self.state, default_port=taken_port)["key"]

        srv = dashboard.create_server(state_dir=self.state, homes_root=self.homes, static_dir=self.static,
                                      default_port=taken_port)
        chosen = srv.server_address[1]
        self.assertNotEqual(chosen, taken_port)
        self.assertEqual(dashboard.read_state(self.state), {"key": secret, "port": chosen})
        srv.server_close()

        # On restart, the server reuses the saved port.
        srv2 = dashboard.create_server(state_dir=self.state, homes_root=self.homes, static_dir=self.static,
                                       default_port=taken_port)
        try:
            self.assertEqual(srv2.server_address[1], chosen)
        finally:
            srv2.server_close()

    def test_a_second_server_exits_immediately_when_lock_is_held(self):
        lock = watcher.hold(self.state, dashboard.LOCK)
        self.addCleanup(lock.close)
        self.assertTrue(dashboard.running(self.state))
        with patch.object(dashboard, "create_server") as create:
            self.assertEqual(dashboard.serve(state_dir=self.state, homes_root=self.homes, static_dir=self.static), 0)
        create.assert_not_called()

    def test_the_server_ends_by_itself_when_its_code_changes(self):
        versions = iter(["v1", "v1", "v2"])

        def next_version():
            return next(versions, "v2")

        rc = dashboard.serve(state_dir=self.state, homes_root=self.homes, static_dir=self.static,
                             port=0, check_interval=0.05, version_fn=next_version)
        self.assertEqual(rc, 0)
        self.assertFalse(dashboard.running(self.state), "lock released on exit")
        self.assertFalse((self.state / dashboard.PID_FILE).exists(), "pid file cleaned up")
        self.assertIn("code changed", (self.state / dashboard.LOG_FILE).read_text(encoding="utf-8"))

    def test_stop_terminates_a_running_server_process_and_releases_its_lock(self):
        # Run a real short-lived child dashboard server bound to an ephemeral port in the temp state folder.
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import dashboard; "
            "sys.exit(dashboard.serve(state_dir=sys.argv[2], homes_root=sys.argv[3], static_dir=sys.argv[4], port=0, check_interval=5))"
        )
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(CODE / "scripts"), str(self.state), str(self.homes), str(self.static)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (dashboard.running(self.state) and (self.state / dashboard.PID_FILE).exists()):
            time.sleep(0.05)
        self.assertTrue(dashboard.running(self.state))
        self.assertTrue(dashboard.stop(self.state, timeout=5.0))
        proc.wait(timeout=5)
        self.assertFalse(dashboard.running(self.state))


if __name__ == "__main__":
    unittest.main()
