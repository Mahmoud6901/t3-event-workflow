"""The watcher against a real binding and a stand-in T3 projection database."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import flow
import harness
import health
import watch

PROJECT, ORCH = "app", "orch"
START = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)


def at(minutes):
    return (START + timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class NoWindowTests(unittest.TestCase):
    def test_git_opens_no_console_window(self):
        """The watcher has no console, so on Windows a console program it starts without this flag flashes a terminal."""
        with patch.object(subprocess, "run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as run:
            flow.git(".", "status")
        self.assertEqual(run.call_args.kwargs.get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def test_t3_send_opens_no_console_window(self):
        """The watcher has no console, so on Windows a console program it starts without this flag flashes a terminal."""
        with patch.object(subprocess, "run", return_value=MagicMock(returncode=0, stdout="{}", stderr="")) as run:
            watch.t3_send("thread", "hello")
        self.assertEqual(run.call_args.kwargs.get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0))


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        patcher = patch.object(flow, "T3_CACHES", root / "no-t3")  # Never this computer's T3.
        patcher.start()
        self.addCleanup(patcher.stop)
        (root / "app").mkdir()
        self.db = root / "state" / "harness.sqlite3"
        self.op("init", workspace=str(root / "app"), repo="owner/app", requiredChecks=["acceptance"], noChecksReason="Test")
        self.op("control", action="activate", authorization="Go.")
        self.op("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        (call,) = self.op("next")["calls"]
        self.worker, self.target = call["worker"], call["arguments"]["target"]
        self.op("done", results=[{"call": call["call"], "taskId": "task-1", "childThreadId": "child"}])
        self.native_path = root / "native.sqlite"
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.executescript("""
                CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, thread_id TEXT, status TEXT, requested_at TEXT);
                CREATE TABLE orchestration_v2_projection_messages (thread_id TEXT, role TEXT, created_at TEXT, updated_at TEXT,
                                                                   payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_turn_items (thread_id TEXT, updated_at TEXT);
                CREATE TABLE orchestration_v2_projection_runtime_requests (
                    runtime_request_id TEXT, thread_id TEXT, node_id TEXT, provider_turn_id TEXT, kind TEXT, status TEXT,
                    created_at TEXT, resolved_at TEXT, payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_subagents (
                    subagent_id TEXT, status TEXT, completed_at TEXT, payload_json TEXT);""")
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('run-1', 'child', 'running', ?)", (at(0),))
        self.moved(1)
        self.sent = []
        patcher = patch.object(flow, "T3_STATE", self.native_path)  # next's own look at T3's requests.
        patcher.start()
        self.addCleanup(patcher.stop)

    def op(self, op, **fields):
        result = harness.run(["--db", str(self.db)], json.dumps({"op": op, "projectId": PROJECT, "threadId": ORCH, **fields}),
                             hub=lambda repo: None, jev=lambda config, context, role: {})
        self.assertTrue(result["ok"], result)
        return result

    def test_branch_checks_leave_the_watcher_free_and_retry_the_wake_without_repeating_the_check(self):
        started, release = threading.Event(), threading.Event()
        workers = []

        def check(branch, required, sha):
            workers.append(threading.current_thread())
            started.set()
            release.wait(10)
            return {"status": "failed", "failed": ["acceptance"]}

        hub = MagicMock()
        hub.branch_ci.side_effect = check
        send = MagicMock(side_effect=[OSError("offline"), None])
        with closing(flow.Flow(self.db, hub=lambda repo: hub)) as engine:
            engine.transact(PROJECT, lambda c, s: s.update(ciRecheck=[{"branch": "main", "sha": "abc"}]), "merge")
            self.op("control", action="pause")
            with patch.object(watch.threading, "Thread") as thread:
                self.assertEqual(watch.branch_checks(engine, send), [])
                thread.assert_not_called()
            self.op("control", action="resume", authorization="Go.")
            try:
                self.assertEqual(watch.branch_checks(engine, send), [])
                self.assertTrue(started.wait(5))
                self.assertEqual(watch.branch_checks(engine, send), [])
                self.assertTrue(workers[0].is_alive())
            finally:
                release.set()
                for worker in workers:
                    worker.join(10)
            self.assertEqual(watch.branch_checks(engine, send), [])
            self.assertEqual(watch.branch_checks(engine, send), [PROJECT])
            self.assertEqual(watch.branch_checks(engine, send), [])
            hub.branch_ci.assert_called_once_with("main", ["acceptance"], sha="abc")
            self.assertEqual(send.call_args.args[0], ORCH)
            self.assertIn("use t3 workflow", send.call_args.args[1])

    def moved(self, minutes):
        """The child thread did something (a tool call, say) at START + minutes."""
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES ('child', ?)", (at(minutes),))

    def scan(self, minutes, send=None):
        engine = flow.Flow(self.db)
        native = sqlite3.connect(self.native_path)
        try:
            return watch.scan(engine, native, send or (lambda thread, text: self.sent.append((thread, text))),
                              now=START + timedelta(minutes=minutes))
        finally:
            native.close()
            engine.close()

    def test_a_worker_quiet_past_its_minutes_is_named_to_the_orchestrator_once_per_quiet_spell(self):
        self.op("control", action="pause")  # Paused, nobody is replaced: the quiet worker is only told.
        self.assertEqual(self.scan(20), [])
        self.assertEqual(self.scan(40), [self.worker])
        ((thread, text),) = self.sent
        self.assertEqual(thread, ORCH)
        self.assertIn("use t3 workflow", text)
        self.assertIn(self.worker, text)
        step = self.op("next")
        self.assertEqual(step["calls"], [])
        self.assertTrue(any(self.worker in line and "restart Fix the login typo" in line for line in step["tell"]),
                        step["tell"])
        self.assertEqual(self.scan(50), [], "one message per quiet spell")
        self.moved(55)
        self.assertEqual(self.scan(90), [self.worker], "moving again starts a new spell")

    def test_an_active_bindings_quiet_worker_wakes_the_orchestrator_whose_next_replaces_it(self):
        self.assertEqual(self.scan(40), [self.worker])
        self.assertEqual(len(self.sent), 1)
        step = self.op("next")
        self.assertEqual([(c["tool"], c["worker"]) for c in step["calls"]][0], ("task_cancel", self.worker))
        (fresh,) = [c for c in step["calls"] if c["tool"] == "delegate_task"]
        self.assertNotEqual(fresh["worker"], self.worker)
        self.assertIn(f"{self.worker}, the implementer of Fix the login typo (M30) was quiet since {at(1)}, so it was "
                      f"stopped and a new implementer took over.", step["tell"])
        self.assertEqual(self.scan(90), [], "the stopped worker is not watched")

    def test_a_worker_whose_run_ended_is_left_to_its_wake(self):
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("UPDATE orchestration_v2_projection_runs SET status='completed'")
        self.assertEqual(self.scan(120), [])

    def ended(self, minutes, words="Delegated task task-1 (M30: Fix the login typo) in child thread child [completed]:"):
        """The child's run ended, and T3 left its notice on the orchestrator's thread at START + minutes."""
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("UPDATE orchestration_v2_projection_runs SET status='completed'")
            db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, 'user', ?, ?, ?)", (ORCH, at(minutes), at(minutes), json.dumps({
                "role": "user", "createdBy": "agent", "creationSource": "server", "text": f"{words}\nDone.",
                "delegatedCompletion": {"parentRunId": "run-orch-1", "generation": 1, "taskIds": ["task-1"]}})))

    def repair(self, minutes):
        """One pass's repair and its wake: (the workers recorded, the projects woken)."""
        engine = flow.Flow(self.db)
        native = sqlite3.connect(self.native_path)
        try:
            recorded = watch.repair(engine, native, now=START + timedelta(minutes=minutes))
            return recorded, watch.lates(engine, lambda thread, text: self.sent.append((thread, text)))
        finally:
            native.close()
            engine.close()

    def test_a_workers_end_the_hook_missed_is_recorded_after_a_while_and_the_orchestrator_woken_once(self):
        self.ended(30)
        self.assertEqual(self.repair(35), ([], []), "the orchestrator's own turn reads a fresh notice")
        self.assertEqual(self.repair(41), ([self.worker], [PROJECT]))
        ((thread, text),) = self.sent
        self.assertEqual(thread, ORCH)
        self.assertIn("use t3 workflow", text)
        self.assertIn('{"op":"next"}', text)
        self.assertEqual(self.repair(45), ([], []), "recorded once, woken once")
        (nudge,) = self.op("next")["calls"]
        self.assertEqual(nudge["tool"], "t3_thread_send", "next acts on the end: the implementer has not reported")

    def test_a_late_end_at_a_quota_is_read_from_when_its_notice_was_written_not_from_when_it_is_recorded(self):
        # The notice is from 2026-11-10, so its "resets 8:10am" is long past: read from today, it would be tomorrow's.
        self.ended(30, "Delegated task task-1 (M30: Fix the login typo) in child thread child [failed]:\n"
                       "You've hit your 5-hour limit · resets 8:10am")
        self.assertEqual(self.repair(41), ([self.worker], [PROJECT]))
        (fresh,) = self.op("next")["calls"]
        self.assertEqual(fresh["tool"], "delegate_task", "its run stopped at a quota: no follow-up")
        self.assertIn(fresh["arguments"]["target"]["model"], flow.PAIR, "the account's limit reset long ago: no stand-in")
        engine = flow.Flow(self.db)
        try:
            self.assertFalse(engine.load(PROJECT)[1].get("limits"), "a reset already past is not learned")
        finally:
            engine.close()

    def test_a_late_end_next_already_acted_on_wakes_nobody(self):
        self.ended(30)
        engine = flow.Flow(self.db)
        native = sqlite3.connect(self.native_path)
        try:
            self.assertEqual(watch.repair(engine, native, now=START + timedelta(minutes=41)), [self.worker])
        finally:
            native.close()
            engine.close()
        self.op("next")
        self.assertEqual(self.repair(42), ([], []))
        self.assertEqual(self.sent, [])

    def interrupted(self, minutes, words):
        """The child's run was interrupted at START + minutes, of which T3 leaves no notice."""
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("UPDATE orchestration_v2_projection_runs SET status='interrupted'")
            db.execute("INSERT INTO orchestration_v2_projection_subagents VALUES ('task-1', 'interrupted', ?, ?)",
                       (at(minutes), json.dumps({"result": words})))

    def test_a_worker_someone_stopped_in_t3_is_recorded_and_its_task_waits_for_the_user(self):
        for words in ("Running the tests.\n\nStopped by user", "Stopped by an agent: No plan is needed.\nIt is done directly."):
            with self.subTest(words):
                self.setUp()
                self.interrupted(30, words)
                self.assertEqual(self.repair(35), ([], []))
                self.assertEqual(self.repair(41), ([self.worker], [PROJECT]))
                self.assertEqual(self.repair(45), ([], []), "recorded once, woken once")
                step = self.op("next")
                self.assertEqual(step["calls"], [], "it is not started again against their will")
                self.assertIn("Fix the login typo (M30) is blocked: its implementer was stopped in T3. Say restart to give "
                              "it a new implementer, or drop it.", step["tell"])

    def test_a_worker_t3_interrupted_by_itself_is_asked_to_finish(self):
        self.interrupted(30, "Waiting for the full checks to finish.")
        self.assertEqual(self.repair(41), ([self.worker], [PROJECT]))
        (nudge,) = self.op("next")["calls"]
        self.assertEqual(nudge["tool"], "t3_thread_send")

    def test_a_stopped_worker_that_went_on_is_not_recorded_as_ended(self):
        self.interrupted(30, "Stopped by user")
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('run-2', 'child', 'running', ?)", (at(32),))
        self.assertEqual(self.repair(60), ([], []))

    def test_an_end_the_hook_recorded_is_left_alone(self):
        self.ended(30)
        self.op("ended", taskId="task-1", status="completed")
        self.assertEqual(self.repair(41), ([], []))

    def stopped(self, minutes, words="⚠ Individual quota reached. Resets in 1h10m."):
        """The orchestrator's own turn failed at START + minutes, ending on `words` (by default its model's quota)."""
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('run-orch-2', ?, 'failed', ?)", (ORCH, at(minutes)))
            db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, 'assistant', ?, ?, ?)",
                       (ORCH, at(minutes), at(minutes), json.dumps({"role": "assistant", "text": words})))

    def stalls(self, minutes):
        """One pass's check of the orchestrator's own stopped turn: the projects woken."""
        engine = flow.Flow(self.db)
        native = sqlite3.connect(self.native_path)
        try:
            return watch.stalls(engine, native, lambda thread, text: self.sent.append((thread, text)),
                                now=START + timedelta(minutes=minutes))
        finally:
            native.close()
            engine.close()

    def test_an_orchestrator_stopped_at_its_own_limit_is_woken_once_it_resets_when_work_waits(self):
        self.op("ended", taskId="task-1", status="completed")  # The hook recorded it; the orchestrator's turn then failed.
        self.stopped(30)
        self.assertEqual(self.stalls(60), [], "its limit has not reset yet")
        self.assertEqual(self.stalls(101), [PROJECT])
        ((thread, text),) = self.sent
        self.assertEqual(thread, ORCH)
        self.assertIn("use t3 workflow", text)
        self.assertIn('{"op":"next"}', text)
        self.assertEqual(self.stalls(110), [], "once per stopped turn")
        (nudge,) = self.op("next")["calls"]
        self.assertEqual(nudge["tool"], "t3_thread_send", "next acts on the end it could not act on before")

    def test_a_stopped_turn_with_no_work_waiting_or_not_stopped_at_a_limit_wakes_nobody(self):
        self.stopped(30)
        self.assertEqual(self.stalls(101), [], "nothing waits for next")
        self.op("ended", taskId="task-1", status="completed")
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("DELETE FROM orchestration_v2_projection_messages WHERE role='assistant'")
        self.stopped(40, words="The provider session closed unexpectedly.")
        self.assertEqual(self.stalls(200), [], "a turn that failed for another reason is T3's to resume")
        self.assertEqual(self.sent, [])

    def test_a_failed_send_is_tried_again_on_each_pass_and_keeps_failing_into_a_problem(self):
        down = MagicMock(side_effect=OSError("T3 refused"))
        for minutes in (40, 41, 42):
            self.assertEqual(self.scan(minutes, send=down), [])
        (problem,) = health.problems(self.db.parent)
        self.assertEqual((problem["part"], problem["lastError"]), ("send", "OSError: T3 refused"))
        self.assertEqual(self.scan(43), [self.worker])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(health.problems(self.db.parent), [])

    def asked(self, minutes, request="req-1", kind="command"):
        """The child's turn asked for the user's approval at START + minutes, and stopped there."""
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?, 'child', 'node-1', 'turn-1', ?, "
                       "'pending', ?, NULL, '{}')", (request, kind, at(minutes)))

    def answered(self, request="req-1"):
        with closing(sqlite3.connect(self.native_path)) as db, db:
            db.execute("UPDATE orchestration_v2_projection_runtime_requests SET status='resolved' WHERE runtime_request_id=?",
                       (request,))

    def waits(self, minutes):
        engine = flow.Flow(self.db)
        native = sqlite3.connect(self.native_path)
        try:
            return watch.waits(engine, native, lambda thread, text: self.sent.append((thread, text)),
                               now=START + timedelta(minutes=minutes))
        finally:
            native.close()
            engine.close()

    def state(self):
        engine = flow.Flow(self.db)
        try:
            return engine.load(PROJECT)[1]
        finally:
            engine.close()

    def moved_on(self, step):
        """next's one call for a worker moved on past an approval, after checking nothing else came with it."""
        (call,) = step["calls"]
        self.assertEqual((call["tool"], call["worker"]), ("t3_thread_send", self.worker))
        self.assertEqual((call["arguments"]["threadId"], call["arguments"]["mode"]), ("child", "restart"))
        self.assertEqual(call["arguments"]["clientRequestId"], call["call"])
        return call

    def test_a_worker_that_waited_15_minutes_for_an_approval_is_told_to_go_on_without_it_and_the_user_told(self):
        self.asked(2)
        self.assertEqual(self.waits(16), [], "under 15 minutes nothing happens")
        self.assertEqual(self.waits(17), [self.worker])
        ((thread, text),) = self.sent
        self.assertEqual(thread, ORCH)
        self.assertIn(f"use t3 workflow: {self.worker}, the implementer of Fix the login typo (M30) has waited 15 minutes "
                      "for your approval of a command.", text)
        self.assertIn('{"op":"next"}', text)
        self.assertEqual(self.waits(18), [], "the orchestrator is woken once")
        step = self.op("next")
        words = self.moved_on(step)["arguments"]["message"]
        for part in ("did not answer your request for approval of a command within 15 minutes and is away",
                     "do not ask for one again in this job", "Go on without that command",
                     "Finish the job as your brief says", "what you left undone"):
            self.assertIn(part, words)
        self.assertIn(f"{self.worker}, the implementer of Fix the login typo (M30) waited 15 minutes for your approval of "
                      "a command, so it was told to go on without it.", step["tell"])
        self.op("done", results=[{"call": step["calls"][0]["call"], "taskId": "task-2"}])
        state = self.state()
        self.assertEqual(state["workers"][self.worker]["state"], "working", "not cancelled, not replaced")
        self.assertEqual(len(state["workers"]), 1)
        self.assertEqual(state["tasks"][state["workers"][self.worker]["task"]]["state"], "implementing")
        self.assertEqual(self.waits(60), [], "once per job")
        self.assertEqual(self.op("next")["calls"], [])

    def test_a_restart_not_made_is_withdrawn_once_the_user_answers_the_approval(self):
        self.asked(2)
        self.waits(17)
        self.moved_on(self.op("next"))  # The orchestrator's turn stopped before it made the call.
        self.assertEqual(len(self.op("next")["calls"]), 1, "it stays a call while the worker still waits")
        self.answered()
        self.assertEqual(self.op("next")["calls"], [], "made now, it would interrupt a turn that waits for nothing")
        self.assertEqual(self.state()["workers"][self.worker]["state"], "working")

    def test_a_restart_t3_refused_is_withdrawn_once_the_waiting_turn_ended(self):
        self.asked(2)
        self.waits(17)
        self.moved_on(self.op("next"))  # T3 refuses it: the turn ended first, so there is none to restart.
        self.assertTrue(self.op("ended", taskId="task-1", status="completed")["new"], "the end is the worker's own")
        self.assertFalse([c for c in self.op("next")["calls"] if c["arguments"].get("mode") == "restart"])

    def test_a_request_that_is_not_an_approval_is_left_alone(self):
        self.asked(2, kind="user_input")
        self.asked(3, request="req-2", kind="mcp-elicitation")
        self.assertEqual(self.waits(60), [])
        self.assertEqual(self.sent, [])

    def test_an_approval_the_user_gave_is_not_acted_on(self):
        self.asked(2)
        self.answered()
        self.assertEqual(self.waits(60), [], "answered before the watcher saw it")
        self.asked(20, request="req-2")
        self.assertEqual(self.waits(36), [self.worker])
        self.answered("req-2")
        step = self.op("next")  # next itself looks at T3's requests.
        self.assertEqual(step["calls"], [])
        self.assertFalse(any("go on" in line for line in step["tell"]), step["tell"])

    def test_a_wait_the_watcher_sees_answered_is_withdrawn_even_when_next_cannot_read_t3(self):
        self.asked(2)
        self.assertEqual(self.waits(17), [self.worker])
        self.answered()
        self.assertEqual(self.waits(18), [])
        self.assertFalse(self.state()["workers"][self.worker]["wait"]["move"])
        with patch.object(flow, "T3_STATE", Path(self.tmp.name) / "no-t3.sqlite"):
            self.assertEqual(self.op("next")["calls"], [])

    def test_while_t3_cannot_be_read_next_moves_the_worker_on_as_if_still_waiting(self):
        self.asked(2)
        self.waits(17)
        with patch.object(flow, "T3_STATE", Path(self.tmp.name) / "no-t3.sqlite"):
            self.moved_on(self.op("next"))

    def test_a_second_wait_in_the_same_job_falls_to_the_quiet_rule_and_a_new_job_is_moved_on_again(self):
        self.asked(2)
        self.waits(17)
        step = self.op("next")
        self.op("done", results=[{"call": self.moved_on(step)["call"], "taskId": "task-2"}])
        self.moved(20)
        self.asked(25, request="req-2")
        self.assertEqual(self.waits(50), [], "moved on once per job")
        self.assertEqual(self.scan(56), [self.worker], "the quiet rule deals with it")
        step = self.op("next")
        self.assertEqual([c["tool"] for c in step["calls"]], ["task_cancel", "delegate_task"])

    def test_a_new_job_of_the_same_worker_is_moved_on_again_past_a_new_request_only(self):
        self.asked(2)
        self.waits(17)
        step = self.op("next")
        self.op("done", results=[{"call": self.moved_on(step)["call"], "taskId": "task-2"}])
        engine = flow.Flow(self.db)
        try:
            engine.transact(PROJECT, lambda config, state: state["workers"][self.worker].update(
                job={"kind": "fix", "reported": False, "nudged": 0}), "test")
        finally:
            engine.close()
        self.assertEqual(self.waits(60), [], "the request it was moved on past, still pending in T3, is not a new wait")
        self.asked(61, request="req-3", kind="file-change")
        self.assertEqual(self.waits(77), [self.worker])
        self.assertIn("Go on without that file change", self.moved_on(self.op("next"))["arguments"]["message"])

    def test_a_paused_binding_only_tells_the_user_of_the_wait_once(self):
        self.op("control", action="pause")
        self.asked(2)
        self.assertEqual(self.waits(17), [self.worker])
        step = self.op("next")
        self.assertEqual(step["calls"], [])
        self.assertIn(f"{self.worker}, the implementer of Fix the login typo (M30) has waited since {at(2)} for your "
                      "approval of a command. Answer it in T3, or say restart Fix the login typo to replace it.", step["tell"])
        self.assertEqual(self.waits(40), [])
        self.assertEqual(self.op("next")["tell"], [])

    def test_the_end_of_the_turn_the_restart_interrupted_does_not_hand_the_work_back(self):
        self.asked(2)
        self.waits(17)
        restart = self.moved_on(self.op("next"))["call"]
        # T3 gave the restart a task of its own: the interrupted one is an older run.
        self.op("done", results=[{"call": restart, "taskId": "task-2"}])
        self.assertFalse(self.op("ended", taskId="task-1", status="interrupted")["new"])
        self.assertEqual(self.op("next")["calls"], [])
        self.assertEqual(self.state()["workers"][self.worker]["state"], "working")

    def test_without_a_new_task_the_interrupted_turns_end_is_not_the_workers_and_a_later_end_is(self):
        self.asked(2)
        self.waits(17)
        restart = self.moved_on(self.op("next"))["call"]
        self.op("done", results=[{"call": restart}])
        self.assertFalse(self.op("ended", taskId="task-1", status="interrupted", at=at(18))["new"])
        self.assertEqual(self.op("next")["calls"], [])
        self.ended(18, "Delegated task task-1 (M30: Fix the login typo) in child thread child [interrupted]:")
        self.assertEqual(self.repair(40), ([], []), "the watcher does not record that notice late either")
        self.interrupted(18, "Stopped by an agent")
        self.assertEqual(self.repair(40), ([], []), "nor the interruption the workflow asked for itself")
        self.assertTrue(self.op("ended", taskId="task-1", status="completed", at=at(45))["new"])
        (nudge,) = self.op("next")["calls"]
        self.assertEqual((nudge["tool"], nudge["arguments"]["mode"]), ("t3_thread_send", "queue"),
                         "the worker's own end: it has not reported")

    def test_an_interrupted_end_recorded_before_the_restart_was_confirmed_is_dropped(self):
        self.asked(2)
        self.waits(17)
        restart = self.moved_on(self.op("next"))["call"]
        self.assertTrue(self.op("ended", taskId="task-1", status="cancelled")["new"])
        self.op("done", results=[{"call": restart}])
        self.assertEqual(self.op("next")["calls"], [])
        self.assertEqual(self.state()["workers"][self.worker]["state"], "working")

    def test_a_worker_both_waiting_and_quiet_is_moved_on_not_replaced(self):
        self.asked(1)
        self.assertEqual(self.scan(40), [self.worker])
        self.assertEqual(self.waits(40), [self.worker])
        step = self.op("next")
        self.moved_on(step)
        self.assertFalse(any("stopped" in line for line in step["tell"]), step["tell"])
        self.assertEqual(len(self.state()["workers"]), 1)

    def test_a_worker_due_to_be_moved_on_is_not_also_named_quiet(self):
        self.asked(1)
        self.assertEqual(self.waits(20), [self.worker])
        self.assertEqual(self.scan(40), [])

    def watch_once(self, native=None):
        with patch.object(watch, "DEFAULT_DB", self.db), patch.object(watch, "NATIVE_DB", native or self.native_path), \
                patch.object(watch, "LOG", self.db.parent / "watch.log"), patch.object(watch, "t3_running", return_value=True), \
                patch.object(watch, "t3_send", MagicMock()), patch.object(sys, "argv", ["watch.py", "--once"]):
            self.assertEqual(watch.main(), 0)

    def test_each_pass_keeps_every_projects_own_watcher_alive(self):
        import dashboard
        root = Path(self.tmp.name) / "state" / "homes"
        for name in ("app-1", "shop-2"):
            (root / name / "state").mkdir(parents=True)
            (root / name / "home.json").write_text(json.dumps({"project": name, "workspace": str(root / name)}))
        ensure = MagicMock(return_value=False)
        with patch.object(watch, "HOMES", root), patch.object(watch.watcher, "ensure", ensure):
            self.watch_once()
        self.assertEqual([c.args for c in ensure.call_args_list], [
            (self.db.parent, watch.DASHBOARD_SCRIPT, dashboard.LOCK),
            *[(root / n / "state", root / n / "scripts" / "watch.py") for n in ("app-1", "shop-2")],
        ])

    def test_each_pass_keeps_the_dashboard_alive_even_while_t3_is_closed(self):
        import dashboard
        root = Path(self.tmp.name) / "state" / "homes"
        root.mkdir(parents=True)
        ensure = MagicMock(return_value=False)
        with patch.object(watch, "HOMES", root), patch.object(watch.watcher, "ensure", ensure), \
                patch.object(watch, "DEFAULT_DB", self.db), patch.object(watch, "NATIVE_DB", self.native_path), \
                patch.object(watch, "LOG", self.db.parent / "watch.log"), patch.object(watch, "t3_running", return_value=False), \
                patch.object(sys, "argv", ["watch.py", "--once"]):
            self.assertEqual(watch.main(), 0)
        self.assertEqual([c.args for c in ensure.call_args_list],
                         [(self.db.parent, watch.DASHBOARD_SCRIPT, dashboard.LOCK)])

    def test_after_an_uninstall_the_watcher_starts_no_dashboard_server(self):
        import dashboard
        root = Path(self.tmp.name) / "state" / "homes"
        root.mkdir(parents=True)
        (self.db.parent / dashboard.OFF_FILE).write_text("", encoding="utf-8")
        ensure = MagicMock(return_value=False)
        with patch.object(watch, "HOMES", root), patch.object(watch.watcher, "ensure", ensure):
            self.watch_once()
        self.assertEqual(ensure.call_args_list, [])

    def test_a_watcher_whose_code_changed_ends_so_the_new_code_starts(self):
        with patch.object(watch, "code_version", side_effect=["before", "after"]), patch.object(watch.time, "sleep") as sleep, \
                patch.object(watch, "DEFAULT_DB", self.db), patch.object(watch, "NATIVE_DB", self.native_path), \
                patch.object(watch, "LOG", self.db.parent / "watch.log"), patch.object(watch, "t3_running", return_value=True), \
                patch.object(watch, "t3_send", MagicMock()), patch.object(sys, "argv", ["watch.py"]):
            self.assertEqual(watch.main(), 0)
        sleep.assert_not_called()
        self.assertIn("code changed", (self.db.parent / "watch.log").read_text())

    def test_a_pass_that_keeps_failing_is_a_problem_and_a_good_pass_clears_it(self):
        broken = Path(self.tmp.name) / "not-a-database.sqlite"
        broken.write_text("not sqlite")
        for _ in range(3):
            self.watch_once(broken)
        (problem,) = health.problems(self.db.parent)
        self.assertEqual((problem["part"], problem["failures"]), ("scan", 3))
        self.watch_once()
        self.assertEqual(health.problems(self.db.parent), [])

    def test_watcher_stays_silent_for_workers_cancelled_by_stop_while_stopped_and_after_resume(self):
        self.op("control", action="stop", authorization="Stop the workflow.")
        # Even when T3 still shows the cancelled worker as running, quiet, waiting for approval, or with a late end:
        self.asked(2)
        self.assertEqual(self.scan(40), [])
        self.assertEqual(self.waits(20), [])
        self.ended(30)
        self.assertEqual(self.repair(45), ([], []))
        self.stopped(30)
        self.assertEqual(self.stalls(101), [])
        engine = flow.Flow(self.db)
        try:
            self.assertFalse(engine.quiet(PROJECT, self.worker, at(1), 30)["send"])
            self.assertFalse(engine.waited(PROJECT, self.worker, "req-1", "command", at(2))["send"])
            self.assertFalse(engine.late_wake(PROJECT)["send"])
            self.assertFalse(engine.stall_wake(PROJECT, "run-orch-2")["send"])
            self.assertFalse(engine.reset_wake(PROJECT)["send"])
        finally:
            engine.close()
        self.assertEqual(self.sent, [])
        # Record the cancel call and resume: watcher still stays silent about the old stop-cancelled worker.
        (cancel,) = self.op("next")["calls"]
        self.assertEqual(cancel["tool"], "task_cancel")
        self.op("done", results=[{"call": cancel["call"]}])
        self.op("control", action="resume", authorization="Resume.")
        (fresh,) = self.op("next")["calls"]
        self.op("done", results=[{"call": fresh["call"], "taskId": "task-2", "childThreadId": "child-2"}])
        self.assertEqual(self.scan(40), [])
        self.assertEqual(self.waits(20), [])
        self.assertEqual(self.repair(45), ([], []))
        self.assertEqual(self.stalls(101), [])
        self.assertEqual(self.sent, [])

    def test_watcher_wakes_once_when_model_change_save_times_out_and_skips_quiet_or_wait(self):
        # Change implementer effort so the working worker is asked to save for a model change.
        with patch.object(flow, "now", return_value=START.isoformat(timespec="seconds")):
            picked = self.op("pick", role="implementer", effort="medium", authorization="Medium effort.")
            self.assertEqual(len(picked["restarting"]), 1)
            (save_call,) = self.op("next")["calls"]
            self.assertEqual(save_call["arguments"]["mode"], "restart")
            self.op("done", results=[{"call": save_call["call"], "taskId": "task-save"}])
        # While saving, watcher neither flags the worker quiet nor moves it on past an approval.
        self.asked(2)
        self.assertEqual(self.scan(40), [])
        self.assertEqual(self.waits(20), [])
        engine = flow.Flow(self.db)
        try:
            self.assertEqual(watch.saves(engine, lambda t, m: self.sent.append((t, m)),
                                         now=START + timedelta(minutes=flow.SAVE_MINUTES - 1)), [])
            self.assertEqual(watch.saves(engine, lambda t, m: self.sent.append((t, m)),
                                         now=START + timedelta(minutes=flow.SAVE_MINUTES)), [PROJECT])
            self.assertEqual(watch.saves(engine, lambda t, m: self.sent.append((t, m)),
                                         now=START + timedelta(minutes=flow.SAVE_MINUTES + 5)), [],
                             "wakes once per timeout set")
        finally:
            engine.close()
        ((thread, text),) = self.sent
        self.assertEqual(thread, ORCH)
        self.assertIn("10 minutes", text)
        self.assertIn('{"op":"next"}', text)


if __name__ == "__main__":
    unittest.main()
