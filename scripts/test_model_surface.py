"""What the model reads stays small and true: each role's docs have a budget, and everything they name exists."""
import inspect
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import flow
import t3_hooks

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
REFERENCES = ROOT / "references"
DOCS = [*sorted(REFERENCES.glob("*.md")), ROOT / "SKILL.md"]
CODE = sorted(p for p in SCRIPTS.glob("*.py") if not p.name.startswith("test_"))
OPERATIONS = [SCRIPTS / name for name in ("harness.py", "flow.py")]

# Characters a role reads to start: the orchestrator its docs and the context its hook adds each turn, a worker the doc its
# brief names. Raise one only on purpose, and cut something first if you can: a session pays for these on every turn.
ROLE_DOCS = {**t3_hooks.ROLE_DOCS, "implementer": ("implementer.md",), "reviewer": ("reviewer.md",), "devops": ("devops.md",),
             "lead": ("lead.md",), "docs": ("docs.md",)}
# About 5% over 2026-11-10; raised 2026-11-23. The orchestrator's rose by 490 for the lead (spec, submit), after its
# planning text moved to lead.md, by 260 for the one-task rule (noSpec), and by 430 for the docs worker (docs, unchanged).
# Raised by 262 on 2026-11-28 for moving on a worker that waits for an approval (the restart mode it must keep).
# Raised on 2026-12-05 for the scope rules: the implementer's by 320 (the smallest change, what to ask before, secrets and
# production), the reviewer's by 350 (what alone blocks a PR, and follow-ups that nobody builds in it).
# Raised on 2026-12-05: the docs worker's by 560 for AGENTS.md, which it creates and keeps true, and by 80 for the
# first task that writes it before any plan; the orchestrator's by 38 for that task, in protocol.md, and by 40 for the
# docs PR that changes only AGENTS.md and goes on without a review (worker pr's row); the docs worker's by 20 for it.
# Raised on 2026-12-05: the orchestrator's by 1870 for the new settings operations (lead, reviewer, skip, quiet,
# per-task pick, pair efforts, and family warnings) in protocol.md and orchestrator.md.
# Raised on 2026-12-05: the orchestrator's by 295 for stop cancelling running workers and keeping tasks and PRs, in
# protocol.md and orchestrator.md.
# Raised on 2026-12-05: the orchestrator's by 311 for the dashboard shortcut, its address in status and init, and
# "From the dashboard:" lines in orchestrator.md and protocol.md.
# Raised on 2026-12-09 for self-checking projects: shared engineering rules (docs +384), automatic project bootstrap,
# DevOps branch protection on bootstrap (devops +237), per-task notes (lead +185), implementer/reviewer gates
# (implementer +234, reviewer +447), and CI-off local check enforcement/labeling/recheck (orchestrator +1287).
# Raised on 2026-12-12: the orchestrator's by 240 for picking the orchestrator's model and t3_thread_configure in
# protocol.md and orchestrator.md.
# Raised on 2026-12-12: the orchestrator's by 400 for pick restarting working workers and worker saved in protocol.md.
# The lead's task type line needs 34 more characters.
# Lessons in AGENTS.md, reviewer commands and fix PRs need 354 more for the orchestrator, 196 for the implementer,
# 384 for the reviewer, 38 for DevOps, 41 for the lead and 311 for docs.
# Default branch fixes add 398 for the orchestrator, 170 for the implementer and 96 for the reviewer.
# Raised on 2026-12-19: the orchestrator's by 200 for the jevEffort switch (its row and one line in protocol.md), and
# the reviewer's by 97 for naming each check (Correctness first) and when Docs and Conflicts apply. The orchestrator's
# by 10 more for worker pr's own path and secret checks in its row.
# Raised on 2026-12-23 for the general rules: the orchestrator's by 2706 (deciding small points itself with own, what
# stays the user's, the decide switch, new paths for a task, follow-ups, and checking each task's live worker), the
# implementer's by 266 and the lead's by 384 (the user's decisions file, which wins over the plan), the reviewer's by 360
# (real cases only, and the three findings that send a PR back), DevOps's by 823 (the merge lane and its label, checks
# listed before they are watched, one rerun per separate failure, runners on the user's computer) and the docs
# worker's by 322 (keeping the decisions file).
BUDGET = {"orchestrator": 24528, "implementer": 3892, "reviewer": 3817, "devops": 4251, "lead": 2649,
          "docs": 3701}
with patch.object(t3_hooks, "REFERENCES", Path("references")):  # Where the copy is installed is not the docs' length.
    FIXED_CONTEXT = {"orchestrator": t3_hooks.orchestrator_context("codex")}  # The longer of the two runtimes' contexts.


def read(path):
    return path.read_text(encoding="utf-8")


def dispatched(method):
    """The names a dispatcher maps to its handlers: {"next": self.next, ...}."""
    return set(re.findall(r'"(\w+)": self\.\w+', inspect.getsource(method)))


def known_ops():
    """Every operation the orchestrator can run, from its handler map and the ones it runs before the binding check."""
    source = inspect.getsource(flow.Flow.orchestrator)
    return {*re.findall(r'op == "(\w+)"', source), *dispatched(flow.Flow.orchestrator)}


def known_commands():
    """Every worker command."""
    return dispatched(flow.Flow.worker)


def known_fields():
    """Every key the code reads from a request, or names in one."""
    code = "\n".join(read(path) for path in OPERATIONS)
    return set(re.findall(r'"(\w+)"', code))


CALL = re.compile(r'\\?"op\\?"\s*:\s*\\?"(\w+)\\?"')
JSON_CALL = re.compile(r'\{"op":.*?\}(?=`|\s|\.|,|$)', re.M)


def named_ops(text):
    return set(CALL.findall(text))


def named_fields(text):
    """The keys of each `{"op":...}` call written in a document. A field starts in lower case; a plan's name (M36) is data."""
    return {key for call in JSON_CALL.findall(text) for key in re.findall(r'"([a-z]\w*)"\s*:', call)}


def heading_slugs(text):
    slugs = set()
    for heading in re.findall(r"^#+ (.+)$", text, re.M):
        slugs.add(re.sub(r"[^\w\- ]", "", heading.lower()).strip().replace(" ", "-"))
    return slugs


class ModelSurfaceTests(unittest.TestCase):
    def test_each_roles_docs_stay_within_their_budget(self):
        for role, budget in BUDGET.items():
            size = sum(len(read(REFERENCES / name)) for name in ROLE_DOCS[role]) + len(FIXED_CONTEXT.get(role, ""))
            self.assertLessEqual(size, budget, f"{role} reads {size} characters; its budget is {budget}")

    def test_the_reviewer_checks_correctness_first_and_leaves_mechanical_checks_to_worker_pr(self):
        checks = read(REFERENCES / "reviewer.md").split("2. **Check what matters**", 1)[1].split("3. **Try it**", 1)[0]
        names = re.findall(r"^   - \*\*(\w[\w ]*)", checks, re.M)
        self.assertEqual(names, ["Correctness", "Scope", "Tests", "Lessons", "Public types", "Placeholders",
                                 "Decisions", "Docs", "Conflicts"])
        self.assertIn("`worker pr` already refused paths outside the task,\n   obvious secrets and missing lessons", checks)
        self.assertIn("**Docs**, only when the task owns doc updates", checks)
        self.assertIn("**Conflicts**, only after a merge or rebase that resolved one", checks)
        self.assertNotIn("appears once", checks, "worker pr counts the lessons")
        self.assertIsNone(re.search(r"\b(?:MUST|NEVER|IMPORTANT)\b", checks))

    def test_the_general_rules_stay_in_the_doc_of_each_role_they_bind(self):
        docs = {path.stem: read(path) for path in REFERENCES.glob("*.md")}
        rules = {
            "orchestrator": ("**A ready PR merges** once its reviewer approved it and its checks pass.",
                             "Never hold one for the\n  user's word or ask them to confirm a merge.",
                             "Run `answer` with `own`", "add one line that undoes it",
                             "**These stay the user's:** a spec, a guarded path, dropping a task",
                             "costs money", "touches a live system or real data",
                             "Every open question is settled before building starts.",
                             "check a live worker holds it", "Say so per task."),
            "lead": ("Every question is settled before building starts.", "They win over the request, a backlog and older plans."),
            "implementer": ("They win over your brief and task note.", "a step that costs money, or one that\ntouches a live "
                                                                      "system or real data"),
            "reviewer": ("in real cases only", "A case that cannot occur in\n   real life, that no user can trigger and "
                                               "that cannot happen in the live application is invalid",
                         "A finding sends the PR back only when it breaks a rule the user gave",
                         "leaves something worse than before the PR", "for one later task"),
            "devops": ("none listed is not a pass", "once for each separate failure",
                       "Only the same failure\n  in the same place a second time counts", "--add-label merging"),
            "docs": ("Never reword or remove an earlier one",),
            "setup": ("## CI on your own computer", "Never use it for a public repo",
                      "contains(github.event.pull_request.labels.*.name, 'merging') && 'merge' || 'ci'"),
        }
        for name, lines in rules.items():
            for words in lines:
                with self.subTest(f"{name}: {words}"):
                    self.assertIn(words, docs[name])
        for name in ("orchestrator", "lead", "implementer", "reviewer", "docs"):
            self.assertIn("`docs/decisions.md`", docs[name], name)
        self.assertNotIn("Never answer one yourself", docs["orchestrator"])
        self.assertNotIn("rerun the failed jobs once", docs["devops"], "a second, different failure is not the pipeline's")

    def test_every_op_the_docs_and_fixed_text_name_exists(self):
        ops = known_ops()
        for path in [*DOCS, *CODE]:
            with self.subTest(path.name):
                self.assertEqual(sorted(named_ops(read(path)) - ops), [])

    def test_every_worker_command_the_docs_name_exists(self):
        for path in DOCS:
            with self.subTest(path.name):
                self.assertEqual(sorted(set(re.findall(r"`worker (\w+)", read(path))) - known_commands()), [])

    def test_every_field_in_a_documented_call_exists(self):
        fields = known_fields()
        for path in DOCS:
            with self.subTest(path.name):
                self.assertEqual(sorted(named_fields(read(path)) - fields), [])

    def test_every_script_the_docs_name_exists(self):
        for path in DOCS:
            for name in re.findall(r"`(?:scripts/)?(\w+\.(?:py|mjs))\b", read(path)):
                with self.subTest(f"{path.name}: {name}"):
                    self.assertTrue((SCRIPTS / name).exists() or (ROOT / name).exists())

    def test_every_relative_link_and_its_heading_resolve(self):
        for path in DOCS:
            for target in re.findall(r"\]\(([^)\s]+)\)", read(path)):
                if re.match(r"\w+:", target):
                    continue
                file, _, anchor = target.partition("#")
                linked = (path.parent / file).resolve() if file else path
                with self.subTest(f"{path.name}: {target}"):
                    self.assertTrue(linked.exists())
                    if anchor:
                        self.assertIn(anchor, heading_slugs(read(linked)))

    def test_the_example_config_is_a_valid_binding(self):
        example = json.loads(read(ROOT / "assets" / "config.example.json"))
        with tempfile.TemporaryDirectory() as folder:
            stored = flow.validate_config({**example, "workspace": folder})
        self.assertEqual({**stored, "workspace": example["workspace"]}, example, "it shows every key init stores")

    def test_the_checks_can_fail(self):
        # They scan text, so a broken pattern would pass by finding nothing.
        self.assertLessEqual({"init", "next", "done", "status"}, known_ops())
        self.assertNotIn("pr", known_ops())
        self.assertLessEqual({"pr", "review", "take", "merge"}, known_commands())
        self.assertEqual(named_ops('Run {"op":"made_up"} and {\\"op\\":\\"also_made_up\\"}.'), {"made_up", "also_made_up"})
        self.assertEqual(named_fields('`{"op":"next","taskId":"t1","invented":1}`'), {"op", "taskId", "invented"})
        self.assertIn("every-wake", heading_slugs("## Every wake"))


if __name__ == "__main__":
    unittest.main()
