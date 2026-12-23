"""The harness command line (seam 1): a task's whole life in the delegated PR workflow, against a temporary database,
real git repositories and a fake GitHub."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zoneinfo

sys.path.insert(0, str(Path(__file__).parent))
from unittest.mock import patch  # noqa: E402

import flow  # noqa: E402
import github  # noqa: E402
import harness  # noqa: E402
import health  # noqa: E402
import jev  # noqa: E402
import record  # noqa: E402
import store  # noqa: E402

def levels(*ids):
    return [{"id": i, "label": i.title()} for i in ids]


# The shape of T3's ~/.t3/caches entries (2026-11-17): each effort option lists its levels.
GOOSE_LIST = [
    {"slug": "qwen/qwen3.8-flash", "name": "qwen/qwen3.8-flash",
     "capabilities": {"optionDescriptors": [{"id": "provider"}, {"id": "mode"}]}},
    {"slug": "anthropic/claude-sonnet-4", "name": "anthropic/claude-sonnet-4",
     "capabilities": {"optionDescriptors": [{"id": "provider"}, {"id": "mode"},
                                            {"id": "thinking_effort", "options": levels("off", "low", "medium", "high", "max")}]}},
    {"slug": "qwen/qwen3.8-max", "name": "qwen/qwen3.8-max", "capabilities": {"optionDescriptors": [{"id": "provider"}]}},
]
# T3's Antigravity list (2026-11-22): its effort option is `thought_level`, and it also lists Claude models.
ANTIGRAVITY_LIST = [
    {"slug": "gemini-4-neon", "name": "Gemini 4 Neon", "capabilities": {"optionDescriptors": [
        {"id": "thought_level", "options": levels("low", "medium", "high", "xhigh")}]}},
    {"slug": "claude-opus-5-5", "name": "Claude Opus 5.5", "capabilities": {"optionDescriptors": [
        {"id": "thought_level", "options": levels("low", "medium", "high")}]}},
]
# The paid routes of approved models, as T3's goose list names them on OpenRouter.
PAID_LIST = [{"slug": s, "name": s, "capabilities": {"optionDescriptors": [
    {"id": "provider"}, {"id": "thinking_effort", "options": levels("off", "low", "medium", "high", "max")}]}}
             for s in ("anthropic/claude-opus-5.5", "openai/gpt-6.2-astra", "google/gemini-4-neon", "google/gemini-4-carbon",
                       "qwen/qwen4-max")]
PAID_LIST.append({"slug": "moonshotai/kimi-k3.1-pro", "name": "moonshotai/kimi-k3.1-pro",
                  "capabilities": {"optionDescriptors": [{"id": "provider"}, {"id": "mode"}]}})  # It takes no effort.
CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultrathink"]
CLAUDE_LIST = [{"slug": s, "capabilities": {"optionDescriptors": [{"id": "effort", "options": levels(*CLAUDE_EFFORTS)}]}}
               for s in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")]
CODEX_LIST = [{"slug": s, "capabilities": {"optionDescriptors": [
    {"id": "reasoningEffort", "options": levels("low", "medium", "high", "xhigh", "max", "ultra")}]}}
              for s in ("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-luna", "gpt-6-astra")]

SHIPPED_CACHES = {
    "claude": [*CLAUDE_LIST, {**CLAUDE_LIST[0], "slug": "claude-opus-5-6"}],
    "codex": [*CODEX_LIST, {**CODEX_LIST[0], "slug": "gpt-6.3-astra"}],
    "antigravity": ANTIGRAVITY_LIST,
}

SPENT = [{"id": "five_hour", "kind": "session", "usedPercent": 100, "resetsAt": "2999-01-01T00:00:00.000Z"}]
# The end of a run stopped by its model's quota, as T3's wake notice gives it (2026-11-23).
QUOTA_STOP = ("Antigravity stopped this turn because of an error.\n\nLast assistant message before the run failed:\n\n\n"
              "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 4h11m25s.\n")
CLAUDE_STOP = ("Claude API rate limit reached. Try again later.\n\nLast assistant message before the run failed:\n\n"
               "You've hit your 5-hour limit · resets 1:50am (Europe/Berlin)")
# Scores as scores.py writes them. Astra leads on Coding, but Neon has the best average and Sol the worst.
SCORES = {"fetched": "2026-11-22", "boards": {"livebench": {
    "label": "LiveBench 2.0", "scale": "0 to 100",
    "suites": {"coding": {"name": "Coding", "measures": "bug fixes"}, "long_agentic": {"name": "Long Agentic", "measures": "long work"}},
    "models": {"gpt-6.2-sol": {"coding": 70.0, "long_agentic": 60.0}, "gpt-6.2-astra": {"coding": 90.0, "long_agentic": 70.0},
               "gemini-4-neon": {"coding": 85.0, "long_agentic": 85.0}}}}}

# The pair's rules (turns, takeovers, limits, routes) are the same for any pair. These tests were written on the
# Opus 5.5 and Gemini 4 Neon routes, with GPT-6.2 Astra reviewing, so they keep that lineup; ShippedLineupTests checks
# the lineup this version ships.
PINNED = {"PAIR": ("claude-opus-5-5", "gemini-4-neon"),
          "DEFAULTS": {**flow.DEFAULTS, "implementer": "claude-opus-5-5", "reviewer": "gpt-6.2-astra"},
          "SHIPPED": {"reviewer": ("claude-opus-5-5",), "docs": ("gemini-4-neon",)}}
ORCH = "thread-orch"
PROJECT = "proj-1"
SHARED_RULES = flow.ENGINEERING_RULES.read_text(encoding="utf-8")
REPO = "owner/app"
LESSON = "Blank names passed. Rule: Reject blank names. Enforced by: the empty name test."
OTHER_LESSON = "Long names broke login. Rule: Limit name length. Enforced by: the length test."
LESSON_FILE = f"# Lessons\n\n- {LESSON}\n"


def git(cwd, *args, check=True):
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if not check:
        return done.returncode, done.stdout.strip()
    if done.returncode:
        raise AssertionError(f"git {' '.join(args)} failed: {done.stderr}")
    return done.stdout.strip()


class FakeHub:
    """GitHub as the flow sees it: PRs over the real origin repository, statuses and checks held here."""

    def __init__(self, origin):
        self.origin = origin
        self.prs = {}
        self.statuses = {}  # (sha, context) -> state
        self.checks_on = {}  # sha -> {name: state}
        self.posted = []
        self.merged = []
        self.labels = {}
        self.ci_triggers = []
        self.ci_trigger_reply = {"status": "dispatched", "workflow": "ci.yml"}
        self.branch_ci_reply = {"status": "passed", "failed": []}
        self.setup_error = None
        self.protection = [{"context": "t3/review"}, {"context": "acceptance", "app_id": 15368}]  # main's required checks

    def open(self, number, branch, files, body="Fixes it.\n\n## Decisions\nNone", lines=2):
        head = git(self.origin, "rev-parse", f"refs/heads/{branch}")
        body = self.prs[number]["body"] if number in self.prs else body  # A push keeps the PR's body.
        self.prs[number] = {"number": number, "state": "open", "merged": False, "head": head, "branch": branch,
                            "base": "main", "url": f"https://github.com/{REPO}/pull/{number}", "mergeCommit": None,
                            "body": body, "files": files, "changedFiles": len(files), "additions": lines - lines // 2,
                            "deletions": lines // 2}

    def pull(self, number):
        return dict(self.prs[number])

    def checks(self, sha, names):
        found = {**self.checks_on.get(sha, {}), **{c: s for (h, c), s in self.statuses.items() if h == sha}}
        return {n: found.get(n, "missing") for n in names}

    def approve(self, sha, description):
        self.posted.append((sha, "t3/review", "success"))
        self.statuses[(sha, "t3/review")] = "success"

    def setup(self, branch, required):
        self.setups = getattr(self, "setups", []) + [(branch, list(required))]
        if self.setup_error:
            raise self.setup_error
        return ["delete_branch_on_merge", f"protection of {branch}"] if len(self.setups) == 1 else []

    def passed_checks(self, sha):
        return sorted(n for n, s in self.checks_on.get(sha, {}).items() if s == "success" and n != github.REVIEW_CONTEXT)

    def label(self, number, name):
        labels = self.labels.setdefault(number, [])
        if name not in labels:
            labels.append(name)

    def branch_exists(self, branch):
        return git(self.origin, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)[0] == 0

    def trigger_ci(self, branch, workflow="ci.yml"):
        self.ci_triggers.append((branch, workflow))
        return dict(self.ci_trigger_reply)

    def branch_ci(self, branch, required=(), sha=None):
        self.checked_branch = (branch, list(required), sha)
        return dict(self.branch_ci_reply)

    def drop_ci_checks(self, branch):
        removed = [c for c in self.protection if c["context"] != "t3/review"]
        self.protection = [c for c in self.protection if c["context"] == "t3/review"]
        return ([f"required checks of {branch}"] if removed else []), removed

    def restore_ci_checks(self, branch, checks):
        back = [c for c in checks if c["context"] not in {p["context"] for p in self.protection}]
        self.protection = self.protection + back
        return [f"required checks of {branch}"] if back else []

    def helper(self):
        """A clone that plays GitHub's side: merging into main and updating PR branches."""
        clone = self.origin.parent / "github-side"
        if not clone.exists():
            git(self.origin.parent, "clone", str(self.origin), str(clone))
            git(clone, "config", "user.email", "gh@example.com")
            git(clone, "config", "user.name", "GitHub")
        git(clone, "fetch", "origin")
        return clone

    def identity(self, number):
        clone = self.helper()
        return github.fingerprint(git(clone, "diff", "origin/main...origin/" + self.prs[number]["branch"]))

    def update(self, number, head, base="main"):
        pr, clone = self.prs[number], self.helper()
        assert pr["head"] == head
        if git(clone, "merge-base", "--is-ancestor", "origin/main", "origin/" + pr["branch"], check=False)[0] == 0:
            return "current", head
        git(clone, "checkout", "-B", pr["branch"], "origin/" + pr["branch"])
        if git(clone, "merge", "--no-edit", "origin/main", check=False)[0] != 0:
            git(clone, "merge", "--abort")
            return "conflict", head
        git(clone, "push", "origin", pr["branch"])
        pr["head"] = git(clone, "rev-parse", "HEAD")
        return "updated", pr["head"]

    def merge(self, number, sha, title):
        pr, clone = self.prs[number], self.helper()
        assert pr["head"] == sha, "head moved"
        git(clone, "checkout", "-B", "main", "origin/main")
        git(clone, "merge", "--squash", "origin/" + pr["branch"])
        git(clone, "commit", "-m", title)
        git(clone, "push", "origin", "main")
        pr.update(state="closed", merged=True, mergeCommit=git(clone, "rev-parse", "HEAD"))
        self.merged.append(number)
        return pr["mergeCommit"]


def worker_command(call):
    """The worker id and token a brief carries."""
    text = call["arguments"]["task"] if call["tool"] == "delegate_task" else call["arguments"]["message"]
    worker = text.split("--worker ")[1].split()[0]
    token = text.split("--token ")[1].split()[0]
    return worker, token


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        git(root, "init", "--bare", "-b", "main", str(self.origin))
        self.workspace = root / "app"
        git(root, "clone", str(self.origin), str(self.workspace))
        git(self.workspace, "config", "user.email", "t@example.com")
        git(self.workspace, "config", "user.name", "Test")
        (self.workspace / "src").mkdir()
        (self.workspace / "src" / "login.ts").write_text("export const a = 1;\n")
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests" / "login.test.ts").write_text("export const ok = true;\n")
        (self.workspace / ".github" / "workflows").mkdir(parents=True)
        (self.workspace / ".github" / "workflows" / "ci.yml").write_text(
            "name: ci\non: [push, pull_request]\njobs:\n  acceptance:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: npm run check\n")
        (self.workspace / "docs").mkdir()
        (self.workspace / "docs/lessons.md").write_text("# Lessons\n")
        # Baseline self-checking setup so unrelated tests do not start with a bootstrap or AGENTS.md task first.
        (self.workspace / "AGENTS.md").write_text("# Agents\nRun npm run check before every commit; it must pass.\n\n"
                                                  "## Shared engineering rules\n\n" + SHARED_RULES)
        git(self.workspace, "add", ".")
        git(self.workspace, "commit", "-m", "start")
        git(self.workspace, "push", "origin", "main")
        self.db = root / "state" / "harness.sqlite3"
        self.hub = FakeHub(self.origin)
        self.jev_answer = {"implementer": "gpt-6.2-astra", "implementerEffort": "medium",
                           "reviewer": "claude-sonnet-5-5", "reviewerEffort": "high"}
        self.caches = root / "t3-caches"  # T3's model lists; missing until a test writes them, so nothing is checked.
        patcher = patch.object(flow, "T3_CACHES", self.caches)
        patcher.start()
        self.pins = [patch.object(flow, name, value) for name, value in PINNED.items()]
        for pinned in self.pins:
            pinned.start()
            self.addCleanup(pinned.stop)
        self.addCleanup(patcher.stop)
        scores = root / "scores.json"
        scores.write_text(json.dumps(SCORES), encoding="utf-8")
        patcher = patch.object(jev, "SCORES_FILE", scores)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, request):
        return harness.run(["--db", str(self.db)], json.dumps(request), hub=lambda repo: self.hub, jev=self.advise)

    def advise(self, config, context, role):
        """Jev, as flow.default_jev answers: the role's model. An implementer's effort in jev_answer stands for one an
        older version's answer kept in a task's choice, which no worker may run at."""
        self.jev_asked = getattr(self, "jev_asked", 0) + 1
        self.jev_roles = [*getattr(self, "jev_roles", []), role]
        self.jev_models = sorted(config["models"])
        self.jev_records = {m: item.get("record") for m, item in config["models"].items()}
        return {key: self.jev_answer[key] for key in (role, *([role + "Effort"] if role == "implementer" else []))
                if key in self.jev_answer}

    def orchestrator(self, op, **fields):
        return self.call({"op": op, "projectId": PROJECT, "threadId": ORCH, **fields})

    def bind(self, checks=None, **fields):
        fields.setdefault("docs", False)  # A plan ends with its own tasks here; the docs worker's tests turn it on.
        result = self.orchestrator("init", workspace=str(self.workspace), repo=REPO, requiredChecks=["acceptance"],
                                   checks=checks or [], noChecksReason=None if checks else "Test project", **fields)
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.orchestrator("control", action="activate", authorization="Activate the workflow.")["ok"])

    def test_a_queued_task_starts_its_implementer_in_its_own_worktree_on_the_default_opus_at_xhigh(self):
        self.bind()
        queued = self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [
            {"task": "Fix the login typo", "brief": "Rename nmae to name in src/login.ts."}]}])
        self.assertTrue(queued["ok"], queued)
        step = self.orchestrator("next")
        self.assertTrue(step["ok"], step)
        (call,) = step["calls"]
        self.assertEqual(call["tool"], "delegate_task")
        arguments = call["arguments"]
        self.assertEqual((arguments["isolation"], arguments["role"], arguments["mode"]), ("worktree", "implementation", "async"))
        self.assertEqual(arguments["target"], {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5",
                                               "options": {"effort": "xhigh"}})
        self.assertEqual(getattr(self, "jev_asked", 0), 0, "Jev chooses no implementer while Opus can start")
        self.assertEqual(arguments["clientRequestId"], call["call"])
        self.assertIn("Rename nmae to name in src/login.ts.", arguments["task"])
        self.assertIn("worker pr --worker", arguments["task"])
        self.assertIn(f"Plan M30 started: 1 task.", step["tell"])
        again = self.orchestrator("next")  # Not confirmed yet: the same call again, never a second worker.
        self.assertEqual([c["call"] for c in again["calls"]], [call["call"]])
        self.assertEqual(again["calls"][0]["arguments"]["clientRequestId"], call["call"])

    def t3_caches(self, goose=GOOSE_LIST, claude=CLAUDE_LIST, codex=CODEX_LIST, antigravity=None, usage=None, **goose_top):
        """T3's provider caches as T3 writes them; None leaves that provider's out, as when it is not installed. `usage`
        gives a provider's usage windows, as T3 shows its limits."""
        self.caches.mkdir(exist_ok=True)
        for provider, models, top in (("claudeAgent", claude, {}), ("codex", codex, {}), ("acpRegistry_goose", goose, goose_top),
                                      ("antigravity", antigravity, {})):
            path = self.caches / f"{provider}.json"
            if models is None:
                path.unlink(missing_ok=True)
                continue
            limits = {"usageLimits": {"windows": usage[provider]}} if provider in (usage or {}) else {}
            path.write_text(json.dumps({"enabled": True, "installed": True, "status": "ready",
                                        "auth": {"status": "authenticated"}, "models": models, **limits, **top}))

    def test_setup_searches_every_model_t3_can_run_by_name_before_the_project_is_bound(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        found = self.orchestrator("models", search="QWEN")
        self.assertTrue(found["ok"], found)
        self.assertEqual(found["models"], [{"model": "qwen/qwen3.8-flash", "provider": "goose", "efforts": []},
                                           {"model": "qwen/qwen3.8-max", "provider": "goose", "efforts": []}])
        self.assertEqual(self.orchestrator("models", search="sonnet")["models"],
                         [{"model": "claude-sonnet-5-5", "provider": "Claude", "efforts": CLAUDE_EFFORTS},
                          {"model": "anthropic/claude-sonnet-4", "provider": "goose", "efforts": ["low", "medium", "high", "max"]}])
        self.assertEqual(found["providers"], {"Claude": "ready", "Codex": "ready", "goose": "ready", "Antigravity": "ready"})

    def test_setup_is_told_why_a_provider_cannot_run_and_without_t3_nothing_is_checked(self):
        self.assertFalse(self.orchestrator("models")["known"])
        self.t3_caches(goose=None)
        self.assertIn("not installed", self.orchestrator("models")["providers"]["goose"])
        self.t3_caches(enabled=False)
        self.assertIn("not enabled", self.orchestrator("models")["providers"]["goose"])
        self.t3_caches(goose=[])
        self.assertEqual(self.orchestrator("models")["providers"]["goose"], "T3's goose list is empty")
        self.t3_caches(auth={"status": "unauthenticated"})
        self.assertIn("not signed in", self.orchestrator("models")["providers"]["goose"])

    def test_without_codex_setup_needs_a_pick_for_the_reviewer_and_the_implementer_runs_on_opus(self):
        self.t3_caches(codex=None)
        found = self.orchestrator("models")
        self.assertEqual(found["defaults"]["implementer"], {"models": list(flow.PAIR), "effort": "xhigh", "runs": True})
        self.assertEqual(found["defaults"]["reviewer"], {"model": "gpt-6.2-astra", "effort": "xhigh", "runs": False})
        refused = self.orchestrator("init", workspace=str(self.workspace), repo=REPO, requiredChecks=["acceptance"], checks=[],
                                    noChecksReason="Test project")
        self.assertIn("T3 cannot run gpt-6.2-astra, the reviewer's default", refused.get("error", ""))
        self.bind(picks={"reviewer": "claude-opus-5-5"})
        self.jev_answer = {}
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        (call,) = self.orchestrator("next")["calls"]
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5",
                                                       "options": {"effort": "xhigh"}})

    def test_with_both_of_the_pair_at_their_limits_a_task_waits_for_the_first_reset_and_starts_then(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5",
                                                       "options": {"effort": "xhigh"}})
        self.assertEqual(self.last_done["tell"], ["Implementer for Fix the login typo (M30) started on claude-opus-5-5 at "
                                                  "xhigh (taking turns with gemini-4-neon)."])
        soon = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(timespec="seconds")
        later = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat(timespec="seconds")
        windows = lambda at: [{"id": "five_hour", "usedPercent": 100, "resetsAt": at}]  # noqa: E731
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": windows(later), "antigravity": windows(soon)})
        self.jev_answer = {"implementer": "gpt-6.2-sol"}
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a footer", "brief": "Add it."}])["ok"])
        self.assertEqual(self.start(), [], "no stand-in and no paid route: the task waits")
        self.assertEqual(getattr(self, "jev_asked", 0), 0)
        self.assertIn(f"Add a footer (M30) waits until {soon}: every model its implementer could run on is at its usage "
                      "limit. It starts by itself then.", self.last_step["tell"], "the first reset, Antigravity's")
        self.assertEqual([t["held"] for t in self.status()["tasks"]], [None, soon])
        self.assertEqual(self.reset_wakes(), [])
        self.reset_comes()
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": windows(later)})  # Antigravity's limit reset.
        (wake,) = self.reset_wakes()
        self.assertEqual(wake[0], ORCH)
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                       "options": {"thought_level": "xhigh"}}, "Neon, which has capacity")
        self.assertEqual(self.status()["models"]["implementer"]["models"], list(flow.PAIR), "the role's own models stay")

    def test_opus_and_neon_take_turns_so_tasks_that_start_together_are_split_between_them(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        found = self.orchestrator("models")
        self.assertEqual(found["defaults"]["implementer"],
                         {"models": ["claude-opus-5-5", "gemini-4-neon"], "effort": "xhigh", "runs": True})
        self.bind()
        self.assertEqual(self.status()["models"]["implementer"],
                         {"models": ["claude-opus-5-5", "gemini-4-neon"], "modelSource": "default", "effort": "xhigh",
                          "effortSource": "default"})
        self.queue("Fix the login typo", "Add a footer")
        opus, neon = self.start()
        self.assertEqual(opus["arguments"]["target"], {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5",
                                                       "options": {"effort": "xhigh"}})
        self.assertEqual(neon["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                       "options": {"thought_level": "xhigh"}})
        self.assertEqual(getattr(self, "jev_asked", 0), 0)
        self.assertEqual(self.last_done["tell"], [
            "Implementer for Fix the login typo (M30) started on claude-opus-5-5 at xhigh (taking turns with gemini-4-neon).",
            "Implementer for Add a footer (M30) started on gemini-4-neon at xhigh (taking turns with claude-opus-5-5)."])
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a header", "brief": "Add it."}])["ok"])
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "claude-opus-5-5",
                         "a tie goes to the one that did not start the last implementer")

    def test_tasks_that_run_one_after_another_alternate_between_opus_and_neon(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fix the login typo")
        (first,) = self.start()
        self.assertEqual(first["arguments"]["target"]["model"], "claude-opus-5-5", "with no history, Opus")
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        self.start()
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a footer", "brief": "Add it."}])["ok"])
        (second,) = self.start()
        self.assertEqual(second["arguments"]["target"]["model"], "gemini-4-neon")

    def test_a_member_of_the_pair_that_cannot_start_gives_its_turn_to_the_other_without_a_stand_in(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"antigravity": SPENT})
        self.bind()
        self.queue("Fix the login typo", "Add a footer")
        calls = self.start()
        self.assertEqual([c["arguments"]["target"]["model"] for c in calls], ["claude-opus-5-5", "claude-opus-5-5"])
        self.assertEqual(getattr(self, "jev_asked", 0), 0, "no stand-in while one of the pair can start")
        self.assertFalse([line for line in self.last_step["tell"] if "usage limit" in line], self.last_step["tell"])
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": SPENT, "antigravity": SPENT})
        self.jev_answer = {"implementer": "gpt-6.2-sol"}
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a header", "brief": "Add it."}])["ok"])
        self.assertEqual(self.start(), [], "with neither able to start, nothing stands in: the task waits")
        self.assertEqual(getattr(self, "jev_asked", 0), 0)
        self.assertTrue(any(line.startswith("Add a header (M30) waits until") for line in self.last_step["tell"]),
                        self.last_step["tell"])

    def test_one_of_the_pair_at_its_limit_leaves_every_task_to_the_other_on_its_subscription(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST[:1], usage={"claudeAgent": SPENT})
        self.bind()
        self.queue("Fix the login typo", "Add a footer", "Add a header")
        calls = self.start()
        self.assertEqual([c["arguments"]["target"] for c in calls], [{"providerInstanceId": "antigravity",
                                                                      "model": "gemini-4-neon",
                                                                      "options": {"thought_level": "xhigh"}}] * 3,
                         "neither Opus's paid route nor a stand-in: Neon takes them all")
        self.assertEqual(getattr(self, "jev_asked", 0), 0)
        self.assertFalse([line for line in self.last_step["tell"] if "usage limit" in line], self.last_step["tell"])

    def test_the_users_pick_for_the_implementer_overrides_the_turns(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(picks={"implementer": "claude-opus-5-5"})
        self.assertEqual(self.status()["models"]["implementer"]["model"], "claude-opus-5-5")
        self.queue("Fix the login typo", "Add a footer")
        self.assertEqual([c["arguments"]["target"]["model"] for c in self.start()], ["claude-opus-5-5", "claude-opus-5-5"])

    def test_an_older_binding_gains_the_implementers_default_and_a_users_pick_stays(self):
        self.t3_caches()
        self.bind()
        defaults = {k: v for k, v in flow.DEFAULTS.items() if k != "implementer"}
        self.stored_config(defaults=defaults)  # As 0.8.0 to 0.10.0 stored it: no implementer model.
        self.assertEqual(self.status()["models"]["implementer"],
                         {"models": list(flow.PAIR), "modelSource": "default", "effort": "xhigh", "effortSource": "default"})
        self.stored_config(defaults={**defaults, "implementer": "gpt-6.2-sol"})  # As a version before 0.8.0 stored it.
        self.assertEqual(self.status()["models"]["implementer"]["models"], list(flow.PAIR))
        self.assertTrue(self.orchestrator("pick", role="implementer", model="gpt-6.2-astra",
                                          authorization="Use Astra for the implementer.")["ok"])
        self.stored_config(defaults=defaults)
        self.assertEqual(self.status()["models"]["implementer"],
                         {"model": "gpt-6.2-astra", "modelSource": "pick", "effort": "xhigh", "effortSource": "default"})
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "gpt-6.2-astra")

    def test_jev_advises_only_among_the_models_t3_can_run(self):
        self.t3_caches(goose=None, claude=CLAUDE_LIST[1:])  # T3 runs neither of the pair, so a stand-in implements.
        self.bind(picks={"lead": "claude-sonnet-5-5"})  # Neither lead runs here.
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        self.orchestrator("next")
        self.assertIn("gpt-6.2-sol", self.jev_models)
        self.assertFalse([m for m in self.jev_models if "/" in m], self.jev_models)

    def test_a_model_approved_after_a_project_was_bound_reaches_jev_once_t3_lists_it(self):
        self.t3_caches(usage={"claudeAgent": SPENT})  # T3 has no Antigravity list yet, so Jev leaves Gemini 4 Neon out.
        self.bind(picks={"implementer": "claude-opus-5-5"})  # The user's Opus, which Jev stands in for.
        self.queue("Fix the login typo")
        self.start()
        self.assertNotIn("gemini-4-neon", self.jev_models)
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1], usage={"claudeAgent": SPENT})
        self.jev_answer = {"implementer": "gemini-4-neon"}
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a footer", "brief": "Add it."}])["ok"])
        (call,) = self.start()
        self.assertIn("gemini-4-neon", self.jev_models)
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                       "options": {"thought_level": "xhigh"}})

    def test_a_retired_model_leaves_a_bound_projects_list_and_an_older_bindings_defaults_give_way(self):
        retired = ("gpt-6-luna", "gpt-6.1-sol", "gpt-6-astra")
        self.bind()
        self.stored_config(models={**flow.MODELS, **{m: {"provider": "codex", "tier": tier, "roles": ["implementer"]}
                                                     for tier, m in enumerate(retired, 1)}})
        self.stored_defaults(implementer="gpt-6.2-sol", devops="claude-haiku-5-5")  # As a binding before 0.8.0 keeps them.
        models = self.status()["models"]
        self.assertEqual(models["implementer"]["models"], list(flow.PAIR), "the implementer's default is this version's")
        self.assertEqual(models["devops"]["model"], "claude-sonnet-5-5", "a retired default moves to the current one")
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "claude-opus-5-5")
        self.assertIn("gpt-6.2-astra", self.loaded_models())
        self.assertFalse(set(retired) & set(self.loaded_models()))

    def stored_config(self, **changes):
        """The binding's config as an older version stored it."""
        db = store.connect(self.db)
        try:
            with db:
                config = json.loads(db.execute("SELECT config FROM projects WHERE id=?", (PROJECT,)).fetchone()[0])
                config.update(changes)
                db.execute("UPDATE projects SET config=? WHERE id=?", (store.packed(config), PROJECT))
        finally:
            db.close()

    def loaded_models(self):
        engine = flow.Flow(self.db)
        try:
            return engine.load(PROJECT)[0]["models"]
        finally:
            engine.close()

    def test_only_a_model_with_a_card_is_approved_each_in_its_roles(self):
        self.assertEqual(set(jev.cards()), set(flow.MODELS), "every shipped model has a card, and every card a model")
        self.assertEqual(set(flow.approved()), set(flow.MODELS))
        roles = {role: sorted(m for m, item in flow.approved().items() if role in item["roles"]) for role in flow.ROLES}
        self.assertEqual(roles["implementer"], sorted(set(flow.MODELS) - {"claude-fable-5-2"}))
        self.assertEqual(roles["reviewer"], sorted(["gpt-6.2-astra", "claude-opus-5-5", "claude-sonnet-5-5", "gemini-4-neon",
                                                    "google/gemini-4-carbon"]))
        self.assertEqual(roles["devops"], sorted(["claude-sonnet-5-5", "claude-opus-5-5", "gemini-4-neon"]))
        for model, card in jev.cards().items():
            with self.subTest(model):
                self.assertTrue(2 <= len(card["good_at"]) <= 4 and 2 <= len(card["weak_at"]) <= 4, card)
                self.assertTrue(card["maker"] and card["read"] and card["sources"])
        with patch.object(jev, "cards", return_value={m: c for m, c in jev.cards().items() if m != "qwen/qwen4-max"}):
            self.assertNotIn("qwen/qwen4-max", flow.approved(), "a model without a card is never offered")

    def test_an_older_binding_picks_up_the_approved_list_with_the_models_that_came_back(self):
        self.bind()
        self.stored_config(models={"gpt-6.2-sol": {"provider": "codex", "roles": ["implementer"]},
                                   "made-up/model": {"provider": "codex", "roles": ["implementer", "reviewer"]}},
                           defaults={**flow.DEFAULTS, "reviewer": "made-up/model"})
        models = self.loaded_models()
        self.assertEqual(set(models), set(flow.MODELS))
        for model in ("deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3-prime", "moonshotai/kimi-k3.1-pro"):
            self.assertIn("implementer", models[model]["roles"])
        self.assertEqual(self.status()["models"]["reviewer"]["model"], "gpt-6.2-astra", "a default without a card gives way")

    def test_a_model_whose_first_route_is_at_its_limit_starts_on_its_next_at_the_effort_that_route_takes(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": SPENT})
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(getattr(self, "jev_asked", 0), 0, "its Antigravity route has capacity, so no stand-in")
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "claude-opus-5-5",
                                                       "options": {"thought_level": "high"}}, "Antigravity offers no xhigh")
        self.assertEqual(self.last_done["tell"], ["Implementer for Fix the login typo (M30) started on claude-opus-5-5 "
                                                  "through Antigravity at high (taking turns with gemini-4-neon)."])

    def test_a_quota_one_route_stopped_at_leaves_the_models_other_routes(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[1:])  # Opus alone: Neon cannot take the turn.
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["providerInstanceId"], "claudeAgent")
        self.end(call, "failed", CLAUDE_STOP)
        (fresh,) = self.start()
        self.assertEqual(getattr(self, "jev_asked", 0), 0)
        self.assertEqual((fresh["arguments"]["target"]["providerInstanceId"], fresh["arguments"]["target"]["model"]),
                         ("antigravity", "claude-opus-5-5"))

    def test_an_implementer_on_the_pair_never_runs_on_a_paid_route_and_waits_instead(self):
        # Opus runs here through Claude, which is spent, and Neon only through goose; their goose routes are paid.
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, usage={"claudeAgent": SPENT})
        self.bind()
        self.jev_answer = {"implementer": "gpt-6.2-sol"}
        self.queue("Fix the login typo")
        self.assertEqual(self.start(), [], "neither a stand-in nor a paid route")
        everything = {"codex": SPENT, "claudeAgent": SPENT, "antigravity": SPENT}
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST, usage=everything)
        self.assertEqual(self.start(), [], "with every subscription spent, the paid routes still do not count")
        self.assertEqual(getattr(self, "jev_asked", 0), 0)
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["waiting"])
        self.assertTrue(self.status()["tasks"][0]["held"])

    def test_paid_routes_still_serve_a_stand_in_while_t3_runs_neither_of_the_pair(self):
        # T3 lists neither Opus nor Neon on a subscription, only their paid goose routes: other users' setups work as before.
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, claude=CLAUDE_LIST[1:], codex=None)
        self.jev_answer = {}
        self.bind(picks={"reviewer": "claude-sonnet-5-5"})
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "claude-sonnet-5-5", "a subscription stand-in comes first")
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, claude=CLAUDE_LIST[1:], codex=None, usage={"claudeAgent": SPENT})
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a footer", "brief": "Add it."}])["ok"])
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "acpRegistry_goose", "model": "anthropic/claude-opus-5.5",
                                                       "options": {"provider": "openrouter", "thinking_effort": "high"}},
                         "with every subscription spent, the default's paid route comes before a stand-in")
        self.assertEqual(self.last_done["tell"], [
            "Implementer for Add a footer (M30) started on claude-opus-5-5 through goose at high (taking turns with "
            "gemini-4-neon; paid through OpenRouter, as the subscription models are at their limits)."])

    def test_the_default_reviewers_paid_route_comes_before_a_stand_in_only_once_every_subscription_is_spent(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST, usage={"codex": SPENT})
        self.jev_answer = {"implementer": "gpt-6.2-sol", "reviewer": "gemini-4-neon"}  # Sol is not an option: Codex is spent.
        _, review, _ = self.to_review()
        self.assertEqual(review["arguments"]["target"]["model"], "gemini-4-neon")
        self.assertIn("gpt-6.2-astra is at its usage limit, so a new reviewer runs on gemini-4-neon until it resets.",
                      self.last_step["tell"])
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST,
                       usage={"codex": SPENT, "claudeAgent": SPENT, "antigravity": SPENT})
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart the review.")["ok"])
        fresh = [c for c in self.start() if c["tool"] == "delegate_task"]
        self.assertEqual([c["arguments"]["target"]["model"] for c in fresh], ["openai/gpt-6.2-astra"])
        self.assertEqual(self.last_done["tell"], [
            "Reviewer for Fix the login typo (M30) started on gpt-6.2-astra through goose at high (the default; paid "
            "through OpenRouter, as the subscription models are at their limits)."])

    def test_a_picked_paid_model_runs_as_picked_without_the_paid_note(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST)
        self.bind(picks={"implementer": "qwen/qwen4-max"})
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "qwen/qwen4-max")
        self.assertEqual(self.last_done["tell"], ["Implementer for Fix the login typo (M30) started on qwen/qwen4-max at "
                                                  "xhigh (your choice)."])

    def test_without_jevs_answer_the_best_scored_option_stands_in_for_the_users_opus(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": SPENT, "antigravity": SPENT})
        self.jev_answer = {"implementer": "made-up/model"}  # An option Jev was not offered counts as no answer.
        self.bind(picks={"implementer": "claude-opus-5-5"})  # The user's own pick keeps its stand-ins.
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "gpt-6.2-astra", "the best scored of the options")
        self.assertIn("claude-opus-5-5 is at its usage limit, so a new implementer runs on gpt-6.2-astra until it resets.",
                      self.last_step["tell"])
        self.assertEqual(self.last_done["tell"], ["Implementer for Fix the login typo (M30) started on gpt-6.2-astra at xhigh "
                                                  "(a stand-in for claude-opus-5-5)."])

    def test_a_stand_in_for_a_model_t3_does_not_run_is_not_called_a_usage_limit(self):
        self.t3_caches(claude=[m for m in CLAUDE_LIST if m["slug"] != "claude-opus-5-5"], goose=None)  # No route of Opus.
        self.jev_answer = {}
        self.bind(picks={"lead": "claude-sonnet-5-5"})  # Neither lead runs here.
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "gpt-6.2-astra")
        self.assertFalse([line for line in self.last_step["tell"] if "usage limit" in line], self.last_step["tell"])

    def test_a_merged_task_adds_its_counts_to_the_record_jev_reads_next(self):
        # T3 runs neither Opus nor Neon, so Jev's stand-ins implement and read the record; Sonnet is spent, so the
        # reviewer has no other family to move to.
        self.t3_caches(claude=CLAUDE_LIST[1:], usage={"claudeAgent": SPENT})
        self.jev_answer["implementer"] = "gpt-6.2-sol"
        call, devops, _ = self.to_devops(picks={"lead": "claude-sonnet-5-5"})  # Neither lead runs here.
        job = self.worker("take", *devops)
        self.worker("update", *devops)
        self.green(job["head"])
        self.assertTrue(self.worker("merge", *devops)["ok"])
        kept = self.db.parent / "record.sqlite3"
        self.assertEqual(record.lines(kept, "implementer"),
                         {"gpt-6.2-sol": "small: 1 task, 1 approved first time, 0.0 review rounds on average"})
        self.assertEqual(record.lines(kept, "reviewer"), {"gpt-6.2-astra": "small: 1 task, 0.0 change requests on average"})
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a footer", "brief": "Add it."}])["ok"])
        self.start()
        self.assertEqual(self.jev_records["gpt-6.2-sol"],
                         "small: 1 task, 1 approved first time, 0.0 review rounds on average")
        self.assertIsNone(self.jev_records["gpt-6.2-astra"], "no record yet as an implementer")

    def test_a_dropped_task_counts_under_its_prs_last_size_and_a_quiet_worker_counts_too(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7, files=[f"src/{n}.ts" for n in range(13)])
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        self.assertEqual(record.lines(self.db.parent / "record.sqlite3", "implementer"),
                         {"claude-opus-5-5": "large: 1 task, 0 approved first time, 0.0 review rounds on average, 1 dropped"})

    def test_a_record_that_cannot_be_written_fails_nothing_and_health_reports_it(self):
        with patch.object(record, "add", side_effect=OSError("disk full")):
            self.bind()
            self.queue("Fix the login typo")
            self.start()
            self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        self.assertEqual(self.status()["tasks"][0]["state"], "dropped")
        kept = health.read(health.record(self.db.parent, "record"))
        self.assertEqual(kept["failures"], 1, "three in a row make it a problem in status")
        self.assertIn("disk full", kept["lastError"])
        engine = flow.Flow(self.db)
        try:
            self.assertEqual(engine.record, self.db.parent.resolve() / "record.sqlite3", "never the shared one in a test")
        finally:
            engine.close()

    def bound_before_0_10(self):
        """The binding as a version before GPT-6.2 Astra reviewed stored it: Opus 5.5 the reviewer's default, and Astra
        approved for the implementer alone."""
        self.stored_defaults(reviewer="claude-opus-5-5")
        self.stored_config(models={"gpt-6.2-astra": {"provider": "codex", "roles": ["implementer"]},
                                   "claude-opus-5-5": {"provider": "claudeAgent", "roles": ["reviewer", "devops"]}})

    def test_gpt_6_2_astra_is_the_default_reviewer_and_an_older_bindings_shipped_default_moves_to_it(self):
        self.t3_caches()
        self.assertEqual(self.orchestrator("models")["defaults"]["reviewer"],
                         {"model": "gpt-6.2-astra", "effort": "xhigh", "runs": True})
        self.bind()
        self.bound_before_0_10()
        self.assertEqual(self.status()["models"]["reviewer"],
                         {"model": "gpt-6.2-astra", "modelSource": "default", "effort": "xhigh", "effortSource": "default"})
        self.t3_caches(codex=None)
        self.assertEqual(self.status()["models"]["reviewer"]["model"], "claude-opus-5-5",
                         "it stays while T3 cannot run the new default")
        self.t3_caches()
        say = {"authorization": "Use Opus for the reviewer."}
        self.assertTrue(self.orchestrator("pick", role="reviewer", model="claude-opus-5-5", **say)["ok"])
        self.assertEqual(self.status()["models"]["reviewer"]["modelSource"], "pick", "the user's pick stays")

    def test_a_reviewer_of_the_implementers_family_runs_on_the_best_scored_reviewer_of_another_family(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        call, review, _ = self.to_review(picks={"reviewer": {"model": "claude-sonnet-5-5", "effort": "ultrathink"}})
        self.assertEqual(call["arguments"]["target"]["model"], "claude-opus-5-5")
        self.assertEqual(review["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                         "options": {"thought_level": "xhigh"}},
                         "the user's pick gives way, and so does the effort only that model has")
        self.assertEqual(self.last_done["tell"], ["Reviewer for Fix the login typo (M30) started on gemini-4-neon at xhigh "
                                                  "(a different family than the implementer's claude-opus-5-5)."])

    def test_with_no_reviewer_of_another_family_that_can_run_the_reviewer_runs_as_it_would_have(self):
        # Opus implements through Antigravity, which lists no Neon, and every Claude model is at its limit.
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[1:], usage={"claudeAgent": SPENT})
        _, review, _ = self.to_review()
        self.assertEqual(review["arguments"]["target"]["model"], "gpt-6.2-astra")
        self.assertEqual(self.last_done["tell"],
                         ["Reviewer for Fix the login typo (M30) started on gpt-6.2-astra at xhigh (the default)."])

    def test_models_belong_to_their_makers_family_whichever_provider_runs_them(self):
        self.assertEqual([flow.family(m) for m in ("claude-opus-5-5", "anthropic/claude-sonnet-4", "gpt-6.2-astra",
                                                   "openai/gpt-x", "gemini-4-neon", "google/gemini-4-neon",
                                                   "qwen/qwen3.8-max", "made-up")],
                         ["Anthropic", "Anthropic", "OpenAI", "OpenAI", "Google", "Google", "qwen", "made-up"])

    def test_gemini_4_neon_runs_through_antigravity_in_its_effort_terms_and_no_longer_through_goose(self):
        goose_neon = {"slug": "google/gemini-4-neon", "capabilities": {"optionDescriptors": [{"id": "provider"}]}}
        # Opus has no route with capacity, so Neon takes the turn.
        self.t3_caches(goose=GOOSE_LIST + [goose_neon], antigravity=ANTIGRAVITY_LIST[:1], usage={"claudeAgent": SPENT})
        self.bind(picks={"implementer": {"effort": "max"}})
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                       "options": {"thought_level": "xhigh"}}, "it has no max, so max goes as xhigh")

    def test_a_model_both_claude_and_antigravity_list_is_picked_through_claude(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(picks={"implementer": "claude-opus-5-5"})
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["providerInstanceId"], "claudeAgent")

    def test_a_role_picked_at_setup_runs_on_that_model_whatever_jev_advises(self):
        self.t3_caches()
        self.bind(picks={"implementer": {"model": "anthropic/claude-sonnet-4", "effort": "medium"},
                         "reviewer": {"model": "qwen/qwen3.8-flash"}})
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        (call,) = self.orchestrator("next")["calls"]
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "acpRegistry_goose", "model": "anthropic/claude-sonnet-4",
                                                       "options": {"provider": "openrouter", "thinking_effort": "medium"}})

    def test_jev_is_not_asked_when_the_implementers_model_is_picked(self):
        self.t3_caches()
        self.bind(picks={"implementer": "qwen/qwen3.8-flash"})
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        self.assertTrue(self.orchestrator("next")["calls"])
        self.assertEqual(getattr(self, "jev_asked", 0), 0)

    def test_without_a_limit_jev_is_not_asked_and_each_role_runs_on_its_own_model(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.jev_answer.update(devops="gemini-4-neon")  # Answers Jev would give, which no role asks for.
        call, review, tree = self.to_review()
        self.assertEqual(call["arguments"]["target"]["model"], "claude-opus-5-5")
        self.assertEqual(review["arguments"]["target"]["model"], "gpt-6.2-astra", "the implementer's Opus is Anthropic's")
        head = git(tree, "rev-parse", "HEAD")
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        (devops,) = self.start()
        self.assertEqual(devops["arguments"]["target"]["model"], "claude-sonnet-5-5")
        self.assertEqual(getattr(self, "jev_roles", []), [])

    def test_a_reviewer_whose_model_is_at_its_usage_limit_runs_on_jevs_stand_in_from_another_provider(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(picks={"reviewer": "claude-opus-5-5", "implementer": "gpt-6.2-astra"})
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": SPENT})
        self.jev_answer["reviewer"] = "gemini-4-neon"
        (review,) = self.start()
        self.assertEqual(review["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                         "options": {"thought_level": "xhigh"}})
        self.assertEqual(self.jev_roles, ["reviewer"])
        self.assertFalse([m for m in self.jev_models if m.startswith("claude-")], "no Claude model has capacity")
        self.assertIn("claude-opus-5-5 is at its usage limit, so a new reviewer runs on gemini-4-neon until it resets.",
                      self.last_step["tell"])
        self.assertEqual(self.status()["models"]["reviewer"]["model"], "claude-opus-5-5", "the role's own model stays")

    def test_a_limit_that_has_reset_and_one_for_another_model_family_change_nothing(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": [
            {"id": "five_hour", "usedPercent": 100, "resetsAt": "2020-01-01T00:00:00.000Z"},
            {"id": "seven_day", "usedPercent": 99, "resetsAt": "2999-01-01T00:00:00.000Z"},
            {"id": "seven_day_fable", "usedPercent": 100, "resetsAt": "2999-01-01T00:00:00.000Z"}]})
        self.assertEqual(flow.t3_limits(), {"claudeAgent": {"fable"}})
        self.jev_answer["reviewer"] = "gemini-4-neon"
        _, review, _ = self.to_review(picks={"reviewer": "claude-opus-5-5", "implementer": "gpt-6.2-astra"})
        self.assertEqual(review["arguments"]["target"]["model"], "claude-opus-5-5")
        self.assertEqual(getattr(self, "jev_roles", []), [])

    def test_a_model_the_user_picked_is_stood_in_for_at_its_limit_and_runs_again_once_it_resets(self):
        spent = {"codex": [{"id": "primary", "usedPercent": 100, "resetsAt": "2999-01-01T00:00:00.000Z"}]}
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage=spent)
        self.bind(picks={"implementer": "gpt-6.2-astra"})
        self.jev_answer["implementer"] = "gemini-4-neon"
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                       "options": {"thought_level": "xhigh"}})
        self.assertFalse([m for m in self.jev_models if m.startswith("gpt-")], "no Codex model has capacity")
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart it.")["ok"])
        fresh = [c for c in self.start() if c["tool"] == "delegate_task"]
        self.assertEqual([c["arguments"]["target"]["model"] for c in fresh], ["gpt-6.2-astra"])

    def test_a_stand_in_runs_at_xhigh_when_the_users_effort_is_a_level_only_their_own_model_has(self):
        spent = {"codex": [{"id": "primary", "usedPercent": 100, "resetsAt": "2999-01-01T00:00:00.000Z"}]}
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(picks={"implementer": {"model": "gpt-6.2-astra", "effort": "ultra"}})
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage=spent)
        self.jev_answer["implementer"] = "gemini-4-neon"
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                       "options": {"thought_level": "xhigh"}})

    def test_a_task_restarted_once_t3_runs_the_pair_leaves_its_stand_in_for_the_pair(self):
        self.t3_caches(claude=CLAUDE_LIST[1:])  # T3 runs neither Opus nor Neon, so a stand-in implements.
        self.bind(picks={"lead": "claude-sonnet-5-5"})  # Neither lead runs here.
        self.jev_answer["implementer"] = "gpt-6.2-sol"
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "gpt-6.2-sol")
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart it.")["ok"])
        fresh = [c for c in self.start() if c["tool"] == "delegate_task"]
        self.assertEqual([c["arguments"]["target"]["model"] for c in fresh], ["claude-opus-5-5"])
        self.assertEqual(self.jev_roles, ["implementer"], "no stand-in once the pair can start")

    def test_an_implementer_stopped_by_its_models_quota_hands_its_task_at_once_to_the_other_of_the_pair(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1])  # Opus runs here through Claude alone, Neon through Antigravity.
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "claude-opus-5-5")
        self.jev_answer["implementer"] = "gpt-6.2-astra"
        self.end(call, "failed", CLAUDE_STOP)
        (fresh,) = self.start()
        self.assertEqual(fresh["tool"], "delegate_task", "no follow-up: it would stop at the same quota")
        self.assertNotEqual(fresh["worker"], call["worker"])
        self.assertEqual(fresh["arguments"]["target"]["model"], "gemini-4-neon", "the other of the pair, not Jev's choice")
        self.assertEqual(getattr(self, "jev_asked", 0), 0)
        self.assertTrue(any("Fix the login typo" in line and "claude-opus-5-5" in line for line in self.last_step["tell"]),
                        self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing"])
        self.assertEqual(self.last_done["tell"], ["Implementer for Fix the login typo (M30) started on gemini-4-neon at "
                                                  "xhigh (taking turns with claude-opus-5-5)."])

    def test_an_implementer_stopped_by_its_quota_while_the_other_is_spent_waits_for_the_first_reset(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1], usage={"antigravity": SPENT})
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.end(call, "failed", CLAUDE_STOP)
        self.assertEqual(self.start(), [], "neither of the pair has capacity, and nothing stands in")
        self.assertTrue(any(line.startswith("Fix the login typo (M30) waits until") for line in self.last_step["tell"]),
                        self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["waiting"])
        self.reset_comes()
        self.assertTrue(self.reset_wakes())
        (fresh,) = self.start()
        self.assertEqual(fresh["arguments"]["target"]["model"], "claude-opus-5-5", "Claude's 5-hour limit reset")

    def test_a_quota_notice_read_after_its_reset_puts_the_work_back_and_keeps_the_model_in(self):
        self.t3_caches()  # Opus runs here through Claude alone, and Neon not at all.
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.jev_answer["implementer"] = "gpt-6.2-astra"
        written = datetime.now(timezone.utc) - timedelta(hours=25)  # Its "resets 1:50am" came within the day after.
        self.end(call, "failed", CLAUDE_STOP, at=written.isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        (fresh,) = self.start()
        self.assertEqual(fresh["tool"], "delegate_task", "its run still stopped at a quota: no follow-up")
        self.assertNotEqual(fresh["worker"], call["worker"])
        self.assertEqual(fresh["arguments"]["target"]["model"], "claude-opus-5-5", "that limit reset before the notice was read")
        self.assertEqual(getattr(self, "jev_roles", []), [], "no stand-in: the account is not at its limit")
        self.assertTrue(any("Fix the login typo" in line and "which reset at" in line for line in self.last_step["tell"]),
                        self.last_step["tell"])

    def test_an_implementer_stopped_by_its_quota_mid_fix_tells_its_successor_why_the_pr_came_back(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1])  # Opus runs here through Claude alone, Neon through Antigravity.
        _, review, tree = self.to_review()
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        (fix,) = self.start()
        self.jev_answer["implementer"] = "gpt-6.2-astra"
        self.end(fix, "failed", CLAUDE_STOP)
        (fresh,) = self.start()
        brief = fresh["arguments"]["task"]
        self.assertEqual(fresh["arguments"]["target"]["model"], "gemini-4-neon", "the other of the pair, on the same PR")
        self.assertIn("PR #7 already holds this task's work", brief)
        self.assertIn("It came back because: The reviewer asked for changes on PR #7.", brief)
        self.assertIn("gh pr view 7 --comments", brief)
        self.assertEqual(brief.count(LESSON), 1)
        self.assertIn("Paths you may change: src/, docs/lessons.md.", brief)

    def test_a_reviewer_stopped_by_its_quota_moves_without_jevs_answer_to_the_best_scored_model_with_capacity(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        _, review, _ = self.to_review(picks={"reviewer": "claude-opus-5-5", "implementer": "gpt-6.2-astra"})
        self.assertEqual(review["arguments"]["target"]["model"], "claude-opus-5-5")
        self.jev_answer = {}  # No Jev key: Jev never answers.
        self.end(review, "failed", CLAUDE_STOP)
        (fresh,) = self.start()
        self.assertEqual((fresh["tool"], fresh["arguments"]["role"]), ("delegate_task", "review"))
        self.assertEqual(fresh["arguments"]["target"]["model"], "gemini-4-neon", "the best average with capacity")
        self.assertIn("claude-opus-5-5 is at its usage limit, so a new reviewer runs on gemini-4-neon until it resets.",
                      self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["reviewing"])

    def test_a_devops_worker_stopped_by_its_quota_is_replaced_and_the_task_it_held_waits_for_the_new_one(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        _, review, tree = self.to_review()
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        (devops,) = self.start()
        self.assertEqual(devops["arguments"]["target"]["model"], "claude-sonnet-5-5")
        self.assertEqual(self.worker("take", *worker_command(devops))["pr"], 7)
        self.jev_answer["devops"] = "gemini-4-neon"
        self.end(devops, "failed", CLAUDE_STOP)
        (fresh,) = self.start()
        self.assertEqual((fresh["tool"], fresh["arguments"]["role"]), ("delegate_task", "general"))
        self.assertNotEqual(fresh["worker"], devops["worker"])
        self.assertEqual(fresh["arguments"]["target"]["model"], "gemini-4-neon")
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["confirmed"], "the new DevOps worker takes it")

    def reset_comes(self):
        """The time a quota a run stopped at resets comes: its reset, and every wait for it, are behind us now."""
        past = "2020-01-01T00:00:00+00:00"
        db = store.connect(self.db)
        try:
            with db:
                state = json.loads(db.execute("SELECT state FROM projects WHERE id=?", (PROJECT,)).fetchone()[0])
                for limit in (state.get("limits") or {}).values():
                    limit["until"] = past
                for item in [*state["tasks"].values(), *state["devops"].values()]:
                    if item.get("held"):
                        item["held"] = past
                db.execute("UPDATE projects SET state=? WHERE id=?", (store.packed(state), PROJECT))
        finally:
            db.close()

    def reset_wakes(self):
        """One watcher pass over the work that waits for a quota to reset. Returns the messages it sent."""
        import watch
        sent = []
        engine = flow.Flow(self.db, hub=lambda repo: self.hub)
        try:
            watch.resets(engine, lambda thread, text: sent.append((thread, text)))
        finally:
            engine.close()
        return sent

    def test_with_no_model_left_with_capacity_the_work_waits_for_the_reset_and_the_watcher_wakes_it_then(self):
        # Neon is the only implementer with capacity.
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1], usage={"codex": SPENT, "claudeAgent": SPENT})
        self.bind()
        self.jev_answer["implementer"] = "gemini-4-neon"
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.end(call, "failed", QUOTA_STOP)
        self.assertEqual(self.start(), [], "no worker starts on a model at its limit")
        self.assertTrue(any(line.startswith("Fix the login typo (M30) waits until") for line in self.last_step["tell"]),
                        self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["waiting"])
        self.assertEqual(self.start(), [])
        self.assertEqual(self.last_step["tell"], [], "the wait is told once")
        self.assertEqual(self.reset_wakes(), [], "the quota has not reset")
        self.reset_comes()
        (wake,) = self.reset_wakes()
        self.assertEqual(wake[0], ORCH)
        self.assertTrue(wake[1].startswith("use t3 workflow:"), wake)
        self.assertEqual(self.reset_wakes(), [], "one wake per reset")
        (fresh,) = self.start()
        self.assertEqual((fresh["tool"], fresh["arguments"]["target"]["model"]), ("delegate_task", "gemini-4-neon"))
        self.assertEqual(self.reset_wakes(), [], "nothing waits now")

    def test_a_task_dropped_while_it_waits_for_a_reset_wakes_nobody(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1], usage={"codex": SPENT, "claudeAgent": SPENT})
        self.bind()
        self.jev_answer["implementer"] = "gemini-4-neon"
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.end(call, "failed", QUOTA_STOP)
        self.start()
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        self.reset_comes()
        self.assertEqual(self.reset_wakes(), [])

    def test_a_restart_during_a_limit_starts_the_new_worker_on_a_stand_in(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        _, review, _ = self.to_review(picks={"reviewer": "claude-opus-5-5", "implementer": "gpt-6.2-astra"})
        self.assertEqual(review["arguments"]["target"]["model"], "claude-opus-5-5")
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": SPENT})
        self.jev_answer["reviewer"] = "gemini-4-neon"
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="It is stuck at its limit.")["ok"])
        fresh = [c for c in self.start() if c["tool"] == "delegate_task"]
        self.assertEqual([c["arguments"]["target"] for c in fresh], [{"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                                     "options": {"thought_level": "xhigh"}}])

    def test_with_no_other_provider_to_run_on_the_worker_keeps_its_model_and_jev_is_not_asked(self):
        self.t3_caches(goose=None, codex=None, usage={"claudeAgent": SPENT})
        _, review, _ = self.to_review(picks={"implementer": "claude-sonnet-5-5", "reviewer": "claude-opus-5-5"})
        self.assertEqual(review["arguments"]["target"]["model"], "claude-opus-5-5")
        self.assertEqual(getattr(self, "jev_roles", []), [])

    def test_devops_at_its_usage_limit_runs_on_a_stand_in(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        _, review, tree = self.to_review()
        head = git(tree, "rev-parse", "HEAD")
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"claudeAgent": SPENT})
        self.jev_answer["devops"] = "gemini-4-neon"
        (devops,) = self.start()
        self.assertEqual(devops["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                         "options": {"thought_level": "high"}})
        self.assertIn("claude-sonnet-5-5 is at its usage limit, so a new DevOps runs on gemini-4-neon until it resets.",
                      self.last_step["tell"])

    def test_claudes_5_hour_limit_a_worker_stopped_at_keeps_every_model_on_that_route_out(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        call, review, tree = self.to_review()
        self.assertEqual(call["arguments"]["target"]["providerInstanceId"], "claudeAgent")
        self.end(call, "failed", CLAUDE_STOP)  # The account's limit, which Sonnet shares with Opus.
        head = git(tree, "rev-parse", "HEAD")
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        self.jev_answer["devops"] = "gemini-4-neon"
        (devops,) = self.start()
        self.assertEqual(devops["arguments"]["target"]["model"], "gemini-4-neon")
        self.assertIn("claude-sonnet-5-5 is at its usage limit, so a new DevOps runs on gemini-4-neon until it resets.",
                      self.last_step["tell"])

    def test_an_effort_the_user_sets_alone_holds_and_the_model_stays_the_default(self):
        self.bind(picks={"implementer": {"effort": "max"}})
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        (call,) = self.orchestrator("next")["calls"]
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5",
                                                       "options": {"effort": "max"}})

    def test_a_pick_t3_does_not_list_is_refused_and_nothing_is_bound(self):
        self.t3_caches()
        refused = self.orchestrator("init", workspace=str(self.workspace), repo=REPO, requiredChecks=["acceptance"], checks=[],
                                    noChecksReason="Test project", picks={"reviewer": "made-up/model"})
        self.assertFalse(refused["ok"])
        self.assertIn("T3 cannot run made-up/model", refused["error"])
        self.assertFalse(self.orchestrator("status")["ok"], "the refused setup bound nothing")

    def test_the_user_changes_a_roles_model_later_and_a_started_worker_keeps_its_own(self):
        self.t3_caches()
        self.bind()
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        self.orchestrator("next")
        self.assertFalse(self.orchestrator("pick", role="implementer", model="qwen/qwen3.8-flash")["ok"], "it needs the user's words")
        changed = self.orchestrator("pick", role="implementer", model="qwen/qwen3.8-flash", authorization="Use qwen for the implementer.")
        self.assertTrue(changed["ok"], changed)
        (call,) = self.orchestrator("next")["calls"]
        self.assertEqual(call["arguments"]["target"]["model"], "claude-opus-5-5", "the started implementer keeps its model")
        self.assertEqual(self.orchestrator("status")["models"]["implementer"],
                         {"model": "qwen/qwen3.8-flash", "modelSource": "pick", "effort": "xhigh", "effortSource": "default"})
        self.assertTrue(self.orchestrator("pick", role="implementer", model=None, authorization="Back to the default.")["ok"])
        self.assertEqual(self.orchestrator("status")["models"]["implementer"],
                         {"models": list(flow.PAIR), "modelSource": "default", "effort": "xhigh", "effortSource": "default"})

    def test_the_user_sets_a_roles_model_and_effort_apart_and_puts_each_back(self):
        self.t3_caches()
        self.bind()
        say = {"authorization": "Use max for the reviewer."}
        reviewer = lambda: self.status()["models"]["reviewer"]  # noqa: E731
        self.assertEqual(self.orchestrator("pick", role="reviewer", effort="max", **say)["effort"], "max")
        self.assertEqual(reviewer(), {"model": "gpt-6.2-astra", "modelSource": "default", "effort": "max", "effortSource": "pick"})
        self.assertTrue(self.orchestrator("pick", role="reviewer", model="claude-sonnet-5-5", **say)["ok"])
        self.assertEqual(reviewer(), {"model": "claude-sonnet-5-5", "modelSource": "pick", "effort": "max", "effortSource": "pick"})
        self.assertTrue(self.orchestrator("pick", role="reviewer", model="default", **say)["ok"])
        self.assertEqual(reviewer(), {"model": "gpt-6.2-astra", "modelSource": "default", "effort": "max", "effortSource": "pick"})
        self.assertTrue(self.orchestrator("pick", role="reviewer", effort="default", **say)["ok"])
        self.assertEqual(reviewer()["effortSource"], "default")
        self.assertFalse(self.orchestrator("pick", role="reviewer", **say)["ok"], "a change names a model or an effort")

    def test_an_effort_is_one_its_model_offers_and_one_set_alone_is_one_every_model_has(self):
        self.t3_caches()
        self.bind(picks={"implementer": {"model": "gpt-6.1-sol", "effort": "ultra"}})
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        (call,) = self.orchestrator("next")["calls"]
        self.assertEqual(call["arguments"]["target"]["options"], {"reasoningEffort": "ultra", "serviceTier": "default"})
        say = {"authorization": "Change the efforts."}
        alone = self.orchestrator("pick", role="reviewer", effort="ultra", **say)
        self.assertIn("pick the model with it", alone.get("error", ""))
        kept = self.orchestrator("pick", role="implementer", model="claude-sonnet-5-5", **say)  # its ultra is Codex's alone
        self.assertIn("claude-sonnet-5-5 takes the effort low, medium, high, xhigh, max, ultrathink, not ultra",
                      kept.get("error", ""))
        goose = self.orchestrator("pick", role="implementer", model="anthropic/claude-sonnet-4", effort="xhigh", **say)
        self.assertIn("takes the effort low, medium, high, max, not xhigh", goose.get("error", ""))
        self.assertEqual(self.status()["models"]["implementer"]["effort"], "ultra", "a refused change changes nothing")

    def test_an_openrouter_worker_gets_only_the_options_its_model_declares(self):
        # T3's goose list (2026-11-16): most OpenRouter models declare `provider` and `mode`, not `thinking_effort`,
        # so the effort has no option to go in.
        self.t3_caches()
        self.bind(picks={"implementer": "qwen/qwen3.8-max"})
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        (call,) = self.orchestrator("next")["calls"]
        self.assertEqual(call["arguments"]["target"], {"providerInstanceId": "acpRegistry_goose",
                                                       "model": "qwen/qwen3.8-max", "options": {"provider": "openrouter"}})

    def test_an_openrouter_model_that_declares_thinking_gets_the_effort_in_its_own_terms(self):
        # Its choices are off, low, medium, high and max: there is no xhigh.
        self.t3_caches()
        self.bind(picks={"implementer": "anthropic/claude-sonnet-4"})  # At the implementer's default, xhigh.
        self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo"}]}])
        (call,) = self.orchestrator("next")["calls"]
        self.assertEqual(call["arguments"]["target"]["options"], {"provider": "openrouter", "thinking_effort": "high"})

    # Helpers that play the workers and T3.

    def queue(self, *tasks, owns=("src/",)):
        """The orchestrator queues plan M30; more than one task carries the user's words to skip the spec."""
        self.assertTrue(self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": list(owns), "tasks": [
            {"task": t, "brief": f"Do {t}."} if isinstance(t, str) else t for t in tasks]}],
            **({"noSpec": "No spec for these."} if len(tasks) > 1 else {}))["ok"])

    def start(self, tool="delegate_task"):
        """next, then T3 runs each call: the orchestrator confirms them with done. Returns the calls."""
        step = self.orchestrator("next")
        self.assertTrue(step["ok"], step)
        results = []
        self.runs = getattr(self, "runs", {})
        for call in step["calls"]:
            self.t3_task = getattr(self, "t3_task", 0) + 1
            self.runs[call["call"]] = f"task-{self.t3_task}"
            results.append({"call": call["call"], "taskId": f"task-{self.t3_task}", "childThreadId": f"child-{call['worker']}"}
                           if call["tool"] in {"delegate_task", "t3_thread_send"} else {"call": call["call"]})
        self.last_done = None
        if results:
            done = self.orchestrator("done", results=results)
            self.assertTrue(done["ok"], done)
            self.last_done = done
        self.last_step = step
        return step["calls"]

    def implement(self, call, content, number, files=("src/login.ts",), lesson=False):
        """The implementer's work in its own worktree: commit, push, open the PR. Returns the worktree."""
        worker, token = worker_command(call)
        tree = Path(self.tmp.name) / f"wt-{worker}"
        if not tree.exists():
            git(self.workspace, "worktree", "add", "-b", f"t3/{worker}", str(tree), "origin/main")
        (tree / "src" / "login.ts").write_text(content)
        if lesson:
            (tree / "docs/lessons.md").write_text(LESSON_FILE)
            files = [*files, "docs/lessons.md"]
        git(tree, "commit", "-am", f"work {number}")
        git(tree, "push", "-u", "origin", "HEAD")
        self.hub.open(number, f"t3/{worker}", list(files))
        return worker, token, tree

    def worker(self, command, worker, token, *args, path=None):
        argv = ["--db", str(self.db), "worker", command, "--worker", worker, "--token", token, *args]
        if path:
            argv += ["--path", str(path)]
        return harness.run(argv, hub=lambda repo: self.hub, jev=self.advise)

    def status(self):
        result = self.orchestrator("status")
        self.assertTrue(result["ok"], result)
        return result

    def shipped(self):
        """Lift PINNED, so the test runs on the lineup this version ships."""
        for pinned in self.pins:
            pinned.stop()

    def stored_defaults(self, **defaults):
        """The binding's defaults as an older version stored them."""
        db = store.connect(self.db)
        try:
            with db:
                config = json.loads(db.execute("SELECT config FROM projects WHERE id=?", (PROJECT,)).fetchone()[0])
                config["defaults"].update(defaults)
                db.execute("UPDATE projects SET config=? WHERE id=?", (store.packed(config), PROJECT))
        finally:
            db.close()

    def test_each_confirmed_start_names_its_role_task_model_effort_and_why_once(self):
        call, review, tree = self.to_review()
        self.assertEqual(self.last_done["tell"],
                         ["Reviewer for Fix the login typo (M30) started on gpt-6.2-astra at xhigh (the default)."])
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        self.start()
        self.assertEqual(self.last_done["tell"], ["DevOps for plan M30 started on claude-sonnet-5-5 at high (the default)."])
        again = self.orchestrator("done", results=[{"call": review["call"], "taskId": "task-9", "childThreadId": "c"}])
        self.assertEqual((again["tell"], again["unknown"]), ([], [review["call"]]), "a start is told once")

    def test_the_implementers_start_says_whose_choice_its_model_was(self):
        self.bind()
        self.queue("Fix the login typo")
        step = self.orchestrator("next")
        self.assertFalse(any("started on" in line for line in step["tell"]), "nothing is told before T3 confirms the start")
        self.start()
        self.assertEqual(self.last_done["tell"],
                         ["Implementer for Fix the login typo (M30) started on claude-opus-5-5 at xhigh "
                          "(taking turns with gemini-4-neon)."])

    def test_a_picked_model_and_a_stand_in_say_so_when_they_start(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(picks={"implementer": {"model": "gpt-6.2-sol", "effort": "high"}})
        self.queue("Fix the login typo")
        self.start()
        self.assertEqual(self.last_done["tell"],
                         ["Implementer for Fix the login typo (M30) started on gpt-6.2-sol at high (your choice)."])
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"codex": SPENT})
        self.jev_answer["implementer"] = "gemini-4-neon"
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart it.")["ok"])
        self.start()
        self.assertIn("gpt-6.2-sol is at its usage limit, so a new implementer runs on gemini-4-neon until it resets.",
                      self.last_step["tell"])
        self.assertEqual(self.last_done["tell"], ["Implementer for Fix the login typo (M30) started on gemini-4-neon at "
                                                  "high (a stand-in for gpt-6.2-sol)."])

    def test_a_confirmed_start_is_not_handed_out_again(self):
        self.bind()
        self.queue("Fix the login typo")
        self.start()
        self.assertEqual(self.orchestrator("next")["calls"], [])

    def test_a_pull_request_whose_checks_pass_goes_to_a_fresh_reviewer_in_the_implementers_checkout(self):
        self.bind(checks=[{"name": "lint", "argv": [sys.executable, "-c", "print('lint ok')"]}])
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        result = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], "review_needed")
        (review,) = self.start()
        arguments = review["arguments"]
        self.assertEqual((arguments["isolation"], arguments["role"]), ("shared", "review"))
        self.assertEqual(arguments["target"]["model"], "gpt-6.2-astra", "not the family of the implementer's Opus")
        head = git(tree, "rev-parse", "HEAD")
        self.assertIn(head, arguments["task"])
        self.assertIn(str(tree.resolve()).replace("\\", "/"), arguments["task"])
        self.assertIn("lint: passed", arguments["task"])
        self.assertIn(f"run it in {str(tree.resolve()).replace(chr(92), '/')} and try what the task changed, as a user "
                      f"would. Something that fails when tried is a blocking finding.", arguments["task"])
        self.assertIn("say what you tried and what happened, or why you could not run it", arguments["task"])

    def test_a_project_whose_t3_id_a_folder_name_cannot_hold_still_runs_its_checks(self):
        # T3 gave a project an id of the form mcp:<uuid> (2026-11-23), and worker pr crashed making its log folder.
        with patch.object(sys.modules[__name__], "PROJECT", "mcp:00000000-1111-4222-8333-444444444444"):
            self.bind(checks=[{"name": "lint", "argv": [sys.executable, "-c", "print('lint ok')"]}])
            self.queue("Fix the login typo")
            (call,) = self.start()
            worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
            result = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], "review_needed")
        (folder,) = (self.db.parent / "harness-artifacts").iterdir()
        self.assertRegex(folder.name, r"^[A-Za-z0-9._-]+$", "only characters every system takes in a folder name")

    def test_a_pull_request_whose_checks_fail_is_refused_with_the_output(self):
        self.bind(checks=[{"name": "unit", "argv": [sys.executable, "-c", "import sys; print('2 failed'); sys.exit(1)"]}])
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        result = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertFalse(result["ok"])
        self.assertIn("unit", result["error"])
        self.assertIn("2 failed", result["error"])
        engine = flow.Flow(self.db)
        self.addCleanup(engine.close)
        self.assertEqual([a["kind"] for a in engine.flow_status(PROJECT)["alerts"]], ["checks"])
        self.assertEqual(self.orchestrator("next")["calls"], [])
        # The same worker carries on after a question. A restart replaces it entirely.
        self.assertTrue(self.worker("stuck", worker, token, "--why", "Which case?")["ok"])
        (ask,) = self.orchestrator("next")["ask"]
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="Both.")["ok"])
        self.start()
        self.assertEqual(engine.flow_status(PROJECT)["alerts"], [])
        self.assertFalse(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        self.assertEqual([a["kind"] for a in engine.flow_status(PROJECT)["alerts"]], ["checks"])
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Try again.")["ok"])
        self.start()
        self.assertEqual(engine.flow_status(PROJECT)["alerts"], [])

    def test_a_pull_request_without_a_decisions_section_is_refused_with_how_to_add_one(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        brief = call["arguments"]["task"]
        self.assertIn("and a Decisions section", brief)
        self.assertIn("\"## Decisions\" section: each call this brief left open", brief)
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        for body in ("Renames nmae to name.", "Decisions were easy.", "## Decisions\n\n## Tests\nRan them."):
            self.hub.prs[7]["body"] = body
            result = self.worker("pr", worker, token, "--pr", "7", path=tree)
            self.assertFalse(result["ok"], body)
            self.assertIn("no Decisions section", result["error"])
            self.assertIn("gh pr edit 7 --body-file", result["error"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing"])
        self.hub.prs[7]["body"] = "Renames nmae to name.\r\n\r\n**Decisions:**\r\n- Kept the old export too, for callers."
        result = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertTrue(result["ok"], result)
        (review,) = self.start()
        self.assertIn("Check each decision in the PR body's Decisions section", review["arguments"]["task"])

    def test_a_decisions_section_reads_in_the_forms_a_pr_body_writes_it(self):
        for body in ("## Decisions\nNone", "Decisions: None", "### decisions\n\n- Chose v2: the brief names it.",
                     "**Decisions**\nNone"):
            self.assertTrue(flow.has_decisions(body), body)
        for body in ("", None, "## Decisions", "## Decisions\n## Testing\nok", "Decisions were easy."):
            self.assertFalse(flow.has_decisions(body), body)

    def test_a_worker_command_with_a_wrong_token_is_refused(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, _, tree = self.implement(call, "export const name = 1;\n", 7)
        result = self.worker("pr", worker, "0" * 32, "--pr", "7", path=tree)
        self.assertFalse(result["ok"])
        self.assertIn("token", result["error"])

    def test_a_worker_reports_when_an_earlier_project_has_a_worker_with_the_same_id(self):
        # Worker ids are counters per project, so two bound projects share them; the token tells them apart.
        other = Path(self.tmp.name) / "other"
        git(Path(self.tmp.name), "clone", str(self.origin), str(other))
        first = {"projectId": "proj-0", "threadId": "thread-other"}
        self.assertTrue(self.call({"op": "init", **first, "workspace": str(other), "repo": "owner/other",
                                   "requiredChecks": ["acceptance"], "checks": [], "noChecksReason": "Test project"})["ok"])
        self.assertTrue(self.call({"op": "control", **first, "action": "activate",
                                   "authorization": "Activate the workflow."})["ok"])
        self.assertTrue(self.call({"op": "queue_set", **first, "plans": [{"plan": "M1", "owns": ["src/"], "tasks": [
            {"task": "Another task", "brief": "Do another task."}]}]})["ok"])
        (theirs,) = self.call({"op": "next", **first})["calls"]
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["worker"], theirs["worker"])
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        result = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], "review_needed")
        wrong = self.worker("pr", worker, "0" * 32, "--pr", "7", path=tree)
        self.assertFalse(wrong["ok"])
        self.assertIn("token", wrong["error"])

    def to_review(self, content="export const name = 1;\n", number=7, files=("src/login.ts",), owns=("src/",), devops=None,
                  **binding):
        """One task queued, implemented and in review. Returns (implementer call, reviewer call, worktree)."""
        self.bind(**({} if devops is None else {"devops": devops}), **binding)
        self.queue("Fix the login typo", owns=owns)
        (call,) = self.start()
        worker, token, tree = self.implement(call, content, number, files)
        self.assertTrue(self.worker("pr", worker, token, "--pr", str(number), path=tree)["ok"])
        (review,) = self.start()
        return call, review, tree

    def test_an_approval_posts_t3_review_on_that_commit_and_the_rule_confirms_it_for_devops(self):
        _, review, tree = self.to_review()
        head = git(tree, "rev-parse", "HEAD")
        result = self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.hub.posted, [(head, "t3/review", "success")])
        (devops,) = self.start()
        arguments = devops["arguments"]
        self.assertEqual((arguments["isolation"], arguments["role"]), ("worktree", "general"))
        self.assertEqual(arguments["target"], {"providerInstanceId": "claudeAgent", "model": "claude-sonnet-5-5",
                                               "options": {"effort": "high"}})
        self.assertIn("worker take", arguments["task"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["confirmed"])

    def test_an_approval_of_a_commit_that_is_no_longer_the_head_is_refused(self):
        _, review, _ = self.to_review()
        result = self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", "0" * 40)
        self.assertFalse(result["ok"])
        self.assertEqual(self.hub.posted, [])

    def test_new_reviews_require_a_short_single_line_lesson_for_changes(self):
        _, review, tree = self.to_review()
        self.assertIn("--verdict changes --lesson", review["arguments"]["task"])
        self.assertNotIn("protocol.md", review["arguments"]["task"])
        args = ["review", *worker_command(review), "--verdict", "changes", "--sha", git(tree, "rev-parse", "HEAD")]
        for extra, reason in (([], "--lesson"), (["--lesson", " "], "non-empty"),
                              (["--lesson", "Be careful."], "Rule:"),
                              (["--lesson", LESSON + "\n- extra"], "one line"),
                              (["--lesson", LESSON + "x" * flow.LESSON_CHARS], "at most")):
            refused = self.worker(*args, *extra)
            self.assertFalse(refused["ok"])
            self.assertIn(reason, refused["error"])
        self.assertEqual(self.stored()["tasks"]["t1"]["state"], "reviewing")
        self.assertEqual(self.hub.posted, [])
        self.end(review)
        (nudge,) = self.start()
        self.assertIn("for changes add --lesson", nudge["arguments"]["message"])

    def submit_lessons(self, call, tree, *lessons):
        """Push the fix PR's lesson list, including deliberately incomplete lists."""
        (tree / "docs").mkdir(exist_ok=True)
        (tree / "docs/lessons.md").write_text("# Lessons\n\n" + "".join(f"- {line}\n" for line in lessons))
        git(tree, "add", "docs/lessons.md")
        git(tree, "commit", "-am", "Update the fix and its lessons")
        git(tree, "push")
        self.hub.open(7, f"t3/{call['worker']}", ["src/login.ts", "docs/lessons.md"])
        return self.worker("pr", *worker_command(call), "--pr", "7", path=tree)

    def test_one_review_with_two_bugs_requires_both_lessons_even_when_the_project_has_no_docs_directory(self):
        self.remove_from_main("docs/lessons.md")
        call, review, tree = self.to_review()
        self.assertFalse((tree / "docs").exists())
        result = self.worker("review", *worker_command(review), "--verdict", "changes", "--sha", git(tree, "rev-parse", "HEAD"),
                             "--lesson", LESSON, "--lesson", OTHER_LESSON)
        self.assertTrue(result["ok"], result)
        (fix,) = self.start()
        for line in (LESSON, OTHER_LESSON):
            self.assertEqual(fix["arguments"]["message"].count(line), 1)
        self.assertIn("Commit docs/lessons.md", self.worker("pr", *worker_command(call), "--pr", "7", path=tree)["error"])
        (tree / "src/login.ts").write_text("export const name = 'fixed';\n")
        self.assertIn(OTHER_LESSON, self.submit_lessons(call, tree, LESSON)["error"])
        self.assertEqual(self.submit_lessons(call, tree, LESSON, OTHER_LESSON)["state"], "review_needed")
        (second,) = self.start()
        for line in (LESSON, OTHER_LESSON):
            self.assertEqual(second["arguments"]["task"].count(line), 1)
        self.assertEqual(flow.flow_lessons(tree), {"count": 2, "latest": [OTHER_LESSON, LESSON]})

    def test_a_second_rejection_keeps_the_first_lesson_and_requires_each_exactly_once(self):
        def reject(review, line):
            result = self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", line,
                                 "--sha", git(tree, "rev-parse", "HEAD"))
            self.assertTrue(result["ok"], result)
            (fix,) = self.start()
            return fix["arguments"]["message"]

        call, review, tree = self.to_review()
        self.assertEqual(reject(review, LESSON).count(LESSON), 1)
        self.assertEqual(self.submit_lessons(call, tree, LESSON)["state"], "review_needed")
        (second,) = self.start()
        message = reject(second, OTHER_LESSON)
        self.assertEqual(message.count(LESSON), 1)
        self.assertEqual(message.count(OTHER_LESSON), 1)
        for lines, problem in (((OTHER_LESSON,), LESSON), ((LESSON,), OTHER_LESSON),
                               ((LESSON, LESSON, OTHER_LESSON), LESSON), ((LESSON, OTHER_LESSON, OTHER_LESSON), OTHER_LESSON)):
            with self.subTest(lines=lines):
                self.assertIn(problem, self.submit_lessons(call, tree, *lines)["error"])
        self.assertEqual(self.submit_lessons(call, tree, LESSON, OTHER_LESSON)["state"], "review_needed")
        (final,) = self.start()
        for line in (LESSON, OTHER_LESSON):
            self.assertEqual(final["arguments"]["task"].count(line), 1)

    def test_check_lessons_reads_numbered_items_with_a_bom_and_crlf_from_the_commit(self):
        data = f"1. {LESSON}\r\n2. {OTHER_LESSON}\r\n".encode("utf-8-sig")
        (self.workspace / "docs/lessons.md").write_bytes(data)
        git(self.workspace, "-c", "core.autocrlf=false", "add", "docs/lessons.md")
        git(self.workspace, "commit", "-m", "Record numbered lessons")
        self.assertEqual(subprocess.check_output(["git", "show", "HEAD:docs/lessons.md"], cwd=self.workspace), data)
        pr = {"head": "HEAD", "files": ["docs/lessons.md"]}
        task = {"reviews": [{"verdict": "changes", "lessons": [LESSON, OTHER_LESSON]}]}
        flow.check_lessons(self.workspace, pr, task)
        self.assertEqual(flow.flow_lessons(self.workspace), {"count": 2, "latest": [OTHER_LESSON, LESSON]})

    def test_a_review_already_in_flight_can_finish_with_its_old_command(self):
        call, review, tree = self.to_review()
        self.edited_state(lambda s: s["workers"][review["worker"]]["job"].pop("requiresLesson"))
        result = self.worker("review", *worker_command(review), "--verdict", "changes",
                             "--sha", git(tree, "rev-parse", "HEAD"))
        self.assertTrue(result["ok"], result)
        (fix,) = self.start()
        self.assertNotIn("docs/lessons.md", fix["arguments"]["message"])
        worker, token, tree = self.implement(call, "export const name = 'fixed';\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (fresh,) = self.start()
        self.assertIn("--lesson", fresh["arguments"]["task"])
        self.approve(fresh, tree)

    def test_a_fix_queued_with_a_lesson_owns_only_its_extra_file_and_preserves_guarded_paths(self):
        self.bind(guarded=["docs/"])
        self.queue({"task": "Reject blank names", "type": "bug", "lesson": LESSON}, "Other work")
        call, other = self.start()
        self.assertIn("Paths you may change: src/, docs/lessons.md.", call["arguments"]["task"])
        self.assertIn(f"- {LESSON}", call["arguments"]["task"])
        self.assertNotIn("docs/lessons.md", other["arguments"]["task"])
        worker, token, tree = self.implement(call, "export const name = 2;\n", 7, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.assertIn(LESSON, review["arguments"]["task"])
        self.approve(review, tree)
        self.start()
        question = self.last_step["ask"][0]["question"]
        self.assertIn("changes guarded files: docs/lessons.md", question)
        self.assertNotIn("outside", question)

    def test_requested_changes_go_back_to_the_same_implementer_and_its_next_push_gets_a_fresh_reviewer(self):
        call, review, tree = self.to_review()
        head = git(tree, "rev-parse", "HEAD")
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--sha", head,
                                    "--lesson", LESSON, "--lesson", LESSON)["ok"])
        self.assertEqual(self.hub.posted, [])
        (fix,) = self.start()
        implementer = worker_command(call)[0]
        self.assertEqual(fix["tool"], "t3_thread_send")
        self.assertEqual(fix["arguments"]["threadId"], f"child-{implementer}")
        self.assertIn("asked for changes", fix["arguments"]["message"])
        self.assertIn("worker pr", fix["arguments"]["message"])
        self.assertIn("same PR", fix["arguments"]["message"])
        self.assertIn("exactly once in docs/lessons.md", fix["arguments"]["message"])
        self.assertEqual(fix["arguments"]["message"].count(LESSON), 1)
        self.assertEqual(self.stored()["tasks"]["t1"]["owns"], ["src/", "docs/lessons.md"])
        refused = self.worker("pr", *worker_command(call), "--pr", "7", path=tree)
        self.assertIn("exactly once", refused["error"])
        (tree / "docs/lessons.md").write_text(LESSON_FILE + f"* {LESSON}\n")
        worker, token, tree = self.implement(call, "export const name = 'retry';\n", 7)
        self.assertIn("exactly once", self.worker("pr", worker, token, "--pr", "7", path=tree)["error"])
        worker, token, tree = self.implement(call, "export const name = 'fixed';\n", 7, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (second,) = self.start()
        self.assertEqual(second["tool"], "delegate_task")
        self.assertNotEqual(worker_command(second)[0], worker_command(review)[0])
        self.assertIn("Paths it may change: src/, docs/lessons.md.", second["arguments"]["task"])
        self.assertIn("Confirm this PR includes", second["arguments"]["task"])
        self.assertEqual(second["arguments"]["task"].count(LESSON), 1)
        self.assertEqual(flow.flow_lessons(tree), {"count": 1, "latest": [LESSON]})

    def test_a_second_review_starts_from_the_first_one(self):
        call, review, tree = self.to_review()
        first = git(tree, "rev-parse", "HEAD")
        self.assertNotIn("reviewed before", review["arguments"]["task"])
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON, "--sha", first)["ok"])
        self.start()
        worker, token, tree = self.implement(call, "export const name = 'fixed';\n", 7, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (second,) = self.start()
        brief = second["arguments"]["task"]
        self.assertIn(f"This PR was reviewed before: changes requested on {first[:12]}.", brief)
        self.assertIn("It came back because: The reviewer asked for changes on PR #7.", brief)
        self.assertIn(f"gh pr view 7 --repo {REPO} --comments", brief)
        self.assertIn(f"diff {first} {git(tree, 'rev-parse', 'HEAD')}", brief)

    def to_devops(self, **kwargs):
        """One task approved and confirmed, DevOps started. Returns (implementer call, devops worker and token, worktree)."""
        call, review, tree = self.to_review(**kwargs)
        head = git(tree, "rev-parse", "HEAD")
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        (devops,) = self.start()
        return call, worker_command(devops), tree

    def green(self, sha):
        self.hub.checks_on[sha] = {"acceptance": "success"}

    def test_devops_takes_the_confirmed_task_merges_it_after_ci_and_the_project_folder_moves_forward(self):
        _, devops, tree = self.to_devops()
        job = self.worker("take", *devops)
        self.assertTrue(job["ok"], job)
        self.assertEqual((job["job"], job["pr"]), ("merge", 7))
        self.assertEqual(self.worker("update", *devops)["result"], "current")
        self.green(job["head"])
        merged = self.worker("merge", *devops)
        self.assertTrue(merged["ok"], merged)
        self.assertEqual(self.hub.merged, [7])
        self.assertEqual(git(self.workspace, "rev-parse", "main"), git(self.origin, "rev-parse", "main"))
        self.assertEqual((self.workspace / "src" / "login.ts").read_text(), "export const name = 1;\n")
        step = self.orchestrator("next")
        self.assertIn("Merged PR #7: Fix the login typo (M30).", step["tell"])
        self.assertIn("Plan M30 done: 1 merged.", step["tell"])
        self.assertEqual(self.status()["plans"], {"M30": "done"})

    def test_a_merge_waits_for_every_required_check_and_the_review_on_the_head(self):
        _, devops, _ = self.to_devops()
        job = self.worker("take", *devops)
        self.hub.checks_on[job["head"]] = {"acceptance": "pending"}
        refused = self.worker("merge", *devops)
        self.assertFalse(refused["ok"])
        self.assertIn("acceptance", refused["error"])
        self.assertEqual(self.hub.merged, [])

    def test_with_nothing_confirmed_take_ends_the_turn_and_new_work_wakes_devops_with_a_follow_up(self):
        self.bind()
        self.queue("Fix the login typo", {"task": "Add a footer", "brief": "Add it.", "after": []})
        first, second = self.start()
        w1, t1, tree1 = self.implement(first, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", w1, t1, "--pr", "7", path=tree1)["ok"])
        (review,) = self.start()
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree1, "rev-parse", "HEAD"))["ok"])
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.worker("take", *devops)
        self.green(git(tree1, "rev-parse", "HEAD"))
        self.assertTrue(self.worker("merge", *devops)["ok"])
        nothing = self.worker("take", *devops)
        self.assertIsNone(nothing["job"])
        self.assertEqual(self.orchestrator("next")["calls"], [])
        w2, t2, tree2 = self.implement(second, "export const footer = 1;\n", 8)
        self.assertTrue(self.worker("pr", w2, t2, "--pr", "8", path=tree2)["ok"])
        (review2,) = self.start()
        self.assertTrue(self.worker("review", *worker_command(review2), "--verdict", "approve",
                                    "--sha", git(tree2, "rev-parse", "HEAD"))["ok"])
        (wake,) = self.start()
        self.assertEqual((wake["tool"], wake["arguments"]["threadId"]), ("t3_thread_send", f"child-{devops[0]}"))
        self.assertIn("worker take", wake["arguments"]["message"])

    def push_main(self, path, content):
        """Someone else's change lands on origin's main."""
        clone = self.hub.helper()
        git(clone, "checkout", "-B", "main", "origin/main")
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(content)
        git(clone, "add", ".")
        git(clone, "commit", "-m", f"main: {path}")
        git(clone, "push", "origin", "main")

    def test_when_main_moved_on_other_files_update_carries_the_approval_and_the_checkout_follows(self):
        _, devops, tree = self.to_devops()
        self.push_main("src/other.ts", "export const other = 1;\n")
        job = self.worker("take", *devops)
        updated = self.worker("update", *devops)
        self.assertEqual(updated["result"], "updated", updated)
        head = updated["head"]
        self.assertNotEqual(head, job["head"])
        self.assertIn((head, "t3/review", "success"), self.hub.posted)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), head)
        self.green(head)
        self.assertTrue(self.worker("merge", *devops)["ok"])
        self.assertTrue((self.workspace / "src" / "other.ts").exists())

    def test_when_the_change_reads_differently_after_the_update_it_goes_back_for_another_look(self):
        call, devops, _ = self.to_devops()
        self.push_main("src/login.ts", "export const name = 1;\n")  # main already holds the same change
        self.worker("take", *devops)
        self.assertEqual(self.worker("update", *devops)["result"], "updated")
        self.assertEqual(len(self.hub.posted), 1, "the approval is not carried")
        (fix,) = self.start()
        self.assertEqual(fix["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        self.assertIn("git pull", fix["arguments"]["message"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing"])

    def test_a_conflict_goes_back_to_the_implementer_and_its_resolution_gets_a_fresh_review(self):
        call, devops, tree = self.to_devops()
        self.push_main("src/login.ts", "export const a = 2;\n")
        self.worker("take", *devops)
        self.assertEqual(self.worker("update", *devops)["result"], "conflict")
        (fix,) = self.start()
        self.assertIn("git merge origin/main", fix["arguments"]["message"])
        git(tree, "fetch", "origin")
        git(tree, "merge", "origin/main", check=False)
        (tree / "src" / "login.ts").write_text("export const name = 2;\n")
        git(tree, "commit", "-am", "resolve")
        git(tree, "push")
        self.hub.open(7, f"t3/{worker_command(call)[0]}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", *worker_command(call), "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.assertIn(git(tree, "rev-parse", "HEAD"), review["arguments"]["task"])
        self.assertIn("This PR was reviewed before: approved on", review["arguments"]["task"])
        self.assertIn("It came back because: PR #7 conflicts with main.", review["arguments"]["task"])

    def test_a_ci_failure_in_the_tasks_code_goes_back_to_its_implementer(self):
        call, devops, _ = self.to_devops()
        job = self.worker("take", *devops)
        self.worker("update", *devops)
        self.hub.checks_on[job["head"]] = {"acceptance": "failure"}
        refused = self.worker("merge", *devops)
        self.assertIn("acceptance is failure", refused["error"])
        self.assertTrue(self.worker("failed", *devops, "--cause", "task", "--detail", "The login test fails")["ok"])
        (fix,) = self.start()
        self.assertEqual(fix["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        self.assertIn("The login test fails", fix["arguments"]["message"])
        self.assertIn("gh run view", fix["arguments"]["message"])

    def test_a_failure_seen_before_devops_takes_the_task_is_handed_over_for_triage(self):
        _, review, tree = self.to_review()
        head = git(tree, "rev-parse", "HEAD")
        self.hub.checks_on[head] = {"acceptance": "failure"}
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        (devops_call,) = self.start()
        job = self.worker("take", *worker_command(devops_call))
        self.assertEqual((job["job"], job["failed"]), ("triage", ["acceptance"]))

    # CI off: when GitHub cannot run CI (its billing stopped Actions), a PR merges on its local checks and review.

    def test_with_ci_off_a_pr_whose_ci_never_ran_merges_on_its_review(self):
        _, review, tree = self.to_review()
        head = git(tree, "rev-parse", "HEAD")
        self.hub.checks_on[head] = {"acceptance": "failure"}  # The job never started: GitHub billing.
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.assertFalse(self.orchestrator("ci", on=False)["ok"], "it needs the user's words")
        off = self.orchestrator("ci", on=False, authorization="Turn CI off: GitHub billing stopped Actions.")
        self.assertTrue(off["ok"], off)
        (task,) = self.status()["tasks"]
        self.assertEqual((off["ci"], off["changed"], off["freed"]), (False, ["required checks of main"], [task["id"]]))
        self.assertEqual(self.hub.protection, [{"context": "t3/review"}])
        self.assertFalse(self.status()["ci"])
        self.assertEqual(self.worker("take", *devops)["job"], "merge")
        self.assertIn("CI is off", self.worker("update", *devops)["next"])
        merged = self.worker("merge", *devops)
        self.assertTrue(merged["ok"], merged)
        self.assertEqual(self.hub.merged, [7])

    def test_with_ci_off_a_task_held_for_a_pipeline_fix_merges_and_devops_cannot_hold_another(self):
        _, devops, _ = self.to_devops()
        job = self.worker("take", *devops)
        self.hub.checks_on[job["head"]] = {"acceptance": "failure"}
        held = self.worker("failed", *devops, "--cause", "pipeline", "--detail", "GitHub billing: the job never started")
        self.assertEqual(held["state"], "pipeline_wait")
        off = self.orchestrator("ci", on=False, authorization="Turn CI off.")
        self.assertEqual(off["freed"], [job["task"]])
        self.assertEqual(self.worker("take", *devops)["job"], "merge")
        refused = self.worker("failed", *devops, "--cause", "pipeline", "--detail", "Still red")
        self.assertIn("CI is off", refused["error"])
        self.worker("update", *devops)
        self.assertTrue(self.worker("merge", *devops)["ok"])
        self.assertEqual(self.hub.merged, [7])

    def test_without_devops_ci_off_merges_once_the_review_is_on_the_head(self):
        _, review, tree = self.to_review(devops=False)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.approve(review, tree)
        self.start()
        self.start()
        self.assertEqual(self.hub.merged, [7])

    def test_turning_ci_back_on_requires_the_ci_checks_again(self):
        _, devops, _ = self.to_devops()
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        on = self.orchestrator("ci", on=True, authorization="Billing is fixed: turn CI on.")
        self.assertEqual((on["ci"], on["freed"]), (True, []))
        self.assertEqual(self.hub.protection, [{"context": "t3/review"}, {"context": "acceptance", "app_id": 15368}])
        self.assertTrue(self.status()["ci"])
        self.worker("take", *devops)
        self.worker("update", *devops)
        refused = self.worker("merge", *devops)
        self.assertIn("acceptance is missing", refused["error"])
        self.assertEqual(self.hub.merged, [])

    def test_ci_off_drops_a_required_check_the_binding_does_not_name_and_on_brings_back_all_of_them(self):
        self.bind()
        # As 0.6.0 left one project: its CI off took only acceptance off main, and postgres-stores still blocked merges.
        self.hub.protection = [{"context": "t3/review"}, {"context": "postgres-stores", "app_id": 15368}]
        self.assertEqual(self.orchestrator("ci", on=False, authorization="Turn CI off.")["changed"], ["required checks of main"])
        self.assertEqual(self.hub.protection, [{"context": "t3/review"}])
        self.assertEqual(self.orchestrator("ci", on=False, authorization="Turn CI off again.")["changed"], [])
        on = self.orchestrator("ci", on=True, authorization="Turn CI on.")
        self.assertEqual(on["changed"], ["required checks of main"])
        self.assertEqual(self.hub.protection, [{"context": "t3/review"}, {"context": "postgres-stores", "app_id": 15368},
                                               {"context": "acceptance"}])

    def test_setup_github_leaves_the_ci_checks_out_while_ci_is_off(self):
        self.bind()
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.assertTrue(self.orchestrator("setup_github", authorization="Set up GitHub.")["ok"])
        self.assertEqual(self.hub.setups, [("main", [])])

    # DevOps off: the harness merges, and the watcher wakes the orchestrator when there is a step to take.

    def approve(self, review, tree):
        head = git(tree, "rev-parse", "HEAD")
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        return head

    def wakes(self):
        """One watcher pass over the merges the harness runs. Returns the messages it sent."""
        import watch
        sent = []
        engine = flow.Flow(self.db, hub=lambda repo: self.hub)
        try:
            watch.merges(engine, lambda thread, text: sent.append((thread, text)))
        finally:
            engine.close()
        return sent

    def test_without_devops_the_harness_merges_a_confirmed_pr_once_ci_passes_and_the_watcher_wakes_it(self):
        _, review, tree = self.to_review(devops=False)
        head = self.approve(review, tree)
        self.assertEqual(self.start(), [], "no DevOps worker starts")
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["confirmed"])
        (wake,) = self.wakes()
        self.assertEqual(wake[0], ORCH)
        self.assertTrue(wake[1].startswith("use t3 workflow:"), wake)
        self.assertEqual(self.wakes(), [], "one wake per step")
        self.start()
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["merging"], "the harness holds it while CI runs")
        self.assertEqual(self.wakes(), [], "CI has not finished")
        self.green(head)
        self.assertEqual(len(self.wakes()), 1)
        step = self.orchestrator("next")
        self.assertEqual(self.hub.merged, [7])
        self.assertIn("Merged PR #7: Fix the login typo (M30).", step["tell"])
        self.assertIn("Plan M30 done: 1 merged.", step["tell"])
        self.assertEqual(git(self.workspace, "rev-parse", "main"), git(self.origin, "rev-parse", "main"))

    def test_without_devops_a_ci_failure_goes_to_the_implementer_who_can_ask_the_user_about_the_pipeline(self):
        call, review, tree = self.to_review(devops=False)
        head = self.approve(review, tree)
        self.start()
        self.start()
        self.hub.checks_on[head] = {"acceptance": "failure"}
        (fix,) = self.start()
        self.assertEqual(fix["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        message = fix["arguments"]["message"]
        self.assertIn("acceptance", message)
        self.assertIn("gh run view", message)
        self.assertIn("worker stuck", message, "a broken pipeline is the user's call")
        self.assertEqual(self.hub.merged, [])

    def test_without_devops_a_pr_behind_main_is_updated_and_keeps_its_approval_when_its_change_is_the_same(self):
        _, review, tree = self.to_review(devops=False)
        self.approve(review, tree)
        self.start()
        self.push_main("src/other.ts", "export const other = 1;\n")
        self.start()
        head = self.hub.prs[7]["head"]
        self.assertIn((head, "t3/review", "success"), self.hub.posted)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), head, "the checkout follows its PR")
        self.green(head)
        self.start()
        self.assertEqual(self.hub.merged, [7])
        self.assertTrue((self.workspace / "src" / "other.ts").exists())

    def test_without_devops_a_conflict_with_main_goes_back_to_the_implementer(self):
        call, review, tree = self.to_review(devops=False)
        self.approve(review, tree)
        self.start()
        self.push_main("src/login.ts", "export const a = 2;\n")
        (fix,) = self.start()
        self.assertEqual(fix["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        self.assertIn("git merge origin/main", fix["arguments"]["message"])

    def test_turning_devops_on_leaves_a_running_plan_without_it_and_a_new_plan_gets_it(self):
        _, review, tree = self.to_review(devops=False)
        self.assertFalse(self.orchestrator("devops", on=True)["ok"], "it needs the user's words")
        turned = self.orchestrator("devops", on=True, authorization="Turn DevOps on.")
        self.assertEqual((turned["devops"], turned["keep"]), (True, ["M30"]))
        self.assertTrue(self.status()["devops"])
        self.green(self.approve(review, tree))
        self.assertEqual(self.start(), [], "M30 started without DevOps and keeps it that way")
        self.start()
        self.assertEqual(self.hub.merged, [7])
        self.assertTrue(self.orchestrator("queue_edit", plans=[{"plan": "M31", "owns": ["src/"], "tasks": [
            {"task": "Add a footer", "brief": "Add it."}]}])["ok"])
        (call,) = self.start()
        worker, token, tree2 = self.implement(call, "export const footer = 1;\n", 8)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree2)["ok"])
        (review2,) = self.start()
        self.approve(review2, tree2)
        (devops,) = self.start()
        self.assertIn("worker take", devops["arguments"]["task"])

    def test_a_pipeline_failure_holds_the_task_until_devops_own_fix_is_reviewed_and_merged(self):
        self.t3_caches()
        _, devops, _ = self.to_devops(picks={"reviewer": "claude-opus-5-5"})
        job = self.worker("take", *devops)
        self.hub.checks_on[job["head"]] = {"acceptance": "failure"}
        held = self.worker("failed", *devops, "--cause", "pipeline", "--detail", "The runner image lost Node")
        self.assertEqual(held["state"], "pipeline_wait", held)
        git(self.workspace, "fetch", "origin")
        fix_tree = Path(self.tmp.name) / "wt-devops"
        git(self.workspace, "worktree", "add", "-b", "t3/devops", str(fix_tree), "origin/main")
        (fix_tree / ".github").mkdir(exist_ok=True)
        (fix_tree / ".github" / "ci.yml").write_text("node: 24\n")
        git(fix_tree, "add", ".")
        git(fix_tree, "commit", "-m", "Pin Node")
        git(fix_tree, "push", "-u", "origin", "HEAD")
        self.hub.open(9, "t3/devops", [".github/ci.yml"], body="Pins Node 24.")  # No Decisions: a pipeline fix needs none.
        registered = self.worker("pipeline", *devops, "--pr", "9", path=fix_tree)
        self.assertTrue(registered["ok"], registered)
        self.assertIsNone(self.worker("take", *devops)["job"])
        (review,) = self.start()
        self.assertIn("PR #9", review["arguments"]["task"])
        self.assertEqual(review["arguments"]["target"]["model"], "gpt-6.2-astra", "DevOps wrote it on Sonnet 5.5")
        self.assertEqual(self.last_done["tell"], ["Reviewer for Fix the pipeline (PR #9) (M30) started on gpt-6.2-astra at "
                                                  "xhigh (a different family than the DevOps worker's claude-sonnet-5-5)."])
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(fix_tree, "rev-parse", "HEAD"))["ok"])
        (wake,) = self.start()
        self.assertIn("worker take", wake["arguments"]["message"])
        fix_job = self.worker("take", *devops)
        self.assertEqual(fix_job["pr"], 9)
        self.assertEqual(self.worker("update", *devops)["result"], "current")
        self.green(fix_job["head"])
        self.assertTrue(self.worker("merge", *devops)["ok"])
        again = self.worker("take", *devops)
        self.assertEqual((again["job"], again["pr"]), ("merge", 7))
        updated = self.worker("update", *devops)
        self.assertEqual(updated["result"], "updated")
        self.green(updated["head"])
        self.assertTrue(self.worker("merge", *devops)["ok"])
        self.assertEqual(self.hub.merged, [9, 7])

    def outside(self):
        """An approved PR that also changes package.json, outside the task's src/: worker pr refuses that, so the PR
        gains it after worker pr checked it, and the orchestrator's rule still asks. Returns (implementer call, ask)."""
        call, review, tree = self.to_review()
        self.hub.prs[7]["files"] = ["src/login.ts", "package.json"]
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [])
        (ask,) = step["ask"]
        self.assertIn("package.json", ask["question"])
        self.assertEqual(ask["options"], ["merge", "back", "drop"])
        self.assertEqual(self.orchestrator("next")["ask"], [], "a question is asked once")
        return call, ask

    def test_worker_pr_refuses_files_outside_the_tasks_paths_before_any_review(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7, files=("src/login.ts", "package.json"))
        refused = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertFalse(refused["ok"])
        self.assertIn("changes files outside this task's paths (src/): package.json", refused["error"])
        self.assertIn("worker stuck", refused["error"])
        self.assertEqual(self.stored()["tasks"]["t1"]["state"], "implementing")
        self.hub.prs[7]["files"] = ["src/login.ts"]  # The change taken out and pushed again.
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        self.assertEqual(self.stored()["tasks"]["t1"]["state"], "review_needed")

    def test_worker_pr_refuses_a_renamed_file_that_left_the_tasks_paths(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        self.hub.prs[7]["renamedFrom"] = ["lib/login.ts"]
        refused = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertIn("lib/login.ts", refused["error"])

    def test_worker_pr_refuses_what_looks_like_a_real_secret_and_never_echoes_it(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        token_value = "ghp_" + "aB3dE5fG7hJ9" * 3  # Built here, so no key-shaped text sits in this file.
        worker, token, tree = self.implement(call, f'export const name = 1;\nexport const key = "{token_value}";\n', 7)
        refused = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertFalse(refused["ok"])
        self.assertIn("looks like a GitHub token at src/login.ts line 2", refused["error"])
        self.assertNotIn(token_value, refused["error"])
        self.assertEqual(self.stored()["tasks"]["t1"]["state"], "implementing")
        for value in ("AKIA" + "IOSFODNN7EXAMPLE", "sk-ant-api03-" + "x" * 40):  # A documented example, a placeholder.
            (tree / "src" / "login.ts").write_text(f'export const name = 1;\nexport const key = "{value}";\n')
            git(tree, "commit", "-am", "A made-up value")
            git(tree, "push")
            self.hub.open(7, f"t3/{worker}", ["src/login.ts"])
            self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"], value)
            self.edited_state(lambda state: state["tasks"]["t1"].update(state="implementing"))

    def test_the_secret_shapes_worker_pr_refuses(self):
        first = flow.secret_in
        key = "Zq8" + "Wm4Rt7Yp2Kd9Lx5Nv3Bc6Hj1Fg0Ts8"  # Built here, so no key-shaped text sits in this file.
        self.assertEqual(first("-----BEGIN RSA " + "PRIVATE KEY-----"), "a private key")
        self.assertEqual(first("AKIA" + "Q7W2E9R4T6Y1U3I5"), "an AWS access key")
        self.assertEqual(first("sk-" + "ant-api03-" + key + key), "an Anthropic or OpenAI key")
        self.assertEqual(first("xox" + "b-" + key), "a Slack token")
        self.assertEqual(first("AIza" + key + "abc"), "a Google API key")
        self.assertEqual(first("sk" + "_live_" + key), "a Stripe live key")
        for harmless in ("sk-learn", "ghp_" + "x" * 36, "AKIA" + "IOSFODNN7EXAMPLE", "const skip = true;"):
            self.assertIsNone(first(harmless), harmless)

    def test_files_outside_the_tasks_paths_are_asked_about_and_merge_hands_it_to_devops(self):
        _, ask = self.outside()
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="merge")["ok"])
        (devops,) = self.start()
        self.assertEqual(devops["arguments"]["role"], "general")

    def test_sending_it_back_names_the_files_to_take_out(self):
        call, ask = self.outside()
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="back")["ok"])
        (fix,) = self.start()
        self.assertEqual(fix["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        self.assertIn("package.json", fix["arguments"]["message"])

    def test_dropping_the_last_task_ends_its_plan(self):
        _, ask = self.outside()
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="drop")["ok"])
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [])
        self.assertIn("Plan M30 done: 0 merged, 1 dropped.", step["tell"])

    def guarded_ask(self, files, **binding):
        """An approved PR changing files (one outside the task's src/ gained after worker pr checked it); returns
        (implementer call, the one ask next puts)."""
        call, review, tree = self.to_review(files=tuple(f for f in files if f.startswith("src/")), **binding)
        self.hub.prs[7]["files"] = list(files)
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [])
        (ask,) = step["ask"]
        self.assertEqual(ask["options"], ["merge", "back", "drop"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["asking"])
        return call, ask

    def test_a_pr_changing_a_guarded_path_inside_its_own_paths_waits_for_your_answer(self):
        _, ask = self.guarded_ask(("src/login.ts", "src/db/001_users.sql"), guarded=["src/db/"])
        self.assertIn("guarded files: src/db/001_users.sql", ask["question"])
        self.assertNotIn("outside", ask["question"])
        self.assertEqual(self.status()["guarded"], ["src/db/"])
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="merge")["ok"])
        (devops,) = self.start()
        self.assertEqual(devops["arguments"]["role"], "general")

    def test_a_pr_both_outside_its_paths_and_guarded_gets_one_ask_and_back_names_both(self):
        call, ask = self.guarded_ask(("src/db/001_users.sql", "package.json"), guarded=["src/db/"])
        self.assertIn("outside src/: package.json", ask["question"])
        self.assertIn("guarded files: src/db/001_users.sql", ask["question"])
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="back")["ok"])
        (fix,) = self.start()
        self.assertEqual(fix["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        self.assertIn("package.json", fix["arguments"]["message"])
        self.assertIn("src/db/001_users.sql", fix["arguments"]["message"])

    def test_without_devops_a_guarded_path_waits_for_your_answer_too(self):
        _, ask = self.guarded_ask(("src/login.ts",), devops=False, guarded=["src/login.ts"])
        self.assertIn("guarded files: src/login.ts", ask["question"])

    def test_the_user_changes_the_guarded_paths_on_their_word_and_new_approvals_follow_them(self):
        call, review, tree = self.to_review(files=("src/login.ts", "deploy/app.yml"), owns=("src/", "deploy/"))
        self.assertEqual(self.status()["guarded"], [], "none by default")
        self.assertFalse(self.orchestrator("guarded", paths=["deploy/"])["ok"], "it needs the user's own words")
        self.assertFalse(self.orchestrator("guarded", paths=["../elsewhere/"], authorization="Guard it.")["ok"])
        changed = self.orchestrator("guarded", paths=["deploy/"], authorization="Guard the deploy folder.")
        self.assertEqual(changed["guarded"], ["deploy/"], changed)
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        (ask,) = self.orchestrator("next")["ask"]
        self.assertIn("guarded files: deploy/app.yml", ask["question"])
        self.assertTrue(self.orchestrator("guarded", paths=[], authorization="Guard nothing.")["ok"])
        self.assertEqual(self.status()["guarded"], [])

    def rounds(self, call, review, tree, count, number=7):
        """count reviews in a row ask for changes; the implementer pushes a fix after each but the last. Returns the
        last reviewer call."""
        for round_ in range(1, count + 1):
            self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON,
                                        "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
            if round_ == count:
                return review
            (fix,) = self.start()
            self.assertEqual(fix["tool"], "t3_thread_send")
            worker, token, tree = self.implement(call, f"export const name = 'round {round_}';\n", number, lesson=True)
            self.assertTrue(self.worker("pr", worker, token, "--pr", str(number), path=tree)["ok"])
            (review,) = self.start()

    # The question after the review rounds is switched off since the automatic takeover replaced it; uncommenting
    # these tests, with the blocks marked so in flow.py, brings it back.
    # def rounds_ask(self, **kwargs):
    #     """A task whose third review asked for changes. Returns (implementer call, worktree, ask)."""
    #     call, review, tree = self.to_review(**kwargs)
    #     self.rounds(call, review, tree, 3)  # The first two go back to the implementer as before.
    #     step = self.orchestrator("next")
    #     self.assertEqual(step["calls"], [], "the third round does not go back to its implementer")
    #     self.assertIn("Fix the login typo (M30) stopped after 3 review rounds: each asked for changes.", step["tell"])
    #     (ask,) = step["ask"]
    #     self.assertEqual(ask["options"], ["carry on", "restart", "drop"])
    #     self.assertIn("PR #7", ask["question"])
    #     self.assertEqual([t["state"] for t in self.status()["tasks"]], ["asking"])
    #     return call, tree, ask

    # def test_after_three_review_rounds_carry_on_sends_it_back_and_the_count_starts_again(self):
    #     call, tree, ask = self.rounds_ask()
    #     self.assertFalse(self.orchestrator("answer", ask=ask["id"], answer="merge")["ok"])
    #     self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="carry on")["ok"])
    #     (fix,) = self.start()
    #     self.assertEqual((fix["tool"], fix["arguments"]["threadId"]), ("t3_thread_send", f"child-{worker_command(call)[0]}"))
    #     self.assertIn("asked for changes", fix["arguments"]["message"])
    #     worker, token, tree = self.implement(call, "export const name = 'again';\n", 7)
    #     self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
    #     (review,) = self.start()
    #     self.rounds(call, review, tree, 2)
    #     step = self.orchestrator("next")
    #     self.assertEqual(step["ask"], [], "two more rounds after carry on go back without asking")
    #     self.assertEqual([c["tool"] for c in step["calls"]], ["t3_thread_send"])
    #     self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing"])

    # def test_after_three_review_rounds_restart_gives_the_pr_to_a_new_implementer_on_another_model(self):
    #     call, tree, ask = self.rounds_ask()
    #     self.assertEqual(call["arguments"]["target"]["model"], "claude-opus-5-5")
    #     self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="restart")["ok"])
    #     cancel, fresh = self.start()  # The old implementer's run had not ended here, so it is cancelled.
    #     self.assertEqual((cancel["tool"], cancel["worker"]), ("task_cancel", call["worker"]))
    #     self.assertEqual(fresh["tool"], "delegate_task")
    #     self.assertNotEqual(fresh["worker"], call["worker"])
    #     self.assertEqual(fresh["arguments"]["target"]["model"], "gpt-6.2-astra", "Jev's choice")
    #     self.assertNotIn("claude-opus-5-5", self.jev_models, "Jev weighs only the other models")
    #     self.assertEqual(self.last_done["tell"], ["Implementer for Fix the login typo (M30) started on gpt-6.2-astra at "
    #                                               "xhigh (Jev's choice)."])
    #     brief = fresh["arguments"]["task"]
    #     self.assertIn("PR #7 already holds this task's work", brief)
    #     self.assertIn("It came back because: The reviewer asked for changes on PR #7 3 times", brief)
    #     self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing"])

    # def test_after_three_review_rounds_restart_without_jevs_answer_runs_the_best_scored_other_model(self):
    #     call, tree, ask = self.rounds_ask()
    #     self.jev_answer = {"implementer": "claude-opus-5-5"}  # The model that held it is not an option, so no answer.
    #     self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="restart")["ok"])
    #     _, fresh = self.start()
    #     self.assertEqual(fresh["arguments"]["target"]["model"], "gemini-4-neon", "the best average of the other models")
    #     self.assertEqual(self.last_done["tell"], ["Implementer for Fix the login typo (M30) started on gemini-4-neon at "
    #                                               "xhigh (the best-scored model that could start, as Jev gave no answer)."])

    # def test_after_three_review_rounds_restart_keeps_the_implementer_model_the_user_picked(self):
    #     self.t3_caches()
    #     call, tree, ask = self.rounds_ask(picks={"implementer": "gpt-6.2-sol"})
    #     self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="restart")["ok"])
    #     cancel, fresh = self.start()  # The old implementer's run had not ended here, so it is cancelled.
    #     self.assertEqual((cancel["tool"], cancel["worker"]), ("task_cancel", call["worker"]))
    #     self.assertNotEqual(fresh["worker"], call["worker"])
    #     self.assertEqual(fresh["arguments"]["target"]["model"], "gpt-6.2-sol")

    # def test_three_review_rounds_ask_you_while_t3_runs_the_paid_models_too(self):
    #     self.t3_caches(goose=GOOSE_LIST + PAID_LIST)
    #     self.rounds_ask()  # No model takes the task over by itself: only your answer moves it on.

    # def test_after_three_review_rounds_drop_ends_the_task(self):
    #     _, _, ask = self.rounds_ask()
    #     self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="drop")["ok"])
    #     step = self.orchestrator("next")
    #     self.assertEqual(step["calls"], [])
    #     self.assertIn("Plan M30 done: 0 merged, 1 dropped.", step["tell"])

    def pushed(self, call, content, number=7):
        """The implementer this call started pushes its work and opens (or updates) the PR; its reviewer starts. Returns
        (reviewer call, worktree)."""
        worker, token, tree = self.implement(call, content, number, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", str(number), path=tree)["ok"])
        (review,) = self.start()
        return review, tree

    def taken_over(self, caches, first, other, **binding):
        """A task on `first` that came back from review 3 times while `other` of the pair had capacity. Returns the new
        implementer's call."""
        call, review, tree = self.to_review(**binding)
        self.assertEqual(call["arguments"]["target"]["model"], first)
        self.t3_caches(**caches)
        self.rounds(call, review, tree, 3)
        cancel, fresh = self.start()  # The old implementer's run had not ended here, so it is cancelled.
        self.assertEqual((cancel["tool"], cancel["worker"]), ("task_cancel", call["worker"]))
        self.assertEqual(fresh["tool"], "delegate_task")
        self.assertEqual(fresh["arguments"]["target"]["model"], other)
        self.assertEqual(fresh["arguments"]["task"].count(LESSON), 1, "one copy across three reviews")
        self.assertEqual(self.last_step["ask"], [], "nobody is asked")
        self.assertIn(f"Fix the login typo (M30) came back from review 3 times, so {other} took PR #7 over from {first}.",
                      self.last_step["tell"])
        self.assertEqual(self.last_done["tell"], [f"Implementer for Fix the login typo (M30) started on {other} at xhigh "
                                                  "(taking it over after 3 review rounds)."])
        brief = fresh["arguments"]["task"]
        self.assertIn("PR #7 already holds this task's work", brief)
        self.assertIn("It came back because: The reviewer asked for changes on PR #7 3 times, and the workflow gave the "
                      "task to a new implementer.", brief)
        self.assertIn("gh pr view 7 --comments", brief)
        self.assertEqual(getattr(self, "jev_asked", 0), 0, "the other of the pair, by rule")
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing"])
        return fresh

    def test_this_version_ships_astra_and_opus_taking_turns_with_neon_reviewing(self):
        self.shipped()
        self.t3_caches(**SHIPPED_CACHES)
        found = self.orchestrator("models")["defaults"]
        self.assertEqual(found["implementer"], {"models": ["gpt-6.3-astra", "claude-opus-5-6"], "effort": "xhigh", "runs": True})
        self.assertEqual(found["reviewer"], {"model": "gemini-4-neon", "effort": "xhigh", "runs": True})
        self.bind()
        self.queue("Fix the login typo", "Add a footer")
        astra, opus = self.start()
        self.assertEqual(astra["arguments"]["target"], {"providerInstanceId": "codex", "model": "gpt-6.3-astra",
                                                        "options": {"reasoningEffort": "xhigh", "serviceTier": "default"}})
        self.assertEqual(opus["arguments"]["target"], {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-6",
                                                       "options": {"effort": "xhigh"}})
        self.assertEqual(self.last_done["tell"], [
            "Implementer for Fix the login typo (M30) started on gpt-6.3-astra at xhigh (taking turns with claude-opus-5-6).",
            "Implementer for Add a footer (M30) started on claude-opus-5-6 at xhigh (taking turns with gpt-6.3-astra)."])

    def test_neon_reviews_a_pr_by_the_shipped_pair(self):
        self.shipped()
        self.t3_caches(**SHIPPED_CACHES)
        call, review, _ = self.to_review()
        self.assertEqual(call["arguments"]["target"]["model"], "gpt-6.3-astra")
        self.assertEqual(review["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                         "options": {"thought_level": "xhigh"}})

    def test_after_three_review_rounds_opus_takes_astras_task_over_on_the_same_pr(self):
        self.shipped()
        self.t3_caches(**SHIPPED_CACHES)
        self.taken_over(SHIPPED_CACHES, "gpt-6.3-astra", "claude-opus-5-6")

    def test_after_three_review_rounds_astra_takes_opus_task_over_on_the_same_pr(self):
        self.shipped()
        self.t3_caches(**SHIPPED_CACHES, usage={"codex": SPENT})  # Opus starts the task.
        self.taken_over(SHIPPED_CACHES, "claude-opus-5-6", "gpt-6.3-astra")

    def test_older_implementer_default_updates_but_an_explicit_model_stays(self):
        self.shipped()
        self.t3_caches(**SHIPPED_CACHES)
        self.bind()
        self.stored_defaults(implementer="gpt-6.2-astra")
        self.assertEqual(self.status()["models"]["implementer"]["models"], ["gpt-6.3-astra", "claude-opus-5-6"])
        self.assertTrue(self.orchestrator("pick", role="implementer", model="claude-opus-5-5",
                                          authorization="Keep Opus 5.5.")["ok"])
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(call["arguments"]["target"]["model"], "claude-opus-5-5")

    def test_an_older_bindings_shipped_reviewer_moves_to_neon_once_t3_runs_it_and_a_pick_stays(self):
        self.shipped()
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        for old in ("gpt-6.2-astra", "claude-opus-5-5"):
            self.stored_defaults(reviewer=old)
            self.t3_caches()
            self.assertEqual(self.status()["models"]["reviewer"]["model"], old, "it stays while T3 cannot run Neon")
            self.t3_caches(antigravity=ANTIGRAVITY_LIST)
            self.assertEqual(self.status()["models"]["reviewer"],
                             {"model": "gemini-4-neon", "modelSource": "default", "effort": "xhigh", "effortSource": "default"})
        say = {"authorization": "Use Astra for the reviewer."}
        self.assertTrue(self.orchestrator("pick", role="reviewer", model="gpt-6.2-astra", **say)["ok"])
        self.assertEqual(self.status()["models"]["reviewer"],
                         {"model": "gpt-6.2-astra", "modelSource": "pick", "effort": "xhigh", "effortSource": "default"})

    def test_after_three_review_rounds_neon_takes_opus_task_over_on_the_same_pr(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.taken_over({"antigravity": ANTIGRAVITY_LIST}, "claude-opus-5-5", "gemini-4-neon")

    def test_after_three_review_rounds_opus_takes_neons_task_over_on_the_same_pr(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1], usage={"claudeAgent": SPENT})  # Neon starts the task.
        self.taken_over({"antigravity": ANTIGRAVITY_LIST[:1]}, "gemini-4-neon", "claude-opus-5-5")

    def test_three_more_returns_after_the_takeover_block_the_task_and_your_restart_starts_it_afresh(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        fresh = self.taken_over({"antigravity": ANTIGRAVITY_LIST}, "claude-opus-5-5", "gemini-4-neon")
        review, tree = self.pushed(fresh, "export const name = 'taken over';\n")
        self.rounds(fresh, review, tree, 3)
        self.assertEqual(self.start(), [], "its run reported, so it is left to end; no third implementer starts")
        self.assertEqual(self.last_step["ask"], [])
        self.assertIn("Fix the login typo (M30) is blocked: it came back from review 3 more times after the takeover. Say "
                      "restart to give it a new implementer, or drop it.", self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["blocked"])
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart it.")["ok"])
        (again,) = self.start()
        self.assertEqual((again["tool"], again["arguments"]["target"]["model"]), ("delegate_task", "claude-opus-5-5"))
        self.assertIn("It came back because: The reviewer asked for changes on PR #7 3 times, and the user gave the task "
                      "to a new implementer.", again["arguments"]["task"])
        review, tree = self.pushed(again, "export const name = 'restarted';\n")
        self.rounds(again, review, tree, 3)
        _, taken = self.start()
        self.assertEqual(taken["arguments"]["target"]["model"], "gemini-4-neon", "the count and the takeover started afresh")
        self.assertIn("Fix the login typo (M30) came back from review 3 times, so gemini-4-neon took PR #7 over from "
                      "claude-opus-5-5.", self.last_step["tell"])

    def test_while_the_other_is_at_its_limit_the_implementer_carries_on_and_the_takeover_comes_after_the_reset(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1])
        call, review, tree = self.to_review()
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1], usage={"antigravity": SPENT})
        self.rounds(call, review, tree, 3)
        (fix,) = self.start()
        self.assertEqual((fix["tool"], fix["arguments"]["threadId"]), ("t3_thread_send", f"child-{call['worker']}"))
        self.assertIn("asked for changes", fix["arguments"]["message"])
        self.assertEqual(self.last_step["ask"], [])
        self.assertIn("Fix the login typo (M30) came back from review 3 times, but gemini-4-neon is at its usage limit: "
                      "claude-opus-5-5 carries on, and gemini-4-neon takes PR #7 over at its next return after that limit "
                      "resets.", self.last_step["tell"])
        review, tree = self.pushed(call, "export const name = 'round 3';\n")
        self.rounds(call, review, tree, 1)
        (fix,) = self.start()
        self.assertEqual(fix["tool"], "t3_thread_send", "still at its limit: it carries on again")
        self.assertFalse([line for line in self.last_step["tell"] if "came back from review" in line], "told once")
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1])  # Neon's limit reset during the fix: nobody is cancelled for it.
        review, tree = self.pushed(call, "export const name = 'round 4';\n")
        self.rounds(call, review, tree, 1)
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], fresh["arguments"]["target"]["model"]), ("task_cancel", "gemini-4-neon"))
        self.assertIn("Fix the login typo (M30) came back from review 3 times, so gemini-4-neon took PR #7 over from "
                      "claude-opus-5-5.", self.last_step["tell"])

    def test_a_task_approved_before_the_other_comes_back_from_its_limit_is_never_taken_over(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1])
        call, review, tree = self.to_review()
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1], usage={"antigravity": SPENT})
        self.rounds(call, review, tree, 3)
        self.start()
        self.t3_caches(antigravity=ANTIGRAVITY_LIST[:1])
        review, tree = self.pushed(call, "export const name = 'round 3';\n")
        self.approve(review, tree)
        (devops,) = self.start()
        self.assertEqual(devops["arguments"]["role"], "general")
        self.assertFalse([line for line in self.last_step["tell"] if "took PR #7 over" in line])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["confirmed"])

    def blocked_at_once(self, why, **binding):
        """A task that came back from review 3 times and is blocked at once, told why. Returns its implementer's call."""
        call, review, tree = self.to_review(**binding)
        self.rounds(call, review, tree, 3)
        self.assertEqual(self.start(), [], "its implementer's run reported, so it is left to end")
        self.assertEqual(self.last_step["ask"], [])
        self.assertIn(f"Fix the login typo (M30) is blocked: it came back from review 3 times, and {why}. Say restart to "
                      f"give it a new implementer, or drop it.", self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["blocked"])
        return call

    def test_a_task_on_the_users_own_implementer_model_is_blocked_at_once_after_three_returns(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        call = self.blocked_at_once("its implementer runs on your own model, so no other takes it over",
                                    picks={"implementer": "gpt-6.2-sol"})
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart it.")["ok"])
        (fresh,) = self.start()
        self.assertNotEqual(fresh["worker"], call["worker"])
        self.assertEqual(fresh["arguments"]["target"]["model"], "gpt-6.2-sol", "the user's pick stays")

    def test_a_task_is_blocked_at_once_when_t3_does_not_run_the_other_of_the_pair(self):
        self.t3_caches()  # Opus runs here, Neon not at all.
        self.blocked_at_once("T3 does not run gemini-4-neon to take it over")
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        self.assertIn("Plan M30 done: 0 merged, 1 dropped.", self.orchestrator("next")["tell"])

    def test_a_pipeline_fix_that_comes_back_three_times_is_blocked_at_once_and_its_devops_worker_stays(self):
        self.t3_caches()
        _, devops, _ = self.to_devops(picks={"reviewer": "claude-opus-5-5"})
        job = self.worker("take", *devops)
        self.hub.checks_on[job["head"]] = {"acceptance": "failure"}
        self.assertTrue(self.worker("failed", *devops, "--cause", "pipeline", "--detail", "The runner image lost Node")["ok"])
        git(self.workspace, "fetch", "origin")
        fix_tree = Path(self.tmp.name) / "wt-devops"
        git(self.workspace, "worktree", "add", "-b", "t3/devops", str(fix_tree), "origin/main")
        (fix_tree / ".github").mkdir(exist_ok=True)
        (fix_tree / ".github" / "ci.yml").write_text("node: 24\n")
        git(fix_tree, "add", ".")
        git(fix_tree, "commit", "-m", "Pin Node")
        git(fix_tree, "push", "-u", "origin", "HEAD")
        self.hub.open(9, "t3/devops", [".github/ci.yml"], body="Pins Node.")
        self.assertTrue(self.worker("pipeline", *devops, "--pr", "9", path=fix_tree)["ok"])
        (review,) = self.start()
        # Its first two reviews asked for changes already.
        self.edited_state(lambda state: [t.update(rounds=2) for t in state["tasks"].values() if t.get("kind") == "pipeline"])
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(fix_tree, "rev-parse", "HEAD"))["ok"])
        self.assertEqual(self.start(), [], "no takeover, and its DevOps worker is not cancelled")
        self.assertEqual(self.last_step["ask"], [])
        self.assertIn("Fix the pipeline (PR #9) (M30) is blocked: it came back from review 3 times, and a pipeline fix is "
                      "not taken over. Say restart to give it a new implementer, or drop it.", self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["pipeline_wait", "blocked"])
        self.assertIn(devops[0], self.status()["working"])

    def test_a_stuck_implementer_gets_your_answer_as_a_follow_up(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        stuck = self.worker("stuck", *worker_command(call), "--why", "Which login API, v1 or v2?")
        self.assertTrue(stuck["ok"], stuck)
        (ask,) = self.orchestrator("next")["ask"]
        self.assertIn("Which login API, v1 or v2?", ask["question"])
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="Use v2.")["ok"])
        (fix,) = self.start()
        self.assertEqual(fix["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        self.assertIn("Use v2.", fix["arguments"]["message"])
        self.assertIn("--pr <number>", fix["arguments"]["message"])

    def end(self, call, status="completed", text=None, at=None):
        """T3 wakes the orchestrator: the run this call started has ended; its hook records that, with the notice's text
        (and, with `at`, when T3 wrote the notice)."""
        ended = self.orchestrator("ended", taskId=self.runs[call["call"]], status=status, **({"text": text} if text else {}),
                                  **({"at": at} if at else {}))
        self.assertTrue(ended["ok"], ended)

    def test_a_worker_that_ends_without_reporting_is_asked_once_then_its_task_is_blocked_until_restarted(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.end(call)
        (nudge,) = self.start()
        self.assertEqual(nudge["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        self.assertIn("worker pr", nudge["arguments"]["message"])
        self.end(nudge)
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [])
        self.assertTrue(any("Fix the login typo" in line and "blocked" in line for line in step["tell"]), step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["blocked"])
        refused = self.orchestrator("restart", task="Fix the login typo")
        self.assertFalse(refused["ok"], "a restart needs your own words")
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart it.")["ok"])
        (fresh,) = self.start()
        self.assertEqual(fresh["tool"], "delegate_task")
        self.assertNotEqual(worker_command(fresh)[0], worker_command(call)[0])

    # Deciding without the user (2026-12-23): a small open point is the orchestrator's to answer, labelled as its own
    # and told to the user; a spec, a guarded path and a dropped task stay the user's, and the decide switch turns it off.

    def stuck_ask(self, why="Which login API, v1 or v2?"):
        """One task whose implementer is stuck. Returns (implementer call, the ask next puts)."""
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertTrue(self.worker("stuck", *worker_command(call), "--why", why)["ok"])
        (ask,) = self.orchestrator("next")["ask"]
        return call, ask

    def test_the_orchestrators_own_answer_to_a_stuck_question_is_sent_and_told_as_its_own(self):
        call, ask = self.stuck_ask()
        self.assertIs(self.status()["decide"], True, "on by default")
        refused = self.orchestrator("answer", ask=ask["id"], answer="Use v2.", own=" ")
        self.assertFalse(refused["ok"], "own names the decision the answer follows")
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="Use v2.", own="The spec says v2 everywhere.")["ok"])
        (fix,) = self.start()
        self.assertEqual(fix["arguments"]["threadId"], f"child-{worker_command(call)[0]}")
        self.assertIn("Use v2.", fix["arguments"]["message"])
        (told,) = [line for line in self.last_step["tell"] if line.startswith("Decided without asking you")]
        for words in (f"({ask['id']})", "Which login API, v1 or v2?", "Answer: Use v2.", "Why: The spec says v2 everywhere."):
            self.assertIn(words, told)
        self.assertEqual(self.stored()["asks"][ask["id"]]["own"], "The spec says v2 everywhere.")

    def test_the_users_own_answer_is_told_as_no_decision_of_the_orchestrators(self):
        _, ask = self.stuck_ask()
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="Use v2.")["ok"])
        self.start()
        self.assertFalse([line for line in self.last_step["tell"] if "without asking you" in line])
        self.assertNotIn("own", self.stored()["asks"][ask["id"]])

    def test_with_decide_off_every_question_goes_to_the_user(self):
        _, ask = self.stuck_ask()
        self.assertFalse(self.orchestrator("decide", on=False)["ok"], "the switch needs your own words")
        self.assertFalse(self.orchestrator("decide", on="no", authorization="Ask me everything.")["ok"])
        self.assertEqual(self.orchestrator("decide", on=False, authorization="Ask me everything.")["decide"], False)
        self.assertIs(self.status()["decide"], False)
        refused = self.orchestrator("answer", ask=ask["id"], answer="Use v2.", own="The spec says v2.")
        self.assertFalse(refused["ok"])
        self.assertIn("put the question to them", refused["error"])
        again = self.orchestrator("restart", task="Fix the login typo", own="No live worker.")
        self.assertFalse(again["ok"])
        self.assertIn("own words as authorization", again["error"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["blocked"], "a refused call changes nothing")
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="Use v2.")["ok"], "the user's answer still works")

    def test_a_guarded_path_is_never_the_orchestrators_own_answer(self):
        _, ask = self.guarded_ask(("src/login.ts", "src/db/001_users.sql"), guarded=["src/db/"])
        for reply in ("merge", "back"):
            refused = self.orchestrator("answer", ask=ask["id"], answer=reply, own="It is a small migration.")
            self.assertFalse(refused["ok"], reply)
            self.assertIn("guarded files", refused["error"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["asking"])
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="merge")["ok"], "the user's answer lets it through")

    def test_the_orchestrator_may_merge_or_send_back_a_pr_outside_its_paths_itself_but_never_drop_it(self):
        _, ask = self.guarded_ask(("src/login.ts", "package.json"))
        refused = self.orchestrator("answer", ask=ask["id"], answer="drop", own="It is out of scope.")
        self.assertFalse(refused["ok"])
        self.assertIn("Dropping a task is the user's call", refused["error"])
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="merge",
                                          own="package.json gains only the test script the task note names.")["ok"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["confirmed"])
        self.start()
        self.assertTrue(any(line.startswith(f"Decided without asking you ({ask['id']})") and "Answer: merge." in line
                            for line in self.last_step["tell"]), self.last_step["tell"])

    def test_a_spec_is_never_the_orchestrators_own_answer(self):
        lead = self.to_spec()
        self.assertTrue(self.worker("submit", *worker_command(lead), "--file", self.spec_file())["ok"])
        (ask,) = self.orchestrator("next")["ask"]
        refused = self.orchestrator("answer", ask=ask["id"], answer="approve", own="It matches what they asked for.")
        self.assertFalse(refused["ok"])
        self.assertIn("A spec is the user's", refused["error"])
        self.assertEqual(self.status()["tasks"], [], "nothing is queued without their approval")
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="approve")["ok"])

    def test_status_names_the_worker_that_holds_each_task_in_progress_and_none_when_no_working_worker_does(self):
        call, review, tree = self.to_review()
        (task,) = self.status()["tasks"]
        reviewer = worker_command(review)[0]
        self.assertEqual(task["worker"], {"id": reviewer, "role": "reviewer", "state": "working", "thread": f"child-{reviewer}"})
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes",
                                    "--sha", git(tree, "rev-parse", "HEAD"), "--lesson", LESSON)["ok"])
        self.start()
        implementer = worker_command(call)[0]
        (task,) = self.status()["tasks"]
        self.assertEqual((task["state"], task["worker"]),
                         ("implementing", {"id": implementer, "role": "implementer", "state": "working",
                                           "thread": f"child-{implementer}"}))
        self.quiet(call, since="2026-11-23T09:00:00Z")
        self.assertEqual(self.status()["tasks"][0]["worker"]["quietSince"], "2026-11-23T09:00:00Z")
        self.edited_state(lambda state: state["workers"][implementer].update(state="cancelled"))
        (task,) = self.status()["tasks"]
        self.assertEqual((task["state"], task["worker"]), ("implementing", None), "implementing, and nobody works on it")
        self.edited_state(lambda state: state["workers"][implementer].update(state="idle"))
        self.assertEqual(self.status()["tasks"][0]["worker"]["state"], "idle", "its run ended and no new one started")

    def test_a_task_that_needs_no_worker_shows_none_in_status(self):
        self.bind()
        self.queue("Fix the login typo", {"task": "Add a footer", "brief": "Do it.", "after": ["Fix the login typo"]})
        self.start()
        first, second = self.status()["tasks"]
        self.assertIn("worker", first)
        self.assertEqual((second["state"], "worker" in second), ("waiting", False))

    def test_the_orchestrator_restarts_a_task_no_live_worker_holds_once_itself_and_tells_the_user(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertFalse(self.orchestrator("restart", task="Fix the login typo", own="")["ok"], "own says what it saw")
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", own="Its thread has no run since 14:02.")["ok"])
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], fresh["tool"]), ("task_cancel", "delegate_task"))
        self.assertIn("Restarted without asking you: Fix the login typo (M30). Why: Its thread has no run since 14:02.",
                      self.last_step["tell"])
        again = self.orchestrator("restart", task="Fix the login typo", own="No run again.")
        self.assertFalse(again["ok"])
        self.assertIn("once already", again["error"])
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart it.")["ok"])
        self.start()
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", own="No run a third time.")["ok"],
                        "the user's restart starts the count again")

    def test_the_orchestrators_own_restart_never_passes_a_question_that_waits_for_the_user(self):
        _, ask = self.stuck_ask()
        refused = self.orchestrator("restart", task="Fix the login typo", own="No live worker holds it.")
        self.assertFalse(refused["ok"])
        self.assertIn(f"waits for the answer to {ask['id']}", refused["error"])
        self.assertIsNone(self.stored()["asks"][ask["id"]].get("answered"))
        lead = self.orchestrator("restart", spec="M30", own="The lead is gone.")
        self.assertFalse(lead["ok"])
        self.assertIn("user's own words", lead["error"])

    def test_queue_edit_gives_a_started_task_new_paths_so_its_pr_passes_and_the_user_is_told(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7, files=("src/login.ts", "package.json"))
        self.assertFalse(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        for bad in ({"owns": ["src/", "package.json"]}, {"owns": [], "why": "It needs it."}, {"owns": "src/", "why": "It needs it."}):
            self.assertFalse(self.orchestrator("queue_edit", task="Fix the login typo", **bad)["ok"], bad)
        self.assertEqual(self.stored()["tasks"]["t1"]["owns"], ["src/"])
        widened = self.orchestrator("queue_edit", task="Fix the login typo", owns=["src/", "package.json"],
                                    why="The test script lives in package.json.")
        self.assertEqual(widened["owns"], {"task": "t1", "owns": ["src/", "package.json"]})
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.assertIn("Fix the login typo (M30) may now change src/, package.json: The test script lives in package.json.",
                      self.last_step["tell"])
        self.assertIn("Paths it may change: src/, package.json.", review["arguments"]["task"])

    def test_queue_edit_keeps_a_fix_tasks_lessons_file_and_leaves_a_finished_tasks_paths(self):
        self.bind()
        self.queue("Fix the login typo")
        self.edited_state(lambda state: state["tasks"]["t1"].update(owns=["src/", "docs/lessons.md"]))
        kept = self.orchestrator("queue_edit", task="Fix the login typo", owns=["lib/"], why="The code moved to lib/.")
        self.assertEqual(kept["owns"]["owns"], ["lib/", "docs/lessons.md"])
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        refused = self.orchestrator("queue_edit", task="Fix the login typo", owns=["src/"], why="Too late.")
        self.assertFalse(refused["ok"])
        self.assertIn("already dropped", refused["error"])

    def test_the_dashboard_turns_deciding_small_points_on_and_off_and_status_shows_it(self):
        self.bind()
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        self.addCleanup(engine.close)
        self.assertIs(engine.settings(PROJECT)["switches"]["decide"], True)
        for on in (False, True):
            changed = engine.dashboard(PROJECT, {"changes": [{"op": "decide", "on": on}]})
            self.assertTrue(all(r["ok"] for r in changed["results"]), changed)
            self.assertIs(self.status()["decide"], on)
            self.assertIs(engine.settings(PROJECT)["switches"]["decide"], on)
        self.assertIn("From the dashboard: turned deciding small points without you on.", self.orchestrator("next")["tell"])

    def test_devops_waits_until_the_required_checks_are_listed_and_reruns_once_per_separate_failure(self):
        config, state = {"github": {"repo": REPO, "requiredChecks": ["acceptance", "unit"]}}, {"ciOn": True}
        steps = flow.wait_steps(config, state, {"pr": 7})
        for words in ("none listed is not a pass", f"gh pr checks 7 --repo {REPO} --required until it lists acceptance, unit",
                      "then add --watch", "one rerun per separate failure"):
            self.assertIn(words, steps)
        self.assertNotIn("rerun a flaky one once", steps)
        triage = flow.devops_steps(config, {"job": "triage", "pr": 7, "ciFailed": ["acceptance"]})
        self.assertIn("a failure in a file the PR does not touch, gets one rerun per separate failure", triage)
        self.assertEqual(flow.wait_steps(config, {"ciOn": False}, {"pr": 7}),
                         "CI is off for this project, so nothing waits for it: run merge.")

    def test_every_brief_points_at_the_users_decisions_file(self):
        call, review, _ = self.to_review()
        for brief in (call["arguments"]["task"], review["arguments"]["task"]):
            self.assertIn("The user's decisions are in docs/decisions.md when the project has it. They win over this "
                          "brief, the task note and the spec.", brief)
        self.assertTrue(self.orchestrator("spec", plan="M31", request="Add a footer.")["ok"])
        (lead,) = self.start()
        self.assertIn("The user's decisions are in docs/decisions.md when the project has it. They win over the request "
                      "and older plans: ask nothing it answers.", lead["arguments"]["task"])

    def test_a_worker_that_reported_and_ended_is_left_alone(self):
        call, review, tree = self.to_review()
        self.end(call)
        self.assertEqual(self.orchestrator("next")["calls"], [])

    def test_restarting_a_worker_still_running_cancels_its_run(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="It went quiet.")["ok"])
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], cancel["arguments"]["taskId"]), ("task_cancel", self.runs[call["call"]]))
        self.assertEqual(fresh["tool"], "delegate_task")

    def quiet(self, call, since="2026-11-23T09:00:00Z"):
        """The watcher finds the worker this call started quiet since `since`. Returns what it would send."""
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            return engine.quiet(PROJECT, call["worker"], since, 30)
        finally:
            engine.close()

    def test_a_quiet_implementer_is_replaced_once_without_you_and_a_quiet_replacement_blocks_its_task(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertTrue(self.quiet(call)["send"])
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], cancel["arguments"]["taskId"]), ("task_cancel", self.runs[call["call"]]))
        self.assertEqual(fresh["tool"], "delegate_task")
        self.assertNotEqual(fresh["worker"], call["worker"])
        self.assertIn(f"{call['worker']}, the implementer of Fix the login typo (M30) was quiet since 2026-11-23T09:00:00Z, "
                      f"so it was stopped and a new implementer took over.", self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing"])
        self.assertTrue(self.quiet(fresh, "2026-11-23T10:00:00Z")["send"])
        (cancel,) = self.start()
        self.assertEqual((cancel["tool"], cancel["worker"]), ("task_cancel", fresh["worker"]), "no third worker starts")
        self.assertIn("Fix the login typo (M30) is blocked: its new implementer was quiet too, since 2026-11-23T10:00:00Z. "
                      "Say restart to give it another implementer, or drop it.", self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["blocked"])
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart it.")["ok"])
        (third,) = self.start()
        self.assertEqual(third["tool"], "delegate_task")
        self.assertTrue(self.quiet(third, "2026-11-23T11:00:00Z")["send"])
        self.assertEqual([c["tool"] for c in self.start()], ["task_cancel", "delegate_task"],
                         "your restart starts the count again")

    def test_a_quiet_reviewer_is_replaced_and_a_reported_review_starts_its_count_again(self):
        call, review, tree = self.to_review()
        self.quiet(review)
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], fresh["arguments"]["role"]), ("task_cancel", "review"))
        self.assertIn("Review M30: Fix the login typo", fresh["arguments"]["title"])
        self.assertTrue(self.worker("review", *worker_command(fresh), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        self.start()
        worker, token, tree = self.implement(call, "export const name = 'fixed';\n", 7, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (second,) = self.start()
        self.quiet(second)
        self.assertEqual([c["tool"] for c in self.start()], ["task_cancel", "delegate_task"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["reviewing"])

    def test_a_quiet_devops_worker_is_replaced_and_the_task_it_held_waits_for_the_new_one(self):
        _, devops, _ = self.to_devops()
        self.assertEqual(self.worker("take", *devops)["pr"], 7)
        self.quiet({"worker": devops[0]})
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], cancel["worker"]), ("task_cancel", devops[0]))
        self.assertEqual((fresh["tool"], fresh["arguments"]["role"]), ("delegate_task", "general"))
        self.assertIn(f"{devops[0]}, the DevOps worker of Fix the login typo (M30) was quiet since 2026-11-23T09:00:00Z, so "
                      f"it was stopped and a new DevOps worker took over.", self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["confirmed"])
        self.assertEqual(self.worker("take", *worker_command(fresh))["pr"], 7)
        self.quiet(fresh, "2026-11-23T10:00:00Z")
        (cancel,) = self.start()
        self.assertEqual((cancel["tool"], cancel["worker"]), ("task_cancel", fresh["worker"]))
        self.assertIn("Fix the login typo (M30) is blocked: its new DevOps worker was quiet too, since "
                      "2026-11-23T10:00:00Z. Say restart to give it another DevOps worker, or drop it.", self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["blocked"])

    def test_a_paused_binding_replaces_no_quiet_worker_and_tells_you(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertTrue(self.orchestrator("control", action="pause")["ok"])
        self.assertTrue(self.quiet(call)["send"])
        self.assertEqual(self.start(), [])
        self.assertTrue(any("has been quiet since" in line and "Say restart Fix the login typo" in line
                            for line in self.last_step["tell"]), self.last_step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing"])

    def test_when_nothing_more_can_move_without_you_one_summary_leads_with_what_waits_for_you(self):
        self.bind()
        self.queue("Fix the login typo", {"task": "Add a footer", "brief": "Add it."},
                   {"task": "Use the name", "brief": "Use it.", "after": ["Fix the login typo"]})
        first, second = self.start()
        self.assertTrue(self.worker("stuck", *worker_command(first), "--why", "Which login API, v1 or v2?")["ok"])
        self.end(first)
        self.end(second)
        (nudge,) = self.start()
        self.assertFalse([line for line in self.last_step["tell"] if line.startswith("Summary:")], "a follow-up is due")
        self.end(nudge)
        step = self.orchestrator("next")
        (ask,) = self.status()["openAsks"]
        self.assertEqual(step["tell"][-1], (
            f"Summary: nothing more can move without you. Waiting for you: {ask['id']} (Fix the login typo asks: Which "
            f"login API, v1 or v2?); Add a footer (M30) is blocked: its implementer ended twice without reporting. "
            f"So far 0 merged, 0 dropped."))
        self.assertEqual(self.orchestrator("next")["tell"], [], "told once per stop")
        self.assertTrue(self.orchestrator("queue_edit", drop="Add a footer")["ok"])
        self.assertTrue(self.orchestrator("next")["tell"][-1].endswith("So far 0 merged, 1 dropped."), "something changed")

    def test_a_finished_queue_gets_its_summary_once(self):
        call, review, tree = self.to_review()
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.end(call)
        self.end(review)
        job = self.worker("take", *devops)
        self.green(job["head"])
        self.assertTrue(self.worker("merge", *devops)["ok"])
        self.assertFalse([line for line in self.orchestrator("next")["tell"] if line.startswith("Summary:")],
                         "DevOps's run is still going")
        self.end(devops_call)
        step = self.orchestrator("next")
        self.assertEqual(step["tell"][-1], "Summary: the queue is finished: 1 merged, 0 dropped.")
        self.assertEqual(self.orchestrator("next")["tell"], [])

    def test_devops_whose_run_ended_is_woken_by_the_next_confirmation(self):
        self.bind()
        self.queue("Fix the login typo", {"task": "Add a footer", "brief": "Add it.", "after": []})
        first, second = self.start()
        w1, t1, tree1 = self.implement(first, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", w1, t1, "--pr", "7", path=tree1)["ok"])
        (review,) = self.start()
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree1, "rev-parse", "HEAD"))["ok"])
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.worker("take", *devops)
        self.green(git(tree1, "rev-parse", "HEAD"))
        self.assertTrue(self.worker("merge", *devops)["ok"])
        self.end(devops_call)
        self.assertEqual(self.orchestrator("next")["calls"], [], "DevOps reported; it is not nudged")
        w2, t2, tree2 = self.implement(second, "export const footer = 1;\n", 8)
        self.assertTrue(self.worker("pr", w2, t2, "--pr", "8", path=tree2)["ok"])
        (review2,) = self.start()
        self.assertTrue(self.worker("review", *worker_command(review2), "--verdict", "approve",
                                    "--sha", git(tree2, "rev-parse", "HEAD"))["ok"])
        (wake,) = self.start()
        self.assertEqual(wake["arguments"]["threadId"], f"child-{devops[0]}")

    def test_queue_edit_adds_a_task_to_a_running_plan_and_a_dropped_task_frees_the_one_after_it(self):
        self.bind()
        self.queue("Fix the login typo", {"task": "Use the new name", "brief": "Use it.", "after": ["Fix the login typo"]})
        (first,) = self.start()
        added = self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a footer", "brief": "Add it."}])
        self.assertTrue(added["ok"], added)
        (footer,) = self.start()
        self.assertIn("Add a footer", footer["arguments"]["task"])
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        cancel, freed = self.start()
        self.assertEqual((cancel["tool"], cancel["arguments"]["taskId"]), ("task_cancel", self.runs[first["call"]]))
        self.assertIn("Use the new name", freed["arguments"]["task"])

    def test_a_relink_off_an_unmerged_task_needs_why_which_its_implementer_and_status_see_and_the_user_is_not_told(self):
        self.bind()
        self.queue("Fix the login typo", {"task": "Use the new name", "brief": "Use it.", "after": ["Fix the login typo"]})
        self.start()
        refused = self.orchestrator("queue_edit", task="Use the new name", after=[])
        self.assertFalse(refused["ok"])
        self.assertIn("why", refused["error"])
        why = "It only renames the call site; it uses no code from the typo fix."
        self.assertTrue(self.orchestrator("queue_edit", task="Use the new name", after=[], why=why)["ok"])
        (second,) = self.start()
        brief = second["arguments"]["task"]
        self.assertIn("Use the new name", brief)
        self.assertIn(why, brief)
        self.assertIn("worker waits", brief)
        self.assertIn("Fix the login typo (M30)", brief, "the open tasks it could wait for")
        self.assertFalse(any("Fix the login typo" in line for line in self.last_step["tell"]), self.last_step["tell"])
        row = next(t for t in self.status()["tasks"] if t["task"] == "Use the new name")
        self.assertEqual([(u["task"], u["why"]) for u in row["unlinked"]], [("t1", why)])

    def test_a_relink_off_an_unfinished_plan_needs_why_and_its_tasks_briefs_carry_it(self):
        self.bind()
        self.assertTrue(self.orchestrator("queue_set", plans=[
            {"plan": "M30", "owns": ["src/"], "tasks": [{"task": "Fix the login typo", "brief": "Fix it."}]},
            {"plan": "M31", "owns": ["src/"], "dependsOn": ["M30"], "tasks": [{"task": "Add a footer", "brief": "Add it."}]},
        ], noSpec="No spec for these.")["ok"])
        (first,) = self.start()
        self.assertIn("Fix the login typo", first["arguments"]["task"])
        refused = self.orchestrator("queue_edit", plan="M31", dependsOn=[])
        self.assertFalse(refused["ok"])
        self.assertIn("why", refused["error"])
        why = "M31 changes only the footer; nothing in it calls M30's code."
        self.assertTrue(self.orchestrator("queue_edit", plan="M31", dependsOn=[], why=why)["ok"])
        (footer,) = self.start()
        self.assertIn("Add a footer", footer["arguments"]["task"])
        self.assertIn(why, footer["arguments"]["task"])

    def work(self, call, files=None, push=True):
        """An implementer's work in progress in its own worktree, no PR yet: files committed and, unless push is False,
        pushed. Returns (worker, token, worktree)."""
        worker, token = worker_command(call)
        tree = Path(self.tmp.name) / f"wt-{worker}"
        git(self.workspace, "worktree", "add", "-b", f"t3/{worker}", str(tree), "origin/main")
        for name, content in (files or {}).items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(content)
            git(tree, "add", name)
        if files:
            git(tree, "commit", "-m", f"work of {worker}")
            if push:
                git(tree, "push", "-u", "origin", "HEAD")
        return worker, token, tree

    def merge_task(self, call, content, number):
        """The task this call started is implemented, reviewed, approved and merged by DevOps."""
        w, t, tree = self.implement(call, content, number)
        self.assertTrue(self.worker("pr", w, t, "--pr", str(number), path=tree)["ok"])
        (review,) = self.start()
        head = git(tree, "rev-parse", "HEAD")
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.worker("take", *devops)
        self.green(head)
        self.assertTrue(self.worker("merge", *devops)["ok"])

    def test_an_implementer_that_needs_another_tasks_code_waits_and_the_same_one_carries_on_after_it_merges(self):
        self.bind()
        self.queue("Fix the login typo", "Use the new name")  # Parallel: nobody declared the link.
        first, second = self.start()
        w2, t2, tree2 = self.work(second, {"src/use.ts": "export const use = 1;\n"})
        why = "src/login.ts has no name export yet"
        waits = self.worker("waits", w2, t2, "--on", "Fix the login typo", "--why", why, path=tree2)
        self.assertTrue(waits["ok"], waits)
        self.assertEqual(waits["state"], "waiting")
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing", "waiting"])
        self.end(second)
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [], "it reported: no nudge, no second implementer")
        self.assertEqual(step["tell"], [], "nothing for the user")
        row = next(t for t in self.status()["tasks"] if t["task"] == "Use the new name")
        self.assertEqual([(n["task"], n["why"]) for n in row["needed"]], [("t1", why)])
        self.merge_task(first, "export const name = 1;\n", 7)
        (resume,) = self.start()
        self.assertEqual((resume["tool"], resume["arguments"]["threadId"]), ("t3_thread_send", f"child-{w2}"))
        for words in ("Fix the login typo merged.", "git merge origin/main", "worker pr"):
            self.assertIn(words, resume["arguments"]["message"])
        refused = self.worker("waits", w2, t2, "--on", "Fix the login typo", "--why", why, path=tree2)
        self.assertFalse(refused["ok"])
        self.assertIn("merged", refused["error"])
        git(tree2, "fetch", "origin")
        git(tree2, "merge", "--no-edit", "origin/main")
        git(tree2, "push")
        self.hub.open(8, f"t3/{w2}", ["src/use.ts"])
        self.assertTrue(self.worker("pr", w2, t2, "--pr", "8", path=tree2)["ok"])
        (review,) = self.start()
        self.assertIn(f"This task waited for Fix the login typo ({why})", review["arguments"]["task"])

    def test_waits_refuses_what_would_skip_or_stall_the_work_and_changes_nothing(self):
        self.bind()
        self.queue("Fix the login typo", {"task": "Use the new name", "brief": "Use it.", "after": ["Fix the login typo"]},
                   "Add a footer", "Add a header")
        first, _, _ = self.start()
        w1, t1, tree1 = self.work(first)
        self.assertTrue(self.orchestrator("queue_edit", drop="Add a header")["ok"])
        for on, why, words in (("Fix the login typo", "src/login.ts", "its own"),
                               ("Use the new name", "src/use.ts has no use export", "forever"),
                               ("Add a footer", "it needs the footer", "file"),
                               ("Add a header", "src/header.ts has no header", "worker stuck")):
            refused = self.worker("waits", w1, t1, "--on", on, "--why", why, path=tree1)
            self.assertFalse(refused["ok"], on)
            self.assertIn(words, refused["error"])
        (tree1 / "src" / "login.ts").write_text("export const name = 1;\n")
        why = "src/footer.ts has no footer export"
        refused = self.worker("waits", w1, t1, "--on", "Add a footer", "--why", why, path=tree1)
        self.assertFalse(refused["ok"])
        self.assertIn("uncommitted", refused["error"])
        git(tree1, "commit", "-am", "work")
        refused = self.worker("waits", w1, t1, "--on", "Add a footer", "--why", why, path=tree1)
        self.assertFalse(refused["ok"])
        self.assertIn("push", refused["error"])
        self.assertEqual(next(t for t in self.status()["tasks"] if t["task"] == "Fix the login typo")["state"], "implementing")

    def test_a_link_its_implementer_put_back_comes_off_only_when_the_user_says_so(self):
        self.bind()
        self.queue("Fix the login typo", "Use the new name")
        _, second = self.start()
        w2, t2, tree2 = self.work(second)
        self.assertTrue(self.worker("waits", w2, t2, "--on", "Fix the login typo", "--why",
                                    "src/login.ts has no name export yet", path=tree2)["ok"])
        why = "It can use the old name for now."
        refused = self.orchestrator("queue_edit", task="Use the new name", after=[], why=why)
        self.assertFalse(refused["ok"])
        self.assertIn("authorization", refused["error"])
        self.assertTrue(self.orchestrator("queue_edit", task="Use the new name", after=[], why=why,
                                          authorization="Let it start now with the old name.")["ok"])
        (resume,) = self.start()
        self.assertEqual(resume["arguments"]["threadId"], f"child-{w2}")
        self.assertIn(f"The user let this task go on without Fix the login typo: {why}", resume["arguments"]["message"])
        (tree2 / "src" / "use.ts").write_text("export const use = 'old name';\n")
        git(tree2, "add", ".")
        git(tree2, "commit", "-m", "use the old name")
        git(tree2, "push", "-u", "origin", "HEAD")
        self.hub.open(8, f"t3/{w2}", ["src/use.ts"])
        self.assertTrue(self.worker("pr", w2, t2, "--pr", "8", path=tree2)["ok"])
        (review,) = self.start()
        self.assertIn(f"The user let this task go on without Fix the login typo: {why}", review["arguments"]["task"])
        self.assertNotIn("request changes and name it", review["arguments"]["task"], "the user allowed a stand-in")

    def test_a_waiting_task_whose_needed_task_is_dropped_is_told_so_and_waits_only_once(self):
        self.bind()
        self.queue("Fix the login typo", "Use the new name", "Add a footer")
        first, second, _ = self.start()
        w2, t2, tree2 = self.work(second)
        self.assertTrue(self.worker("waits", w2, t2, "--on", "Fix the login typo", "--why",
                                    "src/login.ts has no name export yet", path=tree2)["ok"])
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        cancel, resume = self.start()
        self.assertEqual((cancel["tool"], cancel["arguments"]["taskId"]), ("task_cancel", self.runs[first["call"]]))
        self.assertEqual(resume["arguments"]["threadId"], f"child-{w2}")
        self.assertIn("Fix the login typo was dropped", resume["arguments"]["message"])
        self.assertIn("worker stuck", resume["arguments"]["message"])
        again = self.worker("waits", w2, t2, "--on", "Add a footer", "--why", "src/footer.ts has no footer", path=tree2)
        self.assertFalse(again["ok"])
        self.assertIn("once", again["error"])
        self.assertIn("worker stuck", again["error"])

    def test_queue_edit_refuses_a_relink_that_would_wait_forever_and_changes_nothing(self):
        self.bind()
        self.assertTrue(self.orchestrator("control", action="pause")["ok"])
        self.assertTrue(self.orchestrator("queue_set", plans=[
            {"plan": "M30", "owns": ["src/"], "tasks": [
                {"task": "Fix the login typo", "brief": "Fix it."},
                {"task": "Use the new name", "brief": "Use it.", "after": ["Fix the login typo"]}]},
            {"plan": "M31", "owns": ["src/"], "dependsOn": ["M30"], "tasks": [{"task": "Add a footer", "brief": "Add it."}]},
        ], noSpec="No spec for these.")["ok"])
        for edit in ({"task": "Fix the login typo", "after": ["Fix the login typo"]},
                     {"task": "Fix the login typo", "after": ["Use the new name"]},
                     {"task": "Fix the login typo", "after": ["Add a footer"]},
                     {"plan": "M30", "dependsOn": ["M31"]}):
            refused = self.orchestrator("queue_edit", **edit)
            self.assertFalse(refused["ok"], edit)
            self.assertIn("forever", refused["error"])
        self.assertTrue(self.orchestrator("control", action="resume", authorization="Go on.")["ok"])
        (first,) = self.start()
        self.assertIn("Fix the login typo", first["arguments"]["task"])

    def test_queue_edit_leaves_the_links_of_a_started_task_as_they_are(self):
        self.bind()
        self.queue("Fix the login typo", "Add a footer")
        self.start()
        refused = self.orchestrator("queue_edit", task="Fix the login typo", after=["Add a footer"])
        self.assertFalse(refused["ok"])
        self.assertIn("already started", refused["error"])

    def test_status_shows_what_each_task_and_plan_waits_for(self):
        self.bind()
        self.assertTrue(self.orchestrator("queue_set", plans=[
            {"plan": "M30", "owns": ["src/"], "tasks": [
                {"task": "Fix the login typo", "brief": "Fix it."},
                {"task": "Use the new name", "brief": "Use it.", "after": ["Fix the login typo"]}]},
            {"plan": "M31", "owns": ["src/"], "dependsOn": ["M30"], "tasks": [{"task": "Add a footer", "brief": "Add it."}]},
        ], noSpec="No spec for these.")["ok"])
        status = self.status()
        names = {t["id"]: t["task"] for t in status["tasks"]}
        self.assertEqual({t["task"]: [names[a] for a in t["after"]] for t in status["tasks"]},
                         {"Fix the login typo": [], "Use the new name": ["Fix the login typo"], "Add a footer": []})
        self.assertEqual(status["dependsOn"], {"M31": ["M30"]})

    def test_setup_github_needs_your_words_and_reports_what_it_changed(self):
        self.bind()
        self.assertFalse(self.orchestrator("setup_github")["ok"])
        first = self.orchestrator("setup_github", authorization="Set up GitHub for this project.")
        self.assertEqual(first["changed"], ["delete_branch_on_merge", "protection of main"])
        self.assertEqual(self.hub.setups, [("main", ["acceptance"])])
        self.assertEqual(self.orchestrator("setup_github", authorization="Again.")["changed"], [])

    def test_a_paused_workflow_starts_nothing_until_resumed(self):
        self.bind()
        self.assertTrue(self.orchestrator("control", action="pause")["ok"])
        self.queue("Fix the login typo")
        self.assertEqual(self.start(), [])
        self.assertFalse(self.orchestrator("control", action="resume")["ok"], "resume needs your own words")
        self.assertTrue(self.orchestrator("control", action="resume", authorization="Go on.")["ok"])
        (call,) = self.start()
        self.assertEqual(call["tool"], "delegate_task")

    def test_a_task_after_another_starts_once_that_one_merges(self):
        self.bind()
        self.queue("Fix the login typo", {"task": "Use the new name", "brief": "Use it.", "after": ["Fix the login typo"]})
        (first,) = self.start()
        w1, t1, tree1 = self.implement(first, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", w1, t1, "--pr", "7", path=tree1)["ok"])
        (review,) = self.start()
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve",
                                    "--sha", git(tree1, "rev-parse", "HEAD"))["ok"])
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.worker("take", *devops)
        self.green(git(tree1, "rev-parse", "HEAD"))
        self.assertTrue(self.worker("merge", *devops)["ok"])
        (second,) = self.start()
        self.assertIn("Use the new name", second["arguments"]["task"])

    def test_a_checkout_that_is_not_the_pull_requests_head_is_refused(self):
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        (tree / "src" / "login.ts").write_text("export const name = 2;\n")  # Edited after the push.
        result = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertFalse(result["ok"])
        self.assertIn("uncommitted", result["error"])

    # The lead: a spec and its plan, which the user approves before any implementer starts.

    REQUEST = "Users sign in with their name; split it as you see fit."

    def spec_file(self, **changes):
        """The lead's JSON file, in its temporary folder."""
        plan = {"goal": "Let users sign in with a name.", "inScope": ["The login form"], "outOfScope": ["Sign-up"],
                "questions": [], "owns": ["src/"], "tasks": [
                    {"task": "Fix the login typo", "type": "bug", "brief": "Rename nmae to name in src/login.ts.", "owns": ["src/"]},
                    {"task": "Use the name", "type": "feature", "brief": "Show the name.", "after": ["Fix the login typo"]}]}
        self.files = getattr(self, "files", 0) + 1
        path = Path(self.tmp.name) / f"spec-{self.files}.json"
        path.write_text(json.dumps({**plan, **changes}), encoding="utf-8")
        return str(path)

    def to_spec(self, **binding):
        """A bound project whose lead started on plan M31. Returns the lead's call."""
        self.bind(**binding)
        result = self.orchestrator("spec", plan="M31", request=self.REQUEST)
        self.assertTrue(result["ok"], result)
        (lead,) = self.start()
        return lead

    def submitted_spec(self, **binding):
        """The lead submitted its spec, and its run ended. Returns (the lead's call, the user's question)."""
        lead = self.to_spec(**binding)
        result = self.worker("submit", *worker_command(lead), "--file", self.spec_file())
        self.assertTrue(result["ok"], result)
        self.end(lead)
        (ask,) = self.orchestrator("next")["ask"]
        return lead, ask

    def test_a_spec_starts_a_read_only_lead_on_fable_at_high_once_the_binding_is_active(self):
        self.bind()
        self.assertTrue(self.orchestrator("control", action="pause")["ok"])
        refused = self.orchestrator("spec", plan="M31", request=self.REQUEST)
        self.assertFalse(refused["ok"])
        self.assertIn("active binding", refused["error"])
        self.assertTrue(self.orchestrator("control", action="resume", authorization="Go on.")["ok"])
        self.assertTrue(self.orchestrator("spec", plan="M31", request=self.REQUEST)["ok"])
        self.assertFalse(self.orchestrator("spec", plan="M31", request=self.REQUEST)["ok"], "one open spec per plan")
        (lead,) = self.start()
        arguments = lead["arguments"]
        self.assertEqual((arguments["role"], arguments["isolation"]), ("review", "shared"), "the reviewer's read-only mode")
        self.assertEqual(arguments["target"], {"providerInstanceId": "claudeAgent", "model": "claude-fable-5-2",
                                               "options": {"effort": "high"}})
        for words in (self.REQUEST, "lead.md", "worker submit --worker", "Edit nothing there", "within 4000 characters"):
            self.assertIn(words, arguments["task"])
        self.assertEqual(self.last_done["tell"], ["Lead for plan M31 started on claude-fable-5-2 at high (the default)."])
        status = self.status()
        self.assertEqual(status["specs"], [{"plan": "M31", "state": "writing", "lead": lead["worker"], "goal": None}])
        self.assertEqual((status["models"]["lead"]["model"], status["tasks"]), ("claude-fable-5-2", []))

    def test_the_leads_plan_is_checked_as_queue_set_checks_one_and_nothing_starts_before_you_approve_it(self):
        lead = self.to_spec()
        me = worker_command(lead)
        for changes, words in (({"tasks": [{"task": "A", "brief": "Do A.", "type": "ask", "after": ["Nope"]}]},
                                "No single task is named Nope"),
                               ({"tasks": [{"task": "A", "brief": "Do A."}]}, "type is bug, feature or ask"),
                               ({"tasks": [{"task": "A", "brief": "Do A.", "type": "other"}]}, "type is bug, feature or ask"),
                               ({"tasks": [{"task": "A"}]}, "Task A needs a brief"),
                               ({"owns": [], "tasks": [{"task": "A", "type": "ask", "brief": "Do A."}]}, "owns lists the paths"),
                               ({"questions": ["x" * flow.SPEC_CHARS]}, f"keep it within {flow.SPEC_CHARS}")):
            refused = self.worker("submit", *me, "--file", self.spec_file(**changes))
            self.assertFalse(refused["ok"], changes)
            self.assertIn(words, refused["error"])
            self.assertIn("Fix the file and run this again", refused["error"])
        missing = self.worker("submit", *me, "--file", str(Path(self.tmp.name) / "none.json"))
        self.assertIn("Write the file and run this again", missing["error"])
        self.assertTrue(self.worker("submit", *me, "--file", self.spec_file())["ok"])
        self.assertFalse(self.worker("submit", *me, "--file", self.spec_file())["ok"], "submitted once")
        step = self.orchestrator("next")
        (ask,) = step["ask"]
        self.assertEqual(ask["options"], ["approve", "drop"])
        self.assertEqual(ask["question"], "\n".join([
            "The lead's spec for plan M31.", "Goal: Let users sign in with a name.", "Tasks:",
            "1. Fix the login typo (paths: src/; starts at once)", "2. Use the name (paths: src/; waits for Fix the login typo)",
            "Open questions: none.", "Approve it, drop it, or say what to change."]))
        self.assertEqual(self.status()["tasks"], [], "nothing is queued before you approve")
        self.end(lead)
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [], "a lead that submitted owes nothing")
        self.assertEqual(step["tell"][-1], f"Summary: nothing more can move without you. Waiting for you: {ask['id']} (the "
                                           f"spec of plan M31: approve, drop or say what to change). So far 0 merged, 0 dropped.")

    def test_an_approved_spec_queues_its_plan_and_its_workers_briefs_carry_the_spec(self):
        _, ask = self.submitted_spec()
        answered = self.orchestrator("answer", ask=ask["id"], answer="approve")
        self.assertEqual((answered["spec"], answered["state"]), ("M31", "approved"))
        self.assertEqual([t["type"] for t in self.stored()["tasks"].values()], ["bug", "feature"])
        (call,) = self.start()
        self.assertIn("Plan M31 is queued from its approved spec: 2 tasks.", self.last_step["tell"])
        self.assertEqual([(t["task"], t["state"]) for t in self.status()["tasks"]],
                         [("Fix the login typo", "implementing"), ("Use the name", "waiting")])
        brief = call["arguments"]["task"]
        self.assertIn("Brief: Rename nmae to name in src/login.ts.\nThe plan's goal: Let users sign in with a name.", brief)
        self.assertNotIn("Out of scope", brief, "the implementer gets the goal alone")
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.assertIn("judge the change against it too:\nGoal: Let users sign in with a name.\nIn scope: The login form\n"
                      "Out of scope: Sign-up\nOpen questions: none", review["arguments"]["task"])
        self.assertFalse(self.orchestrator("answer", ask=ask["id"], answer="drop")["ok"], "answered once")

    def test_your_words_on_a_spec_go_to_its_lead_which_submits_again_and_drop_ends_it(self):
        lead, ask = self.submitted_spec()
        answered = self.orchestrator("answer", ask=ask["id"], answer="Split the first task in two.")
        self.assertEqual(answered["state"], "writing")
        (revise,) = self.start()
        self.assertEqual((revise["tool"], revise["arguments"]["threadId"]), ("t3_thread_send", f"child-{lead['worker']}"))
        self.assertIn("The user's answer to your spec: Split the first task in two.", revise["arguments"]["message"])
        self.assertIn("worker submit", revise["arguments"]["message"])
        self.assertTrue(self.worker("submit", *worker_command(lead), "--file", self.spec_file(goal="Sign in by name."))["ok"])
        (again,) = self.orchestrator("next")["ask"]
        self.assertNotEqual(again["id"], ask["id"])
        self.assertIn("Goal: Sign in by name.", again["question"])
        self.assertEqual(self.orchestrator("answer", ask=again["id"], answer="drop")["state"], "dropped")
        self.assertIn("Dropped the spec of plan M31.", self.orchestrator("next")["tell"])
        self.assertEqual((self.status()["specs"][0]["state"], self.status()["tasks"]), ("dropped", []))
        self.assertTrue(self.orchestrator("spec", plan="M31", request=self.REQUEST)["ok"], "the name is free again")

    def test_a_lead_that_ends_without_submitting_is_asked_once_then_blocked_until_you_restart_or_drop_it(self):
        lead = self.to_spec()
        self.end(lead)
        (nudge,) = self.start()
        self.assertIn("worker submit", nudge["arguments"]["message"])
        self.end(nudge)
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [])
        self.assertIn("Spec (M31) is blocked: its lead ended twice without reporting. Say restart to give it a new lead, "
                      "or drop it.", step["tell"])
        self.assertEqual(step["tell"][-1], "Summary: nothing more can move without you. Waiting for you: the spec of plan "
                                           "M31 is blocked: its lead ended twice without reporting. So far 0 merged, 0 dropped.")
        self.assertFalse(self.orchestrator("restart", spec="M31")["ok"], "a restart needs your own words")
        self.assertTrue(self.orchestrator("restart", spec="M31", authorization="Restart the lead.")["ok"])
        (fresh,) = self.start()
        self.assertEqual(fresh["tool"], "delegate_task")
        self.assertNotEqual(fresh["worker"], lead["worker"])
        dropped = self.orchestrator("spec", plan="M31", drop=True)
        self.assertEqual(dropped["state"], "dropped")
        (cancel,) = self.start()
        self.assertEqual((cancel["tool"], cancel["worker"]), ("task_cancel", fresh["worker"]))

    def test_a_quiet_lead_is_replaced_once_without_you(self):
        lead = self.to_spec()
        self.assertTrue(self.quiet(lead)["send"])
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], fresh["tool"], fresh["arguments"]["role"]), ("task_cancel", "delegate_task", "review"))
        self.assertIn(f"{lead['worker']}, the lead of plan M31 was quiet since 2026-11-23T09:00:00Z, so it was stopped and "
                      f"a new lead took over.", self.last_step["tell"])
        self.assertTrue(self.quiet(fresh, "2026-11-23T10:00:00Z")["send"])
        (cancel,) = self.start()
        self.assertEqual((cancel["tool"], cancel["worker"]), ("task_cancel", fresh["worker"]))
        self.assertEqual(self.status()["specs"][0]["state"], "blocked")

    FABLE = [{"slug": "claude-fable-5-2", "capabilities": {"optionDescriptors": [
        {"id": "effort", "options": levels(*CLAUDE_EFFORTS)}]}}]

    def test_a_lead_stopped_at_its_quota_is_replaced_at_once_by_a_stand_in_on_opus(self):
        self.t3_caches(claude=CLAUDE_LIST + self.FABLE, antigravity=ANTIGRAVITY_LIST)
        lead = self.to_spec()
        self.assertEqual(lead["arguments"]["target"]["model"], "claude-fable-5-2")
        self.end(lead, "failed", CLAUDE_STOP)
        (fresh,) = self.start()
        self.assertEqual((fresh["tool"], fresh["arguments"]["target"]["providerInstanceId"], fresh["arguments"]["target"]["model"]),
                         ("delegate_task", "antigravity", "claude-opus-5-5"), "Claude's 5-hour limit keeps Opus out there too")
        self.assertIn("lead", self.jev_roles, "Jev is asked for the stand-in")
        self.assertIn("claude-fable-5-2 is at its usage limit, so a new lead runs on claude-opus-5-5 until it resets.",
                      self.last_step["tell"])
        self.assertEqual(self.last_done["tell"], ["Lead for plan M31 started on claude-opus-5-5 through Antigravity at high "
                                                  "(a stand-in for claude-fable-5-2)."])

    def test_a_lead_whose_only_account_is_at_its_limit_waits_for_the_reset(self):
        self.t3_caches(claude=CLAUDE_LIST + self.FABLE)
        lead = self.to_spec()
        self.end(lead, "failed", CLAUDE_STOP)
        self.assertEqual(self.start(), [], "every model on the Claude account is out")
        self.assertTrue(any("The spec of plan M31 waits until" in line and "every model its lead could run on is at its "
                            "usage limit" in line for line in self.last_step["tell"]), self.last_step["tell"])

    def test_the_lead_has_its_own_model_setting_which_models_status_and_pick_show(self):
        self.t3_caches(claude=CLAUDE_LIST + self.FABLE)
        models = self.orchestrator("models")
        self.assertEqual(models["defaults"]["lead"], {"model": "claude-fable-5-2", "effort": "high", "runs": True})
        self.bind()
        picked = self.orchestrator("pick", role="lead", model="claude-opus-5-5", effort="max", authorization="Opus at max.")
        self.assertTrue(picked["ok"], picked)
        self.assertEqual(self.status()["models"]["lead"], {"model": "claude-opus-5-5", "modelSource": "pick",
                                                           "effort": "max", "effortSource": "pick"})
        self.assertTrue(self.orchestrator("spec", plan="M31", request=self.REQUEST)["ok"])
        self.start()
        self.assertEqual(self.last_done["tell"], ["Lead for plan M31 started on claude-opus-5-5 at max (your choice)."])

    def test_the_orchestrator_writes_more_than_one_task_only_from_an_approved_spec_or_on_the_users_words(self):
        self.bind()
        two = [{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "A", "brief": "Do A."}, {"task": "B", "brief": "Do B."}]}]
        refused = self.orchestrator("queue_set", plans=two)
        self.assertFalse(refused["ok"])
        self.assertIn("This adds 2 tasks", refused["error"])
        self.assertIn('{"op":"spec","plan":"<plan>","request":"<the user\'s words>"}', refused["error"])
        across = [{"plan": "M30", "owns": ["src/"], "tasks": [{"task": "A", "brief": "Do A."}]},
                  {"plan": "M32", "owns": ["lib/"], "tasks": [{"task": "B", "brief": "Do B."}]}]
        self.assertFalse(self.orchestrator("queue_set", plans=across)["ok"], "across plans too")
        self.assertFalse(self.orchestrator("queue_set", plans=two, noSpec=" ")["ok"], "the user's own words, not blank")
        self.assertEqual(self.status()["tasks"], [])
        self.assertTrue(self.orchestrator("queue_set", plans=[{**two[0], "tasks": two[0]["tasks"][:1]}])["ok"], "one task goes in")
        edit = self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "B", "brief": "Do B."}, {"task": "C", "brief": "C."}])
        self.assertFalse(edit["ok"])
        self.assertIn("This adds 2 tasks", edit["error"])
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "B", "brief": "Do B."}])["ok"])
        self.assertTrue(self.orchestrator("queue_edit", plans=across[1:], plan="M30", tasks=[{"task": "C", "brief": "C."}],
                                          noSpec="No spec, just add them.")["ok"])
        self.assertEqual([t["task"] for t in self.status()["tasks"]], ["A", "B", "B", "C"])

    def test_a_binding_an_earlier_version_made_gets_the_leads_default(self):
        self.bind()
        db = store.connect(self.db)
        try:
            with db:
                config = json.loads(db.execute("SELECT config FROM projects WHERE id=?", (PROJECT,)).fetchone()[0])
                for key in ("lead", "leadEffort"):
                    del config["defaults"][key]
                db.execute("UPDATE projects SET config=? WHERE id=?", (store.packed(config), PROJECT))
        finally:
            db.close()
        self.assertEqual(self.status()["models"]["lead"], {"model": "claude-fable-5-2", "modelSource": "default",
                                                           "effort": "high", "effortSource": "default"})

    # The docs worker: once a plan's tasks finish, one docs task brings its docs up to date.

    def to_docs(self, **binding):
        """Plan M30's one task merged, by the harness and with CI off, while the docs worker is on. Returns next's calls
        after the merge."""
        _, review, tree = self.to_review(devops=False, docs=binding.pop("docs", True), **binding)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.approve(review, tree)
        self.start()
        return self.start()

    def agents_md(self, present=True):
        """AGENTS.md lands at the root of GitHub's main, as a merged docs PR would put it there, or leaves it."""
        clone = self.hub.helper()
        git(clone, "checkout", "-B", "main", "origin/main")
        if present:
            (clone / "AGENTS.md").write_text("# Agents\nRun the tests.\n\n## Shared engineering rules\n\n" + SHARED_RULES)
            git(clone, "add", "AGENTS.md")
        else:
            git(clone, "rm", "AGENTS.md")
        git(clone, "commit", "-m", "Add AGENTS.md" if present else "Remove AGENTS.md")
        git(clone, "push", "origin", "main")

    def stored(self):
        """The binding's state as saved."""
        found = {}
        self.edited_state(found.update)
        return found

    def edited_state(self, change):
        """The binding's state, changed as an earlier version would have left it."""
        db = store.connect(self.db)
        try:
            with db:
                state = json.loads(db.execute("SELECT state FROM projects WHERE id=?", (PROJECT,)).fetchone()[0])
                change(state)
                db.execute("UPDATE projects SET state=? WHERE id=?", (store.packed(state), PROJECT))
        finally:
            db.close()

    def test_a_plan_whose_work_merged_gets_a_docs_task_on_kimi_and_is_done_only_after_it(self):
        (docs,) = self.to_docs()
        self.assertEqual(self.hub.merged, [7])
        self.assertIn("Merged PR #7: Fix the login typo (M30).", self.last_step["tell"])
        self.assertFalse([line for line in self.last_step["tell"] if line.startswith("Plan M30 done")])
        self.assertEqual(self.last_done["tell"], ["Docs worker for plan M30 started on moonshotai/kimi-k3.1-pro at high "
                                                  "(the default; paid through OpenRouter)."])
        arguments = docs["arguments"]
        self.assertEqual((arguments["role"], arguments["isolation"]), ("implementation", "worktree"))
        brief = arguments["task"]
        for words in ("docs.md", "Task: Update the docs of M30.", "#7 Fix the login typo",
                      "Paths you may change: README.md, CHANGELOG.md, docs/, AGENTS.md.", "create no changelog",
                      "AGENTS.md at the repo's root is yours too", "worker unchanged --worker", "worker pr --worker"):
            self.assertIn(words, brief)
        self.assertNotIn("worker waits", brief)
        worker, token = worker_command(docs)
        self.assertFalse(self.worker("unchanged", worker, token)["ok"], "it says why")
        ended = self.worker("unchanged", worker, token, "--why", "The README does not describe the login form.")
        self.assertEqual((ended["ok"], ended["state"]), (True, "unchanged"))
        self.end(docs)
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [])
        self.assertIn("The docs of plan M30 needed no update: The README does not describe the login form.", step["tell"])
        self.assertIn("Plan M30 done: 1 merged.", step["tell"])
        self.assertEqual([(t["task"], t["state"]) for t in self.status()["tasks"]],
                         [("Fix the login typo", "merged"), ("Update the docs of M30", "unchanged")])

    def test_the_docs_worker_runs_on_kimi_k3_1_pro_paid_through_openrouter_while_subscriptions_have_capacity(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        self.assertEqual(self.orchestrator("models")["defaults"]["docs"],
                         {"model": "moonshotai/kimi-k3.1-pro", "effort": "high", "runs": True})
        (docs,) = self.to_docs()
        self.assertEqual(docs["arguments"]["target"], {"providerInstanceId": "acpRegistry_goose", "model": "moonshotai/kimi-k3.1-pro",
                                                       "options": {"provider": "openrouter"}})
        self.assertEqual(self.last_done["tell"], ["Docs worker for plan M30 started on moonshotai/kimi-k3.1-pro at high "
                                                  "(the default; paid through OpenRouter)."])
        self.assertEqual(getattr(self, "jev_asked", 0), 0)

    def test_without_goose_another_docs_model_stands_in_for_kimi_and_setup_is_not_refused(self):
        self.t3_caches(goose=None, antigravity=ANTIGRAVITY_LIST)
        self.assertFalse(self.orchestrator("models")["defaults"]["docs"]["runs"])
        self.jev_answer = {}
        (docs,) = self.to_docs()
        self.assertEqual(docs["arguments"]["target"]["model"], "gemini-4-neon", "the best scored docs model T3 runs")
        self.assertEqual(self.last_done["tell"], ["Docs worker for plan M30 started on gemini-4-neon at high "
                                                  "(a stand-in for moonshotai/kimi-k3.1-pro)."])
        self.assertFalse([line for line in self.last_step["tell"] if "usage limit" in line], self.last_step["tell"])
        self.assertTrue(self.orchestrator("pick", role="docs", model="claude-sonnet-5-5",
                                          authorization="Sonnet writes the docs.")["ok"])
        back = self.orchestrator("pick", role="docs", model="default", authorization="Back to the default.")
        self.assertTrue(back["ok"], back)
        self.assertEqual(back["model"], "moonshotai/kimi-k3.1-pro")

    def test_an_older_bindings_docs_default_moves_from_neon_to_kimi_once_t3_runs_it(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(docs=True)
        self.stored_defaults(docs="gemini-4-neon")
        self.assertEqual(self.status()["models"]["docs"]["model"], "gemini-4-neon", "T3 does not run Kimi yet")
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        self.assertEqual(self.status()["models"]["docs"]["model"], "moonshotai/kimi-k3.1-pro")

    def test_a_docs_pr_merges_like_a_task_and_later_work_on_the_plan_gets_its_own_docs_task(self):
        (docs,) = self.to_docs()
        worker, token, tree = self.work(docs, {"README.md": "# App\nUsers sign in by name.\n"})
        self.hub.open(8, f"t3/{worker}", ["README.md"])
        self.assertFalse(self.worker("waits", worker, token, "--on", "Fix the login typo", "--why", "README.md")["ok"],
                         "only an implementer waits")
        self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree)["ok"])
        (review,) = self.start()
        self.assertNotIn("AGENTS.md needs no review", review["arguments"]["task"], "the PR does not change it")
        self.assertFalse(self.worker("unchanged", worker, token, "--why", "Nothing.")["ok"], "its PR is in review")
        self.approve(review, tree)
        self.start()
        self.assertEqual(self.start(), [], "no second docs task: the docs task's own PR needs none")
        self.assertEqual(self.hub.merged, [7, 8])
        self.assertIn("Plan M30 done: 2 merged.", self.last_step["tell"])
        self.assertEqual(record.lines(self.db.parent / "record.sqlite3", "docs"),
                         {"moonshotai/kimi-k3.1-pro": "small: 1 task, 1 approved first time, 0.0 review rounds on average"})
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a footer", "brief": "Add it."}])["ok"])
        (call,) = self.start()
        w, t, tree = self.implement(call, "export const footer = 1;\n", 9)
        self.assertTrue(self.worker("pr", w, t, "--pr", "9", path=tree)["ok"])
        (review,) = self.start()
        self.approve(review, tree)
        self.start()
        (again,) = self.start()
        self.assertIn("Task: Update the docs of M30 (2).", again["arguments"]["task"])
        self.assertIn("#9 Add a footer", again["arguments"]["task"])
        self.assertNotIn("#7", again["arguments"]["task"], "only the work no docs task covered")

    def test_a_docs_pr_that_changes_only_agents_md_goes_on_without_a_review(self):
        (docs,) = self.to_docs()
        worker, token, tree = self.work(docs, {"AGENTS.md": "# Agents\nRun npm test.\n"})
        self.hub.open(8, f"t3/{worker}", ["AGENTS.md"])
        sent = self.worker("pr", worker, token, "--pr", "8", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "approved"), sent)
        self.assertNotIn("review", sent["next"])
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(self.hub.posted[-1], (head, "t3/review", "success"))
        self.assertEqual(self.start(), [], "no reviewer starts")
        self.assertIn("PR #8 changes only AGENTS.md, so it goes on without a review.", self.last_step["tell"])
        self.start()
        self.assertEqual(self.hub.merged, [7, 8])
        self.assertIn("Plan M30 done: 2 merged.", self.last_step["tell"])
        task = next(t for t in self.stored()["tasks"].values() if t.get("kind") == "docs")
        self.assertEqual((task["approvedSha"], task.get("reviews")), (head, None), "nobody reviewed it")
        # Not a review, so neither a first-time approval nor a review round; the one reviewer counts only task 7.
        path = self.db.parent / "record.sqlite3"
        self.assertEqual(record.lines(path, "docs"),
                         {"moonshotai/kimi-k3.1-pro": "small: 1 task, 0 approved first time, 0.0 review rounds on average"})
        self.assertEqual(sum(n["tasks"] for sizes in record.counts(path, "reviewer").values() for n in sizes.values()), 1)

    def test_a_docs_pr_that_changes_only_agents_md_again_after_a_round_is_approved_at_its_new_head(self):
        (docs,) = self.to_docs()
        worker, token, tree = self.work(docs, {"AGENTS.md": "# Agents\nRun npm test.\n"})
        self.hub.open(8, f"t3/{worker}", ["AGENTS.md"])
        self.assertEqual(self.worker("pr", worker, token, "--pr", "8", path=tree)["state"], "approved")
        (tree / "AGENTS.md").write_text("# Agents\nRun npm test, then npm run lint.\n")
        git(tree, "commit", "-am", "round 2")
        git(tree, "push")
        self.hub.open(8, f"t3/{worker}", ["AGENTS.md"])
        self.start()
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["merged", "implementing"], "it moved after approval")
        (fix,) = self.start()
        self.assertEqual(fix["tool"], "t3_thread_send")
        sent = self.worker("pr", worker, token, "--pr", "8", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "approved"), sent)
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(self.hub.posted[-1], (head, "t3/review", "success"))
        self.assertEqual(self.start(), [])
        self.start()
        self.assertEqual(self.hub.merged, [7, 8])

    def test_a_docs_pr_that_changes_agents_md_and_more_is_reviewed_without_agents_md(self):
        (docs,) = self.to_docs()
        worker, token, tree = self.work(docs, {"README.md": "# App\n", "AGENTS.md": "# Agents\nRun npm test.\n"})
        self.hub.open(8, f"t3/{worker}", ["AGENTS.md", "README.md"])
        sent = self.worker("pr", worker, token, "--pr", "8", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "review_needed"), sent)
        (review,) = self.start()
        self.assertIn("AGENTS.md needs no review: leave it out of your findings.", review["arguments"]["task"])

    def test_an_implementers_pr_that_changes_only_agents_md_is_reviewed(self):
        _, review, _ = self.to_review(files=("AGENTS.md",), owns=("AGENTS.md",))
        self.assertIn("worker review", review["arguments"]["task"])
        self.assertNotIn("AGENTS.md needs no review", review["arguments"]["task"])
        self.assertEqual(self.hub.posted, [])

    def test_a_docs_task_that_comes_back_three_times_is_blocked_at_once(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST)
        (docs,) = self.to_docs()
        self.assertEqual(docs["arguments"]["target"]["model"], "moonshotai/kimi-k3.1-pro")
        worker, token, tree = self.work(docs, {"README.md": "# App\nUsers sign in by name.\n"})
        for round_ in range(1, 4):
            self.hub.open(8, f"t3/{worker}", ["README.md"])
            self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree)["ok"])
            (review,) = self.start()
            self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON,
                                        "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
            if round_ < 3:
                (fix,) = self.start()
                self.assertEqual(fix["tool"], "t3_thread_send")
                (tree / "README.md").write_text(f"# App\nRound {round_}.\n")
                (tree / "docs/lessons.md").write_text(LESSON_FILE)
                git(tree, "commit", "-am", f"round {round_}")
                git(tree, "push")
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [], "the third round does not go back to the docs worker, nor to another")
        self.assertEqual(step["ask"], [])
        self.assertIn("Update the docs of M30 (M30) is blocked: it came back from review 3 times, and a docs task is not "
                      "taken over. Say restart to give it a new docs worker, or drop it.", step["tell"])
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["merged", "blocked"])
        self.assertTrue(self.orchestrator("restart", task="Update the docs of M30", authorization="Restart it.")["ok"])
        (fresh,) = self.start()
        self.assertEqual((fresh["tool"], fresh["arguments"]["target"]["model"]), ("delegate_task", "moonshotai/kimi-k3.1-pro"))
        self.assertIn("It came back because: The reviewer asked for changes on PR #8 3 times, and the user gave the task "
                      "to a new docs worker.", fresh["arguments"]["task"])

    def test_a_task_an_earlier_version_left_waiting_on_its_rounds_question_is_taken_over_on_the_next_next(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        call, review, tree = self.to_review()
        self.rounds(call, review, tree, 2)
        (fix,) = self.start()
        review, tree = self.pushed(call, "export const name = 'round 2';\n")

        def asked(engine, config, state, task):  # As 1.2.0 asked the user after the review rounds.
            state["asks"]["a90"] = {"id": "a90", "task": task["id"], "kind": "rounds", "options": ["carry on", "restart", "drop"],
                                    "question": "The reviewer asked for changes on PR #7 (Fix the login typo) 3 times. ..."}
            engine.move(task, "asking", "3 review rounds asked for changes")
        with patch.object(flow.Flow, "rounds_over", asked):
            self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON,
                                        "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Add a footer", "brief": "Add it."}])["ok"])
        self.assertTrue(self.orchestrator("queue_edit", drop="Add a footer")["ok"])
        footer = next(t["id"] for t in self.status()["tasks"] if t["task"] == "Add a footer")
        self.edited_state(lambda state: state["asks"].update(a91={  # A question whose task was dropped meanwhile.
            "id": "a91", "task": footer, "kind": "rounds", "options": ["carry on", "restart", "drop"], "question": "..."}))
        self.assertEqual([a["id"] for a in self.status()["openAsks"]], ["a90", "a91"])
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], fresh["arguments"]["target"]["model"]), ("task_cancel", "gemini-4-neon"))
        self.assertEqual(self.last_step["ask"], [], "neither question is asked again")
        self.assertIn("Fix the login typo (M30) came back from review 3 times, so gemini-4-neon took PR #7 over from "
                      "claude-opus-5-5.", self.last_step["tell"])
        self.assertEqual(self.status()["openAsks"], [])
        self.assertFalse(self.orchestrator("answer", ask="a90", answer="carry on")["ok"], "it is closed")

    def test_a_plan_whose_only_merged_work_is_a_pipeline_fix_gets_no_docs_task(self):
        self.bind(docs=True)
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            state = flow.new_state()
            state["plans"]["M30"] = {"plan": "M30", "owns": ["src/"], "dependsOn": [], "status": "open", "started": True,
                                     "docs": True}
            for task_id, kind, end in (("t1", "task", "dropped"), ("t2", "pipeline", "merged")):
                state["tasks"][task_id] = {"id": task_id, "plan": "M30", "task": task_id, "kind": kind, "state": end}
            engine.finish_plan(state, "M30")
            self.assertEqual((sorted(state["tasks"]), state["plans"]["M30"]["status"]), (["t1", "t2"], "done"))
            self.assertEqual(state["tell"], ["Plan M30 done: 1 merged, 1 dropped."])
        finally:
            engine.close()

    def test_the_docs_worker_turns_off_or_takes_other_paths_on_your_words_for_plans_that_start_later(self):
        refused = self.orchestrator("init", workspace=str(self.workspace), repo=REPO, requiredChecks=["acceptance"],
                                    checks=[], noChecksReason="Test project", docs="yes")
        self.assertFalse(refused["ok"])
        self.bind(docs=["README.md", "site/"])
        self.assertEqual(self.status()["docs"], {"on": True, "paths": ["README.md", "site/", "AGENTS.md", "docs/lessons.md"]})
        self.queue("Fix the login typo")
        self.start()
        self.assertFalse(self.orchestrator("docs", on=False)["ok"], "it needs your own words")
        self.assertFalse(self.orchestrator("docs", paths=[], authorization="No paths.")["ok"])
        off = self.orchestrator("docs", on=False, paths=["README.md"], authorization="Turn the docs worker off.")
        self.assertTrue(off["ok"], off)
        self.assertEqual((off["docs"], off["paths"], off["keep"]), (False, ["README.md", "AGENTS.md", "docs/lessons.md"], ["M30"]))
        self.assertEqual(self.status()["docs"], {"on": False, "paths": ["README.md", "AGENTS.md", "docs/lessons.md"]})

    def test_a_binding_an_earlier_version_made_has_docs_on_but_its_running_plans_get_no_docs_task(self):
        _, review, tree = self.to_review(devops=False, docs=True)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.edited_state(lambda state: [state.pop("docsOn"), state.pop("docsPaths"), state["plans"]["M30"].pop("docs")])
        self.assertEqual(self.status()["docs"], {"on": True, "paths": ["README.md", "CHANGELOG.md", "docs/", "AGENTS.md"]})
        self.approve(review, tree)
        self.start()
        self.assertEqual(self.start(), [])
        self.assertIn("Plan M30 done: 1 merged.", self.last_step["tell"])

    def test_a_docs_task_always_owns_agents_md_whatever_the_paths(self):
        self.assertEqual(flow.docs_owns({}), ["README.md", "CHANGELOG.md", "docs/", "AGENTS.md"])
        self.assertEqual(flow.docs_owns({"docsPaths": ["README.md", "site/"]}), ["README.md", "site/", "AGENTS.md", "docs/lessons.md"])
        self.assertEqual(flow.docs_owns({"docsPaths": ["AGENTS.md", "docs/"]}), ["AGENTS.md", "docs/"], "not doubled")
        self.assertEqual(flow.docs_owns({"docsPaths": ["."]}), ["."], "a path that covers it already")
        self.bind(docs=["README.md", "site/"])
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            state = flow.new_state()
            state["docsPaths"] = ["README.md", "site/"]
            state["plans"]["M30"] = {"plan": "M30", "owns": ["src/"], "dependsOn": [], "status": "open", "started": True,
                                     "docs": True}
            state["tasks"]["t1"] = {"id": "t1", "plan": "M30", "task": "A", "kind": "task", "state": "merged", "pr": 7}
            engine.finish_plan(state, "M30")
            docs = next(t for t in state["tasks"].values() if t.get("kind") == "docs")
            self.assertEqual(docs["owns"], ["README.md", "site/", "AGENTS.md", "docs/lessons.md"])
            self.assertEqual(state["docsPaths"], ["README.md", "site/"], "the stored paths stay the user's")
            self.assertIn("create it if the project has none", docs["brief"])
        finally:
            engine.close()

    def test_next_docs_task_creates_missing_lessons_and_syncs_agents_after_merge(self):
        self.remove_from_main("docs/lessons.md")
        (docs,) = self.to_docs(docs=["README.md"])
        brief = docs["arguments"]["task"]
        for words in ("Paths you may change: README.md, AGENTS.md, docs/lessons.md.", "# Lessons heading",
                      "Sync a short ## Lessons section in AGENTS.md from docs/lessons.md", "Remove duplicates",
                      "mark rules enforced only after verifying the test or lint rule"):
            self.assertIn(words, brief)
        refused = self.worker("unchanged", *worker_command(docs), "--why", "README is current.")
        self.assertIn("main has no docs/lessons.md", refused["error"])
        worker, token, tree = self.work(docs, {"docs/lessons.md": "# Lessons\n"})
        self.hub.open(8, f"t3/{worker}", ["docs/lessons.md"])
        self.assertEqual(self.worker("pr", worker, token, "--pr", "8", path=tree)["state"], "review_needed")
        (review,) = self.start()
        self.assertIn(flow.KEEP_LESSONS, review["arguments"]["task"])
        self.assertIn("Sync Lessons from docs/lessons.md", review["arguments"]["task"])
        self.approve(review, tree)
        self.start()
        self.start()
        self.assertEqual(git(self.origin, "show", "main:docs/lessons.md"), "# Lessons")
        self.assertEqual(flow.flow_lessons(self.workspace), {"count": 0, "latest": []})

    def test_a_pr_cannot_delete_the_lessons_file(self):
        self.bind()
        self.queue("Update docs", owns=("docs/",))
        (call,) = self.start()
        worker, token, tree = self.work(call, push=False)
        git(tree, "rm", "docs/lessons.md")
        git(tree, "commit", "-m", "Remove lessons")
        git(tree, "push", "-u", "origin", "HEAD")
        self.hub.open(7, f"t3/{worker}", ["docs/lessons.md"])
        self.assertIn("Never delete docs/lessons.md", self.worker("pr", worker, token, "--pr", "7", path=tree)["error"])
        self.hub.prs[7].update(files=["docs/archive.md"], renamedFrom=["docs/lessons.md"])
        self.assertIn("Never delete docs/lessons.md", self.worker("pr", worker, token, "--pr", "7", path=tree)["error"])

    def test_worker_unchanged_is_refused_while_the_branch_has_no_agents_md(self):
        (docs,) = self.to_docs()
        self.agents_md(False)
        worker, token = worker_command(docs)
        refused = self.worker("unchanged", worker, token, "--why", "The README already matches.")
        self.assertFalse(refused["ok"])
        self.assertIn("main has no AGENTS.md at its root: create it as docs.md says and open the PR", refused["error"])
        self.agents_md()
        ended = self.worker("unchanged", worker, token, "--why", "The README already matches.")
        self.assertEqual((ended["ok"], ended["state"]), (True, "unchanged"))

    def test_a_docs_task_an_earlier_version_queued_ends_unchanged_without_agents_md(self):
        (docs,) = self.to_docs()
        self.remove_from_main("AGENTS.md", "docs/lessons.md")

        def old_docs(state):
            task = state["tasks"][state["workers"][docs["worker"]]["task"]]
            task["owns"] = ["README.md", "CHANGELOG.md", "docs/"]
            task.pop("requiresLessons")
        self.edited_state(old_docs)
        worker, token = worker_command(docs)
        ended = self.worker("unchanged", worker, token, "--why", "The README already matches.")
        self.assertEqual((ended["ok"], ended["state"]), (True, "unchanged"), "it could not create a file outside its paths")

    def test_worker_unchanged_goes_on_when_git_cannot_tell_whether_agents_md_is_there(self):
        (docs,) = self.to_docs()
        self.agents_md(False)
        worker, token = worker_command(docs)
        real = flow.git

        def broken(cwd, *args, check=True):
            if args[0] == "ls-tree":
                return 128, "", "fatal: not a valid object name"
            return real(cwd, *args, check=check)
        with patch.object(flow, "git", broken):
            ended = self.worker("unchanged", worker, token, "--why", "The README already matches.")
        self.assertEqual((ended["ok"], ended["state"]), (True, "unchanged"))

    # The first AGENTS.md: a project without one gets a docs task that writes it before any plan starts.

    GUIDE_TELL = "The project has no AGENTS.md: the docs worker writes it first, and plans that have not started wait for it."

    def test_a_project_with_no_agents_md_gets_it_written_first_while_queued_plans_wait(self):
        self.agents_md(False)
        self.bind(devops=False, docs=True)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        (guide,) = self.start()
        self.assertIn(self.GUIDE_TELL, self.last_step["tell"])
        self.assertEqual([(t["task"], t["state"]) for t in self.status()["tasks"]], [("Write AGENTS.md", "implementing")])
        self.assertIn("AGENTS.md", self.stored()["plans"])
        brief = guide["arguments"]["task"]
        for words in ("docs.md", "Task: Write AGENTS.md.", "no pull request merged yet", "Paths you may change: AGENTS.md, docs/lessons.md."):
            self.assertIn(words, brief)
        self.queue("Fix the login typo")  # The user's first queue goes in while the guide task is open.
        self.assertEqual(self.start(), [], "the queued plan waits for AGENTS.md")
        self.assertEqual(self.start(), [], "and it is added once only")
        self.assertEqual([t["state"] for t in self.status()["tasks"]], ["implementing", "waiting"])
        worker, token, tree = self.work(guide, {"AGENTS.md": "# Agents\nRun the tests.\n\n## Shared engineering rules\n\n"
                                                             + SHARED_RULES})
        refused = self.worker("unchanged", worker, token, "--why", "Nothing to write.")
        self.assertFalse(refused["ok"], "the file is missing and the task owns it")
        self.hub.open(8, f"t3/{worker}", ["AGENTS.md"])
        sent = self.worker("pr", worker, token, "--pr", "8", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "approved"), "AGENTS.md alone needs no review")
        self.assertEqual(self.hub.posted, [(git(tree, "rev-parse", "HEAD"), "t3/review", "success")])
        self.assertEqual(self.start(), [], "confirmed, not merged yet: no reviewer")
        (implementer,) = self.start()
        self.assertIn("Fix the login typo", implementer["arguments"]["task"], "the queued plan starts once it merged")
        self.assertEqual(self.hub.merged, [8])
        self.assertIn("Plan AGENTS.md done: 1 merged.", self.last_step["tell"])
        self.assertEqual([(t["task"], t["state"]) for t in self.status()["tasks"]],
                         [("Write AGENTS.md", "merged"), ("Fix the login typo", "implementing")], "no second docs task")

    def test_the_task_that_writes_agents_md_merges_through_devops_like_any_other(self):
        self.agents_md(False)
        self.bind(docs=True)
        (guide,) = self.start()
        worker, token, tree = self.work(guide, {"AGENTS.md": "# Agents\n"})
        self.hub.open(8, f"t3/{worker}", ["AGENTS.md"])
        self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree)["ok"])
        (devops,) = self.start()  # No reviewer: AGENTS.md alone needs no review.
        self.assertIn("worker take", devops["arguments"]["task"])
        self.assertIn("plan AGENTS.md", devops["arguments"]["task"])

    def test_no_task_writes_agents_md_when_the_branch_has_it(self):
        self.bind(docs=True)
        self.assertEqual(self.start(), [])
        self.assertEqual((self.status()["tasks"], self.stored()["guide"]), ([], None), "the file is there")
        self.agents_md(False)
        self.assertEqual(self.start(), [], "checked once per binding")
        self.assertEqual(self.status()["tasks"], [])

    def test_with_docs_off_or_paused_nothing_is_checked_until_docs_are_on_and_it_is_active(self):
        self.agents_md(False)
        self.bind()
        self.assertEqual(self.start(), [])
        self.assertNotIn("guide", self.stored(), "docs are off")
        self.assertTrue(self.orchestrator("control", action="pause")["ok"])
        self.assertTrue(self.orchestrator("docs", on=True, authorization="Turn the docs worker on.")["ok"])
        self.assertEqual(self.start(), [])
        self.assertNotIn("guide", self.stored(), "paused")
        self.assertTrue(self.orchestrator("control", action="resume", authorization="Resume.")["ok"])
        self.start()
        self.assertIn(self.GUIDE_TELL, self.last_step["tell"])
        self.assertEqual([t["task"] for t in self.status()["tasks"]], ["Write AGENTS.md"])

    def test_when_git_cannot_tell_nothing_is_added_and_the_next_wake_asks_again(self):
        self.agents_md(False)
        self.bind(docs=True)
        real = flow.git

        def broken(cwd, *args, check=True):
            if args[0] == "ls-tree":
                return 128, "", "fatal: not a valid object name"
            return real(cwd, *args, check=check)
        with patch.object(flow, "git", broken):
            self.assertEqual(self.start(), [])
        self.assertNotIn("guide", self.stored())
        self.assertEqual(len(self.start()), 1)
        self.assertEqual([t["task"] for t in self.status()["tasks"]], ["Write AGENTS.md"])

    def test_queued_plans_go_on_once_the_task_that_writes_agents_md_is_blocked(self):
        self.agents_md(False)
        self.bind(docs=True)
        (guide,) = self.start()
        self.queue("Fix the login typo")
        self.assertEqual(self.start(), [])
        self.assertTrue(self.worker("stuck", *worker_command(guide), "--why", "Which commands are real?")["ok"])
        (implementer,) = self.start()
        self.assertIn("Fix the login typo", implementer["arguments"]["task"])

    def test_only_plans_not_started_wait_and_only_while_the_task_can_finish_without_the_user(self):
        self.bind()
        state = flow.new_state()
        state["plans"] = {"AGENTS.md": {"plan": "AGENTS.md", "owns": ["AGENTS.md"], "dependsOn": [], "status": "open",
                                        "started": True},
                          "M30": {"plan": "M30", "owns": ["src/"], "dependsOn": [], "status": "open", "started": False},
                          "M31": {"plan": "M31", "owns": ["lib/"], "dependsOn": [], "status": "open", "started": True}}
        guide = {"id": "t1", "plan": "AGENTS.md", "state": "implementing", "after": []}
        state["tasks"] = {"t1": guide, "t2": {"id": "t2", "plan": "M30", "state": "waiting", "after": []},
                          "t3": {"id": "t3", "plan": "M31", "state": "waiting", "after": []}}
        state["guide"] = "t1"
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            self.assertEqual([engine.unblocked(state, state["tasks"][t]) for t in ("t1", "t2", "t3")], [True, False, True])
            for change in ({"state": "blocked"}, {"state": "asking"}, {"state": "merged"}, {"state": "dropped"},
                           {"state": "waiting", "held": "2026-12-05T20:00:00+00:00"}):
                with self.subTest(change):
                    guide.update(state="implementing")
                    guide.pop("held", None)
                    guide.update(change)
                    self.assertTrue(engine.unblocked(state, state["tasks"]["t2"]))
        finally:
            engine.close()

    # Worker switches per project: lead and reviewer.

    def test_with_the_lead_off_queue_takes_several_tasks_and_new_specs_are_refused(self):
        self.bind()
        self.assertTrue(self.status()["lead"])
        self.assertNotIn("leadOn", self.stored(), "old bindings have no leadOn key and default to on")
        self.assertFalse(self.orchestrator("lead", on=False)["ok"], "it needs your own words")
        self.assertFalse(self.orchestrator("lead", on="no", authorization="Turn lead off.")["ok"])
        off = self.orchestrator("lead", on=False, authorization="Turn the lead off.")
        self.assertEqual((off["ok"], off["lead"]), (True, False))
        self.assertFalse(self.status()["lead"])
        refused = self.orchestrator("spec", plan="M31", request="Add billing.")
        self.assertFalse(refused["ok"])
        self.assertIn("queue the tasks yourself", refused["error"])
        queued = self.orchestrator("queue_set", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [
            {"task": "Task A", "brief": "Do A."}, {"task": "Task B", "brief": "Do B."}]}])
        self.assertTrue(queued["ok"], queued)
        edited = self.orchestrator("queue_edit", plan="M30", tasks=[
            {"task": "Task C", "brief": "Do C."}, {"task": "Task D", "brief": "Do D."}])
        self.assertTrue(edited["ok"], edited)
        on = self.orchestrator("lead", on=True, authorization="Turn the lead back on.")
        self.assertEqual((on["ok"], on["lead"]), (True, True))
        self.assertFalse(self.orchestrator("queue_edit", plan="M30", tasks=[
            {"task": "Task E", "brief": "Do E."}, {"task": "Task F", "brief": "Do F."}])["ok"], "one-task rule is back")

    def test_an_open_spec_carries_on_after_the_lead_turns_off(self):
        lead, ask = self.submitted_spec()
        self.assertTrue(self.orchestrator("lead", on=False, authorization="Turn the lead off.")["ok"])
        self.assertFalse(self.orchestrator("spec", plan="M32", request="Another plan.")["ok"])
        approved = self.orchestrator("answer", ask=ask["id"], answer="approve")
        self.assertEqual((approved["ok"], approved["state"]), (True, "approved"))
        self.assertIn("M31", self.status()["plans"])
        # Another open spec can still be dropped after the lead turns off.
        self.assertTrue(self.orchestrator("lead", on=True, authorization="Lead on.")["ok"])
        self.assertTrue(self.orchestrator("spec", plan="M32", request="Drop me.")["ok"])
        self.assertTrue(self.orchestrator("lead", on=False, authorization="Lead off.")["ok"])
        dropped = self.orchestrator("spec", plan="M32", drop=True)
        self.assertEqual((dropped["ok"], dropped["state"]), (True, "dropped"))

    def test_with_the_reviewer_off_prs_go_to_approved_without_review_and_confirmation_and_merge_stay(self):
        self.bind(devops=False, guarded=["db/"])
        self.assertTrue(self.status()["reviewer"])
        self.assertNotIn("reviewerOn", self.stored(), "old bindings have no reviewerOn key and default to on")
        self.assertFalse(self.orchestrator("reviewer", on=False)["ok"], "it needs your own words")
        off = self.orchestrator("reviewer", on=False, authorization="Turn the reviewer off.")
        self.assertEqual((off["ok"], off["reviewer"]), (True, False))
        self.assertFalse(self.status()["reviewer"])
        self.queue("Fix login", "Touch guarded", owns=("src/", "db/"))
        first, second = self.start()
        worker, token, tree = self.work(first, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{worker}", ["src/login.ts"])
        sent = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "approved"), sent)
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(self.hub.posted, [(head, "t3/review", "success")])
        self.green(head)
        # Guarded PR also skips review, then still stops at the confirmation rule.
        w2, tok2, tree2 = self.work(second, {"db/m.sql": "CREATE TABLE x(id INT);\n"})
        self.hub.open(8, f"t3/{w2}", ["db/m.sql"])
        sent2 = self.worker("pr", w2, tok2, "--pr", "8", path=tree2)
        self.assertEqual((sent2["ok"], sent2["state"]), (True, "approved"))
        self.assertEqual(self.start(), [], "no reviewer starts; PR 7 confirms and PR 8 asks about guarded")
        self.assertTrue(any("Fix login (M30)" in line and "reviewer is off" in line for line in self.last_step["tell"]),
                        self.last_step["tell"])
        self.assertEqual(len(self.last_step["ask"]), 1)
        self.assertIn("guarded files", self.last_step["ask"][0]["question"])
        self.start()  # Harness merges PR 7.
        self.assertEqual(self.hub.merged, [7])
        stored = self.stored()["tasks"]["t1"]
        self.assertEqual(stored.get("reviews") or [], [], "no review recorded")
        rec = self.db.parent / "record.sqlite3"
        self.assertEqual(record.counts(rec, "reviewer"), {})
        impl_counts = record.counts(rec, "implementer")["claude-opus-5-5"]["small"]
        self.assertEqual((impl_counts["merged"], impl_counts["rounds"], impl_counts["first_approved"]), (1, 0, 0))

    def test_reviewer_off_covers_review_needed_on_next_a_pipeline_fix_and_lets_a_reading_reviewer_finish(self):
        # 1. A reviewer already reading finishes and its verdict counts; the next round goes without review.
        call, review, tree = self.to_review()
        self.assertTrue(self.orchestrator("reviewer", on=False, authorization="Turn the reviewer off.")["ok"])
        head = git(tree, "rev-parse", "HEAD")
        verdict = self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON, "--sha", head)
        self.assertEqual((verdict["ok"], verdict["state"]), (True, "implementing"))
        (fix,) = self.start()
        self.assertEqual(fix["tool"], "t3_thread_send")
        (tree / "src" / "login.ts").write_text("export const name = 2;\n")
        (tree / "docs/lessons.md").write_text(LESSON_FILE)
        git(tree, "commit", "-am", "fix")
        git(tree, "push")
        self.hub.open(7, f"t3/{worker_command(call)[0]}", ["src/login.ts", "docs/lessons.md"])
        sent = self.worker("pr", *worker_command(call), "--pr", "7", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "approved"))
        # 2. Pipeline-fix PR when reviewer is off goes straight to approved.
        head2 = git(tree, "rev-parse", "HEAD")
        self.hub.checks_on[head2] = {"acceptance": "failure"}
        (devops,) = self.start()
        dw, dtok = worker_command(devops)
        self.assertEqual(self.worker("take", dw, dtok)["job"], "triage")
        self.assertTrue(self.worker("failed", dw, dtok, "--cause", "pipeline", "--detail", "CI broken")["ok"])
        dtree = self.work(devops, {".github/workflows/ci.yml": "name: ci\n"})[2]
        self.hub.open(9, f"t3/{dw}", [".github/workflows/ci.yml"])
        pipe = self.worker("pipeline", dw, dtok, "--pr", "9", path=dtree)
        self.assertEqual((pipe["ok"], pipe["state"]), (True, "approved"), pipe)
        self.assertEqual(self.hub.posted[-1], (git(dtree, "rev-parse", "HEAD"), "t3/review", "success"))

    def test_a_task_already_in_review_needed_skips_review_at_the_next_next_when_reviewer_is_off(self):
        self.bind(devops=False)
        self.queue("Fix login")
        (call,) = self.start()
        worker, token, tree = self.work(call, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{worker}", ["src/login.ts"])
        sent = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "review_needed"))
        self.assertTrue(self.orchestrator("reviewer", on=False, authorization="Turn reviewer off.")["ok"])
        head = git(tree, "rev-parse", "HEAD")
        self.green(head)
        self.assertEqual(self.start(), [], "no reviewer starts; task approves and confirms")
        self.assertEqual(self.hub.posted, [(head, "t3/review", "success")])
        self.assertTrue(any("Fix login (M30)" in line and "reviewer is off" in line for line in self.last_step["tell"]),
                        self.last_step["tell"])
        self.assertEqual(self.status()["tasks"][0]["state"], "confirmed")
        self.start()
        self.assertEqual(self.hub.merged, [7])

    # Skips: per-task reviewer and DevOps, per-plan docs.

    def test_skipping_the_reviewer_for_one_task_skips_it_alone_and_can_be_taken_back(self):
        self.bind(devops=False)
        self.queue("Fix login", "Add footer")
        first, second = self.start()
        self.assertFalse(self.orchestrator("skip", task="Fix login", role="reviewer", on=True)["ok"], "needs authorization")
        skipped = self.orchestrator("skip", task="Fix login", role="reviewer", on=True, authorization="Skip review for Fix login.")
        self.assertEqual((skipped["ok"], skipped["skips"]), (True, ["reviewer"]))
        self.assertEqual(self.status()["skips"], {"plans": {}, "tasks": {"t1": ["reviewer"]}})
        # Take it back and set it again.
        unskipped = self.orchestrator("skip", task="Fix login", role="reviewer", on=False, authorization="Review it after all.")
        self.assertEqual((unskipped["ok"], unskipped["skips"]), (True, []))
        self.assertEqual(self.status()["skips"], {"plans": {}, "tasks": {}})
        self.assertTrue(self.orchestrator("skip", task="Fix login", role="reviewer", on=True, authorization="Skip review.")["ok"])
        w1, tok1, tree1 = self.work(first, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{w1}", ["src/login.ts"])
        sent1 = self.worker("pr", w1, tok1, "--pr", "7", path=tree1)
        self.assertEqual((sent1["ok"], sent1["state"]), (True, "approved"))
        w2, tok2, tree2 = self.work(second, {"src/footer.ts": "export const f = 1;\n"})
        self.hub.open(8, f"t3/{w2}", ["src/footer.ts"])
        sent2 = self.worker("pr", w2, tok2, "--pr", "8", path=tree2)
        self.assertEqual((sent2["ok"], sent2["state"]), (True, "review_needed"), "the other task is still reviewed")
        (review,) = self.start()
        self.assertIn("Add footer", review["arguments"]["task"])
        self.assertTrue(any("Fix login (M30)" in line and "you chose to skip the reviewer for this task" in line
                            for line in self.last_step["tell"]), self.last_step["tell"])

    def test_skipping_the_reviewer_while_one_reads_counts_from_the_next_round(self):
        call, review, tree = self.to_review(devops=False)
        self.assertTrue(self.orchestrator("skip", task="Fix the login typo", role="reviewer", on=True,
                                          authorization="Skip reviewer from next round.")["ok"])
        head = git(tree, "rev-parse", "HEAD")
        verdict = self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON, "--sha", head)
        self.assertEqual((verdict["ok"], verdict["state"]), (True, "implementing"))
        (fix,) = self.start()
        self.assertEqual(fix["tool"], "t3_thread_send")
        (tree / "src" / "login.ts").write_text("export const name = 2;\n")
        (tree / "docs/lessons.md").write_text(LESSON_FILE)
        git(tree, "commit", "-am", "fix")
        git(tree, "push")
        self.hub.open(7, f"t3/{worker_command(call)[0]}", ["src/login.ts", "docs/lessons.md"])
        sent = self.worker("pr", *worker_command(call), "--pr", "7", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "approved"))

    def test_skipping_devops_for_one_task_lets_the_harness_merge_it_and_keeps_one_merge_at_a_time(self):
        self.bind()  # DevOps is ON for the plan.
        self.queue("Fix login", "Add footer")
        first, second = self.start()
        self.assertTrue(self.orchestrator("skip", task="Fix login", role="devops", on=True,
                                          authorization="Merge Fix login without DevOps.")["ok"])
        # Task 1 goes through review, CI fails -> goes to implementer (not DevOps!).
        w1, tok1, tree1 = self.work(first, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{w1}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w1, tok1, "--pr", "7", path=tree1)["ok"])
        (rev1,) = self.start()
        head1 = git(tree1, "rev-parse", "HEAD")
        self.hub.checks_on[head1] = {"acceptance": "failure"}
        self.approve(rev1, tree1)
        self.assertEqual(self.start(), [], "confirm sends CI failure back to implementer, not DevOps")
        (ci_fix,) = self.start()
        self.assertIn("CI failed on PR #7", ci_fix["arguments"]["message"])
        self.assertIn("If CI itself is broken", ci_fix["arguments"]["message"])
        # Fix CI, approve again -> harness waits for CI, watcher merge_wake covers it, and merges it.
        (tree1 / "src" / "login.ts").write_text("export const name = 2;\n")
        git(tree1, "commit", "-am", "fix ci")
        git(tree1, "push")
        self.hub.open(7, f"t3/{w1}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w1, tok1, "--pr", "7", path=tree1)["ok"])
        (rev2,) = self.start()
        head2 = git(tree1, "rev-parse", "HEAD")
        self.hub.checks_on[head2] = {"acceptance": "pending"}
        self.approve(rev2, tree1)
        self.assertEqual(self.start(), [], "confirmed, no DevOps called for skipped task")
        # Watcher's merge_wake wakes for confirmed skipped task.
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            self.assertTrue(engine.merge_wake(PROJECT)["send"], "merge_wake covers confirmed task with DevOps skipped")
        finally:
            engine.close()
        # Next puts task 1 into merging held by harness (waiting for CI).
        self.assertEqual(self.start(), [])
        self.assertEqual(self.status()["tasks"][0]["state"], "merging")
        # Refused to unskip DevOps once harness holds it in merging.
        self.assertFalse(self.orchestrator("skip", task="Fix login", role="devops", on=False,
                                           authorization="Use DevOps after all.")["ok"])
        # Meanwhile task 2 gets approved and confirmed, but DevOps does NOT start while harness is merging task 1.
        w2, tok2, tree2 = self.work(second, {"src/footer.ts": "export const f = 1;\n"})
        self.hub.open(8, f"t3/{w2}", ["src/footer.ts"])
        self.assertTrue(self.worker("pr", w2, tok2, "--pr", "8", path=tree2)["ok"])
        (rev3,) = self.start()
        head3 = git(tree2, "rev-parse", "HEAD")
        self.green(head3)
        self.approve(rev3, tree2)
        self.assertEqual(self.start(), [], "DevOps waits while harness holds task 1 in merging")
        # Watcher does not wake while CI is pending on task 1, then wakes when CI turns green.
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            self.assertFalse(engine.merge_wake(PROJECT)["send"])
            self.green(head2)
            self.assertTrue(engine.merge_wake(PROJECT)["send"])
        finally:
            engine.close()
        # Next merges task 1 via harness AND immediately starts DevOps for task 2!
        (devops,) = self.start()
        self.assertEqual(self.hub.merged, [7])
        self.assertIn("worker take", devops["arguments"]["task"])
        dw, dtok = worker_command(devops)
        taken = self.worker("take", dw, dtok)
        self.assertEqual((taken["ok"], taken["task"]), (True, "t2"))
        # Refused to skip DevOps once DevOps holds task 2 in merging.
        refused = self.orchestrator("skip", task="Add footer", role="devops", on=True, authorization="Skip DevOps.")
        self.assertFalse(refused["ok"])
        self.assertIn("merging", refused["error"])

    def test_devops_worker_take_never_gets_a_task_with_devops_skipped(self):
        self.bind()
        self.queue("Fix login", "Add footer")
        first, second = self.start()
        # Task 2 goes through DevOps so a DevOps worker exists for M30.
        w2, tok2, tree2 = self.work(second, {"src/footer.ts": "export const f = 1;\n"})
        self.hub.open(8, f"t3/{w2}", ["src/footer.ts"])
        self.assertTrue(self.worker("pr", w2, tok2, "--pr", "8", path=tree2)["ok"])
        (rev2,) = self.start()
        head2 = git(tree2, "rev-parse", "HEAD")
        self.green(head2)
        self.approve(rev2, tree2)
        (devops,) = self.start()
        dw, dtok = worker_command(devops)
        self.assertEqual(self.worker("take", dw, dtok)["task"], "t2")
        self.assertTrue(self.worker("update", dw, dtok)["ok"])
        self.assertTrue(self.worker("merge", dw, dtok)["ok"])
        self.end(devops)
        # Task 1 skips DevOps and becomes confirmed; worker take must NOT return it.
        self.assertTrue(self.orchestrator("skip", task="Fix login", role="devops", on=True,
                                          authorization="Skip DevOps for Fix login.")["ok"])
        w1, tok1, tree1 = self.work(first, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{w1}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w1, tok1, "--pr", "7", path=tree1)["ok"])
        (rev1,) = self.start()
        head1 = git(tree1, "rev-parse", "HEAD")
        self.hub.checks_on[head1] = {"acceptance": "pending"}
        self.approve(rev1, tree1)
        self.assertEqual(self.start(), [], "t1 is confirmed; DevOps is not woken for it")
        self.assertIsNone(self.worker("take", dw, dtok)["job"], "DevOps worker take never receives a DevOps-skipped task")

    def test_skipping_docs_for_a_plan_prevents_its_docs_task_and_refuses_once_started(self):
        self.bind(devops=False, docs=True)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="CI off.")["ok"])
        self.queue("Fix login")
        (call,) = self.start()
        skipped = self.orchestrator("skip", plan="M30", role="docs", on=True, authorization="Skip docs for M30.")
        self.assertEqual((skipped["ok"], skipped["skipDocs"]), (True, True))
        self.assertEqual(self.status()["skips"], {"plans": {"M30": ["docs"]}, "tasks": {}})
        # Take it back, then skip again.
        self.assertTrue(self.orchestrator("skip", plan="M30", role="docs", on=False, authorization="Keep docs.")["ok"])
        self.assertEqual(self.status()["skips"], {"plans": {}, "tasks": {}})
        self.assertTrue(self.orchestrator("skip", plan="M30", role="docs", on=True, authorization="Skip docs.")["ok"])
        w, tok, tree = self.work(call, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{w}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w, tok, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.approve(review, tree)
        self.start()
        self.start()
        self.assertEqual(self.hub.merged, [7])
        self.assertEqual(self.status()["plans"]["M30"], "done")
        self.assertEqual(len(self.status()["tasks"]), 1, "no docs task was queued")
        # Refused once plan is done.
        self.assertFalse(self.orchestrator("skip", plan="M30", role="docs", on=False, authorization="Undo.")["ok"])

    def test_skipping_docs_for_a_plan_is_refused_once_its_docs_task_has_started(self):
        (docs,) = self.to_docs()
        refused = self.orchestrator("skip", plan="M30", role="docs", on=True, authorization="Skip docs.")
        self.assertFalse(refused["ok"])
        self.assertIn("started", refused["error"])

    # Per-task picks, family warnings, pair-model takeover, and pair efforts.

    def test_per_task_pick_follows_task_then_project_then_default_and_refuses_other_roles(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(picks={"implementer": {"model": "claude-sonnet-5-5", "effort": "medium"}})
        self.queue("Task A", "Task B")
        say = {"authorization": "Per-task models."}
        self.assertFalse(self.orchestrator("pick", task="Task A", role="devops", model="claude-opus-5-5", **say)["ok"])
        self.assertFalse(self.orchestrator("pick", task="Task A", role="lead", model="claude-opus-5-5", **say)["ok"])
        self.assertFalse(self.orchestrator("pick", task="Task A", role="docs", model="claude-opus-5-5", **say)["ok"])
        picked = self.orchestrator("pick", task="Task A", role="implementer", model="gpt-6.2-sol", effort="high", **say)
        self.assertEqual((picked["ok"], picked["model"], picked["modelSource"], picked["effort"], picked["effortSource"]),
                         (True, "gpt-6.2-sol", "task", "high", "task"), picked)
        # Task B only overrides effort; its model still comes from the project pick.
        picked_b = self.orchestrator("pick", task="Task B", role="implementer", effort="low", **say)
        self.assertEqual((picked_b["ok"], picked_b["model"], picked_b["modelSource"], picked_b["effort"], picked_b["effortSource"]),
                         (True, "claude-sonnet-5-5", "pick", "low", "task"), picked_b)
        call_a, call_b = self.start()
        self.assertEqual(call_a["arguments"]["target"], {"providerInstanceId": "codex", "model": "gpt-6.2-sol",
                                                         "options": {"reasoningEffort": "high", "serviceTier": "default"}})
        self.assertEqual(call_b["arguments"]["target"], {"providerInstanceId": "claudeAgent", "model": "claude-sonnet-5-5",
                                                         "options": {"effort": "low"}})
        # Clearing task A's model and effort with "default" falls back to project pick.
        cleared = self.orchestrator("pick", task="Task A", role="implementer", model="default", effort="default", **say)
        self.assertEqual((cleared["ok"], cleared["model"], cleared["modelSource"], cleared["effort"], cleared["effortSource"]),
                         (True, "claude-sonnet-5-5", "pick", "medium", "pick"))

    def test_a_docs_task_refuses_an_implementer_pick_and_accepts_a_reviewer_pick(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        (docs,) = self.to_docs()
        say = {"authorization": "Docs picks."}
        refused = self.orchestrator("pick", task="Update the docs of M30", role="implementer", model="claude-opus-5-5", **say)
        self.assertFalse(refused["ok"])
        self.assertIn("docs worker", refused["error"])
        ok = self.orchestrator("pick", task="Update the docs of M30", role="reviewer", model="gemini-4-neon", effort="high", **say)
        self.assertEqual((ok["ok"], ok["model"], ok["effort"]), (True, "gemini-4-neon", "high"), ok)
        worker, token, tree = self.work(docs, {"README.md": "# App\nUpdated.\n"})
        self.hub.open(8, f"t3/{worker}", ["README.md"])
        self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree)["ok"])
        (review,) = self.start()
        self.assertEqual(review["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                         "options": {"thought_level": "high"}})

    def test_a_task_pick_at_its_limit_uses_a_stand_in_and_returns_after_reset(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"codex": SPENT})
        self.bind()
        self.queue("Task A", "Task B")
        say = {"authorization": "Use Sol."}
        self.assertTrue(self.orchestrator("pick", task="Task A", role="implementer", model="gpt-6.2-sol", **say)["ok"])
        self.assertTrue(self.orchestrator("pick", task="Task B", role="implementer", model="gpt-6.2-sol", **say)["ok"])
        self.jev_answer = {"implementer": "gemini-4-neon"}
        call_a, call_b = self.start()
        self.assertEqual(call_a["arguments"]["target"]["model"], "gemini-4-neon")
        self.assertTrue(any("a stand-in for gpt-6.2-sol" in line for line in self.last_done["tell"]), self.last_done["tell"])
        # After reset, a new worker for Task A goes back to its picked model.
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.assertTrue(self.orchestrator("restart", task="Task A", authorization="Restart after reset.")["ok"])
        cancel, fresh = self.start()
        self.assertEqual((cancel["tool"], fresh["arguments"]["target"]["model"]), ("task_cancel", "gpt-6.2-sol"))

    def test_pick_warns_when_reviewer_is_same_family_as_implementer_and_replaces_at_review(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        # Project-level pick with no tasks yet warns about family match with default reviewer Astra.
        proj_warn = self.orchestrator("pick", role="implementer", model="gpt-6.2-astra", authorization="Use Astra.")
        self.assertTrue(proj_warn["ok"])
        self.assertTrue(any("gpt-6.2-astra" in w and "gemini-4-neon" in w for w in proj_warn["warn"]), proj_warn["warn"])
        self.assertTrue(self.orchestrator("pick", role="implementer", model="default", authorization="Back to pair.")["ok"])
        # Per-task reviewer pick of same family as task's started implementer warns and runs another family.
        self.queue("Fix login")
        (impl,) = self.start()  # Opus (Anthropic)
        self.assertEqual(impl["arguments"]["target"]["model"], "claude-opus-5-5")
        warned = self.orchestrator("pick", task="Fix login", role="reviewer", model="claude-sonnet-5-5",
                                   authorization="Sonnet reviews Fix login.")
        self.assertTrue(warned["ok"])
        self.assertTrue(any("Fix login (M30)" in w and "claude-sonnet-5-5" in w and "gemini-4-neon" in w
                            for w in warned["warn"]), warned["warn"])
        w, tok, tree = self.work(impl, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{w}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w, tok, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.assertEqual(review["arguments"]["target"]["model"], "gemini-4-neon",
                         "best-scored reviewer of another family replaces task's same-family reviewer")

    def test_a_task_with_a_pair_model_pick_keeps_pair_takeover_while_other_task_picks_block(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        # Task picks Opus (one of PAIR), even while project has a different pick -> Neon takes over after 3 rounds!
        self.bind(picks={"implementer": "gpt-6.2-sol"})
        self.queue("Pair task", "Other task")
        self.assertTrue(self.orchestrator("pick", task="Pair task", role="implementer", model="claude-opus-5-5",
                                          authorization="Opus for Pair task.")["ok"])
        self.assertTrue(self.orchestrator("pick", task="Other task", role="implementer", model="gpt-6.2-sol",
                                          authorization="Sol for Other task.")["ok"])
        call_pair, call_other = self.start()
        self.assertEqual(call_pair["arguments"]["target"]["model"], "claude-opus-5-5")
        self.assertEqual(call_other["arguments"]["target"]["model"], "gpt-6.2-sol")
        # Drive Pair task through 3 change requests.
        w1, tok1, tree1 = self.work(call_pair, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{w1}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w1, tok1, "--pr", "7", path=tree1)["ok"])
        (rev,) = self.start()
        for r in range(1, 4):
            self.assertTrue(self.worker("review", *worker_command(rev), "--verdict", "changes", "--lesson", LESSON,
                                        "--sha", git(tree1, "rev-parse", "HEAD"))["ok"])
            if r < 3:
                (fix,) = self.start()
                self.assertEqual(fix["tool"], "t3_thread_send")
                (tree1 / "src" / "login.ts").write_text(f"export const name = {r + 1};\n")
                (tree1 / "docs/lessons.md").write_text(LESSON_FILE)
                git(tree1, "commit", "-am", f"r{r}")
                git(tree1, "push")
                self.hub.open(7, f"t3/{w1}", ["src/login.ts"])
                self.assertTrue(self.worker("pr", w1, tok1, "--pr", "7", path=tree1)["ok"])
                (rev,) = self.start()
        cancel, takeover = self.start()
        self.assertEqual((cancel["tool"], takeover["arguments"]["target"]["model"]), ("task_cancel", "gemini-4-neon"),
                         "other of PAIR takes over when task's own chosen model is in PAIR")
        # Drive Other task (task pick outside PAIR) through 3 change requests -> blocked.
        w2, tok2, tree2 = self.work(call_other, {"src/footer.ts": "export const f = 1;\n"})
        self.hub.open(8, f"t3/{w2}", ["src/footer.ts"])
        self.assertTrue(self.worker("pr", w2, tok2, "--pr", "8", path=tree2)["ok"])
        (rev2,) = self.start()
        for r in range(1, 4):
            self.assertTrue(self.worker("review", *worker_command(rev2), "--verdict", "changes", "--lesson", LESSON,
                                        "--sha", git(tree2, "rev-parse", "HEAD"))["ok"])
            if r < 3:
                (fix,) = self.start()
                (tree2 / "src" / "footer.ts").write_text(f"export const f = {r + 1};\n")
                (tree2 / "docs/lessons.md").write_text(LESSON_FILE)
                git(tree2, "commit", "-am", f"r{r}")
                git(tree2, "push")
                self.hub.open(8, f"t3/{w2}", ["src/footer.ts"])
                self.assertTrue(self.worker("pr", w2, tok2, "--pr", "8", path=tree2)["ok"])
                (rev2,) = self.start()
        self.assertEqual(self.start(), [])
        self.assertEqual(self.status()["tasks"][1]["state"], "blocked")

    def test_effort_per_model_of_the_pair_applies_to_turns_takeover_status_and_start_lines(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        say = {"authorization": "Set pair efforts."}
        # Refuses non-implementer, non-pair model, and an effort T3 does not offer for Neon (max).
        self.assertFalse(self.orchestrator("pick", role="reviewer", efforts={"claude-opus-5-5": "high"}, **say)["ok"])
        self.assertFalse(self.orchestrator("pick", role="implementer", efforts={"gpt-6.2-astra": "high"}, **say)["ok"])
        self.assertFalse(self.orchestrator("pick", role="implementer", efforts={"gemini-4-neon": "max"}, **say)["ok"])
        # Set Neon to high; Opus has no own effort so it uses the implementer's role effort (xhigh).
        picked = self.orchestrator("pick", role="implementer", efforts={"gemini-4-neon": "high"}, **say)
        self.assertTrue(picked["ok"], picked)
        self.assertEqual(self.status()["models"]["implementer"]["efforts"],
                         {"claude-opus-5-5": "xhigh", "gemini-4-neon": "high"})
        # Also set Opus to ultrathink (Claude offers it).
        self.assertTrue(self.orchestrator("pick", role="implementer",
                                          efforts={"claude-opus-5-5": "ultrathink", "gemini-4-neon": "high"}, **say)["ok"])
        self.assertEqual(self.status()["models"]["implementer"]["efforts"],
                         {"claude-opus-5-5": "ultrathink", "gemini-4-neon": "high"})
        self.queue("Task A", "Task B")
        opus, neon = self.start()
        self.assertEqual(opus["arguments"]["target"], {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5",
                                                       "options": {"effort": "ultrathink"}})
        self.assertEqual(neon["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                       "options": {"thought_level": "high"}})
        self.assertEqual(self.last_done["tell"], [
            "Implementer for Task A (M30) started on claude-opus-5-5 at ultrathink (taking turns with gemini-4-neon).",
            "Implementer for Task B (M30) started on gemini-4-neon at high (taking turns with claude-opus-5-5)."])
        # When Neon takes Task A over after 3 change requests, Neon runs at its own model's effort (high).
        w, tok, tree = self.work(opus, {"src/login.ts": "export const name = 1;\n"})
        self.hub.open(7, f"t3/{w}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w, tok, "--pr", "7", path=tree)["ok"])
        (rev,) = self.start()
        for r in range(1, 4):
            self.assertTrue(self.worker("review", *worker_command(rev), "--verdict", "changes", "--lesson", LESSON,
                                        "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
            if r < 3:
                (fix,) = self.start()
                (tree / "src" / "login.ts").write_text(f"export const name = {r + 1};\n")
                (tree / "docs/lessons.md").write_text(LESSON_FILE)
                git(tree, "commit", "-am", f"r{r}")
                git(tree, "push")
                self.hub.open(7, f"t3/{w}", ["src/login.ts"])
                self.assertTrue(self.worker("pr", w, tok, "--pr", "7", path=tree)["ok"])
                (rev,) = self.start()
        cancel, takeover = self.start()
        self.assertEqual(takeover["arguments"]["target"], {"providerInstanceId": "antigravity", "model": "gemini-4-neon",
                                                           "options": {"thought_level": "high"}})
        self.assertTrue(any("started on gemini-4-neon at high" in line for line in self.last_done["tell"]),
                        self.last_done["tell"])
        # Clearing both pair efforts with "default" returns to default status shape.
        self.assertTrue(self.orchestrator("pick", role="implementer",
                                          efforts={"claude-opus-5-5": "default", "gemini-4-neon": "default"}, **say)["ok"])
        self.assertEqual(self.status()["models"]["implementer"],
                         {"models": list(flow.PAIR), "modelSource": "default", "effort": "xhigh", "effortSource": "default"})

    # Several implementer models of the user's own.

    CREW = ["gpt-6.2-astra", "claude-opus-5-5", "gemini-4-neon"]

    def crew(self, *models, **fields):
        picked = self.orchestrator("pick", role="implementer", models=list(models), authorization="Use these.", **fields)
        self.assertTrue(picked["ok"], picked)
        return picked

    def test_the_users_several_implementer_models_take_turns_and_clearing_them_brings_the_pair_back(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.crew(*self.CREW, "gpt-6.2-astra", efforts={"gemini-4-neon": "low"})
        self.assertEqual(self.status()["models"]["implementer"], {
            "models": self.CREW, "modelSource": "pick", "effort": "xhigh", "effortSource": "default",
            "efforts": {"gpt-6.2-astra": "xhigh", "claude-opus-5-5": "xhigh", "gemini-4-neon": "low"}})
        self.queue("Task A", "Task B", "Task C", "Task D")
        calls = self.start()
        self.assertEqual([c["arguments"]["target"]["model"] for c in calls], [*self.CREW, "gpt-6.2-astra"])
        self.assertEqual(calls[2]["arguments"]["target"]["options"], {"thought_level": "low"})
        self.assertIn("Implementer for Task A (M30) started on gpt-6.2-astra at xhigh (taking turns with 2 other models).",
                      self.last_done["tell"])
        # Neon no longer takes turns, so it keeps no effort of its own.
        self.crew("gpt-6.2-astra", "claude-opus-5-5")
        self.assertNotIn("efforts", self.status()["models"]["implementer"])
        self.assertTrue(self.orchestrator("pick", role="implementer", model="default", authorization="Back.")["ok"])
        self.assertEqual(self.status()["models"]["implementer"],
                         {"models": list(flow.PAIR), "modelSource": "default", "effort": "xhigh", "effortSource": "default"})

    def test_several_models_are_only_for_the_projects_implementer_and_one_alone_is_its_model(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(picks={"implementer": {"models": self.CREW}})
        self.assertEqual(self.status()["models"]["implementer"]["models"], self.CREW)
        self.queue("Task A")
        say = {"authorization": "Use these."}
        for fields in ({"role": "reviewer", "models": self.CREW}, {"role": "orchestrator", "models": self.CREW},
                       {"role": "implementer", "models": self.CREW, "task": "Task A"},
                       {"role": "implementer", "models": []}, {"role": "implementer", "models": ["gpt-6.2-astra", "no-such"]},
                       {"role": "implementer", "models": self.CREW, "model": "gpt-6.2-astra"},
                       {"role": "implementer", "efforts": {"gpt-6.2-sol": "high"}}):
            self.assertFalse(self.orchestrator("pick", **fields, **say)["ok"], fields)
        self.crew("gpt-6.2-astra")
        self.assertEqual(self.status()["models"]["implementer"],
                         {"model": "gpt-6.2-astra", "modelSource": "pick", "effort": "xhigh", "effortSource": "default"})

    def test_chosen_models_at_their_limits_leave_tasks_to_the_rest_and_with_none_left_a_task_waits(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"codex": SPENT})
        self.bind()
        self.crew("gpt-6.2-astra", "gemini-4-neon")
        self.queue("Task A", "Task B")
        self.assertEqual([c["arguments"]["target"]["model"] for c in self.start()], ["gemini-4-neon"] * 2)
        self.t3_caches(antigravity=ANTIGRAVITY_LIST, usage={"codex": SPENT, "antigravity": SPENT})
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Task C", "brief": "Add it."}])["ok"])
        self.assertEqual(self.start(), [], "Opus has capacity, but it is not one of the user's models")
        self.assertTrue(any(line.startswith("Task C (M30) waits until") for line in self.last_step["tell"]))

    def test_a_chosen_model_with_no_subscription_route_runs_paid_and_an_unapproved_one_where_it_was_picked(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.crew("google/gemini-4-carbon", "gpt-6.1-sol", "anthropic/claude-sonnet-4", "claude-opus-5-5")
        self.queue("Task A", "Task B", "Task C", "Task D")
        calls = self.start()
        self.assertEqual([(c["arguments"]["target"]["providerInstanceId"], c["arguments"]["target"]["model"]) for c in calls],
                         [("acpRegistry_goose", "google/gemini-4-carbon"), ("codex", "gpt-6.1-sol"),
                          ("acpRegistry_goose", "anthropic/claude-sonnet-4"), ("claudeAgent", "claude-opus-5-5")])
        paid = [line for line in self.last_done["tell"] if "OpenRouter" in line]
        self.assertEqual(len(paid), 2, self.last_done["tell"])
        self.assertFalse([line for line in paid if "at their limits" in line], "the user chose them; no limit did")
        self.assertEqual(self.crew("gpt-6.1-sol", "google/gemini-4-carbon", "anthropic/claude-sonnet-4",
                                   "claude-opus-5-5")["restarting"], [], "each worker is still on one of them")
        restarting = self.crew("gpt-6.1-sol", "claude-opus-5-5")["restarting"]
        self.assertEqual({r["oldModel"] for r in restarting}, {"google/gemini-4-carbon", "anthropic/claude-sonnet-4"})
        self.assertLessEqual({r["newModel"] for r in restarting}, {"gpt-6.1-sol", "claude-opus-5-5"})

    def test_after_three_review_rounds_another_of_the_chosen_models_that_can_start_takes_over(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.taken_over({"antigravity": ANTIGRAVITY_LIST[:1], "usage": {"claudeAgent": SPENT}}, "gpt-6.2-astra",
                        "gemini-4-neon", picks={"implementer": {"models": self.CREW}})

    # Quiet minutes.

    def test_quiet_changes_quiet_minutes_within_bounds_for_the_watchers_next_pass(self):
        self.bind()
        self.assertEqual(self.status()["quietMinutes"], flow.QUIET_MINUTES)
        self.assertFalse(self.orchestrator("quiet", minutes=45)["ok"], "needs authorization")
        for bad in (0, -5, 1.5, True, "45", None):
            self.assertFalse(self.orchestrator("quiet", minutes=bad, authorization="Set quiet minutes.")["ok"], repr(bad))
        changed = self.orchestrator("quiet", minutes=45, authorization="Wait 45 minutes before replacing quiet workers.")
        self.assertEqual((changed["ok"], changed["quietMinutes"]), (True, 45))
        self.assertEqual(self.status()["quietMinutes"], 45)
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            (_, config, _), = engine.projects()
            self.assertEqual(config["quietMinutes"], 45)
            self.assertNotIn("models", config, "stored config stays clean without runtime-only keys")
        finally:
            engine.close()

    # Dashboard entry, settings snapshot, and uncapped model catalog.

    def test_dashboard_runs_all_setting_ops_without_authorization_audits_and_tells_once(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(docs=True)
        self.queue("Fix login")
        self.start()
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            # Disallowed operations are refused.
            for bad_op in ("queue_set", "next", "spec", "restart", "setup_github", "init", "answer"):
                with self.assertRaises(flow.Refused, msg=bad_op):
                    engine.dashboard(PROJECT, {"op": bad_op})
            # Single-op call: pause -> wake False; resume -> wake True; stop -> wake False and cancels no workers.
            paused = engine.dashboard(PROJECT, {"op": "control", "action": "pause"})
            self.assertEqual((paused["control"], paused["wake"]), ("paused", False))
            resumed = engine.dashboard(PROJECT, {"op": "control", "action": "resume"})
            self.assertEqual((resumed["control"], resumed["wake"]), ("active", True))
            activated = engine.dashboard(PROJECT, {"op": "control", "action": "activate"})
            self.assertEqual((activated["control"], activated["wake"]), ("active", True))
            # Batch of all remaining setting ops plus one refused op in the middle.
            batch = engine.dashboard(PROJECT, {"changes": [
                {"op": "lead", "on": False},
                {"op": "reviewer", "on": False},
                {"op": "devops", "on": False},
                {"op": "docs", "on": False, "paths": ["README.md"]},
                {"op": "ci", "on": False},
                {"op": "guarded", "paths": ["db/"]},
                {"op": "quiet", "minutes": 45},
                {"op": "skip", "task": "Fix login", "role": "reviewer", "on": True},
                {"op": "skip", "plan": "M30", "role": "docs", "on": True},
                {"op": "pick", "role": "implementer", "efforts": {"gemini-4-neon": "high"}},
                {"op": "queue_set", "plans": []},  # Refused: must not undo earlier or later changes.
                {"op": "pick", "task": "Fix login", "role": "reviewer", "model": "gemini-4-neon"},
            ]})
            self.assertFalse(batch["wake"])
            oks = [r["ok"] for r in batch["results"]]
            self.assertEqual(oks, [True] * 10 + [False, True])
            self.assertIn("cannot run queue_set", batch["results"][10]["error"])
            # Audit rows record dashboard:<op>.
            audit_ops = [row[0] for row in engine.db.execute(
                "SELECT operation FROM audit WHERE project=? AND operation LIKE 'dashboard:%' ORDER BY id", (PROJECT,))]
            self.assertEqual(audit_ops, [
                "dashboard:control", "dashboard:control", "dashboard:control",
                "dashboard:lead", "dashboard:reviewer", "dashboard:devops", "dashboard:docs",
                "dashboard:ci", "dashboard:guarded", "dashboard:quiet", "dashboard:skip",
                "dashboard:skip", "dashboard:pick", "dashboard:pick"])
            # Stop cancels the running worker and reports wake=True with the count.
            stopped = engine.dashboard(PROJECT, {"op": "control", "action": "stop"})
            self.assertEqual((stopped["control"], stopped["cancelled"], stopped["wake"]), ("stopped", 1, True))
        finally:
            engine.close()
        # Next delivers every "From the dashboard:" line once, and not again on the following next.
        step = self.orchestrator("next")
        self.assertTrue(step["ok"])
        dash_lines = [line for line in step["tell"] if line.startswith("From the dashboard:")]
        self.assertEqual(len(dash_lines), 15, dash_lines)
        self.assertEqual([c["tool"] for c in step["calls"]], ["task_cancel"], "stop cancels the running worker")
        again = self.orchestrator("next")
        self.assertEqual([line for line in again["tell"] if line.startswith("From the dashboard:")], [])

    def test_dashboard_dry_run_returns_results_warnings_and_errors_without_saving(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fix login")
        self.start()  # Opus (Anthropic)
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            before_version = self.stored()["version"]
            before_protection = list(self.hub.protection)
            before_audit = engine.db.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
            dry = engine.dashboard(PROJECT, {"dryRun": True, "changes": [
                {"op": "pick", "task": "Fix login", "role": "reviewer", "model": "claude-sonnet-5-5"},
                {"op": "quiet", "minutes": 0},  # Invalid
                {"op": "ci", "on": False},  # Must not mutate GitHub in dryRun
                {"op": "control", "action": "resume"},
            ]})
            self.assertTrue(dry["wake"])
            self.assertEqual([r["ok"] for r in dry["results"]], [True, False, True, True])
            self.assertTrue(any("claude-sonnet-5-5" in w and "gemini-4-neon" in w for w in dry["results"][0]["warn"]),
                            dry["results"][0])
            self.assertIn("quietMinutes", dry["results"][1]["error"])
            self.assertEqual(self.stored()["version"], before_version, "dryRun saves nothing")
            self.assertEqual(self.hub.protection, before_protection, "dryRun does not touch GitHub")
            self.assertEqual(engine.db.execute("SELECT COUNT(*) FROM audit").fetchone()[0], before_audit)
            self.assertEqual(self.stored()["tell"], [])
        finally:
            engine.close()

    def test_settings_returns_full_read_only_snapshot_including_old_bindings(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind(checks=[{"name": "tests", "argv": ["pytest"], "cwd": ".", "timeoutSeconds": 120}],
                  docs=["README.md", "site/"], guarded=["db/"], quietMinutes=25)
        self.queue("Fix login")
        self.start()
        self.assertTrue(self.orchestrator("pick", role="implementer", efforts={"gemini-4-neon": "high"},
                                          authorization="Neon high.")["ok"])
        self.assertTrue(self.orchestrator("pick", task="Fix login", role="reviewer", model="gemini-4-neon", effort="medium",
                                          authorization="Neon reviews Fix login.")["ok"])
        self.assertTrue(self.orchestrator("skip", task="Fix login", role="devops", on=True, authorization="Skip DevOps.")["ok"])
        # Simulate an old binding missing leadOn / reviewerOn.
        self.edited_state(lambda s: [s.pop("leadOn", None), s.pop("reviewerOn", None)])
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            before_version = self.stored()["version"]
            snap = engine.settings(PROJECT)
            self.assertEqual(self.stored()["version"], before_version, "settings is read-only")
            self.assertEqual(snap["control"], "active")
            self.assertEqual(snap["workingWorkers"], 1)
            self.assertEqual(snap["fixed"]["repo"], REPO)
            self.assertEqual(snap["fixed"]["branch"], "main")
            self.assertEqual(snap["fixed"]["requiredChecks"], ["acceptance"])
            self.assertEqual(snap["fixed"]["checks"][0]["name"], "tests")
            self.assertEqual(snap["switches"], {"lead": True, "reviewer": True, "devops": True, "docs": True, "ci": True,
                                            "jevEffort": False, "decide": True})
            self.assertEqual(snap["docsPaths"], ["README.md", "site/", "AGENTS.md", "docs/lessons.md"])
            self.assertEqual(snap["guarded"], ["db/"])
            self.assertEqual(snap["quietMinutes"], 25)
            self.assertEqual(snap["models"]["implementer"]["pair"]["claude-opus-5-5"],
                             {"effort": "xhigh", "effortSource": "default", "ownEffort": False})
            self.assertEqual(snap["models"]["implementer"]["pair"]["gemini-4-neon"],
                             {"effort": "high", "effortSource": "pick", "ownEffort": True})
            self.assertEqual(snap["plans"], [{"name": "M30", "status": "open", "devops": True, "docs": True,
                                              "skipDocs": False, "canChangeDocs": True}])
            (task,) = snap["tasks"]
            self.assertEqual((task["id"], task["name"], task["plan"], task["state"], task["kind"]),
                             ("t1", "Fix login", "M30", "implementing", "task"))
            self.assertIsNone(task["pr"])
            self.assertEqual(task["worker"]["role"], "implementer")
            self.assertIn(task["worker"]["model"], flow.PAIR)
            self.assertTrue(task["worker"]["effort"])
            self.assertEqual(task["waitingOn"], [])
            self.assertEqual(task["skips"], ["devops"])
            self.assertEqual(task["picks"], {"reviewer": {"model": "gemini-4-neon", "effort": "medium"}})
            self.assertEqual(task["canChange"], {"skipReviewer": True, "skipDevops": True,
                                                 "implementer": True, "reviewer": True})
        finally:
            engine.close()

    def test_settings_reports_active_worker_pr_and_waiting_dependencies(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.assertTrue(self.orchestrator("queue_set", noSpec="Direct test plan.", plans=[
            {"plan": "M30", "owns": ["src/"], "tasks": [
                {"task": "Core API", "brief": "Build API."},
                {"task": "UI wiring", "brief": "Call API.", "after": ["Core API"]},
            ]},
            {"plan": "M31", "owns": ["web/"], "dependsOn": ["M30"], "tasks": [
                {"task": "Polish", "brief": "Polish UI."},
            ]},
        ])["ok"])
        (impl,) = self.start()
        ws, toks, trees = self.implement(impl, "export const api = 1;\n", 42)
        self.assertTrue(self.worker("pr", ws, toks, "--pr", "42", path=trees)["ok"])
        self.end(impl)
        (rev,) = self.start()
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            snap = engine.settings(PROJECT)
            by_name = {t["name"]: t for t in snap["tasks"]}
            self.assertEqual(by_name["Core API"]["state"], "reviewing")
            self.assertEqual(by_name["Core API"]["pr"], 42)
            self.assertEqual(by_name["Core API"]["worker"]["role"], "reviewer")
            self.assertEqual(by_name["Core API"]["waitingOn"], [])
            self.assertEqual(by_name["UI wiring"]["state"], "waiting")
            self.assertIsNone(by_name["UI wiring"]["worker"])
            self.assertEqual(by_name["UI wiring"]["waitingOn"], ["Core API"])
            self.assertEqual(by_name["Polish"]["state"], "waiting")
            self.assertIsNone(by_name["Polish"]["worker"])
            self.assertEqual(by_name["Polish"]["waitingOn"], ["M30"])
        finally:
            engine.close()
        self.green(git(trees, "rev-parse", "HEAD"))
        self.approve(rev, trees)
        self.end(rev)
        (dev,) = self.start()
        self.assertEqual(self.worker("take", *worker_command(dev))["job"], "merge")
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            by_name = {t["name"]: t for t in engine.settings(PROJECT)["tasks"]}
            self.assertEqual(by_name["Core API"]["state"], "merging")
            self.assertEqual(by_name["Core API"]["worker"]["role"], "devops")
        finally:
            engine.close()
        self.assertTrue(self.worker("merge", *worker_command(dev))["ok"])
        self.end(dev)
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            by_name = {t["name"]: t for t in engine.settings(PROJECT)["tasks"]}
            self.assertEqual(by_name["Core API"]["state"], "merged")
            self.assertIsNone(by_name["Core API"]["worker"])
            self.assertEqual(by_name["Core API"]["pr"], 42)
            self.assertEqual(by_name["UI wiring"]["waitingOn"], [])
        finally:
            engine.close()

    def test_catalog_lists_every_model_uncapped_with_approval_roles_and_reads_fresh(self):
        self.assertFalse(flow.Flow.catalog()["known"])
        many = [{"slug": f"org/model-{i:02d}", "capabilities": {"optionDescriptors": [
            {"id": "thinking_effort", "options": levels("low", "high")}]}} for i in range(25)]
        self.t3_caches(goose=many + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        cat = flow.Flow.catalog()
        self.assertTrue(cat["known"])
        self.assertGreater(len(cat["models"]), flow.MATCHES, "not capped at MATCHES")
        by_key = {(m["provider"], m["model"]): m for m in cat["models"]}
        self.assertEqual(by_key[("Claude", "claude-opus-5-5")]["approved"], True)
        self.assertIn("lead", by_key[("Claude", "claude-opus-5-5")]["roles"])
        self.assertEqual(by_key[("Claude", "claude-opus-5-5")]["efforts"], CLAUDE_EFFORTS)
        self.assertEqual(by_key[("goose", "anthropic/claude-opus-5.5")]["approved"], True)
        self.assertEqual(by_key[("goose", "org/model-00")]["approved"], False)
        self.assertEqual(by_key[("goose", "org/model-00")]["roles"], [])
        self.assertEqual(by_key[("goose", "org/model-00")]["efforts"], ["low", "high"])
        # Reads fresh from T3's lists on each call.
        self.t3_caches(goose=GOOSE_LIST[:1], claude=None, codex=None, antigravity=None)
        fresh = flow.Flow.catalog()
        self.assertEqual([(m["provider"], m["model"]) for m in fresh["models"]], [("goose", "qwen/qwen3.8-flash")])

    # Stop cancels running workers and restarts open work after activate or resume.

    def test_stop_cancels_working_workers_of_every_role_withdraws_unmade_starts_and_tells_once(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        self.bind(docs=True)
        # Plan M29: one merged task (all its workers ended) so M29 starts a working docs worker.
        self.assertTrue(self.orchestrator("queue_set", plans=[{"plan": "M29", "owns": ["src/"], "tasks": [
            {"task": "Seed M29", "brief": "Seed."}]}])["ok"])
        (seed,) = self.start()
        ws, toks, trees = self.implement(seed, "export const seed = 1;\n", 1)
        self.assertTrue(self.worker("pr", ws, toks, "--pr", "1", path=trees)["ok"])
        self.end(seed)
        (seed_rev,) = self.start()
        self.green(git(trees, "rev-parse", "HEAD"))
        self.approve(seed_rev, trees)
        self.end(seed_rev)
        (seed_dev,) = self.start()
        self.assertEqual(self.worker("take", *worker_command(seed_dev))["job"], "merge")
        self.assertTrue(self.worker("merge", *worker_command(seed_dev))["ok"])
        self.end(seed_dev)
        (docs_call,) = self.start()
        self.assertEqual(self.stored()["workers"][docs_call["worker"]]["role"], "docs")
        # Plan M30: implementer (Task A), reviewer (Task B), DevOps (Task C), and an unmade start (Task D).
        self.assertTrue(self.orchestrator("queue_edit", plans=[{"plan": "M30", "owns": ["src/"], "tasks": [
            {"task": "Task A", "brief": "A."},
            {"task": "Task B", "brief": "B."},
            {"task": "Task C", "brief": "C."}]}], noSpec="No spec.")["ok"])
        impl_a, impl_b, impl_c = self.start()
        # Drive Task B into reviewing (reviewer working).
        wb, tokb, treeb = self.work(impl_b, {"src/b.ts": "export const b = 1;\n"})
        self.hub.open(2, f"t3/{wb}", ["src/b.ts"])
        self.assertTrue(self.worker("pr", wb, tokb, "--pr", "2", path=treeb)["ok"])
        self.end(impl_b)
        # Drive Task C into merging held by DevOps (devops working).
        wc, tokc, treec = self.work(impl_c, {"src/c.ts": "export const c = 1;\n"})
        self.hub.open(3, f"t3/{wc}", ["src/c.ts"])
        self.assertTrue(self.worker("pr", wc, tokc, "--pr", "3", path=treec)["ok"])
        self.end(impl_c)
        rev_b, rev_c = self.start()
        head_c = git(treec, "rev-parse", "HEAD")
        self.green(head_c)
        self.approve(rev_c, treec)
        self.end(rev_c)
        (devops_call,) = self.start()
        wd, tokd = worker_command(devops_call)
        self.assertEqual(self.worker("take", wd, tokd)["job"], "merge")
        # Spec M31: working lead.
        self.assertTrue(self.orchestrator("spec", plan="M31", request="Plan M31.")["ok"])
        (lead_call,) = self.start()
        # Task D: prepared by next, start call NEVER made (no done).
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Task D", "brief": "D."}])["ok"])
        prepared = self.orchestrator("next")
        (unmade_d,) = prepared["calls"]
        self.assertEqual(unmade_d["tool"], "delegate_task")
        # Stop cancels all 5 working workers (docs, implementer, reviewer, devops, lead) and withdraws Task D's start.
        stopped = self.orchestrator("control", action="stop", authorization="Stop the workflow now.")
        self.assertEqual((stopped["ok"], stopped["control"], stopped["cancelled"]), (True, "stopped", 5), stopped)
        # Tasks and specs keep their states and PRs while stopped. Nothing is dropped.
        st = self.status()
        by_name = {t["task"]: t for t in st["tasks"]}
        self.assertEqual(by_name["Update the docs of M29"]["state"], "implementing")
        self.assertEqual(by_name["Task A"]["state"], "implementing")
        self.assertEqual((by_name["Task B"]["state"], by_name["Task B"]["pr"]), ("reviewing", 2))
        self.assertEqual((by_name["Task C"]["state"], by_name["Task C"]["pr"]), ("merging", 3))
        self.assertEqual(by_name["Task D"]["state"], "implementing")
        self.assertEqual(st["specs"], [{"plan": "M31", "state": "writing", "lead": lead_call["worker"], "goal": None}])
        # next returns one task_cancel for each of the 5 working workers, withdraws unmade_d, and tells once.
        step = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in step["calls"]], ["task_cancel"] * 5)
        expected_workers = {docs_call["worker"], impl_a["worker"], rev_b["worker"], devops_call["worker"], lead_call["worker"]}
        self.assertEqual({c["worker"] for c in step["calls"]}, expected_workers)
        self.assertNotIn(unmade_d["worker"], {c["worker"] for c in step["calls"]}, "prepared worker is withdrawn")
        self.assertEqual(step["tell"], ["Stopped the workflow: cancelled 5 running workers."])
        self.assertTrue(self.orchestrator("done", results=[{"call": c["call"]} for c in step["calls"]])["ok"])
        again = self.orchestrator("next")
        self.assertEqual((again["calls"], again["tell"]), ([], []))
        # Stopping an already stopped binding cancels nothing more and tells nothing more.
        second_stop = self.orchestrator("control", action="stop", authorization="Stop again.")
        self.assertEqual((second_stop["ok"], second_stop["control"], second_stop["cancelled"]), (True, "stopped", 0))
        after_second = self.orchestrator("next")
        self.assertEqual((after_second["calls"], after_second["tell"]), ([], []))

    def test_stop_cancelled_worker_triggers_no_nudge_quiet_wait_quota_round_takeover_or_record(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fix login")
        (call,) = self.start()
        # Record both a quiet spell and an approval wait before stop so neither fires on next.
        self.quiet(call)
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            engine.waited(PROJECT, call["worker"], "req-1", "command", "2026-11-23T09:00:00Z")
        finally:
            engine.close()
        stopped = self.orchestrator("control", action="stop", authorization="Stop.")
        self.assertEqual((stopped["ok"], stopped["cancelled"]), (True, 1))
        # Cancel calls delivered and recorded.
        (cancel,) = self.start()
        self.assertEqual(cancel["tool"], "task_cancel")
        # Stop-cancelled worker cannot report worker commands.
        w, tok = worker_command(call)
        refused = self.worker("stuck", w, tok, "--why", "Should be refused")
        self.assertFalse(refused["ok"])
        self.assertIn("stopped", refused["error"])
        # T3 delivers cancelled, quota-failed, and plain completed notices for the cancelled worker: all ignored.
        for status, text in (("cancelled", "Cancelled."), ("failed", QUOTA_STOP), ("completed", "Done.")):
            res = self.orchestrator("ended", taskId=self.runs[call["call"]], status=status, text=text)
            self.assertEqual((res["ok"], res["new"]), (True, False))
        # next produces no nudge, no replacement, no blocked task, no quota limit learned.
        self.assertEqual(self.orchestrator("next")["calls"], [])
        st = self.stored()
        task = st["tasks"]["t1"]
        self.assertEqual(task["state"], "implementing")
        self.assertFalse(st.get("limits"), "no quota learned from stop-cancelled worker")
        self.assertFalse(task.get("stops"), "nothing added to task stops for the record")
        self.assertFalse(task.get("quietReplaced"), "no quiet replacement counted")
        self.assertEqual(task.get("rounds", 0), 0, "no review round used")
        self.assertFalse(task.get("takenOver"), "no takeover counted")
        # Even if dropped while stopped, nothing is added to the record for the stop-cancelled worker.
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix login")["ok"])
        self.assertEqual(record.lines(self.db.parent / "record.sqlite3", "implementer"), {})

    def test_a_worker_that_reported_its_pr_before_a_stop_still_counts_its_task_in_the_record(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fix the login typo")
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        # Its turn has not ended when the stop cancels it, but its work is reported: the PR is up.
        self.assertEqual(self.orchestrator("control", action="stop", authorization="Stop.")["cancelled"], 1)
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        self.assertEqual(record.lines(self.db.parent / "record.sqlite3", "implementer"),
                         {"claude-opus-5-5": "small: 1 task, 0 approved first time, 0.0 review rounds on average, 1 dropped"})

    def test_stop_on_paused_binding_cancels_workers_while_pause_keeps_them_working(self):
        self.bind()
        self.queue("Task A", "Task B")
        (a,) = [self.start()[0]]
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Task C", "brief": "C."}])["ok"])
        (c_unmade,) = self.orchestrator("next")["calls"]
        self.assertEqual(c_unmade["tool"], "delegate_task")
        # Pause cancels nobody and leaves running workers able to finish their current step.
        self.assertTrue(self.orchestrator("control", action="pause")["ok"])
        step = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in step["calls"]], ["delegate_task"], "pause withdraws/cancels nothing")
        # Stop on the paused binding cancels the 2 working workers and withdraws Task C's unmade start.
        stopped = self.orchestrator("control", action="stop", authorization="Stop the paused workflow.")
        self.assertEqual((stopped["ok"], stopped["control"], stopped["cancelled"]), (True, "stopped", 2))
        cancels = self.start()
        self.assertEqual([c["tool"] for c in cancels], ["task_cancel", "task_cancel"])
        self.assertEqual(self.last_step["tell"], ["Stopped the workflow: cancelled 2 running workers."])
        self.assertEqual(self.status()["working"], [])

    def test_resume_and_activate_restart_every_role_preserving_prs_and_returning_merging_to_confirmed(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fresh task", "PR task", "Review task", "DevOps task")
        fresh_call, pr_call, rev_impl_call, dev_impl_call = self.start()
        # Drive PR task to review -> changes requested -> implementer working on PR #7.
        w_pr, tok_pr, tree_pr = self.work(pr_call, {"src/pr.ts": "export const p = 1;\n"})
        self.hub.open(7, f"t3/{w_pr}", ["src/pr.ts"])
        self.assertTrue(self.worker("pr", w_pr, tok_pr, "--pr", "7", path=tree_pr)["ok"])
        self.end(pr_call)
        # Drive Review task to reviewing (PR #8).
        w_rev, tok_rev, tree_rev = self.work(rev_impl_call, {"src/rev.ts": "export const r = 1;\n"})
        self.hub.open(8, f"t3/{w_rev}", ["src/rev.ts"])
        self.assertTrue(self.worker("pr", w_rev, tok_rev, "--pr", "8", path=tree_rev)["ok"])
        self.end(rev_impl_call)
        # Drive DevOps task to merging held by DevOps (PR #9).
        w_dev, tok_dev, tree_dev = self.work(dev_impl_call, {"src/dev.ts": "export const d = 1;\n"})
        self.hub.open(9, f"t3/{w_dev}", ["src/dev.ts"])
        self.assertTrue(self.worker("pr", w_dev, tok_dev, "--pr", "9", path=tree_dev)["ok"])
        self.end(dev_impl_call)
        rev_for_pr, rev_for_rev, rev_for_dev = self.start()
        # Reviewer requests changes on PR task -> send_fix wakes PR task's implementer.
        self.assertTrue(self.worker("review", *worker_command(rev_for_pr), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(tree_pr, "rev-parse", "HEAD"))["ok"])
        self.end(rev_for_pr)
        # Reviewer approves DevOps task -> DevOps starts and takes PR #9 into merging.
        self.green(git(tree_dev, "rev-parse", "HEAD"))
        self.approve(rev_for_dev, tree_dev)
        self.end(rev_for_dev)
        calls = self.start()
        (fix_call,) = [c for c in calls if c["tool"] == "t3_thread_send"]
        (devops_call,) = [c for c in calls if c["tool"] == "delegate_task"]
        wd, tokd = worker_command(devops_call)
        self.assertEqual(self.worker("take", wd, tokd)["job"], "merge")
        # Also open a spec with a working lead.
        self.assertTrue(self.orchestrator("spec", plan="M31", request="Add search.")["ok"])
        (lead_call,) = self.start()
        # Stop cancels all 5 working workers (fresh impl, pr impl, reviewer, devops, lead).
        stopped = self.orchestrator("control", action="stop", authorization="Stop.")
        self.assertEqual(stopped["cancelled"], 5)
        self.assertEqual(len(self.start()), 5)
        # Resume recovers every task/spec; next starts fresh workers in each role with the usual start lines.
        self.assertTrue(self.orchestrator("control", action="resume", authorization="Resume.")["ok"])
        by_name = {t["task"]: t for t in self.status()["tasks"]}
        self.assertEqual(by_name["DevOps task"]["state"], "confirmed", "merging task returns to confirmed")
        self.assertEqual(by_name["PR task"]["pr"], 7, "PR is preserved")
        restarted = self.start()
        self.assertEqual(len(restarted), 5)
        self.assertTrue(all(c["tool"] == "delegate_task" for c in restarted))
        by_title = {c["arguments"]["title"]: c for c in restarted}
        # Fresh task starts afresh.
        self.assertIn("Your checkout is new", by_title["M30: Fresh task"]["arguments"]["task"])
        # PR task carries on from PR #7 without counting an extra review round or takeover.
        pr_brief = by_title["M30: PR task"]["arguments"]["task"]
        self.assertIn("PR #7 already holds this task's work", pr_brief)
        self.assertIn("It came back because: The reviewer asked for changes on PR #7.", pr_brief)
        self.assertEqual(self.stored()["tasks"]["t2"]["rounds"], 1)
        self.assertFalse(self.stored()["tasks"]["t2"].get("takenOver"))
        # Review task starts a new reviewer.
        self.assertIn("Review PR #8", by_title["Review M30: Review task"]["arguments"]["task"])
        # Lead starts again for M31.
        self.assertIn("You are the lead of plan M31", by_title["Lead: M31"]["arguments"]["task"])
        # Plan's DevOps worker starts again for confirmed work.
        self.assertIn("You are the DevOps worker for plan M30", by_title["DevOps: M30"]["arguments"]["task"])
        # Usual start lines tell the user.
        self.assertEqual(len(self.last_done["tell"]), 5, self.last_done["tell"])
        self.assertTrue(any("Implementer for Fresh task (M30) started" in line for line in self.last_done["tell"]))
        self.assertTrue(any("Implementer for PR task (M30) started" in line for line in self.last_done["tell"]))
        self.assertTrue(any("Reviewer for Review task (M30) started" in line for line in self.last_done["tell"]))
        self.assertTrue(any("Lead for plan M31 started" in line for line in self.last_done["tell"]))
        self.assertTrue(any("DevOps for plan M30 started" in line for line in self.last_done["tell"]))
        # Also verify activate (not just resume) restarts after a second stop.
        self.assertEqual(self.orchestrator("control", action="stop", authorization="Stop again.")["cancelled"], 5)
        self.assertEqual(len(self.start()), 5)
        self.assertTrue(self.orchestrator("control", action="activate", authorization="Activate again.")["ok"])
        again = self.start()
        self.assertEqual(len(again), 5)
        self.assertTrue(all(c["tool"] == "delegate_task" for c in again))

    def test_harness_merging_task_and_idle_plan_devops_recover_after_stop_and_activate(self):
        self.bind(devops=False)
        self.queue("Harness task")
        (call,) = self.start()
        w, tok, tree = self.work(call, {"src/login.ts": "export const h = 1;\n"})
        self.hub.open(7, f"t3/{w}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w, tok, "--pr", "7", path=tree)["ok"])
        self.end(call)
        (rev,) = self.start()
        head = git(tree, "rev-parse", "HEAD")
        self.hub.checks_on[head] = {"acceptance": "pending"}
        self.approve(rev, tree)
        self.end(rev)
        self.start()  # confirm -> confirmed
        self.start()  # harness_merges moves it to merging while CI is pending
        self.assertEqual(self.status()["tasks"][0]["state"], "merging")
        # Stop keeps it in merging; activate returns it to confirmed; next resumes and merges when CI turns green.
        stopped = self.orchestrator("control", action="stop", authorization="Stop.")
        self.assertEqual((stopped["ok"], stopped["cancelled"]), (True, 0))
        self.assertEqual(self.status()["tasks"][0]["state"], "merging")
        self.assertTrue(self.orchestrator("control", action="activate", authorization="Activate.")["ok"])
        self.assertEqual(self.status()["tasks"][0]["state"], "confirmed")
        self.green(head)
        self.start()
        self.assertEqual(self.hub.merged, [7])
        self.assertEqual(self.status()["tasks"][0]["state"], "merged")

    def test_devops_worker_cancelled_without_merging_task_starts_again_when_work_arrives(self):
        self.bind()
        self.queue("First", "Second")
        first, second = self.start()
        w1, tok1, tree1 = self.work(first, {"src/a.ts": "export const a = 1;\n"})
        self.hub.open(7, f"t3/{w1}", ["src/a.ts"])
        self.assertTrue(self.worker("pr", w1, tok1, "--pr", "7", path=tree1)["ok"])
        self.end(first)
        (rev1,) = self.start()
        self.green(git(tree1, "rev-parse", "HEAD"))
        self.approve(rev1, tree1)
        self.end(rev1)
        (devops,) = self.start()
        wd, tokd = worker_command(devops)
        self.assertEqual(self.worker("take", wd, tokd)["job"], "merge")
        self.assertTrue(self.worker("update", wd, tokd)["ok"])
        self.assertTrue(self.worker("merge", wd, tokd)["ok"])
        # DevOps reported its merge but its turn has not ended yet when stop cancels it (along with Second's implementer).
        stopped = self.orchestrator("control", action="stop", authorization="Stop.")
        self.assertEqual(stopped["cancelled"], 2)
        self.assertEqual(len(self.start()), 2)
        self.assertTrue(self.orchestrator("control", action="resume", authorization="Resume.")["ok"])
        # No confirmed task yet, so only Second's new implementer starts — not DevOps.
        (second2,) = self.start()
        self.assertEqual(self.stored()["workers"][second2["worker"]]["role"], "implementer")
        # Once Second is approved and confirmed, a new DevOps worker starts for plan M30.
        w2, tok2, tree2 = self.work(second2, {"src/b.ts": "export const b = 1;\n"})
        self.hub.open(8, f"t3/{w2}", ["src/b.ts"])
        self.assertTrue(self.worker("pr", w2, tok2, "--pr", "8", path=tree2)["ok"])
        self.end(second2)
        (rev2,) = self.start()
        self.green(git(tree2, "rev-parse", "HEAD"))
        self.approve(rev2, tree2)
        self.end(rev2)
        (devops2,) = self.start()
        self.assertEqual(self.stored()["workers"][devops2["worker"]]["role"], "devops")
        self.assertNotEqual(devops2["worker"], devops["worker"])

    def test_pr_returned_after_implementer_was_cancelled_on_stop_starts_new_implementer(self):
        self.bind()
        self.queue("Fix login")
        (impl,) = self.start()
        w, tok, tree = self.work(impl, {"src/login.ts": "export const a = 2;\n"})
        self.hub.open(7, f"t3/{w}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w, tok, "--pr", "7", path=tree)["ok"])
        # Implementer's turn has not ended yet when stop cancels it (task is already in review_needed).
        self.assertEqual(self.orchestrator("control", action="stop", authorization="Stop.")["cancelled"], 1)
        self.assertEqual([c["tool"] for c in self.start()], ["task_cancel"])
        self.assertTrue(self.orchestrator("control", action="resume", authorization="Resume.")["ok"])
        (rev,) = self.start()
        self.assertTrue(self.worker("review", *worker_command(rev), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        self.end(rev)
        # Cannot follow up to cancelled implementer: starts a new implementer carrying on from PR #7.
        (fresh,) = self.start()
        self.assertEqual(fresh["tool"], "delegate_task")
        self.assertNotEqual(fresh["worker"], impl["worker"])
        self.assertIn("PR #7 already holds this task's work", fresh["arguments"]["task"])
        self.assertIn("The reviewer asked for changes on PR #7", fresh["arguments"]["task"])

    def test_docs_worker_restarts_after_stop_both_without_and_with_pr(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        (docs,) = self.to_docs()
        # End earlier workers from to_docs so only the docs worker is working.
        for wid, w in self.stored()["workers"].items():
            if wid != docs["worker"] and w["state"] == "working":
                self.orchestrator("ended", taskId=w["taskIds"][-1], status="completed")
        self.start()
        # Stop without a PR -> resume starts a fresh docs worker.
        self.assertEqual(self.orchestrator("control", action="stop", authorization="Stop.")["cancelled"], 1)
        self.assertEqual([c["tool"] for c in self.start()], ["task_cancel"])
        self.assertTrue(self.orchestrator("control", action="resume", authorization="Resume.")["ok"])
        (docs2,) = self.start()
        self.assertEqual(self.stored()["workers"][docs2["worker"]]["role"], "docs")
        self.assertIn("Your checkout is new", docs2["arguments"]["task"])
        self.assertTrue(any("Docs worker for plan M30 started" in line for line in self.last_done["tell"]))
        # Open PR #8, reviewer asks for changes -> docs worker working on PR #8 -> stop & activate carries on from PR #8.
        wd, tokd, treed = self.work(docs2, {"README.md": "# App\nDocs.\n"})
        self.hub.open(8, f"t3/{wd}", ["README.md"])
        self.assertTrue(self.worker("pr", wd, tokd, "--pr", "8", path=treed)["ok"])
        self.end(docs2)
        (rev,) = self.start()
        self.assertTrue(self.worker("review", *worker_command(rev), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(treed, "rev-parse", "HEAD"))["ok"])
        self.end(rev)
        (fix,) = self.start()
        self.assertEqual(fix["tool"], "t3_thread_send")
        self.assertEqual(self.orchestrator("control", action="stop", authorization="Stop.")["cancelled"], 1)
        self.assertEqual([c["tool"] for c in self.start()], ["task_cancel"])
        self.assertTrue(self.orchestrator("control", action="activate", authorization="Activate.")["ok"])
        (docs3,) = self.start()
        self.assertEqual(self.stored()["workers"][docs3["worker"]]["role"], "docs")
        self.assertIn("PR #8 already holds this task's work", docs3["arguments"]["task"])

    def test_dashboard_stop_reports_wake_count_tell_dry_run_and_settings_working_workers(self):
        self.bind()
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            # Active with no working workers: stop reports cancelled=0 and wake=False.
            self.assertEqual(engine.settings(PROJECT)["workingWorkers"], 0)
            dry0 = engine.dashboard(PROJECT, {"op": "control", "action": "stop", "dryRun": True})
            self.assertEqual(dry0, {"control": "stopped", "cancelled": 0, "wake": False})
            stop0 = engine.dashboard(PROJECT, {"op": "control", "action": "stop"})
            self.assertEqual(stop0, {"control": "stopped", "cancelled": 0, "wake": False})
            self.assertEqual(engine.dashboard(PROJECT, {"op": "control", "action": "resume"}),
                             {"control": "active", "wake": True})
        finally:
            engine.close()
        self.orchestrator("next")  # Drain earlier dashboard tell lines.
        # Queue 3 tasks: start 2 working workers and leave 1 prepared (unmade start).
        self.queue("Task A", "Task B")
        self.start()
        self.assertTrue(self.orchestrator("queue_edit", plan="M30", tasks=[{"task": "Task C", "brief": "C."}])["ok"])
        self.assertEqual(len(self.orchestrator("next")["calls"]), 1)
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            self.assertEqual(engine.settings(PROJECT)["workingWorkers"], 2, "prepared workers do not count as working")
            before_version = self.stored()["version"]
            before_calls = dict(self.stored()["calls"])
            # dryRun previews the count and wake=True without changing anything.
            dry = engine.dashboard(PROJECT, {"op": "control", "action": "stop", "dryRun": True})
            self.assertEqual(dry, {"control": "stopped", "cancelled": 2, "wake": True})
            self.assertEqual(self.stored()["version"], before_version)
            self.assertEqual(self.stored()["control"], "active")
            self.assertEqual(self.stored()["calls"], before_calls)
            self.assertEqual(self.stored()["tell"], [])
            self.assertEqual(engine.settings(PROJECT)["workingWorkers"], 2)
            # Real dashboard stop cancels 2 working workers, withdraws the prepared start, and sets wake=True.
            stopped = engine.dashboard(PROJECT, {"op": "control", "action": "stop"})
            self.assertEqual(stopped, {"control": "stopped", "cancelled": 2, "wake": True})
            self.assertEqual(engine.settings(PROJECT)["workingWorkers"], 0)
            # Stopping again from the dashboard cancels nothing more and sets wake=False.
            dry_again = engine.dashboard(PROJECT, {"op": "control", "action": "stop", "dryRun": True})
            self.assertEqual(dry_again, {"control": "stopped", "cancelled": 0, "wake": False})
            again = engine.dashboard(PROJECT, {"op": "control", "action": "stop"})
            self.assertEqual(again, {"control": "stopped", "cancelled": 0, "wake": False})
        finally:
            engine.close()
        # next delivers 2 task_cancel calls (not the withdrawn delegate_task) and the dashboard tell lines.
        step = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in step["calls"]], ["task_cancel", "task_cancel"])
        self.assertEqual(step["tell"], [
            "From the dashboard: stopped the workflow (2 running workers will be cancelled).",
            "From the dashboard: stopped the workflow (no running workers to cancel)."])
        self.assertTrue(self.orchestrator("done", results=[{"call": c["call"]} for c in step["calls"]])["ok"])
        # Resuming from the dashboard wakes and restarts all 3 tasks (2 cancelled + 1 withdrawn).
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            resumed = engine.dashboard(PROJECT, {"op": "control", "action": "resume"})
            self.assertEqual(resumed, {"control": "active", "wake": True})
        finally:
            engine.close()
        restarted = self.start()
        self.assertEqual([c["tool"] for c in restarted], ["delegate_task"] * 3)
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        try:
            self.assertEqual(engine.settings(PROJECT)["workingWorkers"], 3)
        finally:
            engine.close()

    # Self-checking projects: shared rules, automatic bootstrap, DevOps branch protection, task notes, and CI-off gate.

    def remove_from_main(self, *paths):
        clone = self.hub.helper()
        git(clone, "checkout", "-B", "main", "origin/main")
        for rel in paths:
            git(clone, "rm", rel)
        git(clone, "commit", "-m", f"Remove {', '.join(paths)}")
        git(clone, "push", "origin", "main")

    def test_shared_engineering_rules_exist_and_docs_worker_brief_embeds_them(self):
        rules = flow.ENGINEERING_RULES.read_text(encoding="utf-8")
        for phrase in ("Avoid over-engineering. Simpler design comes first.", "Every rule becomes a test", "regression test", "Never delete, skip, or weaken tests",
                       "Never loosen public types silently", "Delete dead code", "Store own copies of registered data"):
            self.assertIn(phrase, rules)
        self.remove_from_main("AGENTS.md", "docs/lessons.md")
        self.bind(docs=True)
        (guide,) = self.start()
        brief = guide["arguments"]["task"]
        self.assertIn(flow.slash(flow.ENGINEERING_RULES), brief)
        self.assertIn("## Shared engineering rules", brief)
        self.assertIn("Never delete docs/lessons.md", brief)
        self.assertIn("# Lessons heading (empty list)", brief)
        worker, token, tree = self.work(guide, {"AGENTS.md": "# Agents\n", "docs/lessons.md": "# Lessons\n"})
        self.hub.open(8, f"t3/{worker}", ["AGENTS.md", "docs/lessons.md"])
        self.assertEqual(self.worker("pr", worker, token, "--pr", "8", path=tree)["state"], "review_needed")
        (review,) = self.start()
        self.assertIn(flow.KEEP_LESSONS, review["arguments"]["task"])
        self.assertIn("Include docs/lessons.md too", review["arguments"]["task"])

    def test_bootstrap_is_created_automatically_when_self_checking_pieces_are_missing_and_holds_plans(self):
        self.remove_from_main("tests/login.test.ts", ".github/workflows/ci.yml", "docs/lessons.md")
        self.bind(devops=False)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        (boot,) = self.start()
        self.assertTrue(any("missing self-checking setup" in line for line in self.last_step["tell"]), self.last_step["tell"])
        self.assertEqual([(t["task"], t["state"]) for t in self.status()["tasks"]],
                         [("Bootstrap project checks and CI", "implementing")])
        brief = boot["arguments"]["task"]
        for words in ("Bootstrap", "Task note:", ".github/workflows/ci.yml", flow.slash(flow.ENGINEERING_RULES),
                      "Never delete docs/lessons.md", "# Lessons heading (empty list)"):
            self.assertIn(words, brief)
        self.queue("Fix the login typo")  # Allowed while bootstrap runs, and waits for it.
        self.assertEqual(self.start(), [], "feature plan waits for bootstrap")
        worker, token, tree = self.work(boot, {
            "tests/login.test.ts": "export const ok = true;\n",
            ".github/workflows/ci.yml": "name: ci\non: [push, pull_request]\njobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npm run check\n",
        })
        self.hub.open(8, f"t3/{worker}", ["tests/login.test.ts", ".github/workflows/ci.yml"])
        self.assertIn("Commit docs/lessons.md", self.worker("pr", worker, token, "--pr", "8", path=tree)["error"])
        (tree / "docs").mkdir()
        (tree / "docs/lessons.md").write_text("# Lessons\n")
        git(tree, "add", "docs/lessons.md")
        git(tree, "commit", "-m", "Start the lessons file")
        git(tree, "push")
        self.hub.open(8, f"t3/{worker}", ["tests/login.test.ts", ".github/workflows/ci.yml", "docs/lessons.md"])
        self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree)["ok"])
        (review,) = self.start()
        self.assertIn(flow.KEEP_LESSONS, review["arguments"]["task"])
        self.assertIn("The project includes docs/lessons.md", review["arguments"]["task"])
        self.approve(review, tree)
        self.start()  # confirm
        (implementer,) = self.start()  # harness merges bootstrap, then starts the queued feature plan
        self.assertEqual(self.hub.merged, [8])
        self.assertEqual(git(self.origin, "show", "main:docs/lessons.md"), "# Lessons")
        self.assertIn("Fix the login typo", implementer["arguments"]["task"])

    RULES_TASK = "Update the shared engineering rules in AGENTS.md"

    def test_shared_rules_current_compares_the_section_line_by_line(self):
        rules = "# Shared engineering rules\n\nIntro.\n\n- **One.** First.\n- **Two.** Second.\n"
        good = "# Agents\nTop.\n\n## Shared engineering rules\n\n" + rules + "\n## Lessons\n- A lesson.\n"
        self.assertTrue(flow.shared_rules_current(good, rules))
        self.assertTrue(flow.shared_rules_current(good.replace("# Shared engineering rules\n\nIntro.", "Intro.  "), rules),
                        "the file's own heading and spacing do not matter")
        self.assertFalse(flow.shared_rules_current(good.replace("Second.", "Changed."), rules))
        self.assertFalse(flow.shared_rules_current(good.replace("- **Two.** Second.\n", ""), rules), "a rule is missing")
        self.assertFalse(flow.shared_rules_current("# Agents\nNo rules.\n", rules), "no section")
        self.assertFalse(flow.shared_rules_current(good.replace("## Lessons\n", ""), rules),
                         "the section ends only at the next ## heading")

    def test_agents_md_with_old_shared_rules_gets_one_docs_task_that_updates_them(self):
        self.push_main("AGENTS.md", "# Agents\nRun npm run check before every commit; it must pass.\n\n"
                                    "## Shared engineering rules\n\n- **An old rule.** Gone now.\n")
        self.bind(docs=True)
        (call,) = self.start()
        self.assertIn("AGENTS.md does not hold the current shared engineering rules: a task updates them.",
                      self.last_step["tell"])
        (task,) = self.status()["tasks"]
        self.assertEqual((task["task"], task["state"]), (self.RULES_TASK, "implementing"))
        stored = self.stored()["tasks"][task["id"]]
        self.assertEqual((stored["kind"], stored["owns"][0]), ("docs", "AGENTS.md"))
        brief = call["arguments"]["task"]
        self.assertIn(flow.slash(flow.ENGINEERING_RULES), brief)
        self.assertIn("Change nothing else", brief)
        self.assertEqual(self.start(), [], "one task at a time")
        self.assertEqual([t["task"] for t in self.status()["tasks"]], [self.RULES_TASK])

    def test_files_that_copy_the_old_shared_rules_section_join_the_rules_task(self):
        old = ["- **First old rule.** Keep every function small and named for what it does.",
               "- **Second old rule.** Check inputs at the edges and trust them inside.",
               "- **Third old rule.** Write the test before the change it covers."]
        self.push_main("AGENTS.md", "# Agents\nRun npm run check before every commit; it must pass.\n\n"
                                    "## Shared engineering rules\n\n" + "\n".join(old) + "\n")
        self.push_main("test/rules_test.js", "const rules = `\n" + "\n".join(old) + "\n`;\n")
        self.push_main("notes.md", "Quoted once: " + old[0] + "\n")
        self.bind(docs=True)
        (call,) = self.start()
        (task,) = self.stored()["tasks"].values()
        self.assertEqual(task["owns"][:2], ["AGENTS.md", "test/rules_test.js"], "one quoted line is not a copy")
        self.assertNotIn("notes.md", task["owns"])
        self.assertNotIn("kind", task, "an implementer, since the docs worker changes no code")
        self.assertIn("update each copy to the new rules the same way: test/rules_test.js.", call["arguments"]["task"])

    def test_with_docs_off_an_implementer_updates_the_shared_rules(self):
        self.push_main("AGENTS.md", "# Agents\nRun npm run check before every commit; it must pass.\n")
        self.bind()
        self.start()
        (task,) = self.stored()["tasks"].values()
        self.assertEqual(task["task"], self.RULES_TASK)
        self.assertNotIn("kind", task, "an ordinary task for the implementer")

    def test_current_shared_rules_add_no_task_and_are_looked_at_again_only_after_the_branch_moves(self):
        self.bind(docs=True)
        self.assertEqual(self.start(), [])
        key = self.stored()["rulesKey"]
        self.push_main("AGENTS.md", "# Agents\nRun npm run check before every commit; it must pass.\n")
        real = flow.Flow.repo_snapshot
        with patch.object(flow.Flow, "repo_snapshot", side_effect=AssertionError("not looked at")):
            self.assertEqual(self.start(), [], "origin/main has not been fetched since, so its head is the same")
        self.assertEqual(self.stored()["rulesKey"], key)
        git(self.workspace, "fetch", "origin", "main")
        with patch.object(flow.Flow, "repo_snapshot", real):
            self.start()
        self.assertEqual([t["task"] for t in self.status()["tasks"]], [self.RULES_TASK])

    def test_bootstrap_detects_missing_agents_check_line_and_incomplete_ci_workflow(self):
        self.push_main("AGENTS.md", "# Agents\nNo check command rule here.\n")
        self.bind()
        (boot,) = self.start()
        self.assertIn("agents_check_line", boot["arguments"]["task"])
        self.assertEqual(self.status()["tasks"][0]["task"], "Bootstrap project checks and CI")

        # Pure workflow detection: push-only workflow without pull_request does not count as CI.
        self.assertFalse(flow.has_ci_workflow(
            [".github/workflows/release.yml"],
            lambda p: "on:\n  push:\n    tags: ['v*']\njobs:\n  rel:\n    steps:\n      - run: echo hi\n"))
        self.assertTrue(flow.has_ci_workflow(
            [".github/workflows/ci.yml"],
            lambda p: "on: [push, pull_request]\njobs:\n  ci:\n    steps:\n      - run: pytest\n"))

    def test_devops_enables_branch_protection_after_bootstrap_ci_passes(self):
        self.remove_from_main("tests/login.test.ts")
        self.bind()
        (boot,) = self.start()
        worker, token, tree = self.work(boot, {"tests/login.test.ts": "export const ok = true;\n"})
        head = git(tree, "rev-parse", "HEAD")
        self.hub.open(8, f"t3/{worker}", ["tests/login.test.ts"])
        self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree)["ok"])
        (review,) = self.start()
        self.approve(review, tree)
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.assertEqual(self.worker("take", *devops)["job"], "merge")
        updated = self.worker("update", *devops)
        self.assertIn("run protect", updated["next"])
        self.hub.checks_on[head] = {"acceptance": "success", "check": "success"}
        protected = self.worker("protect", *devops)
        self.assertEqual((protected["ok"], protected["status"]), (True, "enabled"))
        self.assertEqual(self.hub.setups, [("main", ["acceptance", "check"])])
        self.assertTrue(self.worker("merge", *devops)["ok"])
        # Already attempted: merge does not call setup a second time.
        self.assertEqual(len(self.hub.setups), 1)
        tell = self.orchestrator("next")["tell"]
        self.assertTrue(any("Enabled branch protection on main" in line for line in tell), tell)

    def test_devops_reports_branch_protection_refusal_once_without_retrying(self):
        self.remove_from_main("tests/login.test.ts")
        self.hub.setup_error = github.Failed("Upgrade to GitHub Pro or make this repository public to enable this feature.", 403)
        self.bind()
        (boot,) = self.start()
        worker, token, tree = self.work(boot, {"tests/login.test.ts": "export const ok = true;\n"})
        head = git(tree, "rev-parse", "HEAD")
        self.hub.open(8, f"t3/{worker}", ["tests/login.test.ts"])
        self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree)["ok"])
        (review,) = self.start()
        self.approve(review, tree)
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.worker("take", *devops)
        self.worker("update", *devops)
        self.hub.checks_on[head] = {"acceptance": "success"}
        # Even if DevOps goes straight to merge without calling protect, merge attempts protection once and reports exact reason.
        self.assertTrue(self.worker("merge", *devops)["ok"])
        self.assertEqual(len(self.hub.setups), 1)
        tell = self.orchestrator("next")["tell"]
        self.assertTrue(any("Could not enable branch protection on main: Upgrade to GitHub Pro" in line for line in tell), tell)
        self.assertEqual(self.stored()["branchProtection"]["status"], "failed")
        # Next wakes do not silently retry or re-report.
        self.assertEqual(self.orchestrator("next")["tell"], [])
        self.assertEqual(len(self.hub.setups), 1)

    def test_task_note_is_validated_for_single_and_multi_task_work_and_shown_to_implementer_and_reviewer(self):
        self.bind()
        bad_queue = self.orchestrator("queue_set", plans=[{"plan": "M1", "owns": ["src/"], "tasks": [
            {"task": "Bad note", "brief": "Do it.", "note": {"change": "Only change"}}]}])
        self.assertFalse(bad_queue["ok"])
        self.assertIn("note.rules", bad_queue["error"])

        # Single-task spec asks lead for a short task note without requiring a full spec.
        self.assertTrue(self.orchestrator("spec", plan="S1", request="Fix typo in login", single=True)["ok"])
        (lead,) = self.start()
        self.assertIn("single-task change", lead["arguments"]["task"])
        me = worker_command(lead)
        bad_file = Path(self.tmp.name) / "single-bad.json"
        bad_file.write_text(json.dumps({"owns": ["src/"], "tasks": [{"task": "Fix typo", "brief": "Fix it."}]}))
        refused = self.worker("submit", *me, "--file", str(bad_file))
        self.assertFalse(refused["ok"])
        self.assertIn("needs a note", refused["error"])

        good_file = Path(self.tmp.name) / "single-good.json"
        good_file.write_text(json.dumps({
            "owns": ["src/"],
            "tasks": [{
                "task": "Fix typo", "type": "bug", "lesson": LESSON,
                "note": {
                    "change": "Rename nmae to name in src/login.ts.",
                    "rules": ["Keep strict types"],
                    "tests": ["Add regression test for login name"],
                    "mustNotChange": ["Public LoginResult type", "Existing passing tests"],
                },
            }],
        }))
        self.assertTrue(self.worker("submit", *me, "--file", str(good_file))["ok"])
        self.end(lead)
        (ask,) = self.orchestrator("next")["ask"]
        self.assertIn("paths: src/, docs/lessons.md", ask["question"])
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="approve")["ok"])
        (impl,) = self.start()
        impl_brief = impl["arguments"]["task"]
        self.assertIn(LESSON, impl_brief)
        for phrase in ("Task note:", "What should change: Rename nmae to name in src/login.ts.",
                       "Rules it must keep: Keep strict types",
                       "Tests that prove it: Add regression test for login name",
                       "What must not change: Public LoginResult type; Existing passing tests"):
            self.assertIn(phrase, impl_brief)
        worker, token, tree = self.implement(impl, "export const name = 1;\n", 7, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (rev,) = self.start()
        self.assertIn("Task note:", rev["arguments"]["task"])
        self.assertIn("Add regression test for login name", rev["arguments"]["task"])

    def test_a_check_that_writes_into_the_checkout_leaves_it_clean_for_the_reviewer(self):
        # Like a newer Flutter adding an analyzer exclude to analysis_options.yaml: the check edits a tracked file and
        # leaves a new one, yet the reviewer, who checks in the same checkout, must not be refused for it.
        script = ("import pathlib; p = pathlib.Path('src/login.ts'); p.write_text(p.read_text() + '// touched\\n'); "
                  "pathlib.Path('generated.txt').write_text('x')")
        check = [{"name": "check", "argv": [sys.executable, "-c", script], "cwd": ".", "timeoutSeconds": 30}]
        self.bind(checks=check)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.queue("Fix the login typo")
        (impl,) = self.start()
        worker, token, tree = self.implement(impl, "export const name = 1;\n", 7)
        sent = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(git(tree, "status", "--porcelain"), "", "the checks' writes are undone")
        self.assertEqual(sorted(self.stored()["tasks"]["t1"]["evidence"]["restored"]), ["generated.txt", "src/login.ts"])
        (review,) = self.start()
        head = self.approve(review, tree)
        self.assertEqual(self.stored()["tasks"]["t1"]["reviewerCheckedSha"], head)
        self.assertEqual(git(tree, "status", "--porcelain"), "")

    def test_ci_off_reviewer_reruns_local_check_blocks_failing_commit_and_labels_pr(self):
        sentinel = Path(self.tmp.name) / "check-pass.txt"
        sentinel.write_text("pass", encoding="utf-8")
        check = [{"name": "check", "argv": [sys.executable, "-c",
                  f"import pathlib, sys; sys.exit(0 if pathlib.Path({str(sentinel)!r}).read_text() == 'pass' else 1)"],
                  "cwd": ".", "timeoutSeconds": 30}]
        self.bind(checks=check)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.queue("Fix the login typo")
        (impl,) = self.start()
        self.assertIn("CI is off: run the project's check command before every commit", impl["arguments"]["task"])
        worker, token, tree = self.implement(impl, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.assertIn("CI is off: re-run the project's check command yourself", review["arguments"]["task"])
        head = git(tree, "rev-parse", "HEAD")

        # If the check fails when the reviewer approves while CI is off, approval is refused!
        sentinel.write_text("fail", encoding="utf-8")
        refused = self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)
        self.assertFalse(refused["ok"])
        self.assertIn("CI is off and local checks failed", refused["error"])
        engine = flow.Flow(self.db)
        self.addCleanup(engine.close)
        self.assertEqual([a["kind"] for a in engine.flow_status(PROJECT)["alerts"]], ["checks"])
        self.assertEqual(self.hub.posted, [])
        self.assertEqual(self.hub.labels, {})

        # Only this head and review attempt can show the failure, and only while CI is off.
        config, snapshot = engine.load(PROJECT)
        (task,) = snapshot["tasks"].values()
        task["head"] = "other-head"
        with patch.object(engine, "load", return_value=(config, snapshot)):
            self.assertEqual(engine.flow_status(PROJECT)["alerts"], [])
        self.edited_state(lambda state: state.update(ciOn=True))
        self.assertEqual(engine.flow_status(PROJECT)["alerts"], [])
        self.edited_state(lambda state: state.update(ciOn=False))
        self.assertTrue(self.orchestrator("restart", task="Fix the login typo", authorization="Restart the review.")["ok"])
        (review,) = [c for c in self.start() if c["tool"] == "delegate_task"]
        self.assertEqual(engine.flow_status(PROJECT)["alerts"], [])

        # Once the check passes, reviewer approval succeeds, labels PR "ci-off: checked locally", and DevOps merges.
        sentinel.write_text("pass", encoding="utf-8")
        approved = self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)
        self.assertTrue(approved["ok"], approved)
        self.assertEqual(self.hub.labels.get(7), [flow.CI_OFF_LABEL])
        self.assertEqual(engine.flow_status(PROJECT)["alerts"], [])
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.assertEqual(self.worker("take", *devops)["job"], "merge")
        self.worker("update", *devops)
        self.assertTrue(self.worker("merge", *devops)["ok"])
        self.assertEqual(self.hub.merged, [7])

    def test_ci_off_merge_gate_refuses_commit_without_reviewer_local_check_including_after_update(self):
        check = [{"name": "check", "argv": [sys.executable, "-c", "print('ok')"], "cwd": ".", "timeoutSeconds": 30}]
        self.bind(checks=check)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.queue("Fix the login typo")
        (impl,) = self.start()
        worker, token, tree = self.implement(impl, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        head = self.approve(review, tree)
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.worker("take", *devops)

        # If reviewerCheckedSha does not match head, worker merge refuses fail-closed!
        self.edited_state(lambda s: [t.pop("reviewerCheckedSha", None) for t in s["tasks"].values()])
        refused = self.worker("merge", *devops)
        self.assertFalse(refused["ok"])
        self.assertIn("reviewer's local check has not passed", refused["error"])
        self.assertEqual(self.hub.merged, [])

        # Restore reviewerCheckedSha on head, then advance main so update creates a new merge commit head2:
        # CI is off, so update must NOT carry local-check approval to head2 and sends the task back for review!
        self.edited_state(lambda s: [t.update(reviewerCheckedSha=head) for t in s["tasks"].values()])
        self.push_main("README.md", "# Updated main\n")
        updated = self.worker("update", *devops)
        self.assertEqual((updated["ok"], updated["result"]), (True, "updated"))
        self.assertNotEqual(updated["head"], head)
        self.assertEqual(self.status()["tasks"][0]["state"], "review_needed")

    def test_with_ci_off_a_pr_approved_while_the_reviewer_was_off_goes_to_the_reviewer_once_it_is_back_on(self):
        check = [{"name": "check", "argv": [sys.executable, "-c", "print('ok')"], "cwd": ".", "timeoutSeconds": 30}]
        self.bind(checks=check)
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.assertTrue(self.orchestrator("reviewer", on=False, authorization="Turn the reviewer off.")["ok"])
        self.queue("Fix the login typo")
        (impl,) = self.start()
        worker, token, tree = self.implement(impl, "export const name = 1;\n", 7)
        sent = self.worker("pr", worker, token, "--pr", "7", path=tree)
        self.assertEqual((sent["ok"], sent["state"]), (True, "approved"), sent)
        head = git(tree, "rev-parse", "HEAD")
        self.assertTrue(self.orchestrator("reviewer", on=True, authorization="Turn the reviewer back on.")["ok"])

        # DevOps takes the merge, but no reviewer has checked the commit: update hands it to the reviewer.
        (devops_call,) = self.start()
        devops = worker_command(devops_call)
        self.assertEqual(self.worker("take", *devops)["job"], "merge")
        updated = self.worker("update", *devops)
        self.assertEqual((updated["ok"], updated["result"]), (True, "current"), updated)
        self.assertIn("the reviewer will run the local checks", updated["next"])
        self.assertEqual(self.status()["tasks"][0]["state"], "review_needed")
        self.assertEqual(self.hub.merged, [])

        # The reviewer's approval runs the local checks on that commit, and then the merge goes through.
        review = next(call for call in self.start() if "reviewer" in call["arguments"]["task"])
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "approve", "--sha", head)["ok"])
        self.assertEqual(self.stored()["tasks"]["t1"]["reviewerCheckedSha"], head)
        self.start()
        self.assertEqual(self.worker("take", *devops)["job"], "merge", "the same DevOps worker takes it again")
        self.worker("update", *devops)
        self.assertTrue(self.worker("merge", *devops)["ok"])
        self.assertEqual(self.hub.merged, [7])

    def test_red_merge_uses_one_approved_note_and_requires_a_new_lesson_even_with_the_harness_merging(self):
        _, review, tree = self.to_review(devops=False)
        self.green(self.approve(review, tree))
        self.start()
        url = f"https://github.com/{REPO}/actions/runs/42"
        self.hub.branch_ci_reply = {"status": "failed", "failed": ["acceptance"], "url": url,
                                    "tail": "token=hidden\n/opt/private/test\nAssertion failed"}
        (lead,) = self.start()
        sha = self.hub.prs[7]["mergeCommit"]
        self.assertEqual(self.hub.checked_branch, ("main", ["acceptance"], sha))
        self.assertIn("single-task change", lead["arguments"]["task"])
        (fix,) = [t for t in self.stored()["tasks"].values() if t.get("ciFailure")]
        self.assertEqual((fix["type"], fix["state"], fix["failureUrl"]), ("bug", "waiting", url))
        self.assertIn("Assertion failed", fix["brief"])
        self.assertNotIn("hidden", fix["brief"])
        self.assertNotIn("private", fix["brief"])
        self.assertTrue(any("queued " + fix["id"] in line for line in self.last_step["tell"]))
        note = self.spec_file(tasks=[{"task": "Fix login", "type": "bug", "note": fix["note"]}])
        self.assertTrue(self.worker("submit", *worker_command(lead), "--file", note)["ok"])
        self.end(lead)
        self.assertEqual(self.start(), [])
        (ask,) = self.last_step["ask"]
        self.assertIn("src/, docs/lessons.md", ask["question"])
        self.assertEqual(self.stored()["specs"][fix["plan"]]["state"], "asking")

        # Another merge fails while approval is pending. The same task keeps the evidence.
        self.edited_state(lambda s: s.update(ciRecheck=[{"branch": "main", "sha": "b" * 40}]))
        self.hub.branch_ci_reply = {"status": "failed", "failed": ["lint"]}
        self.assertEqual(self.start(), [])
        self.assertTrue(any("added to " + fix["id"] in line for line in self.last_step["tell"]))
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="approve")["ok"])
        (impl,) = self.start()
        self.assertIn(url, impl["arguments"]["task"])
        self.assertIn("lint", impl["arguments"]["task"])
        self.assertEqual(len(self.status()["tasks"]), 2)
        worker, token, tree = self.implement(impl, "export const name = 2;\n", 8)
        refused = self.worker("pr", worker, token, "--pr", "8", path=tree)
        self.assertIn("new lesson", refused["error"])
        self.implement(impl, "export const name = 2;\n", 8, lesson=True)
        self.assertEqual(self.worker("pr", worker, token, "--pr", "8", path=tree)["state"], "review_needed")
        (review,) = self.start()
        self.green(self.approve(review, tree))
        self.start()
        (new_lead,) = self.start()
        self.assertEqual(self.hub.merged, [7, 8])
        self.assertIn("single-task change", new_lead["arguments"]["task"])
        self.assertEqual(sorted(t["state"] for t in self.stored()["tasks"].values() if t.get("ciFailure")),
                         ["merged", "waiting"])

    def test_red_devops_merge_with_lead_off_starts_the_implementer_and_keeps_the_guarded_gate(self):
        _, devops, _ = self.to_devops()
        self.orchestrator("lead", on=False, authorization="Turn off the lead.")
        self.orchestrator("guarded", paths=["docs/"], authorization="Ask about docs.")
        self.green(self.worker("take", *devops)["head"])
        sha = self.worker("merge", *devops)["merged"]
        self.hub.branch_ci_reply = {"status": "failed", "failed": ["unit"]}
        (impl,) = self.start()
        self.assertIn(f"/commit/{sha}", impl["arguments"]["task"])
        worker, token, tree = self.implement(impl, "export const name = 2;\n", 8, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "8", path=tree)["ok"])
        (review,) = self.start()
        self.approve(review, tree)
        self.start()
        (ask,) = self.last_step["ask"]
        self.assertEqual(ask["guarded"], [flow.LESSONS])
        self.assertEqual(self.hub.merged, [7])

    def test_local_merge_check_uses_the_exact_commit_once_and_removes_its_checkout(self):
        record = Path(self.tmp.name) / "check.txt"
        script = ("import pathlib, subprocess; p = pathlib.Path; "
                  "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(); "
                  "branch = subprocess.check_output(['git', 'branch', '--show-current'], text=True).strip(); "
                  "branch and exit(0); "
                  f"p({str(record)!r}).open('a').write(str(p.cwd()) + '\\n' + head + '\\n'); "
                  "p('src/login.ts').write_text('side effect'); print(p.cwd()); print('Broken assertion'); exit(1)")
        _, review, tree = self.to_review(devops=False, checks=[{"name": "unit", "argv": [sys.executable, "-c", script]}])
        self.orchestrator("ci", on=False, authorization="Turn off CI.")
        self.approve(review, tree)
        self.start()
        self.start()
        sha = self.hub.prs[7]["mergeCommit"]
        self.assertFalse(record.exists(), "next never waits for local checks")
        (self.workspace / "src/login.ts").write_text("uncommitted")
        before = git(self.workspace, "worktree", "list")
        engine = flow.Flow(self.db)
        self.addCleanup(engine.close)
        for action in ("pause", "stop"):
            self.assertTrue(self.orchestrator("control", action=action, authorization="Hold work.")["ok"])
            engine.check_branch_ci(PROJECT, background=True)
            self.assertFalse(record.exists())
        self.assertTrue(self.orchestrator("control", action="activate", authorization="Continue.")["ok"])
        with patch.dict(os.environ, {"GIT_DIR": str(self.workspace / ".git"), "GIT_WORK_TREE": str(self.workspace)}):
            engine.check_branch_ci(PROJECT, background=True)
        engine.check_branch_ci(PROJECT, background=True)
        folder, head = record.read_text().splitlines()
        self.assertEqual(head, sha)
        self.assertFalse(Path(folder).exists())
        self.assertEqual((self.workspace / "src/login.ts").read_text(), "uncommitted")
        self.assertEqual(git(self.workspace, "worktree", "list"), before)
        (fix,) = [t for t in self.stored()["tasks"].values() if t.get("ciFailure")]
        self.assertIn("Broken assertion", fix["brief"])
        self.assertIn("unit", fix["brief"])
        self.assertIn(f"/commit/{sha}", fix["brief"])
        self.assertNotIn(folder, fix["brief"])
        self.assertNotIn("ciRecheck", self.stored())

    def test_default_branch_fix_needs_more_than_reformatting_an_existing_lesson(self):
        path = self.workspace / flow.LESSONS
        path.write_text(LESSON_FILE)
        git(self.workspace, "commit", "-am", "Record the existing rule")
        git(self.workspace, "push", "origin", "main")
        path.write_text(LESSON_FILE.replace("- ", "1. "))
        git(self.workspace, "commit", "-am", "Renumber the lesson")
        pr = {"base": "main", "head": git(self.workspace, "rev-parse", "HEAD"), "files": [flow.LESSONS]}
        with self.assertRaisesRegex(flow.Refused, "new lesson"):
            flow.check_lessons(self.workspace, pr, {"ciFailure": True, "requiresLessons": True})

    def test_interrupted_check_cleans_up_and_is_not_run_again(self):
        self.bind(checks=[{"name": "unit", "argv": [sys.executable, "-V"]}])
        sha = git(self.workspace, "rev-parse", "HEAD")
        job = {"branch": "main", "sha": sha, "local": True}
        self.edited_state(lambda s: s.update(ciOn=False, ciRecheck=[job]))
        engine = flow.Flow(self.db)
        self.addCleanup(engine.close)
        with patch.object(engine, "run_checks", side_effect=OSError("interrupted")) as run:
            engine.check_branch_ci(PROJECT, background=True)
            self.assertFalse(Path(run.call_args.args[3]).exists())
            engine.check_branch_ci(PROJECT, background=True)
            run.assert_called_once()
        self.assertNotIn("ciRecheck", self.stored())
        self.assertTrue(any("interrupted" in line for line in self.stored()["tell"]))

    def test_pending_merge_does_not_hide_a_later_failure_or_overwrite_an_older_recheck(self):
        self.bind()
        engine = flow.Flow(self.db, hub=lambda repo: self.hub)
        self.addCleanup(engine.close)
        self.edited_state(lambda s: s.update(ciRecheck=[{"branch": "main"}, {"branch": "main", "sha": "a" * 40}]))
        self.hub.branch_ci_reply = {"status": "pending"}
        engine.check_branch_ci(PROJECT, background=True)
        self.hub.branch_ci_reply = {"status": "failed", "failed": ["unit"]}
        engine.check_branch_ci(PROJECT, background=True)
        (remaining,) = self.stored()["ciRecheck"]
        self.assertTrue(flow.instant(remaining.pop("at")))
        self.assertEqual(remaining, {"branch": "main"})
        (fix,) = self.stored()["tasks"].values()
        self.assertEqual(fix["failureUrl"], f"https://github.com/{REPO}/commit/" + "a" * 40)
        self.assertEqual(len(engine.flow_status(PROJECT)["queue"]), 1)

    def test_pending_ci_jobs_expire_once_and_polling_does_not_write_versions_or_audit_rows(self):
        self.bind()
        engine = flow.Flow(self.db, hub=lambda repo: self.hub)
        self.addCleanup(engine.close)
        self.edited_state(lambda s: s.update(ciRecheck=[{"branch": "main", "sha": c * 40} for c in "ab"]))
        self.hub.branch_ci_reply = {"status": "pending"}
        start = datetime.now(timezone.utc)
        with patch.object(flow, "now", return_value=start.isoformat()):
            engine.check_branch_ci(PROJECT, background=True)
        first = self.stored()
        self.assertTrue(all(job["at"] == start.isoformat() for job in first["ciRecheck"]))
        audit = engine.db.execute("SELECT COUNT(*) FROM audit").fetchone()
        engine.check_branch_ci(PROJECT, background=True)
        self.assertEqual(self.hub.checked_branch[-1], "b" * 40)
        self.assertEqual(self.stored()["version"], first["version"])
        self.assertEqual(engine.db.execute("SELECT COUNT(*) FROM audit").fetchone(), audit)
        with patch.object(flow, "now", return_value=(start + flow.CI_WINDOW).isoformat()), \
                patch.object(self.hub, "branch_ci") as poll:
            engine.check_branch_ci(PROJECT)
            engine.check_branch_ci(PROJECT)
            poll.assert_not_called()
        state = self.stored()
        self.assertNotIn("ciRecheck", state)
        self.assertEqual(sum("unchecked" in line for line in state["tell"]), 2)
        self.assertTrue(engine.ci_wake(PROJECT)["send"])
        self.assertFalse(state["tasks"])

    def test_queue_cap_keeps_a_claimed_checkout_and_reports_the_oldest_unchecked_commit(self):
        state = {"version": 1, "tell": []}
        with patch.object(flow, "MAX_RECHECKS", 2):
            flow.queue_recheck(state, "main", sha="a" * 40, local=True, started=True)
            flow.queue_recheck(state, "main", sha="b" * 40)
            flow.queue_recheck(state, "main", sha="c" * 40)
        self.assertEqual([j["sha"] for j in state["ciRecheck"]], ["a" * 40, "c" * 40])
        self.assertTrue(all(flow.instant(j["at"]) for j in state["ciRecheck"]))
        self.assertIn("b" * 12, state["tell"][0])

    def test_local_checkout_retries_are_bounded_and_a_refusal_is_permanent(self):
        self.bind()
        engine = flow.Flow(self.db)
        self.addCleanup(engine.close)
        for error, tries in ((OSError("offline"), flow.LOCAL_ATTEMPTS), (flow.Refused("unsafe"), 1)):
            self.edited_state(lambda s: s.update(ciOn=False, tell=[], ciRecheck=[
                {"branch": "main", "sha": "a" * 40, "local": True}]))
            with patch.object(engine, "local_recheck", side_effect=error) as run:
                for _ in range(flow.LOCAL_ATTEMPTS + 1):
                    engine.check_branch_ci(PROJECT, background=True)
            self.assertEqual(run.call_count, tries)
            self.assertNotIn("ciRecheck", self.stored())
            self.assertEqual(sum("unchecked" in line for line in self.stored()["tell"]), 1)

    def test_cleanup_error_preserves_the_failed_check_and_next_run_sweeps_only_its_own_leftovers(self):
        self.bind(checks=[{"name": "unit", "argv": [sys.executable, "-c", "print('broken'); exit(1)"]}])
        engine = flow.Flow(self.db)
        self.addCleanup(engine.close)
        sha = git(self.workspace, "rev-parse", "HEAD")
        job = {"branch": "main", "sha": sha, "local": True}
        self.edited_state(lambda s: s.update(ciOn=False, ciRecheck=[job]))
        legacy = self.db.parent / "t3-check-old12345"
        other = self.db.parent / "checks" / "another" / "t3-check-active"
        legacy.mkdir()
        other.mkdir(parents=True)
        with patch.object(tempfile.TemporaryDirectory, "_rmtree", side_effect=PermissionError("busy")):
            engine.check_branch_ci(PROJECT, background=True)
        (fix,) = self.stored()["tasks"].values()
        self.assertIn("broken", fix["brief"])
        self.assertIn("cleanup", health.read(health.record(self.db.parent, "worktree"))["lastError"])
        self.assertFalse(legacy.exists())
        (stale,) = (self.db.parent / "checks" / PROJECT).glob("t3-check-*")
        self.edited_state(lambda s: s.update(ciRecheck=[dict(job, started=True)]))
        engine.check_branch_ci(PROJECT, background=True)
        self.assertFalse(stale.exists())
        self.assertTrue(other.exists())

    def test_late_merge_without_a_sha_finishes_once_and_does_not_queue_a_check(self):
        _, devops, _ = self.to_devops()
        self.worker("take", *devops)
        self.hub.prs[7].update(state="closed", merged=True, mergeCommit=None)
        self.assertTrue(self.worker("merge", *devops)["ok"])
        state = self.stored()
        (task,) = state["tasks"].values()
        self.assertEqual(task["state"], "merged")
        self.assertEqual(state["plans"][task["plan"]]["status"], "done")
        self.assertNotIn("ciRecheck", state)
        engine = flow.Flow(self.db)
        self.addCleanup(engine.close)
        engine.landed({}, state, task, None, None)
        self.assertEqual(sum("Merged PR #7" in line for line in state["tell"]), 1)

    def test_next_checks_ci_after_reenable_even_while_a_local_job_waits_for_the_watcher(self):
        self.bind(checks=[{"name": "unit", "argv": [sys.executable, "-V"]}])
        self.orchestrator("ci", on=False, authorization="Off.")
        local = {"branch": "main", "sha": "a" * 40, "local": True, "at": flow.now()}
        self.edited_state(lambda s: s.update(ciRecheck=[local]))
        self.orchestrator("ci", on=True, authorization="On.")
        with patch.object(flow.Flow, "local_recheck") as run:
            self.assertIn("CI passed on main after turning CI back on.", self.orchestrator("next")["tell"])
            run.assert_not_called()
        self.assertEqual(self.stored()["ciRecheck"], [local])

    def test_short_environment_values_and_trailing_blanks_do_not_hide_the_error(self):
        with patch.dict(os.environ, {"DEMO_KEY": "1", "DEMO_TOKEN": "sample-value"}):
            report = flow.failure_report({"workspace": str(self.workspace), "github": {"repo": REPO}}, {"workers": {}},
                                         {"tail": "1 error\nsample-value" + "\n   " * 10}, "a" * 40)
        self.assertEqual(report["tail"], "1 error\n[redacted]")

    def test_legacy_branch_recheck_can_be_dropped_without_starting_a_fix(self):
        self.bind()
        self.edited_state(lambda s: s.update(ciRecheck={"branch": "main", "workflow": "ci.yml"}))
        self.hub.branch_ci_reply = {"status": "failed", "failed": ["acceptance"]}
        (lead,) = self.start()
        (fix,) = self.status()["tasks"]
        self.assertTrue(self.orchestrator("spec", plan=fix["plan"], drop=True)["ok"])
        self.assertEqual(self.status()["tasks"][0]["state"], "dropped")
        self.assertNotIn("ciRecheck", self.stored())

    def test_turning_ci_back_on_triggers_ci_on_default_branch_and_reports_failure_as_a_new_task(self):
        self.bind()
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off.")["ok"])
        self.hub.branch_ci_reply = {"status": "failed", "failed": ["acceptance"]}
        on = self.orchestrator("ci", on=True, authorization="Turn CI back on.")
        self.assertTrue(on["ok"], on)
        self.assertEqual(self.hub.ci_triggers, [("main", "ci.yml")])
        self.assertEqual(on["ciRun"]["status"], "dispatched")

        # Next wake observes default-branch CI failure and queues a new task to fix it.
        (fix_call,) = self.start()
        self.assertIn("Fix CI on main", fix_call["arguments"]["task"])
        self.assertTrue(any("CI failed on main after turning CI back on" in line for line in self.last_step["tell"]),
                        self.last_step["tell"])
        self.assertNotIn("ciRecheck", self.stored())

        # Immediate failure reported by trigger_ci also queues a new task immediately.
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Turn CI off again.")["ok"])
        self.hub.ci_trigger_reply = {"status": "failed", "workflow": "ci.yml", "conclusion": "failure"}
        on2 = self.orchestrator("ci", on=True, authorization="Turn CI on again.")
        self.assertTrue(on2.get("ciFailureTask"))
        self.assertEqual(self.stored()["tasks"][on2["ciFailureTask"]]["type"], "bug")
        self.assertTrue(any(t["id"] == on2["ciFailureTask"] and t["task"] == "Fix CI on main"
                            for t in self.status()["tasks"]))

        # When default-branch CI passes on recheck, no failure task is created and the user is told.
        self.assertTrue(self.orchestrator("ci", on=False, authorization="Off once more.")["ok"])
        self.hub.ci_trigger_reply = {"status": "dispatched", "workflow": "ci.yml"}
        self.hub.branch_ci_reply = {"status": "passed", "failed": []}
        before = len(self.status()["tasks"])
        self.assertTrue(self.orchestrator("ci", on=True, authorization="On once more.")["ok"])
        step = self.orchestrator("next")
        self.assertIn("CI passed on main after turning CI back on.", step["tell"])
        self.assertEqual(len(self.status()["tasks"]), before)

    def test_orchestrator_pick_queues_t3_thread_configure_replaces_unmade_and_done_records_it(self):
        self.assertNotIn("orchestrator", flow.ROLES)
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()

        # Before any pick, status and settings both show "set in T3" with no effort.
        self.assertEqual(self.status()["models"]["orchestrator"],
                         {"model": "set in T3", "modelSource": "default", "effort": None, "effortSource": "default"})
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        self.addCleanup(engine.close)
        self.assertEqual(engine.settings(PROJECT)["models"]["orchestrator"],
                         {"model": "set in T3", "modelSource": "default", "effort": None, "effortSource": "default"})

        # Pick Claude with effort -> queues one t3_thread_configure call with worker=None and provider options.
        picked = self.orchestrator("pick", role="orchestrator", model="claude-opus-5-5", effort="ultrathink",
                                   authorization="Switch orchestrator to opus ultrathink.")
        self.assertTrue(picked["ok"], picked)
        self.assertEqual(picked["model"], "claude-opus-5-5")
        self.assertEqual(picked["effort"], "ultrathink")
        self.assertEqual(picked["warn"], [])
        (first_call,) = self.orchestrator("next")["calls"]
        self.assertEqual(first_call["call"], "orchestrator-model")
        self.assertIsNone(first_call["worker"])
        self.assertEqual(first_call["tool"], "t3_thread_configure")
        self.assertEqual(first_call["arguments"]["threadId"], ORCH)
        self.assertEqual(first_call["arguments"]["modelSelection"], {
            "instanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"effort": "ultrathink"},
        })
        first_req_id = first_call["arguments"]["clientRequestId"]
        self.assertTrue(first_req_id)

        # A newer change before done replaces the older unmade call with a fresh clientRequestId.
        second = self.orchestrator("pick", role="orchestrator", model="gpt-6.2-astra", effort="xhigh",
                                   authorization="Actually use astra xhigh.")
        self.assertTrue(second["ok"], second)
        (second_call,) = self.orchestrator("next")["calls"]
        self.assertEqual(second_call["call"], "orchestrator-model")
        self.assertEqual(second_call["arguments"]["modelSelection"], {
            "instanceId": "codex", "model": "gpt-6.2-astra",
            "options": {"serviceTier": "default", "reasoningEffort": "xhigh"},
        })
        self.assertNotEqual(second_call["arguments"]["clientRequestId"], first_req_id)

        # done records the worker=None call cleanly and status/settings show the pick.
        done = self.orchestrator("done", results=[{"call": "orchestrator-model"}])
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["recorded"], ["orchestrator-model"])
        self.assertEqual(self.orchestrator("next")["calls"], [])
        self.assertEqual(self.status()["models"]["orchestrator"],
                         {"model": "gpt-6.2-astra", "modelSource": "pick", "effort": "xhigh", "effortSource": "pick"})
        self.assertEqual(engine.settings(PROJECT)["models"]["orchestrator"],
                         {"model": "gpt-6.2-astra", "modelSource": "pick", "effort": "xhigh", "effortSource": "pick"})

        # Antigravity (thought_level) and goose (thinking vs non-thinking) reuse selection()'s provider options.
        self.assertTrue(self.orchestrator("pick", role="orchestrator", model="gemini-4-neon", effort="xhigh",
                                          authorization="Use neon.")["ok"])
        (ag_call,) = self.orchestrator("next")["calls"]
        self.assertEqual(ag_call["arguments"]["modelSelection"], {
            "instanceId": "antigravity", "model": "gemini-4-neon", "options": {"thought_level": "xhigh"},
        })
        self.assertTrue(self.orchestrator("pick", role="orchestrator", model="anthropic/claude-sonnet-4", effort="high",
                                          authorization="Use goose sonnet.")["ok"])
        (goose_think,) = self.orchestrator("next")["calls"]
        self.assertEqual(goose_think["arguments"]["modelSelection"], {
            "instanceId": "acpRegistry_goose", "model": "anthropic/claude-sonnet-4",
            "options": {"provider": "openrouter", "thinking_effort": "high"},
        })
        self.assertTrue(self.orchestrator("pick", role="orchestrator", model="qwen/qwen3.8-max",
                                          authorization="Use qwen max.")["ok"])
        (goose_plain,) = self.orchestrator("next")["calls"]
        self.assertEqual(goose_plain["arguments"]["modelSelection"], {
            "instanceId": "acpRegistry_goose", "model": "qwen/qwen3.8-max",
            "options": {"provider": "openrouter"},
        })
        self.assertFalse(self.orchestrator("pick", role="orchestrator", effort="high",
                                           authorization="High effort on qwen.")["ok"])

        # Clearing removes any unmade call, queues nothing, and says the thread keeps whatever model it has.
        cleared = self.orchestrator("pick", role="orchestrator", model="default",
                                    authorization="Clear orchestrator pick.")
        self.assertTrue(cleared["ok"], cleared)
        self.assertEqual(cleared["model"], "set in T3")
        self.assertEqual(cleared["modelSource"], "default")
        self.assertIsNone(cleared["effort"])
        self.assertIn("keeps whatever model", cleared["note"])
        self.assertEqual(self.orchestrator("next")["calls"], [])
        self.assertFalse(self.orchestrator("pick", role="orchestrator", effort="high",
                                           authorization="Effort without model.")["ok"])

        # Dashboard apply wakes when orchestrator is set, and does not wake when cleared.
        dash_set = engine.dashboard(PROJECT, {"op": "pick", "role": "orchestrator", "model": "claude-opus-5-5", "effort": "high"})
        self.assertTrue(dash_set["wake"])
        self.assertEqual(dash_set["model"], "claude-opus-5-5")
        self.assertEqual(len(self.orchestrator("next")["calls"]), 1)
        dash_clear = engine.dashboard(PROJECT, {"op": "pick", "role": "orchestrator", "model": "default"})
        self.assertFalse(dash_clear["wake"])
        step = self.orchestrator("next")
        self.assertEqual(step["calls"], [])
        self.assertTrue(any("keeps whatever model" in line for line in step["tell"]), step["tell"])

        # Workers are completely unaffected by an orchestrator pick.
        self.assertTrue(self.orchestrator("pick", role="orchestrator", model="claude-opus-5-5", effort="high",
                                          authorization="Set orchestrator again.")["ok"])
        self.assertTrue(self.orchestrator("done", results=[{"call": "orchestrator-model"}])["ok"])
        self.assertTrue(self.orchestrator("queue_set", plans=[{
            "plan": "M1", "owns": ["src/"], "dependsOn": [],
            "tasks": [{"task": "Fix login", "brief": "Fix login."}],
        }])["ok"])
        (worker_call,) = self.orchestrator("next")["calls"]
        self.assertEqual(worker_call["tool"], "delegate_task")
        self.assertIn(worker_call["arguments"]["target"]["model"], flow.PAIR)

    def test_new_project_seeds_picks_from_shared_model_defaults_and_ignores_broken_file(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.db.parent.mkdir(parents=True, exist_ok=True)
        defaults_path = self.db.parent / "model-defaults.json"
        defaults_path.write_text(json.dumps({
            "orchestrator": {"model": "claude-opus-5-5", "provider": "claudeAgent", "thinking": True,
                             "efforts": CLAUDE_EFFORTS, "effort": "high"},
            "reviewer": {"model": "claude-sonnet-5-5", "provider": "claudeAgent", "thinking": True,
                         "efforts": CLAUDE_EFFORTS, "effort": "medium"},
            "implementer": {"pairEfforts": {"gemini-4-neon": "high"}},
        }), encoding="utf-8")

        self.bind()
        models = self.status()["models"]
        self.assertEqual(models["orchestrator"],
                         {"model": "claude-opus-5-5", "modelSource": "pick", "effort": "high", "effortSource": "pick"})
        self.assertEqual(models["reviewer"],
                         {"model": "claude-sonnet-5-5", "modelSource": "pick", "effort": "medium", "effortSource": "pick"})
        self.assertEqual(models["implementer"]["efforts"]["gemini-4-neon"], "high")
        (call,) = self.orchestrator("next")["calls"]
        self.assertEqual(call["tool"], "t3_thread_configure")
        self.assertEqual(call["arguments"]["modelSelection"]["model"], "claude-opus-5-5")

        # Updating model-defaults.json later does not change an existing project's model resolution.
        defaults_path.write_text(json.dumps({
            "reviewer": {"model": "gemini-4-neon", "provider": "antigravity", "thinking": True,
                         "efforts": ["low", "medium", "high", "xhigh"], "effort": "low"},
        }), encoding="utf-8")
        self.assertEqual(self.status()["models"]["reviewer"]["model"], "claude-sonnet-5-5")

        # Several implementer models seed too, with or without T3's lists; an effort for another model is left out.
        crew = [{"model": m, "provider": p, "thinking": True, "efforts": ["low", "high", "xhigh"]}
                for m, p in (("gpt-6.2-astra", "codex"), ("gemini-4-neon", "antigravity"))]
        saved = {"models": crew, "pairEfforts": {"gemini-4-neon": "low", "claude-opus-5-5": "low"}}
        for lists in (flow.t3_lists()[0], None):
            seeded = flow.seed_pick_from_default("implementer", saved, flow.DEFAULTS, lists)
            self.assertEqual([m["model"] for m in seeded["models"]], ["gpt-6.2-astra", "gemini-4-neon"])
            self.assertEqual(seeded["pairEfforts"], {"gemini-4-neon": "low"})
        self.assertEqual(flow.seed_pick_from_default("implementer", {"models": ["broken"]}, flow.DEFAULTS, None), {})

        # A broken model-defaults.json is tolerated cleanly on init for a new project.
        defaults_path.write_text("{broken json", encoding="utf-8")
        res = self.call({"op": "init", "projectId": "proj-2", "threadId": "orch-2",
                         "workspace": str(self.workspace), "repo": REPO, "requiredChecks": ["acceptance"],
                         "noChecksReason": "Test", "docs": False})
        self.assertTrue(res["ok"], res)
        st2 = self.call({"op": "status", "projectId": "proj-2", "threadId": "orch-2"})
        self.assertEqual(st2["models"]["orchestrator"]["model"], "set in T3")
        self.assertEqual(st2["models"]["reviewer"]["modelSource"], "default")

    # Restarting working workers on model or effort pick changes.

    def test_implementer_pick_sends_restart_save_and_worker_saved_replaces_with_branch_in_brief(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fix login")
        (impl,) = self.start()
        w1, tok1 = worker_command(impl)
        self.assertEqual(impl["arguments"]["target"]["model"], "claude-opus-5-5")

        picked = self.orchestrator("pick", role="implementer", model="gpt-6.2-sol", effort="high",
                                   authorization="Switch implementer to Sol high.")
        self.assertTrue(picked["ok"], picked)
        self.assertEqual(picked["restarting"], [{
            "id": w1, "role": "implementer", "task": "Fix login",
            "oldModel": "claude-opus-5-5", "oldEffort": "xhigh",
            "newModel": "gpt-6.2-sol", "newEffort": "high",
        }])
        step = self.orchestrator("next")
        (save_call,) = step["calls"]
        self.assertEqual(save_call["tool"], "t3_thread_send")
        self.assertEqual(save_call["arguments"]["mode"], "restart")
        self.assertIn("worker saved", save_call["arguments"]["message"])
        self.assertIn("--branch", save_call["arguments"]["message"])
        self.assertTrue(any("Restarting the implementer of Fix login (M30) on gpt-6.2-sol (high) after it saves its work."
                            in line for line in step["tell"]), step["tell"])
        self.assertTrue(self.orchestrator("done", results=[{"call": save_call["call"], "taskId": "run-save-1"}])["ok"])

        # A branch that does not exist on GitHub is refused with clear instructions.
        refused = self.worker("saved", w1, tok1, "--branch", "t3/not-pushed")
        self.assertFalse(refused["ok"])
        self.assertIn("git push", refused["error"])
        # Implementer must supply --branch and cannot pass the default branch.
        self.assertFalse(self.worker("saved", w1, tok1)["ok"])
        self.assertFalse(self.worker("saved", w1, tok1, "--branch", "main")["ok"])

        # Commit and push work to t3/w1, then run worker saved --branch t3/w1.
        _, _, tree = self.work(impl, {"src/login.ts": "export const a = 2;\n"})
        saved = self.worker("saved", w1, tok1, "--branch", f"t3/{w1}")
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["branch"], f"t3/{w1}")

        # Next cancels the old worker and starts a new implementer on gpt-6.2-sol (high) whose brief names the branch.
        step2 = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in step2["calls"]], ["task_cancel", "delegate_task"])
        cancel, fresh = step2["calls"]
        self.assertEqual(cancel["worker"], w1)
        self.assertEqual(fresh["arguments"]["target"], {
            "providerInstanceId": "codex", "model": "gpt-6.2-sol",
            "options": {"serviceTier": "default", "reasoningEffort": "high"},
        })
        self.assertIn(f"t3/{w1}", fresh["arguments"]["task"])
        self.assertIn("fetch it, check it out, and continue from it", fresh["arguments"]["task"])
        self.assertTrue(self.orchestrator("done", results=[
            {"call": cancel["call"]},
            {"call": fresh["call"], "taskId": "run-2", "childThreadId": "child-w2"},
        ])["ok"])

        # Bookkeeping: replacement counts as no review round, no block, no quiet replacement, no quota stop.
        task = next(iter(self.stored()["tasks"].values()))
        self.assertEqual(task.get("rounds", 0), 0)
        self.assertFalse(task.get("stops"))
        self.assertFalse(task.get("quietReplaced"))
        self.assertFalse(any(h["to"] == "blocked" for h in task["history"]))

        # When a PR already exists and a task pick changes the implementer again, the new brief continues on that PR.
        w2, tok2 = worker_command(fresh)
        self.hub.open(7, f"t3/{w1}", ["src/login.ts"])
        self.assertTrue(self.worker("pr", w2, tok2, "--pr", "7", path=tree)["ok"])
        (rev,) = self.start()
        self.assertTrue(self.worker("review", *worker_command(rev), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        (fix_call,) = self.start()
        self.assertEqual(fix_call["tool"], "t3_thread_send")
        picked2 = self.orchestrator("pick", task="Fix login", role="implementer", model="claude-sonnet-5-5",
                                    effort="medium", authorization="Sonnet finishes PR 7.")
        self.assertEqual(len(picked2["restarting"]), 1)
        (save2,) = self.start()
        self.assertEqual(save2["arguments"]["mode"], "restart")
        self.assertTrue(self.worker("saved", w2, tok2, "--branch", f"t3/{w1}")["ok"])
        cancel2, fresh2 = self.start()
        self.assertEqual((cancel2["tool"], fresh2["tool"]), ("task_cancel", "delegate_task"))
        self.assertEqual(fresh2["arguments"]["target"]["model"], "claude-sonnet-5-5")
        self.assertIn("PR #7", fresh2["arguments"]["task"])
        self.assertIn(f"t3/{w1}", fresh2["arguments"]["task"])
        self.assertEqual(fresh2["arguments"]["task"].count(LESSON), 1)
        self.assertIn("docs/lessons.md", fresh2["arguments"]["task"])
        self.assertEqual(next(iter(self.stored()["tasks"].values())).get("rounds"), 1, "model change adds no review round")

    def test_model_change_save_timeout_and_turn_end_without_saved_still_replace_with_tell_line(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Task A", "Task B")
        call_a, call_b = self.start()
        w_a, _ = worker_command(call_a)
        w_b, _ = worker_command(call_b)
        start_time = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)

        # Case 1: worker does not run worker saved within 10 minutes -> replaced anyway with tell line.
        with patch.object(flow, "now", return_value=start_time.isoformat(timespec="seconds")):
            picked_a = self.orchestrator("pick", task="Task A", role="implementer", model="gpt-6.2-sol", effort="high",
                                         authorization="Use Sol for A.")
            self.assertEqual(len(picked_a["restarting"]), 1)
            (save_a,) = self.orchestrator("next")["calls"]
            # Simulate T3 returning no new taskId on restart: the interrupted original turn's ended must be ignored.
            self.assertTrue(self.orchestrator("done", results=[{"call": save_a["call"]}])["ok"])
            task_id_a = self.stored()["workers"][w_a]["taskIds"][-1]
            interrupted = self.orchestrator("ended", taskId=task_id_a, status="cancelled",
                                            at=(start_time + timedelta(seconds=5)).isoformat(timespec="seconds"))
            self.assertTrue(interrupted.get("interrupted"))

        with patch.object(flow, "now", return_value=(start_time + timedelta(minutes=9)).isoformat(timespec="seconds")):
            self.assertEqual(self.orchestrator("next")["calls"], [], "not timed out yet before 10 minutes")

        with patch.object(flow, "now", return_value=(start_time + timedelta(minutes=10)).isoformat(timespec="seconds")):
            step = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in step["calls"]], ["task_cancel", "delegate_task"])
        self.assertEqual(step["calls"][0]["worker"], w_a)
        self.assertEqual(step["calls"][1]["arguments"]["target"]["model"], "gpt-6.2-sol")
        self.assertTrue(any("unsaved work may be lost" in line for line in step["tell"]), step["tell"])
        self.assertTrue(self.orchestrator("done", results=[
            {"call": step["calls"][0]["call"]},
            {"call": step["calls"][1]["call"], "taskId": "run-a2", "childThreadId": "child-a2"},
        ])["ok"])

        # Case 2: worker's save turn ends without running worker saved -> replaced anyway with tell line, no nudge/block.
        with patch.object(flow, "now", return_value=start_time.isoformat(timespec="seconds")):
            picked_b = self.orchestrator("pick", task="Task B", role="implementer", model="claude-sonnet-5-5",
                                         effort="medium", authorization="Use Sonnet for B.")
            self.assertEqual(len(picked_b["restarting"]), 1)
            (save_b,) = self.orchestrator("next")["calls"]
            self.assertTrue(self.orchestrator("done", results=[{"call": save_b["call"], "taskId": "run-save-b"}])["ok"])
            self.assertTrue(self.orchestrator("ended", taskId="run-save-b", status="completed")["ok"])
            step_b = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in step_b["calls"]], ["delegate_task"], "no nudge, direct replacement")
        self.assertEqual(step_b["calls"][0]["arguments"]["target"]["model"], "claude-sonnet-5-5")
        self.assertTrue(any("unsaved work may be lost" in line for line in step_b["tell"]), step_b["tell"])
        task_b = next(t for t in self.stored()["tasks"].values() if t["task"] == "Task B")
        self.assertNotEqual(task_b["state"], "blocked")
        self.assertEqual(self.stored()["workers"][w_b]["job"].get("nudged", 0), 0)

    def test_reviewer_and_lead_pick_changes_replace_at_once_respecting_other_family(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        _, review, tree = self.to_review()
        w_rev, _ = worker_command(review)
        head = git(tree, "rev-parse", "HEAD")
        # Implementer was claude-opus-5-5 (Anthropic); default reviewer is gpt-6.2-astra (OpenAI).
        self.assertEqual(review["arguments"]["target"]["model"], "gpt-6.2-astra")

        # Pick a reviewer of another family (gemini-4-neon, Google) -> cancelled and replaced at once, no save prompt.
        picked = self.orchestrator("pick", role="reviewer", model="gemini-4-neon", effort="high",
                                   authorization="Use Neon for review.")
        self.assertTrue(picked["ok"], picked)
        self.assertEqual(picked["restarting"], [{
            "id": w_rev, "role": "reviewer", "task": "Fix the login typo",
            "oldModel": "gpt-6.2-astra", "oldEffort": "xhigh",
            "newModel": "gemini-4-neon", "newEffort": "high",
        }])
        step = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in step["calls"]], ["task_cancel", "delegate_task"])
        self.assertEqual(step["calls"][0]["worker"], w_rev)
        self.assertEqual(step["calls"][1]["arguments"]["target"]["model"], "gemini-4-neon")
        self.assertIn(head, step["calls"][1]["arguments"]["task"], "new reviewer reviews the same head")
        self.assertTrue(self.orchestrator("done", results=[
            {"call": step["calls"][0]["call"]},
            {"call": step["calls"][1]["call"], "taskId": "run-rev-2", "childThreadId": "child-rev-2"},
        ])["ok"])
        task = next(iter(self.stored()["tasks"].values()))
        self.assertEqual(task.get("rounds", 0), 0, "replacing reviewer counts as no review round")

        # Now pick a same-family reviewer (claude-sonnet-5-5, Anthropic) at the same effort (high):
        # other_family moves it to gemini-4-neon (best-scored non-Anthropic reviewer) at high -> UNCHANGED, no restart!
        same_fam = self.orchestrator("pick", role="reviewer", model="claude-sonnet-5-5", effort="high",
                                     authorization="Use Sonnet.")
        self.assertEqual(same_fam["restarting"], [], "other_family keeps gemini-4-neon at high")
        self.assertEqual(self.orchestrator("next")["calls"], [])

        # Changing effort while still moved by other_family DOES restart gemini-4-neon at the new effort.
        diff_eff = self.orchestrator("pick", role="reviewer", effort="medium", authorization="Medium effort.")
        self.assertEqual(len(diff_eff["restarting"]), 1)
        self.assertEqual((diff_eff["restarting"][0]["newModel"], diff_eff["restarting"][0]["newEffort"]),
                         ("gemini-4-neon", "medium"))
        step2 = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in step2["calls"]], ["task_cancel", "delegate_task"])
        self.assertEqual(step2["calls"][1]["arguments"]["target"], {
            "providerInstanceId": "antigravity", "model": "gemini-4-neon", "options": {"thought_level": "medium"},
        })
        self.assertTrue(self.orchestrator("done", results=[
            {"call": step2["calls"][0]["call"]},
            {"call": step2["calls"][1]["call"], "taskId": "run-rev-3", "childThreadId": "child-rev-3"},
        ])["ok"])

        # Working lead: cancelled and replaced at once via restart_lead path, keeping earlier draft & user answers.
        self.assertTrue(self.orchestrator("spec", plan="M31", request="Add billing page.")["ok"])
        lead_calls = self.start()
        (lead_call,) = [c for c in lead_calls if c["tool"] == "delegate_task"]
        w_lead, tok_lead = worker_command(lead_call)
        spec_file = Path(self.tmp.name) / "spec.json"
        spec_file.write_text(json.dumps({
            "goal": "Add billing page", "inScope": ["UI"], "outOfScope": [], "questions": [],
            "owns": ["src/"], "dependsOn": [],
            "tasks": [{"task": "Build billing", "type": "feature", "brief": "Build it.", "note": {
                "change": "Add billing.", "rules": ["Keep it simple"], "tests": ["Test billing"],
                "mustNotChange": ["Login"],
            }}],
        }), encoding="utf-8")
        self.assertTrue(self.worker("submit", w_lead, tok_lead, "--file", str(spec_file))["ok"])
        (ask,) = self.orchestrator("next")["ask"]
        self.assertTrue(self.orchestrator("answer", ask=ask["id"], answer="Also include invoices.")["ok"])
        (revise_call,) = self.start()
        self.assertEqual(revise_call["tool"], "t3_thread_send")

        lead_pick = self.orchestrator("pick", role="lead", model="claude-sonnet-5-5", effort="max",
                                      authorization="Use Sonnet max for lead.")
        self.assertTrue(lead_pick["ok"], lead_pick)
        self.assertEqual(lead_pick["restarting"], [{
            "id": w_lead, "role": "lead", "task": "M31",
            "oldModel": "claude-opus-5-5", "oldEffort": "high",
            "newModel": "claude-sonnet-5-5", "newEffort": "max",
        }])
        lead_step = self.orchestrator("next")
        self.assertEqual([c["tool"] for c in lead_step["calls"]], ["task_cancel", "delegate_task"])
        self.assertEqual(lead_step["calls"][0]["worker"], w_lead)
        self.assertEqual(lead_step["calls"][1]["arguments"]["target"], {
            "providerInstanceId": "claudeAgent", "model": "claude-sonnet-5-5", "options": {"effort": "max"},
        })
        self.assertIn("Add billing page", lead_step["calls"][1]["arguments"]["task"])
        self.assertIn("Also include invoices.", lead_step["calls"][1]["arguments"]["task"])

    def test_docs_and_devops_pick_changes_save_and_restart_with_optional_devops_branch(self):
        self.t3_caches(goose=GOOSE_LIST + PAID_LIST, antigravity=ANTIGRAVITY_LIST)
        # DevOps worker holding a merging task runs worker saved without --branch and is replaced.
        _, (w_dev, tok_dev), _ = self.to_devops(docs=True)
        self.assertEqual(self.worker("take", w_dev, tok_dev)["job"], "merge")
        dev_pick = self.orchestrator("pick", role="devops", model="claude-opus-5-5", effort="high",
                                     authorization="Use Opus for DevOps.")
        self.assertTrue(dev_pick["ok"], dev_pick)
        self.assertEqual(dev_pick["restarting"], [{
            "id": w_dev, "role": "devops", "task": "Fix the login typo",
            "oldModel": "claude-sonnet-5-5", "oldEffort": "high",
            "newModel": "claude-opus-5-5", "newEffort": "high",
        }])
        (save_dev,) = self.start()
        self.assertEqual(save_dev["tool"], "t3_thread_send")
        self.assertEqual(save_dev["arguments"]["mode"], "restart")
        saved_dev = self.worker("saved", w_dev, tok_dev)
        self.assertTrue(saved_dev["ok"], saved_dev)
        cancel_dev, fresh_dev = self.start()
        self.assertEqual((cancel_dev["tool"], fresh_dev["tool"]), ("task_cancel", "delegate_task"))
        self.assertEqual(fresh_dev["arguments"]["target"]["model"], "claude-opus-5-5")
        self.assertIn("saved", fresh_dev["arguments"]["task"])

        # Complete merge so plan moves to docs worker, then change docs model.
        w_dev2, tok_dev2 = worker_command(fresh_dev)
        job = self.worker("take", w_dev2, tok_dev2)
        self.assertEqual(job["job"], "merge")
        self.hub.checks_on[job["head"]] = {"acceptance": "success"}
        self.assertEqual(self.worker("update", w_dev2, tok_dev2)["result"], "current")
        self.assertTrue(self.worker("merge", w_dev2, tok_dev2)["ok"])
        (docs_call,) = self.start()
        w_docs, tok_docs = worker_command(docs_call)

        docs_pick = self.orchestrator("pick", role="docs", model="claude-sonnet-5-5", effort="medium",
                                      authorization="Use Sonnet for docs.")
        self.assertTrue(docs_pick["ok"], docs_pick)
        self.assertEqual(len(docs_pick["restarting"]), 1)
        self.assertEqual(docs_pick["restarting"][0]["role"], "docs")
        (save_docs,) = self.start()
        self.assertEqual(save_docs["arguments"]["mode"], "restart")
        _, _, docs_tree = self.work(docs_call, {"README.md": "# Updated\n"})
        self.assertTrue(self.worker("saved", w_docs, tok_docs, "--branch", f"t3/{w_docs}")["ok"])
        cancel_docs, fresh_docs = self.start()
        self.assertEqual((cancel_docs["tool"], fresh_docs["tool"]), ("task_cancel", "delegate_task"))
        self.assertEqual(fresh_docs["arguments"]["target"]["model"], "claude-sonnet-5-5")
        self.assertIn(f"t3/{w_docs}", fresh_docs["arguments"]["task"])

    def test_unchanged_effective_model_pair_default_and_paused_binding_restart_nothing(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.queue("Fix login")
        (impl,) = self.start()
        w1, _ = worker_command(impl)
        self.assertEqual(impl["arguments"]["target"]["model"], "claude-opus-5-5")

        # Implementer on default pair: pair-default no-op and changing the OTHER pair model's effort restart nothing.
        noop = self.orchestrator("pick", role="implementer", model="default", authorization="Keep pair.")
        self.assertEqual(noop["restarting"], [])
        other_pair = self.orchestrator("pick", role="implementer", efforts={"gemini-4-neon": "medium"},
                                       authorization="Neon medium.")
        self.assertEqual(other_pair["restarting"], [])
        self.assertEqual(self.orchestrator("next")["calls"], [])

        # Dashboard dryRun reports restarting workers without mutating state.
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        self.addCleanup(engine.close)
        before_version = self.stored()["version"]
        dry = engine.dashboard(PROJECT, {"dryRun": True, "changes": [
            {"op": "pick", "role": "implementer", "efforts": {"claude-opus-5-5": "medium"}},
        ]})
        self.assertTrue(dry["wake"])
        self.assertEqual(len(dry["results"][0]["restarting"]), 1)
        self.assertEqual(dry["results"][0]["restarting"][0]["id"], w1)
        self.assertEqual(dry["results"][0]["restarting"][0]["newEffort"], "medium")
        self.assertEqual(self.stored()["version"], before_version, "dryRun saves nothing")
        self.assertEqual(self.orchestrator("next")["calls"], [], "dryRun queues nothing")

        # Paused binding: even with a working worker, pick restarts nothing.
        self.assertTrue(self.orchestrator("control", action="pause")["ok"])
        paused_pick = self.orchestrator("pick", role="implementer", model="gpt-6.2-sol", effort="high",
                                        authorization="Use Sol while paused.")
        self.assertTrue(paused_pick["ok"], paused_pick)
        self.assertEqual(paused_pick["restarting"], [])
        self.assertEqual(self.orchestrator("next")["calls"], [])

        # Stopped binding: pick restarts nothing.
        self.assertTrue(self.orchestrator("control", action="stop", authorization="Stop.")["ok"])
        (cancel,) = self.orchestrator("next")["calls"]
        self.assertTrue(self.orchestrator("done", results=[{"call": cancel["call"]}])["ok"])
        stopped_pick = self.orchestrator("pick", role="implementer", model="claude-sonnet-5-5", effort="high",
                                         authorization="Use Sonnet while stopped.")
        self.assertTrue(stopped_pick["ok"], stopped_pick)
        self.assertEqual(stopped_pick["restarting"], [])
        self.assertEqual(self.orchestrator("next")["calls"], [])


    # Jev's effort choice: the jevEffort switch, off by default.

    def sizer(self, config, context, role, sizing=None, choose=True):
        """Jev with its effort choice: the role's model as advise answers it, and the level and effort size_answer
        gives for the task (by its name, else "*"). Each call is kept in self.sized as (role, task, asked for a model)."""
        self.sized = [*getattr(self, "sized", []), (role, context.get("request"), choose)]
        if getattr(self, "jev_down", False):
            raise RuntimeError("Jev gave no advice: connection_error")
        answer = {role: self.jev_answer[role]} if choose and role in self.jev_answer else {}
        if sizing:
            self.offered = list(sizing["efforts"])
            answer["sizing"] = dict(self.size_answer.get((role, context.get("request")))
                                    or self.size_answer.get(context.get("request")) or self.size_answer["*"])
        return {**answer, "usage": {"input_tokens": 20, "output_tokens": 10}}

    def jev_effort(self, level="small", effort="medium", **answers):
        """Jev's effort choice on, Jev answering level and effort for every task but those named in answers."""
        self.advise = self.sizer
        self.size_answer = {"*": {"level": level, "effort": effort}, **answers}
        turned = self.orchestrator("jevEffort", on=True, authorization="Let Jev choose the effort.")
        self.assertTrue(turned["ok"], turned)
        self.assertEqual(turned["jevEffort"], True)

    @staticmethod
    def effort_of(call):
        """The effort a delegate call starts its worker at, whatever its provider calls the option."""
        options = call["arguments"]["target"]["options"]
        return next(options[key] for key in ("effort", "reasoningEffort", "thought_level", "thinking_effort") if key in options)

    def sized_review(self, task="Fix the login typo", owns=("src/",), **sizing):
        """One task queued under Jev's effort choice, implemented and in review. Returns (implementer, reviewer, tree)."""
        self.bind()
        self.jev_effort(**sizing)
        self.queue(task, owns=owns)
        (call,) = self.start()
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        return call, review, tree

    def jev_failures(self):
        return health.read(health.record(self.db.parent, "jev")).get("failures", 0)

    def test_with_jevs_effort_choice_off_every_worker_starts_at_its_usual_effort_and_jev_is_not_asked(self):
        self.advise = self.sizer
        self.size_answer = {"*": {"level": "small", "effort": "low"}}
        call, review, _ = self.to_review()
        self.assertEqual((self.effort_of(call), self.effort_of(review)), ("xhigh", "xhigh"))
        self.assertEqual(getattr(self, "sized", []), [], "Jev is asked only for a stand-in at a usage limit")
        self.assertIs(self.status()["jevEffort"], False)
        self.assertNotIn("jev", self.stored()["tasks"]["t1"])
        self.assertEqual(self.jev_failures(), 0)

    def test_jev_sizes_each_task_and_its_implementer_runs_at_the_levels_usual_effort(self):
        self.bind()
        self.jev_effort(**{"Fix the footer typo": {"level": "small", "effort": "medium"},
                           "Add the footer links": {"level": "medium", "effort": "high"},
                           "Build the footer editor": {"level": "large", "effort": "xhigh"}})
        self.queue("Fix the footer typo", "Add the footer links", "Build the footer editor")
        calls = self.start()
        found = {next(t for t in ("typo", "links", "editor") if t in c["arguments"]["title"]): self.effort_of(c) for c in calls}
        self.assertEqual(found, {"typo": "medium", "links": "high", "editor": "xhigh"})
        self.assertEqual(sorted(choose for _, _, choose in self.sized), [False] * 3, "the pair's model is set; Jev sizes alone")
        self.assertEqual(self.offered, list(flow.EFFORTS), "every effort while T3's lists are not here")
        self.assertIn("Implementer for Fix the footer typo (M30) started on claude-opus-5-5 at medium, Jev's effort for a "
                      "small task (taking turns with gemini-4-neon).", self.last_done["tell"])
        kept = self.stored()["tasks"]
        self.assertEqual({t["task"]: t["jev"]["implementer"] for t in kept.values()},
                         {"Fix the footer typo": {"level": "small", "effort": "medium"},
                          "Add the footer links": {"level": "medium", "effort": "high"},
                          "Build the footer editor": {"level": "large", "effort": "xhigh"}})
        self.assertIs(self.status()["jevEffort"], True)

    def test_jevs_effort_offer_is_the_efforts_the_workers_model_takes(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        self.bind()
        self.jev_effort()
        self.queue("Fix the footer typo")
        self.start()
        self.assertEqual(self.offered, ["low", "medium", "high", "xhigh", "max"], "Opus or Neon, as T3 lists them")

    def test_a_reviewer_never_runs_below_high_whatever_jev_picks(self):
        call, review, _ = self.sized_review(level="small", effort="medium")
        self.assertEqual((self.effort_of(call), self.effort_of(review)), ("medium", "high"))
        self.assertEqual(self.stored()["tasks"]["t1"]["jev"]["reviewer"], {"level": "small", "effort": "medium"})
        self.assertIn("Reviewer for Fix the login typo (M30) started on gpt-6.2-astra at high, Jev's effort for a small "
                      "task (the default).", self.last_done["tell"])

    def test_a_task_touching_security_data_loss_migrations_auth_sync_or_money_is_large(self):
        for name, owns in (("Rotate the session secret for security", ("src/",)), ("Add the user table", ("db/migrations/",)),
                           ("Sync the drafts", ("src/",)), ("Fix the OAuth callback", ("src/",)),
                           ("Show the refund total", ("src/",)), ("Guard against data loss on save", ("src/",))):
            with self.subTest(name):
                task = {"task": name, "owns": list(owns)}
                self.assertTrue(flow.risky(task))
                self.assertEqual(flow.sized_effort("implementer", task, {"level": "small", "effort": "low"}, []),
                                 ("xhigh", "large"))
        for name in ("Fix the login typo", "Rename the author field", "Add the footer links"):
            self.assertFalse(flow.risky({"task": name, "owns": ["src/"]}), name)
        call, review, _ = self.sized_review(task="Store payments in cents", level="small", effort="medium")
        self.assertEqual((self.effort_of(call), self.effort_of(review)), ("xhigh", "xhigh"))
        self.assertIn("at xhigh, Jev's effort for a large task", " ".join(self.last_done["tell"]))

    def test_your_effort_pick_for_the_task_the_role_or_a_pair_model_wins_over_jev(self):
        self.bind()
        self.jev_effort(level="large", effort="xhigh")
        self.assertTrue(self.orchestrator("pick", role="reviewer", effort="low", authorization="Review at low.")["ok"])
        self.assertTrue(self.orchestrator("pick", role="implementer", efforts={"claude-opus-5-5": "medium"},
                                          authorization="Opus at medium.")["ok"])
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual((call["arguments"]["target"]["model"], self.effort_of(call)), ("claude-opus-5-5", "medium"))
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.assertEqual(self.effort_of(review), "low", "the user's pick is below the reviewer's floor and still wins")
        self.assertEqual([role for role, _, _ in self.sized], ["implementer"], "nothing to ask for the reviewer")
        self.assertNotIn("reviewer", self.stored()["tasks"]["t1"].get("jev", {}))
        self.assertNotIn("Jev's effort", " ".join(self.last_done["tell"]))
        self.assertEqual(flow.sized_effort("reviewer", {"task": "x"}, {"level": "small", "effort": "low"}, []),
                         ("high", "small"))

    def test_a_task_pick_of_effort_wins_over_jev_too(self):
        self.bind()
        self.jev_effort(level="large", effort="xhigh")
        self.queue("Fix the login typo")
        self.assertTrue(self.orchestrator("pick", role="implementer", task="Fix the login typo", effort="low",
                                          authorization="This one at low.")["ok"])
        (call,) = self.start()
        self.assertEqual(self.effort_of(call), "low")
        self.assertEqual(getattr(self, "sized", []), [])

    def test_when_jev_fails_or_answers_badly_the_worker_starts_at_its_usual_effort_and_health_counts_it(self):
        self.bind()
        self.jev_effort(level="tiny", effort="medium")
        self.queue("Fix the login typo")
        (call,) = self.start()
        self.assertEqual(self.effort_of(call), "xhigh")
        self.assertEqual(self.jev_failures(), 1)
        self.assertNotIn("jev", self.stored()["tasks"]["t1"])
        self.size_answer["*"] = {"level": "small", "effort": "ultra"}  # Not an effort it was offered.
        self.jev_down = False
        worker, token, tree = self.implement(call, "export const name = 1;\n", 7)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (review,) = self.start()
        self.assertEqual(self.effort_of(review), "xhigh")
        self.assertEqual(self.jev_failures(), 2)
        self.jev_down = True
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        self.start()  # The fix goes to the same implementer.
        self.implement(call, "export const name = 2;\n", 7, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (again,) = self.start()
        self.assertEqual(self.effort_of(again), "xhigh")
        self.assertEqual(self.jev_failures(), 3)
        self.assertEqual([p["part"] for p in self.status()["problems"]], ["jev"])

    def test_fix_rounds_keep_the_sessions_effort_and_each_new_review_reuses_the_tasks_sizing(self):
        call, review, tree = self.sized_review(level="medium", effort="high")
        self.assertEqual([role for role, _, _ in self.sized], ["implementer", "reviewer"])
        self.size_answer["*"] = {"level": "large", "effort": "xhigh"}  # Asked again, Jev would answer otherwise.
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        (fix,) = self.start()
        self.assertEqual((fix["tool"], fix["arguments"]["threadId"]), ("t3_thread_send", f"child-{call['worker']}"),
                         "the fix round runs in the same session, at the effort it started at")
        worker, token, tree = self.implement(call, "export const name = 2;\n", 7, lesson=True)
        self.assertTrue(self.worker("pr", worker, token, "--pr", "7", path=tree)["ok"])
        (second,) = self.start()
        self.assertNotEqual(second["worker"], review["worker"])
        self.assertEqual(self.effort_of(second), "high")
        self.assertEqual([role for role, _, _ in self.sized], ["implementer", "reviewer"], "Jev is not asked again")

    def test_a_worker_taking_a_task_over_keeps_its_sizing_and_never_runs_below_the_last_one(self):
        self.t3_caches(antigravity=ANTIGRAVITY_LIST)
        call, review, tree = self.sized_review(level="small", effort="medium")
        self.assertEqual((call["arguments"]["target"]["model"], self.effort_of(call)), ("claude-opus-5-5", "medium"))
        self.edited_state(lambda state: state["workers"][call["worker"]].update(effort="high"))  # It ran higher.
        self.rounds(call, review, tree, 3)
        _, fresh = self.start()
        self.assertEqual((fresh["arguments"]["target"]["model"], self.effort_of(fresh)), ("gemini-4-neon", "high"))
        self.assertEqual([role for role, _, _ in self.sized].count("implementer"), 1, "no new question at a takeover")

    def test_the_record_counts_each_task_by_jevs_level_and_effort_with_jevs_own_calls(self):
        call, review, tree = self.sized_review(level="small", effort="medium")
        self.assertTrue(self.worker("review", *worker_command(review), "--verdict", "changes", "--lesson", LESSON,
                                    "--sha", git(tree, "rev-parse", "HEAD"))["ok"])
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        rows = record.effort_counts(self.db.parent / "record.sqlite3")
        mine = {(r["role"], r["level"], r["effort"]): r for r in rows}
        self.assertEqual(set(mine), {("implementer", "small", "medium"), ("reviewer", "small", "high")})
        author = mine["implementer", "small", "medium"]
        self.assertEqual((author["tasks"], author["dropped"], author["rounds"]), (1, 1, 1))
        self.assertEqual((author["jev_calls"], author["jev_input_tokens"], author["jev_output_tokens"],
                          author["jev_unknown_usage"]), (2, 40, 20, 0), "both of Jev's calls on the task")
        self.assertEqual((mine["reviewer", "small", "high"]["rounds"], mine["reviewer", "small", "high"]["jev_calls"]), (1, 0))

    def test_with_the_switch_off_the_record_counts_tasks_as_unsized_at_the_effort_they_ran_at(self):
        self.to_review()
        self.assertTrue(self.orchestrator("queue_edit", drop="Fix the login typo")["ok"])
        rows = record.effort_counts(self.db.parent / "record.sqlite3")
        self.assertEqual({(r["model"], r["role"], r["level"], r["effort"], r["jev_calls"]) for r in rows},
                         {("claude-opus-5-5", "implementer", "unsized", "xhigh", 0)})

    def test_the_dashboard_turns_jevs_effort_choice_on_and_off_and_status_shows_it(self):
        self.bind()
        self.assertIs(self.status()["jevEffort"], False)
        engine = flow.Flow(self.db, hub=lambda repo: self.hub, jev=self.advise)
        self.addCleanup(engine.close)
        for on in (True, False):
            changed = engine.dashboard(PROJECT, {"changes": [{"op": "jevEffort", "on": on}]})
            self.assertTrue(all(r["ok"] for r in changed["results"]), changed)
            self.assertIs(self.status()["jevEffort"], on)
            self.assertIs(engine.settings(PROJECT)["switches"]["jevEffort"], on)
        refused = self.orchestrator("jevEffort", on="yes", authorization="Turn it on.")
        self.assertFalse(refused["ok"])


class QuotaTests(unittest.TestCase):
    """How the end of a failed run, as T3's wake notice gives it, tells a quota from any other failure, and its reset."""
    AT = datetime(2026, 11, 22, 20, 0, tzinfo=timezone.utc)

    def until(self, text):
        found = flow.quota_until(text, self.AT)
        return found and datetime.fromisoformat(found)

    def test_a_quota_that_says_when_it_resets_is_out_until_then(self):
        self.assertEqual(self.until(QUOTA_STOP), self.AT + timedelta(hours=4, minutes=11, seconds=25))
        self.assertEqual(self.until("You've hit your usage limit. Upgrade to Pro, or try again in 2 hours 5 minutes."),
                         self.AT + timedelta(hours=2, minutes=5))

    def test_a_reset_given_as_a_clock_time_is_its_next_one_in_the_zone_it_names(self):
        until = self.until("Claude API rate limit reached. Try again later.\n\nLast assistant message before the run "
                           "failed:\n\nYou've hit your 5-hour limit · resets 1:50am (Europe/Berlin)")
        try:
            zone = zoneinfo.ZoneInfo("Europe/Berlin")
        except zoneinfo.ZoneInfoNotFoundError:  # Windows without tzdata: the clock is read in this computer's zone.
            zone = None
        self.assertTrue(self.AT < until <= self.AT + timedelta(days=1), until)
        self.assertEqual(until.astimezone(zone).strftime("%H:%M"), "01:50")

    def test_a_quota_that_names_no_reset_is_tried_again_after_half_an_hour(self):
        for text in ("Please check your account with your provider to add more credits, then resend your message to continue.",
                     "Claude API rate limit reached. Try again later."):
            self.assertEqual(self.until(text), self.AT + timedelta(minutes=30), text)

    def test_any_other_failure_is_no_quota_even_when_the_workers_own_words_name_a_limit(self):
        for text in ("The provider event stream closed unexpectedly. Retry the turn; if it keeps failing, check the "
                     "provider and server logs.", "Failed to authenticate. API Error: 403", "Provider turn failed.",
                     "Claude API unknown. Last assistant message before the run failed: I will add a rate limit to "
                     "the login route, then a usage limit page that resets in 5 minutes.", "", None):
            self.assertIsNone(flow.quota_until(text, self.AT), text)


if __name__ == "__main__":
    unittest.main()
