"""The sweep of the workers' worktrees, against a real binding, real git repositories and a stand-in T3 database."""
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import flow
import harness
import health
import sweep
import watch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import install  # noqa: E402

PROJECT, ORCH = "app", "orch"
START = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)


def at(minutes):
    return (START + timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def git(cwd, *args):
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(f"git {' '.join(args)} failed: {done.stderr}")
    return done.stdout.strip()


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = root = Path(self.tmp.name).resolve()
        patcher = patch.object(flow, "T3_CACHES", root / "no-t3")  # Never this computer's T3.
        patcher.start()
        self.addCleanup(patcher.stop)
        self.origin = root / "origin.git"
        git(root, "init", "--bare", "-b", "main", str(self.origin))
        self.workspace = root / "app"
        git(root, "clone", str(self.origin), str(self.workspace))
        git(self.workspace, "config", "user.email", "t@example.com")
        git(self.workspace, "config", "user.name", "Test")
        (self.workspace / ".gitignore").write_text("node_modules/\n")
        (self.workspace / "login.ts").write_text("export const a = 1;\n")
        git(self.workspace, "add", ".")
        git(self.workspace, "commit", "-m", "start")
        git(self.workspace, "push", "origin", "main")
        self.db = root / "state" / "harness.sqlite3"
        result = harness.run(["--db", str(self.db)], json.dumps({
            "op": "init", "projectId": PROJECT, "threadId": ORCH, "workspace": str(self.workspace), "repo": "owner/app",
            "requiredChecks": ["acceptance"], "noChecksReason": "Test"}), hub=lambda repo: None,
            jev=lambda config, context, role: {})
        self.assertTrue(result["ok"], result)
        self.native_path = root / "native.sqlite"
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.executescript("""
                CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, project_id TEXT, archived_at TEXT,
                                                                  deleted_at TEXT, payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, thread_id TEXT, status TEXT, requested_at TEXT);
                CREATE TABLE orchestration_v2_projection_messages (thread_id TEXT, role TEXT, created_at TEXT, updated_at TEXT,
                                                                   payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_turn_items (thread_id TEXT, updated_at TEXT);""")

    # The pieces of a sweep

    def worktree(self, name, push=True):
        """A worker's worktree on its own branch, with an ignored node_modules; its branch pushed unless push is False."""
        tree = self.root / "worktrees" / name
        git(self.workspace, "worktree", "add", "-b", f"t3/{name}", str(tree), "origin/main")
        (tree / "login.ts").write_text(f"export const a = '{name}';\n")
        git(tree, "commit", "-am", name)
        if push:
            git(tree, "push", "origin", f"t3/{name}")
        (tree / "node_modules" / "deep").mkdir(parents=True)
        (tree / "node_modules" / "deep" / "index.js").write_text("module.exports = 1;\n")
        return tree

    def thread(self, thread, folder, minutes=0, running=False, deleted=None):
        """A T3 thread working in folder, last moved at START + minutes."""
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, 'p', NULL, ?, ?)",
                       (thread, deleted, json.dumps({"worktreePath": str(folder) if folder else None, "branch": "x"})))
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?)",
                       (f"run-{thread}", thread, "running" if running else "completed", at(minutes)))
            db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?)", (thread, at(minutes)))

    def change(self, edit):
        engine = flow.Flow(self.db)
        try:
            engine.transact(PROJECT, lambda config, state: edit(state), "test")
        finally:
            engine.close()

    def state(self):
        engine = flow.Flow(self.db)
        try:
            return engine.load(PROJECT)[1]
        finally:
            engine.close()

    def task(self, task_id="t1", state="merged", tree=None, plan="M30", **more):
        """A task of plan M30 and its implementer, whose T3 thread is child-<task>."""
        def edit(st):
            st["plans"].setdefault(plan, {"plan": plan, "owns": ["src/"], "dependsOn": [], "status": "open", "started": True})
            worker = f"w-{task_id}"
            st["tasks"][task_id] = {"id": task_id, "plan": plan, "task": f"Task {task_id}", "brief": "", "owns": ["src/"],
                                    "after": [], "kind": "task", "state": state, "rev": 1, "history": [], "pr": 5,
                                    "implementer": worker, **({"worktree": str(tree), "head": git(tree, "rev-parse", "HEAD")}
                                                              if tree else {}), **more}
            st["workers"][worker] = {"id": worker, "token": "x", "role": "implementer", "plan": plan, "task": task_id,
                                     "model": "claude-opus-5-5", "effort": "xhigh", "modelSource": "default",
                                     "childThreadId": f"child-{task_id}", "taskIds": ["task-1"],
                                     "state": "working" if state == "implementing" else "idle", "job": None,
                                     "path": str(tree) if tree else None}
        self.change(edit)
        return f"w-{task_id}"

    def sweep(self, minutes=61, dry_run=False, native=None):
        engine = flow.Flow(self.db)
        native = native or sqlite3.connect(self.native_path)
        try:
            return sweep.run(engine, native, PROJECT, now=START + timedelta(minutes=minutes), dry_run=dry_run,
                             activity=watch.activity)
        finally:
            native.close()
            engine.close()

    def merged(self, name="t1"):
        """A merged task's clean worktree, its branch on GitHub, last moved at START."""
        tree = self.worktree(name)
        self.task(name, tree=tree)
        self.thread(f"child-{name}", tree)
        return tree

    def registered(self):
        return [line.split(" ", 1)[1] for line in git(self.workspace, "worktree", "list", "--porcelain").splitlines()
                if line.startswith("worktree ")]

    # The rule

    def test_a_merged_tasks_clean_pushed_worktree_goes_after_the_grace_with_its_ignored_files_and_its_branch_stays(self):
        tree = self.merged()
        self.assertEqual(self.sweep(59)["removed"], [], "within the grace it stays")
        self.assertTrue(tree.exists())
        result = self.sweep(61)
        self.assertEqual((result["removed"], result["kept"], result["unfinished"]), ([str(tree)], [], []))
        self.assertFalse(tree.exists(), "node_modules went with it")
        self.assertEqual(len(self.registered()), 1, "only the project folder is left")
        self.assertIn("t3/t1", git(self.workspace, "branch", "--list", "t3/t1"), "the branch stays")
        record = self.state()["sweep"]
        self.assertEqual((record["removed"], record["kept"], record["removing"]), (1, [], []))
        self.assertEqual(self.sweep(200)["removed"], [], "nothing is removed twice")
        self.assertEqual(self.state()["sweep"]["removed"], 1)

    def test_a_working_worker_or_an_unfinished_task_keeps_its_worktree_whatever_the_time(self):
        working = self.worktree("t1")
        self.task("t1", state="implementing", tree=working)
        self.thread("child-t1", working)
        waiting = self.worktree("t2")
        self.task("t2", state="review_needed", tree=waiting)
        self.thread("child-t2", waiting)
        result = self.sweep(500)
        self.assertEqual((result["removed"], result["kept"]), ([], []))
        self.assertTrue(working.exists() and waiting.exists())

    def test_an_unfinished_task_naming_the_folder_keeps_it_though_its_own_worker_is_done(self):
        tree = self.merged()
        self.task("t2", state="review_needed", worktree=str(tree))  # A pipeline fix in the same checkout, say.
        self.assertEqual(self.sweep(500)["removed"], [])

    def test_a_run_still_going_keeps_the_worktree(self):
        tree = self.worktree("t1")
        self.task("t1", tree=tree)
        self.thread("child-t1", tree, running=True)
        self.assertEqual(self.sweep(500)["removed"], [])

    def devops(self, plan_status, task_state):
        tree = self.worktree("devops")
        self.task("t1", state=task_state)

        def edit(st):
            st["plans"]["M30"]["status"] = plan_status
            st["workers"]["w-d"] = {"id": "w-d", "token": "x", "role": "devops", "plan": "M30", "task": None,
                                    "model": "claude-sonnet-5-5", "effort": "high", "modelSource": "default",
                                    "childThreadId": "child-d", "taskIds": ["task-d"], "state": "idle", "job": None, "path": None}
            st["devops"]["M30"] = {"worker": "w-d", "state": "idle"}
        self.change(edit)
        self.thread("child-d", tree)
        return tree

    def test_an_idle_devops_of_a_running_plan_keeps_its_worktree(self):
        tree = self.devops("open", "confirmed")
        self.assertEqual(self.sweep(500)["removed"], [])
        self.assertTrue(tree.exists())

    def test_an_idle_devops_of_a_finished_plan_loses_its_worktree_and_a_plan_that_opens_again_gets_a_new_one(self):
        tree = self.devops("done", "merged")
        self.assertEqual(self.sweep(500)["removed"], [str(tree)])
        state = self.state()
        self.assertEqual(state["workers"]["w-d"]["state"], "cancelled")
        self.assertEqual(state["devops"]["M30"], {"worker": None, "state": "none"})
        self.assertEqual(state["calls"], {}, "an idle worker has no run to cancel")

    def test_a_thread_of_the_users_own_in_the_same_folder_keeps_it_and_a_deleted_one_does_not(self):
        tree = self.merged()
        self.thread("mine", tree)
        self.assertEqual(self.sweep(500), {"removed": [], "kept": [], "unfinished": []})
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=? WHERE thread_id='mine'", (at(1),))
        self.assertEqual(self.sweep(500)["removed"], [str(tree)])

    def test_the_project_folder_is_never_removed(self):
        self.task("t1")
        self.thread("child-t1", self.workspace)
        self.assertEqual(self.sweep(500)["removed"], [])
        self.change(lambda st: st.setdefault("sweep", {}).update(removing=[str(self.workspace)]))
        result = self.sweep(600)
        self.assertEqual(result["removed"], [])
        self.assertTrue((self.workspace / "login.ts").exists())
        self.assertIn("project folder", health.read(health.record(self.db.parent, "worktree"))["lastError"])
        self.assertEqual(self.state()["sweep"]["removing"], [], "dropped from the list, never deleted")

    # Nothing is lost

    def test_uncommitted_changes_keep_the_worktree_and_say_why(self):
        modified, untracked = self.merged("t1"), self.merged("t2")
        (modified / "login.ts").write_text("changed\n")
        (untracked / "new.ts").write_text("new\n")
        result = self.sweep(61)
        self.assertEqual(result["removed"], [])
        self.assertEqual(result["kept"], [{"path": str(modified), "why": "uncommitted changes"},
                                          {"path": str(untracked), "why": "uncommitted changes"}])
        self.assertEqual(self.state()["sweep"]["kept"], result["kept"])

    def test_commits_on_no_branch_that_are_not_pushed_keep_the_worktree(self):
        tree = self.worktree("t1", push=False)
        git(tree, "checkout", "--detach")
        (tree / "login.ts").write_text("only here" + "\n")
        git(tree, "commit", "-am", "on no branch")
        self.task("t1", tree=tree, head="0" * 40)
        self.thread("child-t1", tree)
        self.assertEqual(self.sweep(61)["kept"], [{"path": str(tree), "why": "commits that are not pushed"}])
        self.assertTrue(tree.exists())

    def test_a_branchs_commits_that_are_not_pushed_stay_with_the_branch_when_its_worktree_goes(self):
        tree = self.worktree("t1", push=False)
        head = git(tree, "rev-parse", "HEAD")
        self.task("t1", tree=tree, head="0" * 40)
        self.thread("child-t1", tree)
        self.assertEqual(self.sweep(61)["removed"], [str(tree)])
        self.assertEqual(git(self.workspace, "rev-parse", "t3/t1"), head)

    def test_a_head_that_is_a_prs_recorded_head_goes_though_no_remote_branch_holds_it(self):
        tree = self.worktree("t1", push=False)  # GitHub deleted the merged PR's branch; it keeps the PR's head.
        git(tree, "checkout", "--detach")
        self.task("t1", tree=tree)
        self.thread("child-t1", tree)
        self.assertEqual(self.sweep(61)["removed"], [str(tree)])

    def test_a_locked_worktree_is_kept(self):
        tree = self.merged()
        git(self.workspace, "worktree", "lock", "--reason", "mine", str(tree))
        self.assertEqual(self.sweep(61)["kept"], [{"path": str(tree), "why": "locked"}])

    # Removal

    def test_a_deletion_that_stopped_half_way_is_finished_by_the_next_sweep_without_checking_again(self):
        tree = self.merged()
        (tree / "login.ts").unlink()  # Half deleted: it now looks dirty.
        gone = str(self.root / "worktrees" / "long-gone")
        self.change(lambda st: st.setdefault("sweep", {}).update(removing=[str(tree), gone]))
        self.assertEqual(self.sweep(61)["removed"], [str(tree)])
        self.assertFalse(tree.exists())
        self.assertEqual(self.state()["sweep"]["removing"], [], "a path already gone is dropped")

    def test_when_git_cannot_remove_it_the_folder_is_deleted_here_and_git_forgets_it(self):
        tree = self.merged()
        locked = tree / "node_modules" / "deep" / "index.js"
        os.chmod(locked, stat.S_IREAD)
        real = sweep.git

        def refusing(cwd, *args, **options):
            return (1, "", "Filename too long") if args[:2] == ("worktree", "remove") else real(cwd, *args, **options)
        with patch.object(sweep, "git", refusing):
            self.assertEqual(self.sweep(61)["removed"], [str(tree)])
        self.assertFalse(tree.exists())
        self.assertEqual(len(self.registered()), 1)

    def test_a_folder_that_cannot_be_deleted_stays_on_the_list_and_is_a_problem(self):
        tree = self.merged()
        with patch.object(sweep, "rmtree"), patch.object(sweep, "git", side_effect=lambda cwd, *args, **o: (
                (1, "", "in use") if args[:2] == ("worktree", "remove") else (0, "", ""))):
            for minutes in (61, 100, 140):
                with patch.object(sweep, "listed", return_value=({sweep.norm(tree): (str(tree), False)},
                                                                 [sweep.norm(self.workspace), sweep.norm(tree)])), \
                        patch.object(sweep, "keeps", return_value=None):
                    result = self.sweep(minutes)
                self.assertEqual(result["unfinished"], [str(tree)])
        self.assertEqual(self.state()["sweep"]["removing"], [str(tree)])
        (problem,) = health.problems(self.db.parent)
        self.assertEqual(problem["part"], "worktree")

    def test_a_dry_run_changes_nothing_and_says_what_would_go_and_what_stays(self):
        tree, dirty = self.merged("t1"), self.merged("t2")
        (dirty / "new.ts").write_text("new\n")
        version = self.state()["version"]
        result = self.sweep(61, dry_run=True)
        self.assertEqual(result, {"removed": [str(tree)], "kept": [{"path": str(dirty), "why": "uncommitted changes"}],
                                  "unfinished": []})
        self.assertTrue(tree.exists())
        self.assertEqual(self.state()["version"], version)
        self.assertNotIn("sweep", self.state())

    def test_a_t3_that_keeps_no_worktree_for_its_threads_sweeps_nothing(self):
        tree = self.merged()
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("UPDATE orchestration_v2_projection_threads SET payload_json='{}'")
        self.assertEqual(self.sweep(500), {"removed": [], "kept": [], "unfinished": [], "unknown": True})
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("DROP TABLE orchestration_v2_projection_threads")
        self.assertTrue(self.sweep(500)["unknown"])
        self.assertTrue(tree.exists())

    def test_unused_needs_no_git_and_no_t3(self):
        config = {"workspace": str(self.workspace)}
        state = {"tasks": {"t1": {"id": "t1", "plan": "M", "state": "merged"}}, "plans": {}, "workers": {
            "w1": {"id": "w1", "role": "implementer", "task": "t1", "state": "idle", "childThreadId": "c1"}}}
        folder = sweep.norm(self.root / "elsewhere")
        facts = {"c1": {"folder": folder, "deleted": False, "running": False, "since": at(0)}}
        self.assertEqual(sweep.unused(config, state, facts, START + timedelta(minutes=61)), [folder])
        self.assertEqual(sweep.unused(config, state, facts, START + timedelta(minutes=30)), [])
        upper = {"c1": {**facts["c1"], "folder": sweep.norm(str(self.root / "ELSEWHERE").replace("\\", "/"))}}
        if os.name == "nt":  # Windows compares folders without case or separators.
            self.assertEqual(sweep.unused(config, state, upper, START + timedelta(minutes=61)), [folder])

    def test_the_watchers_sweep_removes_two_at_most_and_goes_on_at_its_next_pass(self):
        trees = [self.merged(name) for name in ("t1", "t2", "t3")]
        engine, native, swept = flow.Flow(self.db), sqlite3.connect(self.native_path), {}
        try:
            first = watch.sweeps(engine, native, swept, now=START + timedelta(minutes=61))
            self.assertEqual((len(first), swept), (2, {}), "the rest waits for the next pass, not for 30 minutes")
            second = watch.sweeps(engine, native, swept, now=START + timedelta(minutes=62))
        finally:
            native.close()
            engine.close()
        self.assertEqual(len(second), 1)
        self.assertFalse(any(tree.exists() for tree in trees))
        self.assertEqual(self.state()["sweep"]["removed"], 3)

    def test_a_sweep_that_changes_nothing_writes_nothing_and_a_missing_project_folder_is_no_problem(self):
        dirty = self.merged()
        (dirty / "new.ts").write_text("new\n")
        self.sweep(61)
        version = self.state()["version"]
        self.sweep(200)
        self.assertEqual(self.state()["version"], version)
        self.change(lambda st: None)
        engine = flow.Flow(self.db)
        try:
            engine.db.execute("UPDATE projects SET config=json_set(config, '$.workspace', ?)", (str(self.root / "gone"),))
            engine.db.commit()
        finally:
            engine.close()
        self.assertEqual(self.sweep(300), {"removed": [], "kept": [], "unfinished": []})

    def test_untracked_files_keep_the_worktree_though_git_is_told_to_hide_them(self):
        tree = self.merged()
        git(self.workspace, "config", "status.showUntrackedFiles", "no")
        (tree / "new.ts").write_text("new\n")
        self.assertEqual(self.sweep(61)["kept"], [{"path": str(tree), "why": "uncommitted changes"}])

    # The watcher and the user

    def test_the_watcher_sweeps_on_its_first_pass_then_at_most_every_30_minutes_whatever_the_control_state(self):
        self.merged()
        swept, runs = {}, []
        real = sweep.run
        with patch.object(sweep, "run", side_effect=lambda *a, **k: runs.append(k["now"]) or real(*a, **k)):
            engine = flow.Flow(self.db)
            native = sqlite3.connect(self.native_path)
            try:
                self.assertEqual(watch.sweeps(engine, native, swept, now=START + timedelta(minutes=61)),
                                 [(PROJECT, str(self.root / "worktrees" / "t1"))])
                watch.sweeps(engine, native, swept, now=START + timedelta(minutes=80))
                watch.sweeps(engine, native, swept, now=START + timedelta(minutes=92))
            finally:
                native.close()
                engine.close()
        self.assertEqual(runs, [START + timedelta(minutes=61), START + timedelta(minutes=92)])
        self.assertEqual(self.state()["control"], "paused")

    def test_a_failing_sweep_is_counted_and_never_stops_the_watcher(self):
        engine = flow.Flow(self.db)
        try:
            with patch.object(sweep, "run", side_effect=OSError("git is gone")):
                self.assertEqual(watch.sweeps(engine, None, {}, now=START), [])
        finally:
            engine.close()
        self.assertIn("git is gone", health.read(health.record(self.db.parent, "worktree"))["lastError"])

    def test_status_shows_what_the_sweeps_removed_and_why_each_unused_worktree_stays(self):
        engine = flow.Flow(self.db)
        try:
            self.assertNotIn("worktrees", engine.status(PROJECT, {}), "nothing to say")
        finally:
            engine.close()
        self.merged("t1")
        dirty = self.merged("t2")
        (dirty / "new.ts").write_text("new\n")
        self.sweep(61)
        engine = flow.Flow(self.db)
        try:
            self.assertEqual(engine.status(PROJECT, {})["worktrees"], {"removed": 1, "kept": 1})
        finally:
            engine.close()
        home = self.root / "state" / "homes" / "app-x"
        (home / "state").mkdir(parents=True)
        (home / "home.json").write_text(json.dumps({"project": PROJECT, "workspace": str(self.workspace)}))
        with closing(sqlite3.connect(self.db)) as source, closing(sqlite3.connect(home / "state" / "harness.sqlite3")) as copy:
            source.backup(copy)
        self.assertEqual(install.worktree_lines(self.root / "state"),
                         ["app: the workflow removed 1 unused worktree",
                          f"app keeps the unused worktree {dirty}: uncommitted changes"])

    def test_the_sweep_command_runs_each_projects_sweep_and_a_dry_run_changes_nothing(self):
        tree = self.merged()
        state = self.root / "state"
        t3 = self.root / "t3home" / "userdata"
        t3.mkdir(parents=True)
        (t3 / "statev2.sqlite").write_bytes(self.native_path.read_bytes())
        # The command's own sweep runs in another process, which reads T3's database where T3CODE_HOME says.
        with patch.dict(os.environ, {"T3CODE_HOME": str(self.root / "t3home")}), patch.object(install, "STATE", state):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(install.main(["sweep", "--dry-run", "--home", str(self.root)]), 0)
            self.assertIn(f"app: would remove {tree}", out.getvalue())
            self.assertTrue(tree.exists(), "a dry run removes nothing")
        self.assertEqual(install.swept_lines("app", {"removed": [], "kept": [], "unfinished": []}, False),
                         ["app: no unused worktree to remove"])


if __name__ == "__main__":
    unittest.main()
