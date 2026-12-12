"""The workflow's local settings dashboard server.

One background process per computer, bound to 127.0.0.1 only, kept alive by the shared watcher (watch.py) whether or
not T3 is running. It never opens a project's database itself: every read and every change for a bound project goes
through that project's own copy (homes.run -> harness.py dashboard).

A secret kept beside the port in the shared state/ folder (dashboard.json, fenced from every T3 session) locks both
the browser and the harness route. GET /unlock?ticket=<ticket> sets an HttpOnly, SameSite=Strict cookie derived from
the secret with HMAC and redirects to /. A ticket is made from the secret for one opening: it works once, for two
minutes, so the address a browser keeps in its history opens nothing later. Every /api/ route requires that cookie,
the static pages under dashboard/ are public and hold no data, every request requires Host to be 127.0.0.1:<port> or
localhost:<port>, every POST requires Origin to match and a JSON body, and every answer sends a strict
Content-Security-Policy. The secret is never printed, logged, put in an address or written to health or errors.

The server and its request handler are in dashboard_http.py, loaded only when a server is made: the hooks import this
file on every tool call, and http.server is slow to import.
"""
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import health  # noqa: E402 - standard library only, like this file
import homes  # noqa: E402
import places  # noqa: E402
import watcher  # noqa: E402

DEFAULT_PORT = 47319
LOCK = "dashboard.lock"
OFF_FILE = "dashboard.off"  # Left by uninstall: the watcher, which runs on until logoff, starts no server after it.
STATE_FILE = "dashboard.json"
MODEL_DEFAULTS_FILE = "model-defaults.json"
PID_FILE = "dashboard.pid"
LOG_FILE = "dashboard.log"
HEALTH_PART = "dashboard"
COOKIE_NAME = "t3_workflow_dashboard"
COOKIE_MAX_AGE = 365 * 24 * 3600  # One year; valid across server restarts until the secret is removed.
COOKIE_CONTEXT = b"t3-workflow-dashboard-cookie-v1"
TICKET_CONTEXT = "t3-workflow-dashboard-ticket-v1"
TICKET_SECONDS = 120  # How long an opening address works; each works once.
CHECK_INTERVAL = 30
COPY_TIMEOUT = 30
MAX_BODY_BYTES = 2 * 1024 * 1024
SCRIPT = Path(__file__).resolve()
STATIC_DIR = places.CODE / "dashboard"
WAKE_MESSAGE = "use t3 workflow: settings changed from the dashboard. Run t3-workflow '{\"op\":\"next\"}' and carry on."
CSP = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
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


def read_model_defaults(state_dir=None):
    """Shared workflow model defaults ({role: pick}) from model-defaults.json; {} if missing or damaged."""
    path = _folder(state_dir) / MODEL_DEFAULTS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {role: dict(pick) for role, pick in data.items()
            if isinstance(role, str) and isinstance(pick, dict) and pick}


def write_model_defaults(defaults, state_dir=None):
    """Atomically save shared workflow model defaults ({role: pick}) to model-defaults.json."""
    clean = {role: dict(pick) for role, pick in (defaults or {}).items()
             if isinstance(role, str) and isinstance(pick, dict) and pick}
    _write_private(_folder(state_dir) / MODEL_DEFAULTS_FILE, json.dumps(clean, indent=1, ensure_ascii=False) + "\n")
    return clean


def update_model_defaults(updates, state_dir=None):
    """Merge {role: pick_or_empty} into shared model-defaults.json, dropping empty entries."""
    current = read_model_defaults(state_dir)
    for role, pick in (updates or {}).items():
        if not isinstance(role, str):
            continue
        if isinstance(pick, dict) and pick:
            current[role] = dict(pick)
        else:
            current.pop(role, None)
    return write_model_defaults(current, state_dir)


def cookie_value(secret):
    """The browser cookie's value, derived from the secret with HMAC so the secret itself never sits in a cookie."""
    return hmac.new(secret.encode("utf-8"), COOKIE_CONTEXT, hashlib.sha256).hexdigest()


def plain_url(port):
    return f"http://127.0.0.1:{int(port)}/"


def address(state_dir=None):
    """The dashboard's plain address (never the secret or a ticket), from the saved port or the default."""
    return plain_url(saved_port(state_dir) or DEFAULT_PORT)


def _ticket_mac(secret, stamp):
    return hmac.new(secret.encode("utf-8"), f"{TICKET_CONTEXT}:{stamp}".encode("utf-8"), hashlib.sha256).hexdigest()


def ticket(secret, now=None):
    """A ticket for one opening of the dashboard: the time, a random part and their HMAC under the secret."""
    stamp = f"{int(time.time() if now is None else now)}.{secrets.token_hex(8)}"
    return f"{stamp}.{_ticket_mac(secret, stamp)}"


def ticket_stamp(secret, value, now=None):
    """The ticket's stamp (which the server remembers, so a ticket works once) when the secret made it within the
    last two minutes, else None."""
    parts = value.split(".") if isinstance(value, str) else []
    if len(parts) != 3 or not (parts[0].isascii() and parts[0].isdigit() and len(parts[0]) <= 12):
        return None
    stamp = f"{parts[0]}.{parts[1]}"
    if not same(parts[2], _ticket_mac(secret, stamp)):
        return None
    return stamp if abs((time.time() if now is None else now) - int(parts[0])) <= TICKET_SECONDS else None


def same(given, expected):
    """Whether two texts are equal, compared in constant time; text that is not ASCII compares too."""
    return (isinstance(given, str) and isinstance(expected, str)
            and hmac.compare_digest(given.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass")))


def unlock_url(port, secret):
    """The address that unlocks a browser: it carries a ticket, never the secret."""
    return f"http://127.0.0.1:{int(port)}/unlock?ticket={ticket(secret)}"


def wanted(state_dir=None):
    """False after an uninstall, until the next install: nothing keeps the server alive then."""
    return not (_folder(state_dir) / OFF_FILE).exists()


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


def __getattr__(name):
    if name in ("DashboardServer", "DashboardHandler"):  # Loaded on first use; see the top of this file.
        import dashboard_http
        return getattr(dashboard_http, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def create_server(state_dir=None, homes_root=None, static_dir=STATIC_DIR, port=None, default_port=DEFAULT_PORT,
                  t3_running_fn=None, send_wake_fn=None, catalog_fn=None, call_copy_fn=None):
    """Bind the dashboard HTTP server on 127.0.0.1, falling back to a free port if the chosen one is taken, and
    saving the port in use beside the secret."""
    from dashboard_http import DashboardServer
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
    import dashboard  # Under its own name, so dashboard_http.py and this run share one copy of this file.
    sys.exit(dashboard.main())
