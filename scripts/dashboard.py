"""The workflow's local settings dashboard server.

One background process per computer, bound to 127.0.0.1 only, kept alive by the shared watcher (watch.py) whether or
not T3 is running. It never opens a project's database itself: every read and every change for a bound project goes
through that project's own copy (homes.run -> harness.py dashboard).

A secret kept beside the port in the shared state/ folder (dashboard.json, fenced from every T3 session) locks both
the browser and the harness route. GET /unlock?key=<secret> sets an HttpOnly, SameSite=Strict cookie derived from the
secret with HMAC and redirects to /. Every other route requires that cookie, every request requires Host to be
127.0.0.1:<port> or localhost:<port>, and every POST requires Origin to match and a JSON body. The secret is never
printed, logged or written to health or errors.
"""
from datetime import datetime, timezone
import hashlib
import hmac
from http import cookies
import http.server
import json
import mimetypes
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import threading
import time
from urllib import parse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import health  # noqa: E402 - standard library only, like this file
import homes  # noqa: E402
import places  # noqa: E402
import watcher  # noqa: E402

DEFAULT_PORT = 47319
LOCK = "dashboard.lock"
STATE_FILE = "dashboard.json"
PID_FILE = "dashboard.pid"
LOG_FILE = "dashboard.log"
HEALTH_PART = "dashboard"
COOKIE_NAME = "t3_workflow_dashboard"
COOKIE_MAX_AGE = 365 * 24 * 3600  # One year; valid across server restarts until the secret is removed.
COOKIE_CONTEXT = b"t3-workflow-dashboard-cookie-v1"
CHECK_INTERVAL = 30
COPY_TIMEOUT = 30
MAX_BODY_BYTES = 2 * 1024 * 1024
SCRIPT = Path(__file__).resolve()
STATIC_DIR = places.CODE / "dashboard"
WAKE_MESSAGE = "use t3 workflow: settings changed from the dashboard. Run t3-workflow '{\"op\":\"next\"}' and carry on."
LOCKED_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>T3 event workflow — Browser not unlocked</title>
</head>
<body>
  <h1>This browser is not unlocked yet</h1>
  <p>Open the dashboard from its shortcut or by running <code>t3-workflow dashboard</code>.</p>
</body>
</html>
"""
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}


def shared_state():
    """The shared install's state/ folder (fenced from every T3 session)."""
    return Path(places.SHARED) / "state"


def _folder(state_dir):
    return Path(state_dir) if state_dir is not None else shared_state()


def sanitize(text, secret=None):
    """Ensure the computer's secret never reaches a log, health file or error."""
    value = str(text)
    if secret and isinstance(secret, str):
        value = value.replace(secret, "[redacted]")
    return value


def _valid_state(data):
    if not isinstance(data, dict):
        return None
    key, port = data.get("key"), data.get("port")
    if not (isinstance(key, str) and len(key) >= 32):
        return None
    if not (isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535):
        return None
    return {"key": key, "port": port}


def read_state(state_dir=None):
    """The saved {"key", "port"} from state/dashboard.json, or None if missing or damaged."""
    path = _folder(state_dir) / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _valid_state(data)


def read_secret(state_dir=None):
    """The computer's dashboard secret, or None when none has been created yet."""
    state = read_state(state_dir)
    return state["key"] if state else None


def saved_port(state_dir=None):
    """The saved dashboard port, or None when none has been saved yet."""
    state = read_state(state_dir)
    return state["port"] if state else None


def ports(state_dir=None):
    """The port(s) a fenced session must not contact: the saved port (if any) and the default port."""
    found = {DEFAULT_PORT}
    saved = saved_port(state_dir)
    if saved:
        found.add(saved)
    return frozenset(found)


def _write_private(path, text):
    """Atomically write a private file (owner-only on POSIX)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    raw = text.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(temporary, flags, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    if os.name != "nt":
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
    os.replace(temporary, path)


def ensure_state(state_dir=None, default_port=DEFAULT_PORT):
    """Return {"key", "port"}, creating the computer's secret once on first need."""
    folder = _folder(state_dir)
    existing = read_state(folder)
    if existing:
        return existing
    folder.mkdir(parents=True, exist_ok=True)
    data = {"key": secrets.token_hex(32), "port": int(default_port)}
    raw = (json.dumps(data, indent=1) + "\n").encode("utf-8")
    path = folder / STATE_FILE
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        return data
    except FileExistsError:
        existing = read_state(folder)
        if existing:
            return existing
        _write_private(path, json.dumps(data, indent=1) + "\n")
        return data


def save_port(state_dir, port):
    """Update the saved port beside the existing secret."""
    folder = _folder(state_dir)
    state = ensure_state(folder, default_port=port)
    if state["port"] != int(port):
        state = {"key": state["key"], "port": int(port)}
        _write_private(folder / STATE_FILE, json.dumps(state, indent=1) + "\n")
    return state


def cookie_value(secret):
    """The browser cookie's value, derived from the secret with HMAC so the secret itself never sits in a cookie."""
    return hmac.new(secret.encode("utf-8"), COOKIE_CONTEXT, hashlib.sha256).hexdigest()


def plain_url(port):
    return f"http://127.0.0.1:{int(port)}/"


def unlock_url(port, secret):
    return f"http://127.0.0.1:{int(port)}/unlock?key={secret}"


def running(state_dir=None):
    return watcher.running(_folder(state_dir), LOCK)


def start(script=SCRIPT):
    watcher.start(script)


def ensure(state_dir=None, script=SCRIPT):
    return watcher.ensure(_folder(state_dir), script, LOCK)


def listening(port, timeout=0.25):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_running(state_dir=None, script=SCRIPT, timeout=10.0):
    """Make sure the dashboard server runs and return (port, secret)."""
    folder = _folder(state_dir)
    state = ensure_state(folder)
    if running(folder):
        current = read_state(folder) or state
        return current["port"], current["key"]
    if os.environ.get("T3_WORKFLOW_NO_WATCHER") == "1":
        raise RuntimeError("The dashboard server is not running (T3_WORKFLOW_NO_WATCHER=1).")
    start(script)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = read_state(folder)
        if current and running(folder) and listening(current["port"]):
            return current["port"], current["key"]
        time.sleep(0.05)
    raise RuntimeError("The dashboard server did not start in time.")


def stop(state_dir=None, timeout=5.0):
    """Stop a running dashboard server and wait for its lock to release. Returns True if stopped (or not running)."""
    folder = _folder(state_dir)
    if not running(folder):
        return True
    pid = None
    try:
        pid = int((folder / PID_FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = None
    if pid and pid > 0 and pid != os.getpid():
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + timeout
        while running(folder) and time.monotonic() < deadline:
            time.sleep(0.05)
    return not running(folder)


def state_files(state_dir=None):
    """Files belonging to the dashboard server under state/, for uninstall."""
    folder = _folder(state_dir)
    return [folder / STATE_FILE, folder / LOCK, folder / PID_FILE, folder / LOG_FILE,
            folder / "health" / f"{HEALTH_PART}.json"]


def code_version(code=places.CODE):
    try:
        return homes.fingerprint(code)
    except OSError:
        return None


def log(state_dir, line, secret=None):
    try:
        folder = _folder(state_dir)
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / LOG_FILE, "a", encoding="utf-8") as out:
            out.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {sanitize(line, secret)}\n")
    except OSError:
        pass


def _default_t3_running():
    import watch
    return watch.t3_running()


def _default_send_wake(thread_id, text):
    import watch
    return watch.t3_send(thread_id, text)


def _default_catalog():
    import flow
    return flow.Flow.catalog()


def _default_call_copy(home, payload):
    return homes.run(home, ["dashboard"], stdin_text=json.dumps(payload, ensure_ascii=False), timeout=COPY_TIMEOUT)


class DashboardServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # Windows SO_REUSEADDR allows two servers on one port.
    daemon_threads = True

    def __init__(self, server_address, state_dir, homes_root, static_dir, secret,
                 t3_running_fn=None, send_wake_fn=None, catalog_fn=None, call_copy_fn=None):
        self.state_dir = Path(state_dir)
        self.homes_root = Path(homes_root)
        self.static_dir = Path(static_dir)
        self.secret = secret
        self.expected_cookie = cookie_value(secret)
        self.t3_running_fn = t3_running_fn or _default_t3_running
        self.send_wake_fn = send_wake_fn or _default_send_wake
        self.catalog_fn = catalog_fn or _default_catalog
        self.call_copy_fn = call_copy_fn or _default_call_copy
        super().__init__(server_address, DashboardHandler)


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        """Never log request lines: /unlock carries the secret in its query string."""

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
        if no_store:
            self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or ()):
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", no_store=True)

    def _send_locked(self, status=403):
        self._send_bytes(status, LOCKED_HTML.encode("utf-8"), "text/html; charset=utf-8", no_store=True)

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
        morsel = jar.get(COOKIE_NAME)
        return bool(morsel and hmac.compare_digest(morsel.value, self.server.expected_cookie))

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
        if length > MAX_BODY_BYTES:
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
        provided = params.get("key", [None])[0]
        if isinstance(provided, str) and hmac.compare_digest(provided, self.server.secret):
            cookie = (f"{COOKIE_NAME}={self.server.expected_cookie}; HttpOnly; SameSite=Strict; "
                      f"Path=/; Max-Age={COOKIE_MAX_AGE}")
            self._send_bytes(303, b"", "text/plain; charset=utf-8",
                             extra_headers=[("Location", "/"), ("Set-Cookie", cookie),
                                            ("Referrer-Policy", "no-referrer")],
                             no_store=True)
            return
        self._send_locked(403)

    def _handle_state(self):
        is_running = bool(self.server.t3_running_fn())
        projects = []
        for home, data in homes.listing(self.server.homes_root):
            project_id = data["project"]
            name = Path(data["workspace"]).name
            res = self.server.call_copy_fn(home, {"key": self.server.secret, "do": "settings", "projectId": project_id})
            if isinstance(res, dict) and res.get("ok"):
                projects.append({"id": project_id, "name": name, "answered": True, "control": res.get("control")})
            else:
                error = sanitize(res.get("error") if isinstance(res, dict) else "No answer", self.server.secret)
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
        error = sanitize(res.get("error") if isinstance(res, dict) else "No answer", self.server.secret)
        self._send_json(502, {"ok": False, "error": error or "The project's own workflow did not answer"})

    def _handle_catalog(self):
        data = self.server.catalog_fn()
        self._send_json(200, {"ok": True, **data})

    def _handle_apply(self, body):
        requests_list = body.get("requests")
        if not isinstance(requests_list, list):
            self._send_json(400, {"ok": False, "error": "requests must be a list"})
            return
        dry_run = body.get("dryRun", False)
        if not isinstance(dry_run, bool):
            self._send_json(400, {"ok": False, "error": "dryRun is true or false"})
            return
        entries = []
        for item in requests_list:
            if not isinstance(item, dict):
                entries.append({"projectId": None, "ok": False, "error": "Each request must be an object"})
                continue
            project_id = item.get("projectId")
            if not isinstance(project_id, str) or not project_id.strip():
                entries.append({"projectId": project_id if isinstance(project_id, str) else None,
                                "ok": False, "error": "projectId is required"})
                continue
            home = homes.for_project(project_id, self.server.homes_root)
            if not home:
                entries.append({"projectId": project_id, "ok": False, "error": f"Unknown project: {project_id}"})
                continue
            changes = item.get("changes")
            if not isinstance(changes, list):
                entries.append({"projectId": project_id, "ok": False, "error": "changes must be a list"})
                continue
            payload = {"key": self.server.secret, "do": "apply", "projectId": project_id,
                       "changes": changes, "dryRun": dry_run}
            res = self.server.call_copy_fn(home, payload)
            if not isinstance(res, dict) or not res.get("ok"):
                error = sanitize(res.get("error") if isinstance(res, dict) else "No answer", self.server.secret)
                entries.append({"projectId": project_id, "ok": False,
                                "error": error or "The project's own workflow failed"})
                continue
            per_change = res.get("results") if isinstance(res.get("results"), list) else []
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
                    self.server.send_wake_fn(orchestrator, WAKE_MESSAGE)
                    entry["woken"] = True
                    health.ok(self.server.state_dir, HEALTH_PART)
                except Exception as error:  # noqa: BLE001 - a failed wake never undoes the change
                    detail = sanitize(f"{type(error).__name__}: {error}", self.server.secret)
                    entry["woken"] = False
                    entry["wakeError"] = detail
                    health.failed(self.server.state_dir, HEALTH_PART, f"wake {project_id}: {detail}")
                    log(self.server.state_dir, f"wake failed for {project_id}: {detail}", self.server.secret)
            entries.append(entry)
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
        ctype = CONTENT_TYPES.get(candidate.suffix.lower()) or mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        self._send_bytes(200, candidate.read_bytes(), ctype)

    def do_GET(self):
        parts = parse.urlsplit(self.path)
        path = parts.path
        if not self._check_host(path):
            return
        if path == "/unlock":
            self._handle_unlock(parts.query)
            return
        if not self._has_valid_cookie():
            if self._is_api(path):
                self._send_json(403, {"ok": False, "error": "This browser is not unlocked yet. Open the dashboard by running t3-workflow dashboard."})
            else:
                self._send_locked(403)
            return
        try:
            if path == "/api/state":
                self._handle_state()
            elif path == "/api/catalog":
                self._handle_catalog()
            elif path.startswith("/api/projects/") and path.endswith("/settings"):
                raw_id = path[len("/api/projects/"):-len("/settings")]
                if raw_id and "/" not in raw_id:
                    self._handle_project_settings(parse.unquote(raw_id))
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})
            elif self._is_api(path):
                self._send_json(404, {"ok": False, "error": "Not found"})
            else:
                self._serve_static(path)
        except Exception as error:  # noqa: BLE001 - report server error to health without leaking secret
            detail = sanitize(f"{type(error).__name__}: {error}", self.server.secret)
            health.failed(self.server.state_dir, HEALTH_PART, detail)
            log(self.server.state_dir, f"request error: {detail}", self.server.secret)
            if self._is_api(path):
                self._send_json(500, {"ok": False, "error": detail})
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
            detail = sanitize(f"{type(error).__name__}: {error}", self.server.secret)
            health.failed(self.server.state_dir, HEALTH_PART, detail)
            log(self.server.state_dir, f"request error: {detail}", self.server.secret)
            self._send_json(500, {"ok": False, "error": detail})

    def _method_not_allowed(self):
        path = parse.urlsplit(self.path).path
        if not self._check_host(path):
            return
        if not self._has_valid_cookie():
            if self._is_api(path):
                self._send_json(403, {"ok": False, "error": "This browser is not unlocked yet. Open the dashboard by running t3-workflow dashboard."})
            else:
                self._send_locked(403)
            return
        if self._is_api(path):
            self._send_json(405, {"ok": False, "error": "Method not allowed"})
        else:
            self._send_bytes(405, b"Method not allowed\n", "text/plain; charset=utf-8", no_store=True)

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_OPTIONS = _method_not_allowed
    do_HEAD = _method_not_allowed


def create_server(state_dir=None, homes_root=None, static_dir=STATIC_DIR, port=None, default_port=DEFAULT_PORT,
                  t3_running_fn=None, send_wake_fn=None, catalog_fn=None, call_copy_fn=None):
    """Bind the dashboard HTTP server on 127.0.0.1, falling back to a free port if the chosen one is taken, and
    saving the port in use beside the secret."""
    folder = _folder(state_dir)
    homes_dir = Path(homes_root) if homes_root is not None else folder / "homes"
    state = ensure_state(folder, default_port=default_port)
    kwargs = dict(state_dir=folder, homes_root=homes_dir, static_dir=static_dir, secret=state["key"],
                  t3_running_fn=t3_running_fn, send_wake_fn=send_wake_fn,
                  catalog_fn=catalog_fn, call_copy_fn=call_copy_fn)
    if port is not None:
        server = DashboardServer(("127.0.0.1", int(port)), **kwargs)
    else:
        try:
            server = DashboardServer(("127.0.0.1", state["port"]), **kwargs)
        except OSError:
            server = DashboardServer(("127.0.0.1", 0), **kwargs)
    actual_port = server.server_address[1]
    if port is None or actual_port != state["port"]:
        save_port(folder, actual_port)
    return server


def serve(state_dir=None, homes_root=None, static_dir=STATIC_DIR, port=None, default_port=DEFAULT_PORT,
          check_interval=CHECK_INTERVAL, version_fn=code_version,
          t3_running_fn=None, send_wake_fn=None, catalog_fn=None, call_copy_fn=None):
    """Run one dashboard server per computer until stopped or until its code changes."""
    folder = _folder(state_dir)
    lock = watcher.hold(folder, LOCK)  # A second server exits.
    if not lock:
        return 0
    pid_path = folder / PID_FILE
    server = None
    done = threading.Event()
    try:
        pid_path.write_text(str(os.getpid()), encoding="utf-8")
        server = create_server(folder, homes_root=homes_root, static_dir=static_dir, port=port,
                               default_port=default_port, t3_running_fn=t3_running_fn,
                               send_wake_fn=send_wake_fn, catalog_fn=catalog_fn, call_copy_fn=call_copy_fn)
        health.ok(folder, HEALTH_PART)
        log(folder, f"dashboard server listening on 127.0.0.1:{server.server_address[1]}")
        version = version_fn()

        def watch_code():
            while not done.wait(check_interval):
                if version_fn() != version:
                    log(folder, "code changed: this dashboard server ends so the new code starts")
                    server.shutdown()
                    return

        monitor = threading.Thread(target=watch_code, daemon=True)
        monitor.start()
        if threading.current_thread() is threading.main_thread():
            def on_signal(signum, frame):
                threading.Thread(target=server.shutdown, daemon=True).start()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, on_signal)
                except (OSError, ValueError):
                    pass
        server.serve_forever(poll_interval=0.2)
        return 0
    except Exception as error:  # noqa: BLE001 - report startup/runtime failures to health
        secret = read_secret(folder)
        detail = sanitize(f"{type(error).__name__}: {error}", secret)
        health.failed(folder, HEALTH_PART, detail)
        log(folder, f"dashboard error: {detail}", secret)
        return 1
    finally:
        done.set()
        if server:
            server.server_close()
        pid_path.unlink(missing_ok=True)
        lock.close()


def main(argv=None):
    return serve()


if __name__ == "__main__":
    sys.exit(main())
