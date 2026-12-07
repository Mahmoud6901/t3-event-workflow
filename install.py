#!/usr/bin/env python3
"""Install the T3 event workflow on this computer (Windows, macOS or Linux).

    t3-workflow install     add the hooks and instruction pointers (safe to repeat)
    t3-workflow status      show what is installed, the dashboard and each project's own copy
    t3-workflow dashboard   make sure the dashboard server runs and open it in the default browser
    t3-workflow upgrade     after updating the package: move each project into its own copy and bring every copy
                            to this version (each bound project runs its own copy of the code, with its own data)
    t3-workflow uninstall   remove them again and stop the dashboard server
    t3-workflow sweep       remove the workers' worktrees nobody uses now, as the watcher does every 30 minutes;
                            --dry-run only shows which would go and which stay, and why

From a clone without the command, `python install.py <action>` does the same.
Standard library only. The workflow runs from where it is installed; the installer only
points your tools at it. It edits these files in your home folder and backs each
one up first, to state/backups in its data folder (a clone's own state/, else ~/.t3-workflow):

    ~/.claude/settings.json   Claude Code hooks: they guard the orchestrator and read its workers' wakes
    ~/.codex/hooks.json       the same hooks for an orchestrator on a Codex model (trust them once with /hooks)
    ~/.claude/CLAUDE.md       pointer to references/session-default.md
    ~/.codex/AGENTS.md        pointer to references/session-default.md
    ~/.t3/userdata/settings.json  OpenRouter models T3 does not list for goose (only while T3 is closed)
    Windows Startup folder    t3-workflow-watch.cmd: starts scripts/watch.py at logon, in place of t3-capacity-watch.cmd
    macOS / Linux             a LaunchAgent / a systemd user unit that does the same
    Shortcut                  "T3 Lineup" on Desktop and Start menu (Windows), ~/Applications (macOS),
                              or ~/.local/share/applications and Desktop (Linux), opening the dashboard with no console
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import struct
import subprocess
import sys
import webbrowser

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
import dashboard  # noqa: E402 - standard library only, like this file
import health  # noqa: E402 - standard library only, like this file
import homes  # noqa: E402
import places  # noqa: E402
import store  # noqa: E402
import watcher  # noqa: E402
STATE, SECRETS = places.STATE, places.SECRETS  # A clone's own state/, or ~/.t3-workflow for an installed copy.
INSTALL_SCRIPT = Path(__file__).resolve()
HOOK_SCRIPT = ROOT / "scripts" / "t3_hooks.py"
WATCH_SCRIPT = ROOT / "scripts" / "watch.py"
WIN_PROGRAMS = Path("AppData/Roaming/Microsoft/Windows/Start Menu/Programs")  # Under the home folder.
WIN_DESKTOP = Path("Desktop")  # Under the home folder; fallback when Known Folders and registry are unavailable.
STARTUP = WIN_PROGRAMS / "Startup"  # Under the home folder.
WATCH_ENTRY, OLD_WATCH_ENTRY = "t3-workflow-watch.cmd", "t3-capacity-watch.cmd"
LAUNCH_AGENT, AGENT_LABEL = Path("Library/LaunchAgents/com.t3-workflow.watch.plist"), "com.t3-workflow.watch"  # macOS
SYSTEMD_UNIT = Path(".config/systemd/user/t3-workflow-watch.service")  # Linux
SHORTCUT_NAME = "T3 Lineup"
OLD_SHORTCUT_NAMES = ("T3 Workflow dashboard", "T3 Orbit")
MAC_APP = Path("Applications") / f"{SHORTCUT_NAME}.app"  # Under the home folder.
MAC_EXEC = "t3-workflow-dashboard"
LINUX_APPLICATIONS = Path(".local/share/applications")
LINUX_DESKTOP_FILE = "t3-workflow-dashboard.desktop"
ICON_ICO = ROOT / "assets" / "dashboard.ico"
ICON_PNG = ROOT / "assets" / "dashboard.png"
ICON_ICNS = ROOT / "assets" / "dashboard.icns"
# Windows Known Folder GUIDs and User Shell Folders registry value names.
KNOWN_FOLDERS = {
    "Desktop": ("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}", "Desktop"),
    "Programs": ("{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}", "Programs"),
}
LNK_CLSID = bytes.fromhex("0114020000000000c000000000000046")
PS_SHORTCUT = (
    "$ws = New-Object -ComObject WScript.Shell\n"
    "$sc = $ws.CreateShortcut($env:T3_SC_PATH)\n"
    "$sc.TargetPath = $env:T3_SC_TARGET\n"
    "$sc.Arguments = $env:T3_SC_ARGS\n"
    "$sc.WorkingDirectory = $env:T3_SC_WORKDIR\n"
    "$sc.Description = $env:T3_SC_DESC\n"
    "if ($env:T3_SC_ICON) { $sc.IconLocation = $env:T3_SC_ICON }\n"
    "$sc.Save()\n"
)
PLATFORM = sys.platform
BEGIN, END = "<!-- BEGIN T3 EVENT WORKFLOW DEFAULT -->", "<!-- END T3 EVENT WORKFLOW DEFAULT -->"
WINDOWS = os.name == "nt"


def fwd(path):
    return str(path).replace("\\", "/")


def windows_python():
    """pythonw.exe when it exists (no console window), else the running Python."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return pythonw if pythonw.exists() else Path(sys.executable)


def desktop_quote(word):
    """Quote one argument for a Freedesktop .desktop Exec= line."""
    escaped = (str(word).replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`")
               .replace("$", "\\$").replace("%", "%%"))
    return f'"{escaped}"'


def _windows_known_folder(kind):
    """Ask Windows where Desktop or Start Menu Programs lives (it may be moved into a synced folder).
    Tries SHGetKnownFolderPath first, then User Shell Folders in the registry, else None."""
    guid_text, reg_name = KNOWN_FOLDERS[kind]
    try:
        import ctypes
        import uuid
        guid = ctypes.create_string_buffer(uuid.UUID(guid_text).bytes_le, 16)
        ptr = ctypes.c_void_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(guid, ctypes.c_uint32(0), ctypes.c_void_p(0), ctypes.byref(ptr))
        if hr == 0 and ptr.value:
            try:
                value = ctypes.wstring_at(ptr.value)
            finally:
                ctypes.windll.ole32.CoTaskMemFree(ptr)
            if value:
                return Path(value)
    except (AttributeError, OSError, ValueError):
        pass
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            value, _ = winreg.QueryValueEx(key, reg_name)
        expanded = os.path.expandvars(str(value)) if value else ""
        if expanded:
            return Path(expanded)
    except (ImportError, OSError, ValueError):
        pass
    return None


def _read_lnk(path):
    """Read target, working dir, arguments and icon from a Windows .lnk file, or None when unreadable."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if len(data) < 76:
        return None
    header_size, = struct.unpack_from("<I", data, 0)
    if header_size != 0x4C or data[4:20] != LNK_CLSID:
        return None
    flags, = struct.unpack_from("<I", data, 20)
    pos = 76
    if flags & 0x01:  # HasLinkTargetIDList
        if pos + 2 > len(data):
            return None
        idlist_size, = struct.unpack_from("<H", data, pos)
        pos += 2 + idlist_size
    target = ""
    if flags & 0x02:  # HasLinkInfo
        if pos + 4 > len(data):
            return None
        info_size, = struct.unpack_from("<I", data, pos)
        if info_size < 28 or pos + info_size > len(data):
            return None
        info = data[pos : pos + info_size]
        info_header_size, info_flags = struct.unpack_from("<II", info, 4)
        if info_flags & 0x01:  # VolumeIDAndLocalBasePath
            if info_header_size >= 0x24 and len(info) >= 32:
                uni_off, = struct.unpack_from("<I", info, 28)
                if uni_off and uni_off < len(info):
                    raw = info[uni_off:]
                    chars = []
                    for i in range(0, len(raw) - 1, 2):
                        ch = raw[i : i + 2]
                        if ch == b"\x00\x00":
                            break
                        chars.append(ch)
                    target = b"".join(chars).decode("utf-16-le", errors="replace")
            if not target:
                ansi_off, = struct.unpack_from("<I", info, 16)
                if ansi_off and ansi_off < len(info):
                    end = info.find(b"\x00", ansi_off)
                    raw = info[ansi_off : end if end != -1 else len(info)]
                    target = raw.decode("mbcs" if os.name == "nt" else "latin-1", errors="replace")
        pos += info_size
    unicode_strings = bool(flags & 0x80)
    fields = {"target": target}
    for bit, name in ((0x04, "description"), (0x08, "relative_path"), (0x10, "working_dir"),
                      (0x20, "arguments"), (0x40, "icon")):
        if flags & bit:
            if pos + 2 > len(data):
                return None
            count, = struct.unpack_from("<H", data, pos)
            pos += 2
            size = count * 2 if unicode_strings else count
            if pos + size > len(data):
                return None
            raw = data[pos : pos + size]
            fields[name] = raw.decode("utf-16-le" if unicode_strings else "latin-1", errors="replace")
            pos += size
    return fields


# Codex's shell, patch and MCP tools. Its code-mode wrapper is left out: Codex hooks the calls inside it by their own names.
CODEX_MATCHER = "^(Bash|apply_patch|Edit|Write|mcp__.*)$"


def windows_short(path):
    """Codex on Windows cannot start a hook whose first word is quoted, so the path must have no spaces."""
    if " " not in path:
        return path
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.kernel32.GetShortPathNameW(path, buffer, len(buffer)) and " " not in buffer.value:
        return buffer.value
    raise SystemExit(f"Path contains spaces and has no short form: {path}. Move the folder or Python to a path without spaces.")


def installed_command():
    """The t3-workflow command: the one running now (its folder may not be on PATH), else the one on PATH."""
    running = Path(sys.argv[0])
    if running.stem == "t3-workflow" and running.is_file():
        return str(running.resolve())
    return shutil.which("t3-workflow")


def command(hook, runtime="claude"):
    """The installed t3-workflow command when there is one (its path survives upgrades), else Python and the file."""
    tool = installed_command()
    paths, words = ([tool], ["hook", runtime, hook]) if tool else ([sys.executable, str(HOOK_SCRIPT)], [runtime, hook])
    if not WINDOWS:
        return shlex.join(paths + words)
    if runtime == "claude":  # Claude Code runs hooks through Bash, where quotes are fine.
        return " ".join([f'"{fwd(path)}"' for path in paths] + words)
    return " ".join([fwd(windows_short(path)) for path in paths] + words)


def hook_groups(runtime="claude"):
    matcher = "*" if runtime == "claude" else CODEX_MATCHER
    return {"PreToolUse": {"matcher": matcher, "hooks": [{"type": "command", "command": command("pre_tool_use", runtime), "timeout": 120}]},
            "UserPromptSubmit": {"hooks": [{"type": "command", "command": command("user_prompt_submit", runtime), "timeout": 30}]},
            "Stop": {"hooks": [{"type": "command", "command": command("stop", runtime), "timeout": 30}]}}


OUR_COMMAND = re.compile(r"\shook\s+(claude|codex)\s+(pre_tool_use|user_prompt_submit|stop)$")


def ours(group):
    """A hook this installer wrote: the Python-file form, or the t3-workflow command (whatever its path looks like)."""
    return any("t3_hooks.py" in h.get("command", "") or OUR_COMMAND.search(h.get("command", ""))
               for h in group.get("hooks", []))


def pointer_block():
    target = ROOT / "references" / "session-default.md"
    return (f"{BEGIN}\n## T3 Code workflow (opt-in)\n\n"
            "Inside T3 Code, use the T3 event workflow only when the user's message says\n"
            "\"use t3 workflow\", or when a harness event arrives in a bound session. Then read\n"
            f"`{target}` and follow it,\n"
            "reusing the instructions in context. Otherwise answer as an ordinary session,\n"
            "even in a bound one. This policy does not apply merely because another\n"
            f"application exposes a T3 connector.\n{END}")


class Installer:
    def __init__(self, home, dry_run=False, custom_home=None):
        self.home = Path(home)
        self.custom_home = (
            os.path.normcase(os.path.realpath(self.home)) != os.path.normcase(os.path.realpath(Path.home()))
            if custom_home is None else bool(custom_home)
        )
        self.stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        self.backups = STATE / "backups"
        self.dry_run = dry_run
        self.changed = []

    # ---- files -------------------------------------------------------------
    def read_json(self, path):
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def write(self, path, text):
        old = path.read_text(encoding="utf-8") if path.exists() else None
        if old == text:
            return
        self.changed.append(str(path))
        if self.dry_run:
            return
        if old is not None:
            self.backups.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, self.backups / f"{path.parent.name}-{path.name}-before-install-{self.stamp}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    def write_json(self, path, data):
        self.write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def delete(self, path):
        if path.exists():
            self.changed.append(str(path))
            if not self.dry_run:
                path.unlink()

    def write_raw(self, path, data, executable=False):
        """Write an installer-owned file (such as a shortcut entry) without cluttering backups; set +x on POSIX."""
        old = path.read_bytes() if path.is_file() else None
        mode_ok = True
        if old == data and executable and os.name != "nt":
            try:
                mode_ok = bool(path.stat().st_mode & 0o111)
            except OSError:
                mode_ok = False
        if old == data and mode_ok:
            return
        self.changed.append(str(path))
        if self.dry_run:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if executable and os.name != "nt":
            path.chmod(0o755)

    # ---- hooks -------------------------------------------------------------
    def set_hooks(self, path, groups, remove=False):
        if remove and not path.exists():
            return
        data = self.read_json(path)
        hooks = data.setdefault("hooks", {})
        for event, group in groups.items():
            existing = hooks.setdefault(event, [])
            index = next((i for i, g in enumerate(existing) if ours(g)), None)
            existing[:] = [g for g in existing if not ours(g)]
            if not remove:
                existing.insert(len(existing) if index is None else index, group)  # Keep its place among the others.
            if not existing:
                del hooks[event]
        self.write_json(path, data)

    def set_pointer(self, path, remove=False):
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if BEGIN in text and END in text:
            start, end = text.index(BEGIN), text.index(END) + len(END)
            text = text[:start] + ("" if remove else pointer_block()) + text[end:]
        elif not remove:
            text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + pointer_block() + "\n"
        self.write(path, text)

    # ---- T3 goose models -------------------------------------------------------
    def goose_models(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import flow
        return [r["model"] for m, spec in flow.MODELS.items() for r in flow.routes(spec, m) if r["provider"] == flow.GOOSE]

    def t3_running(self):
        try:
            if WINDOWS:
                out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=30).stdout
                return any(line.strip('"').startswith("T3 Code") for line in out.splitlines())
            return subprocess.run(["pgrep", "-f", "T3 Code"], capture_output=True).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return True  # Unknown: do not risk an edit T3 would overwrite.

    def set_goose_models(self, remove=False):
        settings = self.home / ".t3" / "userdata" / "settings.json"
        data = self.read_json(settings)
        goose = (data.get("providerInstances") or {}).get("acpRegistry_goose")
        if goose is None:
            return "T3 has no goose provider; OpenRouter models need goose with the OpenRouter provider."
        if self.t3_running():
            return "T3 is running, so its settings were not changed. Quit T3 and run this again for goose models."
        cache = self.read_json(self.home / ".t3" / "caches" / "acpRegistry_goose.json")
        listed = {m.get("slug") for m in cache.get("models") or []}
        custom = goose.setdefault("config", {}).setdefault("customModels", [])
        wanted = [m for m in self.goose_models() if m not in listed]  # T3 lists at most 256 discovered models.
        if remove:
            custom[:] = [m for m in custom if m not in self.goose_models()]
        else:
            custom.extend(m for m in wanted if m not in custom)
        self.write_json(settings, data)
        return None

    # ---- watcher -----------------------------------------------------------------
    def watcher_entry(self):
        """What starts the watcher at logon: the Startup folder on Windows, a LaunchAgent on macOS, else systemd."""
        if WINDOWS:
            return self.home / STARTUP / WATCH_ENTRY
        return self.home / (LAUNCH_AGENT if PLATFORM == "darwin" else SYSTEMD_UNIT)

    def watcher_command(self):
        if WINDOWS:
            return f'@start "" "{windows_python()}" "{WATCH_SCRIPT}"\n'
        if PLATFORM == "darwin":
            return plistlib.dumps({"Label": AGENT_LABEL, "ProgramArguments": [sys.executable, str(WATCH_SCRIPT)],
                                   "RunAtLoad": True, "ProcessType": "Background"}).decode("utf-8")
        return ("[Unit]\nDescription=T3 event workflow watcher\n\n"
                f'[Service]\nExecStart="{sys.executable}" "{WATCH_SCRIPT}"\nRestart=on-failure\n\n'
                "[Install]\nWantedBy=default.target\n")

    def set_watcher(self, remove=False):
        """Start watch.py at logon (on Windows in place of the old capacity watcher); it acts only while T3 runs."""
        if WINDOWS:
            self.delete(self.home / STARTUP / OLD_WATCH_ENTRY)
        systemd = not WINDOWS and PLATFORM != "darwin"
        if remove:
            note = self.systemctl("disable") if systemd and self.watcher_entry().exists() else None
            self.delete(self.watcher_entry())
            return note
        self.write(self.watcher_entry(), self.watcher_command())
        return self.systemctl("enable") if systemd else None

    def systemctl(self, verb):
        """A systemd unit starts at logon only once enabled. Best effort: a note says what to run when it fails."""
        name, manual = SYSTEMD_UNIT.name, f"systemctl --user {verb} {SYSTEMD_UNIT.name}"
        if self.dry_run:
            return None
        if not shutil.which("systemctl"):
            return f"No systemctl here: start the watcher at login yourself ({sys.executable} {WATCH_SCRIPT})."
        try:
            done = subprocess.run(["systemctl", "--user", verb, name], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            return f"{manual} did not run ({error}); run it yourself."
        return f"{manual} failed; run it yourself." if done.returncode else None

    # ---- dashboard shortcut ----------------------------------------------------
    def _windows_shortcut_dirs(self):
        desktop = (None if self.custom_home else _windows_known_folder("Desktop")) or (self.home / WIN_DESKTOP)
        programs = (None if self.custom_home else _windows_known_folder("Programs")) or (self.home / WIN_PROGRAMS)
        return desktop, programs

    def _unique_paths(self, paths):
        seen, unique = set(), []
        for path in paths:
            key = os.path.normcase(os.path.abspath(str(path)))
            if key not in seen:
                seen.add(key)
                unique.append(path)
        return unique

    def windows_shortcut_paths(self):
        """Desktop and Start Menu Programs .lnk paths. A test's --home folder always wins over Windows lookups."""
        desktop, programs = self._windows_shortcut_dirs()
        return self._unique_paths([desktop / f"{SHORTCUT_NAME}.lnk", programs / f"{SHORTCUT_NAME}.lnk"])

    def windows_legacy_shortcut_paths(self):
        desktop, programs = self._windows_shortcut_dirs()
        paths = [folder / f"{name}.lnk" for name in OLD_SHORTCUT_NAMES for folder in (desktop, programs)]
        return self._unique_paths(paths)

    def windows_shortcut_spec(self):
        """(target, arguments, icon) for the Windows .lnk; holds no secret and no address."""
        target = str(windows_python())
        args = f'"{INSTALL_SCRIPT}" dashboard --from-shortcut'
        icon = str(ICON_ICO) if ICON_ICO.is_file() else ""
        return target, args, icon

    def _windows_lnk_matches(self, path):
        info = _read_lnk(path)
        if not info:
            return False
        target, args, icon = self.windows_shortcut_spec()
        return (os.path.normcase(info.get("target", "")) == os.path.normcase(target)
                and info.get("arguments", "") == args
                and os.path.normcase(info.get("icon", "")) == os.path.normcase(icon))

    def _create_windows_lnk(self, path):
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if not shell:
            return "powershell is not on PATH"
        target, args, icon = self.windows_shortcut_spec()
        env = {
            **os.environ,
            "T3_SC_PATH": str(path),
            "T3_SC_TARGET": target,
            "T3_SC_ARGS": args,
            "T3_SC_WORKDIR": str(ROOT),
            "T3_SC_DESC": "Open T3 Lineup, the T3 event workflow dashboard",
            "T3_SC_ICON": f"{icon},0" if icon else "",
        }
        kwargs = {"capture_output": True, "text": True, "timeout": 30, "env": env}
        if getattr(subprocess, "CREATE_NO_WINDOW", 0):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            done = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", PS_SHORTCUT], **kwargs)
        except (OSError, subprocess.SubprocessError) as error:
            return str(error)
        if done.returncode:
            detail = (done.stderr or done.stdout or f"exit {done.returncode}").strip()
            return detail.splitlines()[-1] if detail else f"exit {done.returncode}"
        if not path.is_file():
            return "shortcut file was not created"
        return None

    def mac_shortcut_files(self):
        """Files inside ~/Applications/T3 Lineup.app: (path, bytes, executable)."""
        app = self.home / MAC_APP
        plist = {
            "CFBundleName": SHORTCUT_NAME,
            "CFBundleDisplayName": SHORTCUT_NAME,
            "CFBundleIdentifier": "com.t3-workflow.dashboard",
            "CFBundleVersion": "1.0",
            "CFBundleShortVersionString": "1.0",
            "CFBundleExecutable": MAC_EXEC,
            "CFBundlePackageType": "APPL",
            "LSUIElement": True,
        }
        files = []
        if ICON_ICNS.is_file():
            plist["CFBundleIconFile"] = ICON_ICNS.name
            files.append((app / "Contents" / "Resources" / ICON_ICNS.name, ICON_ICNS.read_bytes(), False))
        files.insert(0, (app / "Contents" / "Info.plist", plistlib.dumps(plist), False))
        script = f"#!/bin/sh\nexec {shlex.join([sys.executable, str(INSTALL_SCRIPT), 'dashboard', '--from-shortcut'])}\n"
        files.insert(1, (app / "Contents" / "MacOS" / MAC_EXEC, script.encode("utf-8"), True))
        return app, files

    def linux_desktop_dir(self):
        """The user's desktop folder on Linux: xdg-user-dir DESKTOP, else ~/Desktop (tests' --home always wins)."""
        if not self.custom_home and shutil.which("xdg-user-dir"):
            try:
                done = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=10)
                if done.returncode == 0:
                    raw = done.stdout.strip()
                    if raw:
                        path = Path(raw).expanduser()
                        # xdg-user-dir returns $HOME itself when a desktop folder is disabled.
                        if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(self.home)):
                            return None
                        return path
            except (OSError, subprocess.SubprocessError):
                pass
        return self.home / "Desktop"

    def linux_desktop_entry(self):
        lines = [
            "[Desktop Entry]",
            "Type=Application",
            f"Name={SHORTCUT_NAME}",
            "Comment=Open T3 Lineup, the T3 event workflow dashboard",
            f"Exec={desktop_quote(sys.executable)} {desktop_quote(INSTALL_SCRIPT)} dashboard --from-shortcut",
            "Terminal=false",
            "Categories=Development;Utility;",
        ]
        if ICON_PNG.is_file():
            lines.append(f"Icon={ICON_PNG}")
        return ("\n".join(lines) + "\n").encode("utf-8")

    def set_shortcut(self, remove=False):
        """Add or remove the 'T3 Lineup' shortcut (and clean up older names). Best effort: failures return a note."""
        if WINDOWS:
            paths = self.windows_shortcut_paths()
            legacy = self.windows_legacy_shortcut_paths()
            if remove:
                errors = []
                for path in self._unique_paths([*paths, *legacy]):
                    try:
                        self.delete(path)
                    except OSError as error:
                        errors.append(str(error))
                return f"Could not remove the {SHORTCUT_NAME} shortcut ({'; '.join(errors)})." if errors else None
            errors = []
            for old_path in legacy:
                try:
                    self.delete(old_path)
                except OSError:
                    pass
            for path in paths:
                if self._windows_lnk_matches(path):
                    continue
                if self.dry_run:
                    self.changed.append(str(path))
                    continue
                error = self._create_windows_lnk(path)
                if error:
                    errors.append(error)
                else:
                    self.changed.append(str(path))
            if errors:
                reason = "; ".join(dict.fromkeys(errors))
                return f"Could not create the {SHORTCUT_NAME} shortcut ({reason}); open the dashboard with t3-workflow dashboard."
            return None
        if PLATFORM == "darwin":
            app, files = self.mac_shortcut_files()
            legacy_apps = [self.home / "Applications" / f"{name}.app" for name in OLD_SHORTCUT_NAMES]
            if remove:
                for target_app in [app, *legacy_apps]:
                    if target_app.exists():
                        self.changed.append(str(target_app))
                        if not self.dry_run:
                            try:
                                shutil.rmtree(target_app)
                            except OSError as error:
                                return f"Could not remove {target_app}: {error}."
                return None
            for old_app in legacy_apps:
                if old_app.exists():
                    self.changed.append(str(old_app))
                    if not self.dry_run:
                        try:
                            shutil.rmtree(old_app)
                        except OSError:
                            pass
            try:
                for path, data, executable in files:
                    self.write_raw(path, data, executable=executable)
            except OSError as error:
                return f"Could not create the {SHORTCUT_NAME} shortcut ({error}); open the dashboard with t3-workflow dashboard."
            return None
        app_file = self.home / LINUX_APPLICATIONS / LINUX_DESKTOP_FILE
        desktop = self.linux_desktop_dir()
        desktop_file = desktop / LINUX_DESKTOP_FILE if desktop else None
        if remove:
            errors = []
            for path in (app_file, desktop_file):
                if path is None:
                    continue
                try:
                    self.delete(path)
                except OSError as error:
                    errors.append(str(error))
            return f"Could not remove the {SHORTCUT_NAME} shortcut ({'; '.join(errors)})." if errors else None
        entry = self.linux_desktop_entry()
        try:
            self.write_raw(app_file, entry, executable=False)
            if desktop_file is not None and desktop.is_dir():
                self.write_raw(desktop_file, entry, executable=True)
        except OSError as error:
            return f"Could not create the {SHORTCUT_NAME} shortcut ({error}); open the dashboard with t3-workflow dashboard."
        return None

    def shortcut_ok(self):
        if WINDOWS:
            return all(self._windows_lnk_matches(path) for path in self.windows_shortcut_paths())
        if PLATFORM == "darwin":
            app = self.home / MAC_APP
            plist_path = app / "Contents" / "Info.plist"
            exec_path = app / "Contents" / "MacOS" / MAC_EXEC
            if not (plist_path.is_file() and exec_path.is_file()):
                return False
            try:
                text = exec_path.read_text(encoding="utf-8")
            except OSError:
                return False
            return shlex.quote(str(INSTALL_SCRIPT)) in text and "dashboard" in text
        app_file = self.home / LINUX_APPLICATIONS / LINUX_DESKTOP_FILE
        desktop = self.linux_desktop_dir()
        targets = [(app_file, False)]
        if desktop and desktop.is_dir():
            targets.append((desktop / LINUX_DESKTOP_FILE, True))
        quoted = desktop_quote(INSTALL_SCRIPT)
        for path, need_exec in targets:
            if not path.is_file():
                return False
            try:
                text = path.read_text(encoding="utf-8")
                if need_exec and os.name != "nt" and not (path.stat().st_mode & 0o111):
                    return False
            except OSError:
                return False
            if quoted not in text or "dashboard" not in text or f"Name={SHORTCUT_NAME}" not in text:
                return False
        return True

    # ---- commands --------------------------------------------------------------
    def remove_dashboard(self):
        """Stop the dashboard server and remove its files under state/. A marker tells the watcher, which runs on
        until logoff, to start no server again; the next install removes the marker."""
        note = None
        if not self.dry_run:
            STATE.mkdir(parents=True, exist_ok=True)
            (STATE / dashboard.OFF_FILE).write_text("", encoding="utf-8")
            if not dashboard.stop(STATE):
                note = "The dashboard server did not stop; stop it and remove its files in state/."
        for path in dashboard.state_files(STATE):
            try:
                self.delete(path)
            except OSError:
                note = note or f"Could not remove {path} (in use?)."
        return note

    def apply(self, remove=False):
        self.set_hooks(self.home / ".claude" / "settings.json", hook_groups(), remove)
        self.set_hooks(self.home / ".codex" / "hooks.json", hook_groups("codex"), remove)
        self.set_pointer(self.home / ".claude" / "CLAUDE.md", remove)
        self.set_pointer(self.home / ".codex" / "AGENTS.md", remove)
        note = self.set_goose_models(remove)
        watcher_note = self.set_watcher(remove)
        shortcut_note = self.set_shortcut(remove)
        dashboard_note = self.remove_dashboard() if remove else self.delete(STATE / dashboard.OFF_FILE)
        note = "\n".join(n for n in (note, watcher_note, shortcut_note, dashboard_note) if n) or None
        if not remove and not self.dry_run:
            STATE.mkdir(parents=True, exist_ok=True)
        return note

    def _core_status(self):
        rows = []
        for name, path, runtime in (("Claude hooks", self.home / ".claude" / "settings.json", "claude"),
                                    ("Codex hooks", self.home / ".codex" / "hooks.json", "codex")):
            hooks = self.read_json(path).get("hooks") or {}
            rows.append((name, all(group in hooks.get(event, []) for event, group in hook_groups(runtime).items())))
        for name, path in (("Claude pointer", self.home / ".claude" / "CLAUDE.md"), ("Codex pointer", self.home / ".codex" / "AGENTS.md")):
            rows.append((name, path.exists() and pointer_block() in path.read_text(encoding="utf-8")))
        entry = self.watcher_entry()
        rows.append(("Watcher at logon", entry.exists() and str(WATCH_SCRIPT) in entry.read_text(encoding="utf-8")
                     and not (WINDOWS and (self.home / STARTUP / OLD_WATCH_ENTRY).exists())))
        return rows

    def is_installed(self):
        """Whether the workflow is installed on this computer (any hook, pointer or logon watcher is in place)."""
        return any(ok for _, ok in self._core_status()) or self.watcher_entry().exists()

    def status(self):
        rows = self._core_status()
        rows.append((f"Dashboard shortcut ({SHORTCUT_NAME})", self.shortcut_ok()))
        key = bool(os.environ.get("TYPESAFE_API_KEY")) or (SECRETS / "typesafe-api-key.txt").is_file()
        rows.append((f"Jev API key, optional ({SECRETS / 'typesafe-api-key.txt'} or TYPESAFE_API_KEY)", key))
        return rows


def requirements():
    problems = []
    if sys.version_info < (3, 11):
        problems.append(f"Python 3.11+ needed (this is {sys.version.split()[0]}).")
    for tool in ("git", "gh"):
        if not shutil.which(tool):
            problems.append(f"`{tool}` is not on PATH.")
    if not (shutil.which("claude") or shutil.which("codex")):
        problems.append("Neither `claude` nor `codex` is on PATH: the orchestrator runs on one of them.")
    if shutil.which("gh"):
        try:
            if subprocess.run(["gh", "auth", "status"], capture_output=True, timeout=60).returncode:
                problems.append("`gh` is not signed in to GitHub: run gh auth login.")
        except (OSError, subprocess.SubprocessError):
            problems.append("`gh auth status` did not run.")
    return problems


NEXT_STEPS = f"""Next steps:
  1. Jev key (optional): put the raw key on one line in {SECRETS / "typesafe-api-key.txt"}, or set TYPESAFE_API_KEY.
  2. GitHub (optional): gh auth refresh -s workflow. Pushes that change CI workflow files need it when git signs in
     through gh; with Git Credential Manager, only a DevOps update where a branch and main changed the same
     workflow file does.
  3. Codex (only for an orchestrator on a Codex model): run codex, type /hooks and trust the three t3_hooks.py
     hooks. Codex skips a hook it has not trusted, and asks again after an install changes one.
  4. Restart T3 Code so its Claude and Codex sessions load the hooks. The watcher starts at your next logon, or
     with the next workflow turn.
  5. In a T3 project hosted on GitHub, open a Claude or Codex session and say "use t3 workflow: set up this
     project". The binding starts paused.
  6. Settings dashboard: open the "{SHORTCUT_NAME}" shortcut (or run t3-workflow dashboard) to change settings."""


def shared_bindings(state):
    """(project id, workspace) of each binding still kept in the shared database, as before each project had its own copy."""
    if not (Path(state) / "harness.sqlite3").exists():
        return []
    db = store.connect(Path(state) / "harness.sqlite3", readonly=True)
    try:
        return [(project, json.loads(config)["workspace"]) for project, config in db.execute("SELECT id, config FROM projects")]
    finally:
        db.close()


def upgrade(state):
    """Each binding still in the shared database moves into its own copy, and every copy's code becomes this version's.
    A worker started before keeps working: the shared harness passes its reports on. Returns the lines to show and
    whether every project made it; one that fails is named, and the others go on."""
    lines, ok = [], True
    for project, workspace in shared_bindings(state):
        try:
            home = homes.move(Path(state) / "harness.sqlite3", project, Path(state) / "homes", shared=Path(state).parent)
            lines.append(f"{Path(workspace).name}: moved into its own folder {home}")
        except Exception as error:  # Its binding stays in the shared data, served as before.
            ok = False
            lines.append(f"{Path(workspace).name}: not moved, it stays in the shared data: {type(error).__name__}: {error}")
    for home, data in homes.listing(Path(state) / "homes"):
        try:
            if homes.upgrade(home):
                lines.append(f"{Path(data['workspace']).name}: brought to this version")
        except OSError as error:
            ok = False
            lines.append(f"{Path(data['workspace']).name}: not brought to this version: {error}")
    return lines or ["Every project already has its own copy at this version."], ok


def project_status(state):
    """A status row per project: its own copy at this version, an older one, or still in the shared data."""
    rows = [(f"{Path(workspace).name} is still in the shared data: run t3-workflow upgrade", False)
            for _, workspace in shared_bindings(state)]
    version = homes.fingerprint(ROOT)
    for home, data in homes.listing(Path(state) / "homes"):
        current = homes.fingerprint(home) == version
        rows.append((f"{Path(data['workspace']).name}: its own copy, this version" if current else
                     f"{Path(data['workspace']).name}: its own copy is an older version: run t3-workflow upgrade", current))
    return rows


def worktree_lines(state):
    """Per project with its own copy, what the watcher's sweeps left to say: how many of its workers' worktrees they
    removed, and each unused one they keep, with why. Nothing when there is nothing to say."""
    lines = []
    for home, data in homes.listing(Path(state) / "homes"):
        try:
            found = homes.rows(home)
        except Exception:  # noqa: BLE001 - an unreadable copy is status's problem line, not this one's
            continue
        name = Path(data["workspace"]).name
        for _, project_state in found:
            swept = project_state.get("sweep") or {}
            count = swept.get("removed", 0)
            if count:
                lines.append(f"{name}: the workflow removed {count} unused worktree{'s' if count != 1 else ''}")
            lines += [f"{name} keeps the unused worktree {kept['path']}: {kept['why']}" for kept in swept.get("kept") or []]
    return lines


def sweep(state, dry_run=False):
    """Each project's sweep of its workers' unused worktrees now, run by the copy that serves it (sweep.py), with the
    same rules as the watcher's but not waiting for its next one. Returns the lines to show and whether every project
    was swept."""
    jobs = [(ROOT, Path(state) / "harness.sqlite3", None)] if shared_bindings(state) else []
    jobs += [(home, homes.database(home), Path(data["workspace"]).name) for home, data in homes.listing(Path(state) / "homes")]
    lines, ok = [], True
    for code, db, name in jobs:
        script = Path(code) / "scripts" / "sweep.py"
        if not script.exists():
            ok = False
            lines.append(f"{name}: its own copy is older than this command: run t3-workflow upgrade")
            continue
        done = subprocess.run([sys.executable, "-B", str(script), "--db", str(db), *(["--dry-run"] if dry_run else [])],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        try:
            results = json.loads(done.stdout)
        except ValueError:
            ok = False
            lines.append(f"{name or 'shared data'}: not swept: {(done.stderr or done.stdout).strip()[-300:]}")
            continue
        for result in results.values():
            lines += swept_lines(name or Path(result["workspace"]).name, result, dry_run)
            ok = ok and not (result.get("error") or result.get("unfinished"))
    return lines or ["No project is bound."], ok


def swept_lines(name, result, dry_run):
    """The lines for one project's sweep."""
    if result.get("error"):
        return [f"{name}: not swept: {result['error']}"]
    if result.get("busy"):
        return [f"{name}: another sweep is running; try again in a minute"]
    lines = [*(f"{name}: {'would remove' if dry_run else 'removed'} {path}" for path in result["removed"]),
             *(f"{name}: could not delete all of {path} (a file in use?); the watcher tries again"
               for path in result["unfinished"]),
             *(f"{name}: keeps {kept['path']}: {kept['why']}" for kept in result["kept"])]
    if result.get("unknown"):
        lines.append(f"{name}: T3's data does not say which thread works in which folder, so none was judged")
    return lines or [f"{name}: no unused worktree to remove"]


def dashboard_status(state):
    """Whether the dashboard server is running, and its plain address (never the key)."""
    is_running = dashboard.running(state)
    return [(f"Dashboard ({dashboard.address(state)}): {'running' if is_running else 'not running'}", is_running)]


def notify_error(title, message):
    """Show an error to the user when the dashboard command ran from its shortcut with no console."""
    try:
        if WINDOWS:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
        elif PLATFORM == "darwin":
            osascript = shutil.which("osascript")
            if osascript:
                subprocess.run(
                    [osascript, "-e", "on run argv",
                     "-e", 'display dialog (item 1 of argv) with title (item 2 of argv) buttons {"OK"} default button "OK" with icon stop',
                     "-e", "end run", "--", message, title],
                    capture_output=True, timeout=60,
                )
        else:
            notify = shutil.which("notify-send")
            if notify:
                done = subprocess.run([notify, "--urgency=critical", title, message], capture_output=True, timeout=15)
                if done.returncode == 0:
                    return
            zenity = shutil.which("zenity")
            if zenity:
                subprocess.run([zenity, "--error", f"--title={title}", f"--text={message}"], capture_output=True, timeout=60)
    except (AttributeError, OSError, subprocess.SubprocessError):
        pass


def open_dashboard(state, from_shortcut=False):
    """Make sure the dashboard server runs and open its unlock address in the default browser. Never prints or logs the key."""
    try:
        port, key = dashboard.ensure_running(state)
    except Exception as error:  # noqa: BLE001
        secret = dashboard.read_secret(state)
        message = f"Could not start the dashboard: {dashboard.sanitize(error, secret)}"
        dashboard.log(state, message, secret)
        print(message)
        if from_shortcut or sys.stdout is None:
            notify_error(SHORTCUT_NAME, message)
        return 1
    url = dashboard.unlock_url(port, key)
    ticket_value = url.rsplit("=", 1)[-1]
    try:
        webbrowser.open(url)
    except Exception as error:  # noqa: BLE001
        clean = dashboard.sanitize(dashboard.sanitize(dashboard.sanitize(error, key), url), ticket_value)
        message = f"Could not open the dashboard in a browser: {clean}"
        dashboard.log(state, message, key)
        print(message)
        if from_shortcut or sys.stdout is None:
            notify_error(SHORTCUT_NAME, message)
        return 1
    print(f"Opened the dashboard at {dashboard.plain_url(port)}")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["hook"]:  # t3-workflow hook <runtime> <hook>: what the installed hooks run.
        import t3_hooks
        return t3_hooks.main(argv[1:])
    parser = argparse.ArgumentParser(prog="t3-workflow", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["install", "status", "upgrade", "sweep", "dashboard", "uninstall"])
    parser.add_argument("--home", default=None, help=argparse.SUPPRESS)  # For tests.
    parser.add_argument("--from-shortcut", action="store_true", help=argparse.SUPPRESS)  # Show a dialog on startup errors.
    parser.add_argument("--dry-run", action="store_true",
                        help="show which files would change; for sweep, which worktrees would go and which stay")
    args = parser.parse_args(argv)
    if args.action == "dashboard":
        return open_dashboard(STATE, from_shortcut=args.from_shortcut)
    custom_home = args.home is not None
    installer = Installer(Path.home() if args.home is None else args.home, args.dry_run, custom_home=custom_home)
    if args.action == "status":
        for name, ok in installer.status() + dashboard_status(STATE) + project_status(STATE):
            print(f"  [{'x' if ok else ' '}] {name}")
        for line in worktree_lines(STATE):
            print(f"  {line}")
        problems = [(None, p) for p in health.problems(STATE, scanning=watcher.running(STATE))]
        for home, data in homes.listing(STATE / "homes"):
            problems += [(Path(data["workspace"]).name, p) for p in
                         health.problems(home / "state", scanning=watcher.running(home / "state"))]
        for name, problem in problems:
            print(f"  Problem{f' in {name}' if name else ''}: {problem['part']} failed {problem['failures']} times in a row "
                  f"since {problem['since']}: {problem['lastError']}")
        return 1 if problems else 0
    if args.action == "upgrade":
        lines, ok = upgrade(STATE)
        if installer.is_installed() and not installer.shortcut_ok():
            shortcut_note = installer.set_shortcut(remove=False)
            if installer.changed:
                verb = "would add" if args.dry_run else "added"
                lines.append(f"Dashboard shortcut ({SHORTCUT_NAME}): {verb} ({', '.join(installer.changed)})")
            if shortcut_note:
                lines.append(f"Note: {shortcut_note}")
        for line in lines:
            print(f"  {line}")
        return 0 if ok else 1
    if args.action == "sweep":
        lines, ok = sweep(STATE, args.dry_run)
        for line in lines:
            print(f"  {line}")
        return 0 if ok else 1
    if args.action == "install":
        problems = requirements()
        for problem in problems:
            print("  missing:", problem)
    note = installer.apply(remove=args.action == "uninstall")
    verb = "Would change" if args.dry_run else "Changed"
    print(f"{verb}: " + (", ".join(installer.changed) if installer.changed else "nothing (already up to date)"))
    if note:
        print("Note:", note)
    if args.action == "install":
        print(NEXT_STEPS)
    else:
        print(f"Removed. Backups are in {STATE / 'backups'}; restart T3 Code.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
