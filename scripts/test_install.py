"""The installer against a temporary home folder."""
import contextlib
import ctypes
import io
import json
import os
from pathlib import Path
import plistlib
import struct
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import install  # noqa: E402


def make_fake_lnk(path, target, arguments="", icon=""):
    """Write a minimal MS-SHLLINK (.lnk) file in a test fake so _read_lnk reads it without running PowerShell."""
    flags = 0x02 | 0x80  # HasLinkInfo | IsUnicode
    if arguments:
        flags |= 0x20
    if icon:
        flags |= 0x40
    header = struct.pack("<I", 0x4C) + install.LNK_CLSID + struct.pack("<I", flags) + b"\x00" * 52
    vol_id = struct.pack("<IIIIB", 17, 0, 0, 16, 0)
    ansi_offset = 36 + len(vol_id)
    ansi_bytes = target.encode("latin-1", errors="replace") + b"\x00"
    uni_offset = ansi_offset + len(ansi_bytes)
    uni_bytes = target.encode("utf-16-le") + b"\x00\x00"
    info_size = uni_offset + len(uni_bytes)
    link_info = (struct.pack("<IIIIIIIII", info_size, 0x24, 1, 36, ansi_offset, 0, 0, uni_offset, 0)
                 + vol_id + ansi_bytes + uni_bytes)
    parts = [header, link_info]
    if arguments:
        parts.append(struct.pack("<H", len(arguments)) + arguments.encode("utf-16-le"))
    if icon:
        icon_path = icon.rsplit(",", 1)[0]
        parts.append(struct.pack("<H", len(icon_path)) + icon_path.encode("utf-16-le"))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(b"".join(parts))


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        (self.home / ".codex").mkdir()
        self.other = {"matcher": "Bash", "hooks": [{"type": "command", "command": "graphify hook-check"}]}
        old = {"hooks": [{"type": "command", "command": "python E:/x/scripts/t3_hooks.py codex user_prompt_submit"}]}
        (self.home / ".codex" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [self.other], "UserPromptSubmit": [old]}}))
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "CLAUDE.md").write_text(f"# Mine\n\n{install.BEGIN}\nold path\n{install.END}\n\nkeep me\n")
        t3 = self.home / ".t3"
        (t3 / "userdata").mkdir(parents=True)
        (t3 / "caches").mkdir()
        (t3 / "userdata" / "settings.json").write_text(json.dumps({"providerInstances": {"acpRegistry_goose": {"driver": "acpRegistry"}}}))
        # An approved OpenRouter model T3 lists, and one it does not, which install adds to goose's custom models.
        patch.object(install.Installer, "goose_models", return_value=["vendor/listed-model", "vendor/unlisted-model"]).start()
        (t3 / "caches" / "acpRegistry_goose.json").write_text(json.dumps({"models": [{"slug": "vendor/listed-model"}]}))
        patch.object(install.Installer, "t3_running", return_value=False).start()
        patch.object(install, "STATE", self.home / "workflow" / "state").start()  # Backups land in the temp folder.
        self.ps_calls = []
        self._real_which = install.shutil.which

        def fake_run(args, **kwargs):
            if any("WScript.Shell" in str(a) for a in args):
                env = kwargs.get("env") or {}
                self.ps_calls.append((list(args), dict(env)))
                make_fake_lnk(env["T3_SC_PATH"], env["T3_SC_TARGET"], env.get("T3_SC_ARGS", ""), env.get("T3_SC_ICON", ""))
                return install.subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return install.subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        patch.object(install.subprocess, "run", side_effect=fake_run).start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        self.temp.cleanup()

    def run_installer(self, action):
        installer = install.Installer(self.home)
        installer.apply(remove=action == "uninstall")
        return installer

    def test_status_names_a_health_problem_and_exits_non_zero(self):
        import contextlib
        import io
        import health
        with patch.object(install, "STATE", self.home / "state"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["status", "--home", str(self.home)]), 0)
            self.assertNotIn("Problem", out.getvalue())
            for _ in range(3):
                health.failed(self.home / "state", "scan", "database is locked")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["status", "--home", str(self.home)]), 1)
            self.assertIn("Problem: scan failed 3 times in a row", out.getvalue())
            self.assertIn("database is locked", out.getvalue())

    def test_upgrade_moves_each_project_into_its_own_copy_and_brings_each_copy_to_this_version(self):
        import contextlib
        import io
        import flow
        import homes
        import store
        state = install.STATE
        workspace = self.home / "my app"
        (workspace / ".git").mkdir(parents=True)
        with patch.object(flow, "T3_CACHES", self.home / "no-t3"):
            engine = flow.Flow(state / "harness.sqlite3", hub=lambda repo: None, jev=lambda config, context, role: {})
            engine.orchestrator({"op": "init", "projectId": "app", "threadId": "orch", "workspace": str(workspace),
                                 "repo": "owner/app", "requiredChecks": ["acceptance"], "noChecksReason": "Test"})
            engine.close()

        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = install.main([*argv, "--home", str(self.home)])
            return code, out.getvalue()
        code, out = run("status")
        self.assertIn("my app is still in the shared data: run t3-workflow upgrade", out)
        code, out = run("upgrade")
        self.assertEqual(code, 0)
        (home, data), = homes.listing(state / "homes")
        self.assertIn(f"my app: moved into its own folder {home}", out)
        db = store.connect(state / "harness.sqlite3", readonly=True)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone(), (0,))
        db.close()
        self.assertIn("[x] my app: its own copy, this version", run("status")[1])
        (home / "scripts" / "flow.py").write_text("# older\n")
        self.assertIn("[ ] my app: its own copy is an older version: run t3-workflow upgrade", run("status")[1])
        self.assertIn("my app: brought to this version", run("upgrade")[1])
        self.assertIn("[x] my app: its own copy, this version", run("status")[1])

    def test_a_project_that_cannot_move_is_named_and_the_others_still_move(self):
        import contextlib
        import io
        with patch.object(install, "shared_bindings", return_value=[("a", "/w/first"), ("b", "/w/second")]), \
                patch.object(install.homes, "move", side_effect=[install.homes.Failed("locked"), Path("/h/second")]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["upgrade", "--home", str(self.home)]), 1)
        self.assertIn("first: not moved, it stays in the shared data: Failed: locked", out.getvalue())
        self.assertIn("second: moved into its own folder", out.getvalue())

    def test_the_command_runs_a_hook(self):
        import t3_hooks
        with patch.object(t3_hooks, "main", return_value=0) as hook:
            self.assertEqual(install.main(["hook", "codex", "stop"]), 0)
        hook.assert_called_once_with(["codex", "stop"])

    def test_the_hooks_call_the_installed_command_in_place_of_the_python_file(self):
        import shlex
        command = str(self.home / "bin" / "t3-workflow")
        with patch.object(install.shutil, "which", lambda name: command if name == "t3-workflow" else None), \
                patch.object(install, "WINDOWS", False):
            self.run_installer("install")
            self.assertEqual(self.run_installer("install").changed, [])
        claude = json.loads((self.home / ".claude" / "settings.json").read_text())
        self.assertEqual(claude["hooks"]["Stop"][0]["hooks"][0]["command"], shlex.join([command, "hook", "claude", "stop"]))
        codex = json.loads((self.home / ".codex" / "hooks.json").read_text())
        commands = [h["command"] for groups in codex["hooks"].values() for g in groups for h in g["hooks"]]
        self.assertFalse([c for c in commands if "t3_hooks.py" in c], "the old Python-file hook is replaced")
        self.assertIn(shlex.join([command, "hook", "codex", "user_prompt_submit"]), commands)

    def test_the_hooks_call_the_running_command_when_it_is_not_on_path(self):
        # uv warns, but installs, when its tool folder is not on PATH.
        running = self.home / "tools" / "t3-workflow.exe"
        running.parent.mkdir()
        running.write_text("")
        with patch.object(install.shutil, "which", return_value=None), patch.object(install.sys, "argv", [str(running), "install"]), \
                patch.object(install, "WINDOWS", False):
            self.run_installer("install")
        claude = json.loads((self.home / ".claude" / "settings.json").read_text())
        import shlex
        self.assertEqual(shlex.split(claude["hooks"]["Stop"][0]["hooks"][0]["command"]),
                         [str(running.resolve()), "hook", "claude", "stop"])

    def test_install_is_idempotent_and_keeps_other_hooks_in_place(self):
        self.assertTrue(self.run_installer("install").changed)
        self.assertEqual(self.run_installer("install").changed, [])
        codex = json.loads((self.home / ".codex" / "hooks.json").read_text())["hooks"]
        self.assertEqual(codex["PreToolUse"][0], self.other, "other hooks keep their place")
        self.assertIn("mcp__", codex["PreToolUse"][1]["matcher"])
        self.assertNotIn("E:/x", json.dumps(codex), "the old workflow's Codex hook is replaced")
        for event, hook in (("PreToolUse", "pre_tool_use"), ("UserPromptSubmit", "user_prompt_submit"), ("Stop", "stop")):
            (ours,) = [g for g in codex[event] if install.ours(g)]
            command = ours["hooks"][0]["command"]
            self.assertTrue(command.endswith(f"codex {hook}"), command)
            if install.WINDOWS:
                self.assertNotIn('"', command, "Codex on Windows cannot start a hook whose first word is quoted")
        claude = json.loads((self.home / ".claude" / "settings.json").read_text())["hooks"]
        self.assertEqual(claude["PreToolUse"][0]["matcher"], "*")
        self.assertTrue(claude["Stop"][0]["hooks"][0]["command"].endswith("claude stop"))  # The orchestrator's held-report reminder.
        text = (self.home / ".claude" / "CLAUDE.md").read_text()
        self.assertIn("session-default.md", text)
        self.assertNotIn("old path", text)
        self.assertTrue(text.startswith("# Mine") and "keep me" in text)
        self.assertTrue((self.home / ".codex" / "AGENTS.md").read_text().startswith(install.BEGIN))
        goose = json.loads((self.home / ".t3" / "userdata" / "settings.json").read_text())
        self.assertEqual(goose["providerInstances"]["acpRegistry_goose"]["config"]["customModels"], ["vendor/unlisted-model"])
        self.assertTrue(all(ok for _, ok in install.Installer(self.home).status()[:4]))

    def test_install_adds_the_codex_hooks_without_a_hooks_file_and_uninstall_creates_none(self):
        (self.home / ".codex" / "hooks.json").unlink()
        self.run_installer("install")
        codex = json.loads((self.home / ".codex" / "hooks.json").read_text())["hooks"]
        self.assertEqual(sorted(codex), ["PreToolUse", "Stop", "UserPromptSubmit"])
        self.assertTrue(dict(install.Installer(self.home).status())["Codex hooks"])
        (self.home / ".codex" / "hooks.json").unlink()
        self.run_installer("uninstall")
        self.assertFalse((self.home / ".codex" / "hooks.json").exists())

    def test_uninstall_removes_only_workflow_entries(self):
        self.run_installer("install")
        self.run_installer("uninstall")
        codex = json.loads((self.home / ".codex" / "hooks.json").read_text())["hooks"]
        self.assertEqual(codex, {"PreToolUse": [self.other]})
        self.assertNotIn("t3_hooks.py", (self.home / ".claude" / "settings.json").read_text())
        self.assertNotIn(install.BEGIN, (self.home / ".claude" / "CLAUDE.md").read_text())
        goose = json.loads((self.home / ".t3" / "userdata" / "settings.json").read_text())
        self.assertEqual(goose["providerInstances"]["acpRegistry_goose"]["config"]["customModels"], [])

    def test_the_watcher_starts_at_logon_on_windows_in_place_of_the_capacity_watcher(self):
        with patch.object(install, "WINDOWS", True):
            old = self.home / install.STARTUP / "t3-capacity-watch.cmd"
            old.parent.mkdir(parents=True)
            old.write_text('@start "" "pythonw.exe" "E:/x/scripts/capacity_watch.py"')
            self.run_installer("install")
            startup = self.home / install.STARTUP / "t3-workflow-watch.cmd"
            self.assertIn("watch.py", startup.read_text())
            self.assertFalse(old.exists())
            self.assertTrue(dict(install.Installer(self.home).status())["Watcher at logon"])
            self.run_installer("uninstall")
            self.assertFalse(startup.exists())

    def test_the_watcher_starts_at_logon_on_macos_from_a_launch_agent(self):
        import plistlib
        with patch.object(install, "WINDOWS", False), patch.object(install, "PLATFORM", "darwin"):
            self.run_installer("install")
            agent = self.home / "Library" / "LaunchAgents" / "com.t3-workflow.watch.plist"
            plist = plistlib.loads(agent.read_bytes())
            self.assertEqual(plist["ProgramArguments"][1:], [str(install.WATCH_SCRIPT)])
            self.assertTrue(plist["RunAtLoad"])
            self.assertTrue(dict(install.Installer(self.home).status())["Watcher at logon"])
            self.run_installer("uninstall")
            self.assertFalse(agent.exists())

    def test_the_watcher_starts_at_logon_on_linux_from_an_enabled_systemd_user_unit(self):
        calls = []
        with patch.object(install, "WINDOWS", False), patch.object(install, "PLATFORM", "linux"), \
                patch.object(install.shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl" else None), \
                patch.object(install.subprocess, "run",
                             lambda args, **kwargs: calls.append(args) or install.subprocess.CompletedProcess(args, 0)):
            self.run_installer("install")
            unit = self.home / ".config" / "systemd" / "user" / "t3-workflow-watch.service"
            self.assertIn(f'"{install.WATCH_SCRIPT}"', unit.read_text())
            self.assertIn(["systemctl", "--user", "enable", "t3-workflow-watch.service"], calls)
            self.assertTrue(dict(install.Installer(self.home).status())["Watcher at logon"])
            self.run_installer("uninstall")
            self.assertIn(["systemctl", "--user", "disable", "t3-workflow-watch.service"], calls)
            self.assertFalse(unit.exists())

    def test_the_requirements_are_python_git_gh_and_claude(self):
        def which(tool):
            return None if tool == "gh" else f"/bin/{tool}"
        with patch.object(install.shutil, "which", which):
            self.assertEqual(install.requirements(), ["`gh` is not on PATH."])

    def test_the_orchestrator_needs_claude_or_codex_not_both(self):
        signed_in = install.subprocess.CompletedProcess(["gh"], 0)
        for missing in (("claude",), ("codex",), ("claude", "codex")):
            with patch.object(install.shutil, "which", lambda tool, m=missing: None if tool in m else f"/bin/{tool}"), \
                    patch.object(install.subprocess, "run", return_value=signed_in):
                problems = install.requirements()
            if len(missing) == 1:
                self.assertEqual(problems, [], missing)
            else:
                self.assertEqual(problems, ["Neither `claude` nor `codex` is on PATH: the orchestrator runs on one of them."])

    def test_dashboard_action_starts_server_opens_unlock_url_and_never_prints_the_key(self):
        import contextlib
        import io
        import dashboard
        secret = dashboard.ensure_state(install.STATE, default_port=52345)["key"]
        opened = []
        out = io.StringIO()
        with patch.object(install.dashboard, "ensure_running", return_value=(52345, secret)), \
                patch.object(install.webbrowser, "open", side_effect=opened.append), \
                contextlib.redirect_stdout(out):
            self.assertEqual(install.main(["dashboard", "--home", str(self.home)]), 0)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].startswith("http://127.0.0.1:52345/unlock?ticket="), "a ticket for one opening")
        self.assertNotIn(secret, opened[0])
        printed = out.getvalue()
        self.assertIn("http://127.0.0.1:52345/", printed)
        self.assertNotIn(secret, printed)
        self.assertNotIn("unlock", printed)

    def test_status_shows_dashboard_address_and_state_and_uninstall_stops_and_removes_its_files(self):
        import contextlib
        import io
        import dashboard
        import watcher
        secret = dashboard.ensure_state(install.STATE, default_port=52400)["key"]
        (install.STATE / dashboard.LOG_FILE).write_text("started\n", encoding="utf-8")
        (install.STATE / dashboard.PID_FILE).write_text("999999", encoding="utf-8")
        # Not running:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(install.main(["status", "--home", str(self.home)]), 0)
        self.assertIn("[ ] Dashboard (http://127.0.0.1:52400/): not running", out.getvalue())
        self.assertNotIn(secret, out.getvalue())
        # Running (simulated with lock held):
        lock = watcher.hold(install.STATE, dashboard.LOCK)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["status", "--home", str(self.home)]), 0)
        finally:
            lock.close()
        self.assertIn("[x] Dashboard (http://127.0.0.1:52400/): running", out.getvalue())
        self.assertNotIn(secret, out.getvalue())
        # Uninstall stops the server and removes its files.
        with patch.object(install.dashboard, "stop", return_value=True) as stop:
            self.run_installer("uninstall")
        stop.assert_called_once_with(install.STATE)
        for path in dashboard.state_files(install.STATE):
            self.assertFalse(path.exists(), path)
        # The watcher runs on until logoff: a marker keeps it from starting the server again, until the next install.
        self.assertFalse(dashboard.wanted(install.STATE))
        self.run_installer("install")
        self.assertTrue(dashboard.wanted(install.STATE))

    def test_windows_shortcut_lifecycle_dry_run_upgrade_and_failure_note(self):
        with patch.object(install, "WINDOWS", True), \
                patch.object(install.shutil, "which", lambda name: "C:/Windows/System32/powershell.exe" if name == "powershell" else None):
            desktop = self.home / "Desktop" / f"{install.SHORTCUT_NAME}.lnk"
            programs = self.home / install.WIN_PROGRAMS / f"{install.SHORTCUT_NAME}.lnk"
            legacy_desktop = self.home / "Desktop" / "T3 Workflow dashboard.lnk"
            legacy_desktop.parent.mkdir(parents=True, exist_ok=True)
            legacy_desktop.write_bytes(b"old")
            # Dry run reports what would change and writes nothing (nor calls PowerShell).
            self.ps_calls.clear()
            dry = install.Installer(self.home, dry_run=True)
            self.assertIsNone(dry.apply(remove=False))
            self.assertIn(str(desktop), dry.changed)
            self.assertIn(str(programs), dry.changed)
            self.assertEqual(self.ps_calls, [])
            self.assertFalse(desktop.exists())
            self.assertFalse(programs.exists())
            self.assertFalse(dict(install.Installer(self.home).status())[f"Dashboard shortcut ({install.SHORTCUT_NAME})"])

            # Install creates both .lnk files with the command and icon, holding no secret or address,
            # and removes the legacy shortcut name.
            note = self.run_installer("install")
            self.assertFalse(legacy_desktop.exists())
            self.assertTrue(desktop.is_file())
            self.assertTrue(programs.is_file())
            self.assertEqual(len(self.ps_calls), 2)
            for path in (desktop, programs):
                info = install._read_lnk(path)
                self.assertEqual(os.path.normcase(info["target"]), os.path.normcase(str(install.windows_python())))
                self.assertIn(str(install.INSTALL_SCRIPT), info["arguments"])
                self.assertIn("dashboard", info["arguments"])
                self.assertNotIn("127.0.0.1", info["arguments"])
                self.assertNotIn("unlock", info["arguments"])
                self.assertEqual(os.path.normcase(info["icon"]), os.path.normcase(str(install.ICON_ICO)))
            self.assertTrue(dict(install.Installer(self.home).status())[f"Dashboard shortcut ({install.SHORTCUT_NAME})"])
            status_out = io.StringIO()
            with contextlib.redirect_stdout(status_out):
                self.assertEqual(install.main(["status", "--home", str(self.home)]), 0)
            self.assertIn(f"[x] Dashboard shortcut ({install.SHORTCUT_NAME})", status_out.getvalue())
            # Idempotent: repeat install makes no change and does not invoke PowerShell again.
            self.ps_calls.clear()
            self.assertEqual(self.run_installer("install").changed, [])
            self.assertEqual(self.ps_calls, [])

            # Upgrade adds a missing shortcut when the workflow is installed (and dry-run upgrade leaves it alone).
            desktop.unlink()
            self.assertFalse(dict(install.Installer(self.home).status())[f"Dashboard shortcut ({install.SHORTCUT_NAME})"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["upgrade", "--dry-run", "--home", str(self.home)]), 0)
            self.assertIn("would add", out.getvalue())
            self.assertFalse(desktop.exists())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["upgrade", "--home", str(self.home)]), 0)
            self.assertIn("added", out.getvalue())
            self.assertTrue(desktop.is_file())

            # Uninstall dry-run leaves shortcuts in place; real uninstall removes both.
            dry_rm = install.Installer(self.home, dry_run=True)
            dry_rm.apply(remove=True)
            self.assertIn(str(desktop), dry_rm.changed)
            self.assertTrue(desktop.is_file() and programs.is_file())
            self.run_installer("uninstall")
            self.assertFalse(desktop.exists())
            self.assertFalse(programs.exists())
            # After uninstall (workflow no longer installed), upgrade does not recreate shortcuts.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["upgrade", "--home", str(self.home)]), 0)
            self.assertFalse(desktop.exists())
            self.assertFalse(programs.exists())

            # When PowerShell fails, install still succeeds and returns a note naming what to run instead.
            with patch.object(install.subprocess, "run",
                              return_value=install.subprocess.CompletedProcess(["powershell"], 1, stdout="", stderr="COM denied")):
                installer = install.Installer(self.home)
                fail_note = installer.apply(remove=False)
            self.assertIsNotNone(fail_note)
            self.assertIn(install.SHORTCUT_NAME, fail_note)
            self.assertIn("t3-workflow dashboard", fail_note)
            self.assertFalse(desktop.exists())
            self.assertTrue(dict(install.Installer(self.home).status())["Claude hooks"])
            # Also when powershell is missing from PATH:
            with patch.object(install.shutil, "which", return_value=None):
                fail_note = install.Installer(self.home).set_shortcut(remove=False)
            self.assertIn("t3-workflow dashboard", fail_note)

    def test_windows_known_folder_and_registry_lookup_never_override_custom_home(self):
        moved_desktop = self.home / "Synced" / "Desktop"
        moved_programs = self.home / "Synced" / "Programs"
        # With custom_home=True (--home), neither ctypes nor winreg is consulted.
        with patch.object(install, "WINDOWS", True), \
                patch.object(install, "_windows_known_folder", side_effect=AssertionError("must not query Windows")):
            paths = install.Installer(self.home, custom_home=True).windows_shortcut_paths()
        self.assertEqual(paths, [self.home / "Desktop" / f"{install.SHORTCUT_NAME}.lnk",
                                 self.home / install.WIN_PROGRAMS / f"{install.SHORTCUT_NAME}.lnk"])
        # With custom_home=False, SHGetKnownFolderPath is used first (mocked through ctypes).
        fake_ptr_values = {
            "Desktop": str(moved_desktop),
            "Programs": str(moved_programs),
        }
        import uuid
        guid_map = {uuid.UUID(guid).bytes_le: kind for kind, (guid, _) in install.KNOWN_FOLDERS.items()}
        freed = []

        def fake_shget(guid_buf, flags, token, out_ptr):
            kind = guid_map[bytes(guid_buf)[:16]]
            out_ptr._obj.value = 1 if kind == "Desktop" else 2
            return 0

        fake_windll = types.SimpleNamespace(
            shell32=types.SimpleNamespace(SHGetKnownFolderPath=fake_shget),
            ole32=types.SimpleNamespace(CoTaskMemFree=lambda p: freed.append(p.value)),
        )
        with patch.object(install, "WINDOWS", True), \
                patch.object(ctypes, "windll", fake_windll, create=True), \
                patch.object(ctypes, "wstring_at", lambda v: fake_ptr_values["Desktop" if v == 1 else "Programs"]):
            paths = install.Installer(self.home, custom_home=False).windows_shortcut_paths()
        self.assertEqual(paths, [moved_desktop / f"{install.SHORTCUT_NAME}.lnk", moved_programs / f"{install.SHORTCUT_NAME}.lnk"])
        self.assertEqual(freed, [1, 2])
        # When SHGetKnownFolderPath fails, User Shell Folders via winreg is used.
        reg_desktop = self.home / "RegDesktop"
        reg_programs = self.home / "RegPrograms"

        class FakeKey:
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        fake_winreg = types.SimpleNamespace(
            HKEY_CURRENT_USER=object(),
            OpenKey=lambda root, sub: FakeKey(),
            QueryValueEx=lambda key, name: (str(reg_desktop if name == "Desktop" else reg_programs), 1),
        )
        broken_windll = types.SimpleNamespace(
            shell32=types.SimpleNamespace(SHGetKnownFolderPath=lambda *a: -1),
            ole32=types.SimpleNamespace(CoTaskMemFree=lambda *a: None),
        )
        with patch.object(install, "WINDOWS", True), \
                patch.object(ctypes, "windll", broken_windll, create=True), \
                patch.dict(sys.modules, {"winreg": fake_winreg}):
            paths = install.Installer(self.home, custom_home=False).windows_shortcut_paths()
        self.assertEqual(paths, [reg_desktop / f"{install.SHORTCUT_NAME}.lnk", reg_programs / f"{install.SHORTCUT_NAME}.lnk"])

    def test_macos_shortcut_lifecycle_dry_run_upgrade_and_failure_note(self):
        with patch.object(install, "WINDOWS", False), patch.object(install, "PLATFORM", "darwin"):
            app = self.home / "Applications" / f"{install.SHORTCUT_NAME}.app"
            plist_path = app / "Contents" / "Info.plist"
            exec_path = app / "Contents" / "MacOS" / install.MAC_EXEC
            # Dry run reports files and creates nothing.
            dry = install.Installer(self.home, dry_run=True)
            dry.apply(remove=False)
            self.assertIn(str(plist_path), dry.changed)
            self.assertIn(str(exec_path), dry.changed)
            self.assertFalse(app.exists())
            # Install creates the .app bundle with plist, script and icon; no secret or address.
            self.run_installer("install")
            self.assertTrue(plist_path.is_file() and exec_path.is_file())
            plist = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(plist["CFBundleName"], install.SHORTCUT_NAME)
            self.assertEqual(plist["CFBundleExecutable"], install.MAC_EXEC)
            self.assertEqual(plist["CFBundleIconFile"], install.ICON_ICNS.name)
            self.assertTrue((app / "Contents" / "Resources" / install.ICON_ICNS.name).is_file())
            script = exec_path.read_text(encoding="utf-8")
            self.assertIn(str(install.INSTALL_SCRIPT), script)
            self.assertIn("dashboard", script)
            self.assertNotIn("127.0.0.1", script)
            self.assertTrue(dict(install.Installer(self.home).status())[f"Dashboard shortcut ({install.SHORTCUT_NAME})"])
            # Idempotent:
            self.assertEqual(self.run_installer("install").changed, [])
            # Upgrade adds it back when missing while installed:
            exec_path.unlink()
            self.assertFalse(dict(install.Installer(self.home).status())[f"Dashboard shortcut ({install.SHORTCUT_NAME})"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["upgrade", "--home", str(self.home)]), 0)
            self.assertIn("added", out.getvalue())
            self.assertTrue(exec_path.is_file())
            # Uninstall dry-run keeps it; real uninstall removes the bundle.
            dry_rm = install.Installer(self.home, dry_run=True)
            dry_rm.apply(remove=True)
            self.assertIn(str(app), dry_rm.changed)
            self.assertTrue(app.exists())
            self.run_installer("uninstall")
            self.assertFalse(app.exists())
            # Failure note when writing fails:
            with patch.object(install.Installer, "write_raw", side_effect=OSError("read-only")):
                note = install.Installer(self.home).set_shortcut(remove=False)
            self.assertIn(install.SHORTCUT_NAME, note)
            self.assertIn("t3-workflow dashboard", note)

    def test_linux_shortcut_lifecycle_desktop_copy_dry_run_upgrade_and_failure_note(self):
        with patch.object(install, "WINDOWS", False), patch.object(install, "PLATFORM", "linux"), \
                patch.object(install.shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl" else None):
            app_file = self.home / ".local" / "share" / "applications" / "t3-workflow-dashboard.desktop"
            desktop_dir = self.home / "Desktop"
            desktop_file = desktop_dir / "t3-workflow-dashboard.desktop"
            # Without a Desktop folder, only the applications entry is created.
            self.run_installer("install")
            self.assertTrue(app_file.is_file())
            self.assertFalse(desktop_file.exists())
            entry = app_file.read_text(encoding="utf-8")
            self.assertIn(f"Name={install.SHORTCUT_NAME}", entry)
            self.assertIn(install.desktop_quote(install.INSTALL_SCRIPT), entry)
            self.assertIn("dashboard", entry)
            self.assertIn(f"Icon={install.ICON_PNG}", entry)
            self.assertNotIn("127.0.0.1", entry)
            self.assertTrue(dict(install.Installer(self.home).status())[f"Dashboard shortcut ({install.SHORTCUT_NAME})"])

            # When a Desktop folder exists, install also places a copy there (dry-run writes nothing).
            desktop_dir.mkdir()
            self.assertFalse(dict(install.Installer(self.home).status())[f"Dashboard shortcut ({install.SHORTCUT_NAME})"])
            dry = install.Installer(self.home, dry_run=True)
            dry.apply(remove=False)
            self.assertIn(str(desktop_file), dry.changed)
            self.assertFalse(desktop_file.exists())
            self.run_installer("install")
            self.assertTrue(desktop_file.is_file())
            if os.name != "nt":
                self.assertTrue(desktop_file.stat().st_mode & 0o111)
            self.assertTrue(dict(install.Installer(self.home).status())[f"Dashboard shortcut ({install.SHORTCUT_NAME})"])
            self.assertEqual(self.run_installer("install").changed, [])

            # Upgrade restores a missing shortcut while installed.
            desktop_file.unlink()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(install.main(["upgrade", "--home", str(self.home)]), 0)
            self.assertIn("added", out.getvalue())
            self.assertTrue(desktop_file.is_file())

            # Uninstall removes both files.
            self.run_installer("uninstall")
            self.assertFalse(app_file.exists())
            self.assertFalse(desktop_file.exists())

            # xdg-user-dir DESKTOP is used when custom_home=False (never when --home is given).
            xdg_desktop = self.home / "Bureau"
            with patch.object(install.shutil, "which", lambda name: "/usr/bin/xdg-user-dir" if name == "xdg-user-dir" else None), \
                    patch.object(install.subprocess, "run",
                                 return_value=install.subprocess.CompletedProcess(["xdg-user-dir"], 0, stdout=f"{xdg_desktop}\n", stderr="")):
                self.assertEqual(install.Installer(self.home, custom_home=False).linux_desktop_dir(), xdg_desktop)
                self.assertEqual(install.Installer(self.home, custom_home=True).linux_desktop_dir(), self.home / "Desktop")

            # Failure note when writing fails:
            with patch.object(install.Installer, "write_raw", side_effect=OSError("disk full")):
                note = install.Installer(self.home).set_shortcut(remove=False)
            self.assertIn(install.SHORTCUT_NAME, note)
            self.assertIn("t3-workflow dashboard", note)

    def test_open_dashboard_failure_from_shortcut_notifies_per_os_logs_and_hides_secret(self):
        import dashboard
        secret = dashboard.ensure_state(install.STATE, default_port=52399)["key"]
        boom = RuntimeError(f"failed with secret {secret}")

        # Windows: MessageBoxW via ctypes
        boxes = []
        fake_windll = types.SimpleNamespace(
            user32=types.SimpleNamespace(MessageBoxW=lambda hwnd, msg, title, flags: boxes.append((title, msg, flags)) or 1)
        )
        with patch.object(install, "WINDOWS", True), \
                patch.object(ctypes, "windll", fake_windll, create=True), \
                patch.object(install.dashboard, "ensure_running", side_effect=boom), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(install.main(["dashboard", "--from-shortcut", "--home", str(self.home)]), 1)
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0][0], install.SHORTCUT_NAME)
        self.assertIn("Could not start the dashboard", boxes[0][1])
        self.assertNotIn(secret, boxes[0][1])
        logged = (install.STATE / dashboard.LOG_FILE).read_text(encoding="utf-8")
        self.assertIn("Could not start the dashboard", logged)
        self.assertNotIn(secret, logged)
        # Under pythonw.exe (sys.stdout is None), the message box also shows even without --from-shortcut.
        boxes.clear()
        with patch.object(install, "WINDOWS", True), \
                patch.object(ctypes, "windll", fake_windll, create=True), \
                patch.object(install.dashboard, "ensure_running", side_effect=boom), \
                patch.object(install.sys, "stdout", None):
            self.assertEqual(install.main(["dashboard", "--home", str(self.home)]), 1)
        self.assertEqual(len(boxes), 1)
        self.assertNotIn(secret, boxes[0][1])

        # macOS: osascript
        mac_calls = []
        with patch.object(install, "WINDOWS", False), patch.object(install, "PLATFORM", "darwin"), \
                patch.object(install.shutil, "which", lambda name: "/usr/bin/osascript" if name == "osascript" else None), \
                patch.object(install.subprocess, "run",
                             side_effect=lambda args, **kw: mac_calls.append(args) or install.subprocess.CompletedProcess(args, 0)), \
                patch.object(install.dashboard, "ensure_running", side_effect=boom), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(install.main(["dashboard", "--from-shortcut", "--home", str(self.home)]), 1)
        self.assertEqual(len(mac_calls), 1)
        self.assertEqual(mac_calls[0][0], "/usr/bin/osascript")
        self.assertIn(install.SHORTCUT_NAME, mac_calls[0])
        self.assertFalse(any(secret in str(a) for a in mac_calls[0]))

        # Linux: notify-send first, then zenity fallback when notify-send is absent.
        linux_calls = []
        with patch.object(install, "WINDOWS", False), patch.object(install, "PLATFORM", "linux"), \
                patch.object(install.shutil, "which", lambda name: "/usr/bin/notify-send" if name == "notify-send" else None), \
                patch.object(install.subprocess, "run",
                             side_effect=lambda args, **kw: linux_calls.append(args) or install.subprocess.CompletedProcess(args, 0)), \
                patch.object(install.dashboard, "ensure_running", side_effect=boom), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(install.main(["dashboard", "--from-shortcut", "--home", str(self.home)]), 1)
        self.assertEqual(linux_calls[0][0], "/usr/bin/notify-send")
        self.assertFalse(any(secret in str(a) for a in linux_calls[0]))

        linux_calls.clear()
        with patch.object(install, "WINDOWS", False), patch.object(install, "PLATFORM", "linux"), \
                patch.object(install.shutil, "which", lambda name: "/usr/bin/zenity" if name == "zenity" else None), \
                patch.object(install.subprocess, "run",
                             side_effect=lambda args, **kw: linux_calls.append(args) or install.subprocess.CompletedProcess(args, 0)), \
                patch.object(install.dashboard, "ensure_running", side_effect=boom), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(install.main(["dashboard", "--from-shortcut", "--home", str(self.home)]), 1)
        self.assertEqual(linux_calls[0][0], "/usr/bin/zenity")
        self.assertFalse(any(secret in str(a) for a in linux_calls[0]))

    def test_next_steps_names_the_shortcut_and_icon_assets_are_valid(self):
        self.assertIn(install.SHORTCUT_NAME, install.NEXT_STEPS)
        png = install.ICON_PNG.read_bytes()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        w, h = struct.unpack_from(">II", png, 16)
        self.assertEqual((w, h), (256, 256))
        ico = install.ICON_ICO.read_bytes()
        reserved, kind, count = struct.unpack_from("<HHH", ico, 0)
        self.assertEqual((reserved, kind, count), (0, 1, 4))
        icns = install.ICON_ICNS.read_bytes()
        self.assertTrue(icns.startswith(b"icns"))


if __name__ == "__main__":
    unittest.main()
