"""The dashboard's HTTP server and its request handler; dashboard.py starts it and holds everything else.

Kept apart from dashboard.py because the hooks import that file on every tool call, and http.server is slow to import.
"""
from concurrent.futures import ThreadPoolExecutor
from http import cookies
import hashlib
import http.server
import json
import mimetypes
import os
from pathlib import Path
import threading
import time
from urllib import parse

import dashboard
import health
import homes

FLOW_WATCH_SECONDS = 0.25  # How often an open Flow stream looks at its project's database.
FLOW_PING_SECONDS = 15  # A quiet stream sends a comment now and then, so it ends soon after its page closes.


def static_build(folder):
    """A short id of the page's own files, so an open page can tell that the server now serves new ones."""
    digest = hashlib.sha256()
    try:
        for path in sorted(p for p in Path(folder).rglob("*") if p.is_file()):
            digest.update(path.relative_to(folder).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    except OSError:
        return ""
    return digest.hexdigest()[:16]


def database_stamp(home):
    """The size and time of the project's database and its write-ahead log: they change with every write."""
    db = homes.database(home)
    stamps = []
    for path in (db, db.with_name(db.name + "-wal")):
        try:
            stat = path.stat()
            stamps.append(f"{stat.st_mtime_ns}.{stat.st_size}")
        except OSError:
            stamps.append("-")
    return ":".join(stamps)


class DashboardServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # Windows SO_REUSEADDR allows two servers on one port.
    daemon_threads = True

    def __init__(self, server_address, state_dir, homes_root, static_dir, secret,
                 t3_running_fn=None, send_wake_fn=None, catalog_fn=None, call_copy_fn=None):
        self.state_dir = Path(state_dir)
        self.homes_root = Path(homes_root)
        self.static_dir = Path(static_dir)
        self.build = static_build(self.static_dir)  # The server restarts when its code changes.
        self.secret = secret
        self.expected_cookie = dashboard.cookie_value(secret)
        self.used_tickets = {}  # Each opening ticket's stamp and when it was used: a ticket works once.
        self.tickets_lock = threading.Lock()
        self.defaults_lock = threading.Lock()
        self.t3_running_fn = t3_running_fn or dashboard._default_t3_running
        self.send_wake_fn = send_wake_fn or dashboard._default_send_wake
        self.catalog_fn = catalog_fn or dashboard._default_catalog
        self.call_copy_fn = call_copy_fn or dashboard._default_call_copy
        self.closing = threading.Event()  # Ends the open Flow streams.
        super().__init__(server_address, DashboardHandler)

    def shutdown(self):
        self.closing.set()
        super().shutdown()

    def server_close(self):
        self.closing.set()
        super().server_close()


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        """Never log request lines: /unlock carries a ticket in its query string."""

    def log_error(self, format, *args):
        """Never log raw errors to stderr without scrubbing."""

    def _port(self):
        return self.server.server_address[1]

    def _is_api(self, path):
        return path == "/api" or path.startswith("/api/")

    def _send_bytes(self, status, body, content_type, extra_headers=None, no_store=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", dashboard.CSP)
        if no_store:
            self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or ()):
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", no_store=True,
                         extra_headers=[("X-Dashboard-Build", self.server.build)])

    def _check_host(self, path):
        port = self._port()
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            if self._is_api(path):
                self._send_json(403, {"ok": False, "error": "Invalid Host header"})
            else:
                self._send_bytes(403, b"Invalid Host header\n", "text/plain; charset=utf-8", no_store=True)
            return None
        return host

    def _check_origin(self, host):
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin != f"http://{host}":
            self._send_json(403, {"ok": False, "error": "Invalid Origin header"})
            return False
        return True

    def _has_valid_cookie(self):
        raw = self.headers.get("Cookie")
        if not raw:
            return False
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw)
        except cookies.CookieError:
            return False
        morsel = jar.get(dashboard.COOKIE_NAME)
        return bool(morsel and dashboard.same(morsel.value, self.server.expected_cookie))

    def _read_json_body(self):
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(415, {"ok": False, "error": "Content-Type must be application/json"})
            return None
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            self._send_json(400, {"ok": False, "error": "Content-Length is required"})
            return None
        if length < 0:
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
            return None
        if length > dashboard.MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": "Request body is too large"})
            return None
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"ok": False, "error": "Request body must be valid JSON"})
            return None
        if not isinstance(body, dict):
            self._send_json(400, {"ok": False, "error": "Request body must be a JSON object"})
            return None
        return body

    def _handle_unlock(self, query):
        params = parse.parse_qs(query, keep_blank_values=True)
        stamp = dashboard.ticket_stamp(self.server.secret, params.get("ticket", [None])[0])
        if stamp and self._use_ticket(stamp):
            cookie = (f"{dashboard.COOKIE_NAME}={self.server.expected_cookie}; HttpOnly; SameSite=Strict; "
                      f"Path=/; Max-Age={dashboard.COOKIE_MAX_AGE}")
            self._send_bytes(303, b"", "text/plain; charset=utf-8",
                             extra_headers=[("Location", "/"), ("Set-Cookie", cookie),
                                            ("Referrer-Policy", "no-referrer")],
                             no_store=True)
            return
        # A ticket that is wrong, old or used sets nothing and goes to the page, which works when this browser is
        # unlocked already (an old address from its history) and else says, in the user's language, how to open it.
        self._send_bytes(303, b"", "text/plain; charset=utf-8", extra_headers=[("Location", "/")], no_store=True)

    def _use_ticket(self, stamp):
        """True the first time a ticket is used. Used ones are kept only as long as a ticket could still work."""
        now = time.time()
        with self.server.tickets_lock:
            used = self.server.used_tickets
            for old in [s for s, at in used.items() if now - at > 2 * dashboard.TICKET_SECONDS]:
                del used[old]
            if stamp in used:
                return False
            used[stamp] = now
            return True

    def _handle_state(self):
        is_running = bool(self.server.t3_running_fn())
        listing = list(homes.listing(self.server.homes_root))

        def ask(entry):
            return self.server.call_copy_fn(entry[0], {"key": self.server.secret, "do": "settings",
                                                       "projectId": entry[1]["project"]})

        if listing:  # Each answer starts a Python process in that project's own copy; together, not one by one.
            with ThreadPoolExecutor(max_workers=min(8, len(listing))) as pool:
                answers = list(pool.map(ask, listing))
        else:
            answers = []
        projects = []
        for (home, data), res in zip(listing, answers):
            project_id = data["project"]
            name = Path(data["workspace"]).name
            if isinstance(res, dict) and res.get("ok"):
                projects.append({"id": project_id, "name": name, "answered": True, "control": res.get("control")})
            else:
                error = dashboard.sanitize(res.get("error") if isinstance(res, dict) else "No answer", self.server.secret)
                projects.append({"id": project_id, "name": name, "answered": False, "control": None,
                                 "error": error or "The project's own workflow did not answer"})
        self._send_json(200, {"ok": True, "t3Running": is_running, "projects": projects})

    def _handle_project_settings(self, project_id):
        home = homes.for_project(project_id, self.server.homes_root)
        if not home:
            self._send_json(404, {"ok": False, "error": f"Unknown project: {project_id}"})
            return
        res = self.server.call_copy_fn(home, {"key": self.server.secret, "do": "settings", "projectId": project_id})
        if isinstance(res, dict) and res.get("ok"):
            self._send_json(200, res)
            return
        error = dashboard.sanitize(res.get("error") if isinstance(res, dict) else "No answer", self.server.secret)
        self._send_json(502, {"ok": False, "error": error or "The project's own workflow did not answer"})

    def _flow_home(self, query):
        """The one asked project's id and home, or (None, None) once an error is sent."""
        ids = parse.parse_qs(query, keep_blank_values=True).get("project", [])
        if len(ids) != 1 or not ids[0].strip():
            self._send_json(400, {"ok": False, "error": "Specify one project"})
            return None, None
        home = homes.for_project(ids[0], self.server.homes_root)
        if not home:
            self._send_json(404, {"ok": False, "error": "Unknown project"})
            return None, None
        return ids[0], home

    def _handle_flow_events(self, query):
        """An event stream that pushes the page's build id when it opens and after each change to the project's database.

        The project's own workflow writes the database from other processes, so the stream watches the file's size and
        time, which costs no read of the database.
        """
        _, home = self._flow_home(query)
        if not home:
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.close_connection = True
        event = f"data: {self.server.build}\n\n".encode()
        sent, last = None, 0.0
        try:
            while True:
                stamp, now = database_stamp(home), time.monotonic()
                if stamp != sent:
                    self.wfile.write(event)
                    sent, last = stamp, now
                elif now - last >= FLOW_PING_SECONDS:
                    self.wfile.write(b": ping\n\n")
                    last = now
                self.wfile.flush()
                if self.server.closing.wait(FLOW_WATCH_SECONDS):
                    return
        except OSError:  # The page closed or moved on.
            return

    def _handle_flow(self, query):
        project, home = self._flow_home(query)
        if not home:
            return
        result = self.server.call_copy_fn(home, {"key": self.server.secret, "do": "flow", "projectId": project})
        # A failed or older copy can include command lines and paths in its error.
        if not isinstance(result, dict) or not result.get("ok") or result.get("projectId") != project:
            self._send_json(502, {"ok": False, "error": "Project flow is unavailable"})
            return
        self._send_json(200, result)

    def _handle_catalog(self):
        data = self.server.catalog_fn()
        self._send_json(200, {"ok": True, **data})

    @staticmethod
    def _merge_default_pick(current, change, settled):
        """Merge one succeeded all-projects pick into the shared model-defaults.json entry for its role."""
        clear = (None, "", "default")
        role = change.get("role")
        settled = settled if isinstance(settled, dict) else {}
        if role == "orchestrator":
            return dict(settled) if settled.get("model") else {}
        out = dict(current or {})
        if "model" in change:
            for key in ("model", "provider", "thinking", "efforts"):
                out.pop(key, None)
            if change["model"] not in clear and settled.get("model"):
                for key in ("model", "provider", "thinking", "efforts"):
                    if key in settled:
                        out[key] = settled[key]
        if "effort" in change:
            out.pop("effort", None)
            if change["effort"] not in clear and settled.get("effort"):
                out["effort"] = settled["effort"]
        if "efforts" in change and role == "implementer" and isinstance(change["efforts"], dict):
            pair = dict(out.get("pairEfforts") or {})
            settled_pair = settled.get("pairEfforts") if isinstance(settled.get("pairEfforts"), dict) else {}
            for model, val in change["efforts"].items():
                if val in clear:
                    pair.pop(model, None)
                elif model in settled_pair:
                    pair[model] = settled_pair[model]
            if pair:
                out["pairEfforts"] = pair
            else:
                out.pop("pairEfforts", None)
        return out

    def _handle_apply(self, body):
        requests_list = body.get("requests")
        if not isinstance(requests_list, list):
            self._send_json(400, {"ok": False, "error": "requests must be a list"})
            return
        dry_run = body.get("dryRun", False)
        if not isinstance(dry_run, bool):
            self._send_json(400, {"ok": False, "error": "dryRun is true or false"})
            return
        # Collect explicit per-project requests and any allProjects fan-out changes.
        plan = []  # ("error", entry) or ("project", project_id)
        by_project = {}  # project_id -> {"home": Path, "changes": list, "all_map": [(change_idx, all_idx)]}
        all_changes = []
        for item in requests_list:
            if not isinstance(item, dict):
                plan.append(("error", {"projectId": None, "ok": False, "error": "Each request must be an object"}))
                continue
            if item.get("allProjects") is True:
                changes = item.get("changes")
                if not isinstance(changes, list):
                    plan.append(("error", {"projectId": None, "ok": False, "error": "changes must be a list"}))
                    continue
                all_changes.extend(changes)
                continue
            project_id = item.get("projectId")
            if not isinstance(project_id, str) or not project_id.strip():
                plan.append(("error", {"projectId": project_id if isinstance(project_id, str) else None,
                                       "ok": False, "error": "projectId is required"}))
                continue
            home = homes.for_project(project_id, self.server.homes_root)
            if not home:
                plan.append(("error", {"projectId": project_id, "ok": False, "error": f"Unknown project: {project_id}"}))
                continue
            changes = item.get("changes")
            if not isinstance(changes, list):
                plan.append(("error", {"projectId": project_id, "ok": False, "error": "changes must be a list"}))
                continue
            if project_id not in by_project:
                by_project[project_id] = {"home": home, "changes": [], "all_map": []}
                plan.append(("project", project_id))
            by_project[project_id]["changes"].extend(changes)

        if all_changes:
            for home, data in homes.listing(self.server.homes_root):
                project_id = data["project"]
                if project_id not in by_project:
                    by_project[project_id] = {"home": home, "changes": [], "all_map": []}
                    plan.append(("project", project_id))
                slot = by_project[project_id]
                start = len(slot["changes"])
                slot["changes"].extend(all_changes)
                for offset in range(len(all_changes)):
                    slot["all_map"].append((start + offset, offset))

        settled_all = {}  # all_idx -> settledPick from the first project where it succeeded
        entries = []
        for kind, target in plan:
            if kind == "error":
                entries.append(target)
                continue
            project_id = target
            slot = by_project[project_id]
            payload = {"key": self.server.secret, "do": "apply", "projectId": project_id,
                       "changes": slot["changes"], "dryRun": dry_run}
            res = self.server.call_copy_fn(slot["home"], payload)
            if not isinstance(res, dict) or not res.get("ok"):
                error = dashboard.sanitize(res.get("error") if isinstance(res, dict) else "No answer", self.server.secret)
                entries.append({"projectId": project_id, "ok": False,
                                "error": error or "The project's own workflow failed"})
                continue
            raw_per_change = res.get("results") if isinstance(res.get("results"), list) else []
            all_index_for = dict(slot["all_map"])
            per_change = []
            for idx, r in enumerate(raw_per_change):
                if isinstance(r, dict):
                    clean = dict(r)
                    settled = clean.pop("settledPick", None)
                    if (not dry_run and clean.get("ok") and isinstance(settled, dict) and idx in all_index_for
                            and all_index_for[idx] not in settled_all):
                        settled_all[all_index_for[idx]] = settled
                    per_change.append(clean)
                else:
                    per_change.append(r)
            wake = bool(res.get("wake"))
            entry = {
                "projectId": project_id,
                "ok": all(isinstance(r, dict) and r.get("ok") for r in per_change),
                "results": per_change,
                "wake": wake,
            }
            if wake and not dry_run:
                orchestrator = res.get("orchestrator")
                try:
                    if not isinstance(orchestrator, str) or not orchestrator.strip():
                        raise ValueError("Project has no orchestrator thread")
                    self.server.send_wake_fn(orchestrator, dashboard.WAKE_MESSAGE)
                    entry["woken"] = True
                    health.ok(self.server.state_dir, dashboard.HEALTH_PART)
                except Exception as error:  # noqa: BLE001 - a failed wake never undoes the change
                    detail = dashboard.sanitize(f"{type(error).__name__}: {error}", self.server.secret)
                    entry["woken"] = False
                    entry["wakeError"] = detail
                    health.failed(self.server.state_dir, dashboard.HEALTH_PART, f"wake {project_id}: {detail}")
                    dashboard.log(self.server.state_dir, f"wake failed for {project_id}: {detail}", self.server.secret)
            entries.append(entry)

        if not dry_run and settled_all:
            with self.server.defaults_lock:
                defaults = dashboard.read_model_defaults(self.server.state_dir)
                changed_defaults = False
                for all_idx, change in enumerate(all_changes):
                    if (all_idx in settled_all and isinstance(change, dict) and change.get("op") == "pick"
                            and change.get("task") is None and isinstance(change.get("role"), str)):
                        role = change["role"]
                        merged = self._merge_default_pick(defaults.get(role), change, settled_all[all_idx])
                        if merged:
                            defaults[role] = merged
                        else:
                            defaults.pop(role, None)
                        changed_defaults = True
                if changed_defaults:
                    dashboard.write_model_defaults(defaults, self.server.state_dir)

        self._send_json(200, {"ok": True, "dryRun": dry_run, "results": entries})

    def _serve_static(self, path):
        raw_rel = parse.unquote(path)
        if "\x00" in raw_rel or "\\" in raw_rel:
            self._send_bytes(403, b"Forbidden\n", "text/plain; charset=utf-8", no_store=True)
            return
        segments = raw_rel.split("/")
        if any(seg == ".." for seg in segments):
            self._send_bytes(403, b"Forbidden\n", "text/plain; charset=utf-8", no_store=True)
            return
        rel = raw_rel.lstrip("/") or "index.html"
        root = self.server.static_dir.resolve()
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root):
            self._send_bytes(403, b"Forbidden\n", "text/plain; charset=utf-8", no_store=True)
            return
        if candidate == root or not candidate.is_file():
            self._send_bytes(404, b"Not found\n", "text/plain; charset=utf-8", no_store=True)
            return
        ctype = dashboard.CONTENT_TYPES.get(candidate.suffix.lower()) or mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        self._send_bytes(200, candidate.read_bytes(), ctype, no_store=True)  # A new version's pages show at once.

    def do_GET(self):
        parts = parse.urlsplit(self.path)
        path = parts.path
        if not self._check_host(path):
            return
        if path == "/unlock":
            self._handle_unlock(parts.query)
            return
        try:
            if self._is_api(path):
                if not self._has_valid_cookie():
                    self._send_json(403, {"ok": False, "error": "This browser is not unlocked yet. Open the dashboard by running t3-workflow dashboard."})
                    return
                if path == "/api/state":
                    self._handle_state()
                elif path == "/api/flow":
                    self._handle_flow(parts.query)
                elif path == "/api/flow/events":
                    self._handle_flow_events(parts.query)
                elif path == "/api/catalog":
                    self._handle_catalog()
                elif path.startswith("/api/projects/") and path.endswith("/settings"):
                    raw_id = path[len("/api/projects/"):-len("/settings")]
                    if raw_id and "/" not in raw_id:
                        self._handle_project_settings(parse.unquote(raw_id))
                    else:
                        self._send_json(404, {"ok": False, "error": "Not found"})
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})
            else:
                self._serve_static(path)
        except Exception as error:  # noqa: BLE001 - report server error to health without leaking secret
            detail = dashboard.sanitize(f"{type(error).__name__}: {error}", self.server.secret)
            health.failed(self.server.state_dir, dashboard.HEALTH_PART, detail)
            dashboard.log(self.server.state_dir, f"request error: {detail}", self.server.secret)
            if self._is_api(path):
                self._send_json(500, {"ok": False, "error": "Project flow is unavailable" if path == "/api/flow" else detail})
            else:
                self._send_bytes(500, b"Internal server error\n", "text/plain; charset=utf-8", no_store=True)

    def do_POST(self):
        path = parse.urlsplit(self.path).path
        host = self._check_host(path)
        if not host:
            return
        if not self._check_origin(host):
            return
        if not self._has_valid_cookie():
            self._send_json(403, {"ok": False, "error": "This browser is not unlocked yet. Open the dashboard by running t3-workflow dashboard."})
            return
        body = self._read_json_body()
        if body is None:
            return
        try:
            if path == "/api/apply":
                self._handle_apply(body)
            else:
                self._send_json(404, {"ok": False, "error": "Not found"})
        except Exception as error:  # noqa: BLE001 - report server error to health without leaking secret
            detail = dashboard.sanitize(f"{type(error).__name__}: {error}", self.server.secret)
            health.failed(self.server.state_dir, dashboard.HEALTH_PART, detail)
            dashboard.log(self.server.state_dir, f"request error: {detail}", self.server.secret)
            self._send_json(500, {"ok": False, "error": detail})

    def _method_not_allowed(self):
        path = parse.urlsplit(self.path).path
        if not self._check_host(path):
            return
        if self._is_api(path):
            if not self._has_valid_cookie():
                self._send_json(403, {"ok": False, "error": "This browser is not unlocked yet. Open the dashboard by running t3-workflow dashboard."})
                return
            self._send_json(405, {"ok": False, "error": "Method not allowed"})
        else:
            self._send_bytes(405, b"Method not allowed\n", "text/plain; charset=utf-8", no_store=True)

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_OPTIONS = _method_not_allowed
    do_HEAD = _method_not_allowed
