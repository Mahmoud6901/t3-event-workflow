"""The GitHub layer (seam 2): what each call sends to `gh`, and how GitHub's answers come back.

A fake `gh` stands in for the real one. It answers `gh api` by method and path, the way the real one does:
the response body on stdout, and on an HTTP error exit code 1 with `gh: <message> (HTTP <status>)` on stderr.
"""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
import github

REPO = "owner/app"


class FakeGh:
    def __init__(self):
        self.routes = {}
        self.calls = []

    def on(self, method, path, *answers):
        """Each answer is a body (HTTP 200) or (status, body); successive calls take successive answers, the last repeats."""
        self.routes[(method, path)] = [a if isinstance(a, tuple) else (200, a) for a in answers]

    def __call__(self, argv, stdin=None, cwd=None, timeout=None):
        assert argv[0] == "gh", argv
        if argv[1] == "api":
            method = argv[argv.index("-X") + 1] if "-X" in argv else "GET"
            path = next(a for a in argv[2:] if not a.startswith("-") and a not in {method, "-"})
            body = json.loads(stdin) if stdin else None
            self.calls.append((method, path, body))
            answers = self.routes.get((method, path))
            if not answers:
                return 1, json.dumps({"message": "Not Found"}), "gh: Not Found (HTTP 404)"
            status, reply = answers.pop(0) if len(answers) > 1 else answers[0]
            text = reply if isinstance(reply, str) else json.dumps(reply)
            if status >= 400:
                message = json.loads(text).get("message", "error") if text.startswith("{") else text
                return 1, text, f"gh: {message} (HTTP {status})"
            return 0, text, ""
        self.calls.append(tuple(argv[1:]))
        answers = self.routes.get(tuple(argv[1:3]))
        if not answers:
            return 1, "", "unknown command"
        status, reply = answers.pop(0) if len(answers) > 1 else answers[0]
        return (0, reply, "") if status < 400 else (1, "", reply)


def hub(fake, sleep=lambda seconds: None):
    return github.GitHub(REPO, run=fake, sleep=sleep)


class RunGhTests(unittest.TestCase):
    def test_gh_opens_no_console_window(self):
        """The watcher has no console, so on Windows a console program it starts without this flag flashes a terminal."""
        with patch.object(subprocess, "run", return_value=MagicMock(returncode=0, stdout="{}", stderr="")) as run:
            github.run_gh(["gh", "api", "rate_limit"])
        self.assertEqual(run.call_args.kwargs.get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0))


class ReviewStatusTests(unittest.TestCase):
    def test_an_approval_posts_t3_review_success_on_the_reviewed_commit(self):
        fake = FakeGh()
        fake.on("POST", f"repos/{REPO}/statuses/abc123", {"state": "success"})
        hub(fake).approve("abc123", "Reviewed by the t3 workflow reviewer")
        self.assertEqual(fake.calls, [("POST", f"repos/{REPO}/statuses/abc123",
                                       {"state": "success", "context": "t3/review",
                                        "description": "Reviewed by the t3 workflow reviewer"})])


def pull_body(number=7, sha="head1", ref="t3/fix-login", state="open", merged=False):
    return {"number": number, "state": state, "merged": merged, "html_url": f"https://github.com/{REPO}/pull/{number}",
            "head": {"sha": sha, "ref": ref}, "base": {"ref": "main"}, "merge_commit_sha": None}


class PullTests(unittest.TestCase):
    def test_a_pull_request_reads_its_head_commit_branch_and_every_changed_file(self):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}/pulls/7", {**pull_body(), "body": "Fixes the typo.\n\n## Decisions\nNone"})
        page_one = [{"filename": f"src/f{i}.ts"} for i in range(100)]
        fake.on("GET", f"repos/{REPO}/pulls/7/files?per_page=100&page=1", page_one)
        fake.on("GET", f"repos/{REPO}/pulls/7/files?per_page=100&page=2",
                [{"filename": "README.md", "previous_filename": "intro.md"}])
        pr = hub(fake).pull(7)
        self.assertEqual((pr["number"], pr["head"], pr["branch"], pr["base"], pr["state"]),
                         (7, "head1", "t3/fix-login", "main", "open"))
        self.assertEqual(pr["body"], "Fixes the typo.\n\n## Decisions\nNone")
        self.assertEqual(len(pr["files"]), 101)
        self.assertEqual(pr["files"][-1], "README.md")
        self.assertEqual(pr["renamedFrom"], ["intro.md"])

    def test_a_pull_request_with_no_body_reads_as_an_empty_one(self):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}/pulls/7", {**pull_body(), "body": None})
        fake.on("GET", f"repos/{REPO}/pulls/7/files?per_page=100&page=1", [])
        self.assertEqual(hub(fake).pull(7)["body"], "")

    def test_a_missing_pull_request_is_a_failure_with_its_status(self):
        with self.assertRaises(github.Failed) as caught:
            hub(FakeGh()).pull(99)
        self.assertEqual(caught.exception.status, 404)


def run(name, status="completed", conclusion="success", started="2026-11-10T10:00:00Z"):
    return {"name": name, "status": status, "conclusion": conclusion, "started_at": started}


class CheckTests(unittest.TestCase):
    def checks(self, runs, statuses, names):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}/commits/s1/check-runs?per_page=100", {"total_count": len(runs), "check_runs": runs})
        fake.on("GET", f"repos/{REPO}/commits/s1/status", {"statuses": statuses})
        return hub(fake).checks("s1", names)

    def test_each_named_check_reads_as_success_failure_pending_or_missing(self):
        found = self.checks(
            [run("acceptance"), run("lint", conclusion="failure"), run("e2e", status="in_progress", conclusion=None),
             run("docs", conclusion="skipped")],
            [{"context": "t3/review", "state": "success"}],
            ["acceptance", "lint", "e2e", "docs", "t3/review", "flutter"])
        self.assertEqual(found, {"acceptance": "success", "lint": "failure", "e2e": "pending", "docs": "success",
                                 "t3/review": "success", "flutter": "missing"})

    def test_a_rerun_check_reads_by_its_latest_run(self):
        found = self.checks([run("acceptance", conclusion="failure", started="2026-11-10T10:00:00Z"),
                             run("acceptance", status="queued", conclusion=None, started="2026-11-10T11:00:00Z")],
                            [], ["acceptance"])
        self.assertEqual(found, {"acceptance": "pending"})

    def test_a_failed_or_errored_status_reads_as_failure(self):
        found = self.checks([], [{"context": "t3/review", "state": "error"}, {"context": "ci", "state": "pending"}],
                            ["t3/review", "ci"])
        self.assertEqual(found, {"t3/review": "failure", "ci": "pending"})


class UpdateTests(unittest.TestCase):
    def fake(self, behind_by):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}/compare/main...head1", {"behind_by": behind_by, "ahead_by": 2})
        fake.on("GET", f"repos/{REPO}/pulls/7/files?per_page=100&page=1", [])
        return fake

    def test_a_branch_already_on_main_is_current_and_left_alone(self):
        fake = self.fake(0)
        fake.on("GET", f"repos/{REPO}/pulls/7", pull_body())
        self.assertEqual(hub(fake).update(7, "head1"), ("current", "head1"))
        self.assertFalse([c for c in fake.calls if c[0] == "PUT"])

    def test_a_branch_behind_main_is_updated_and_waits_for_its_new_head(self):
        fake = self.fake(3)
        fake.on("PUT", f"repos/{REPO}/pulls/7/update-branch", (202, {"message": "Updating pull request branch."}))
        fake.on("GET", f"repos/{REPO}/pulls/7", pull_body(sha="head1"), pull_body(sha="head1"), pull_body(sha="head2"))
        waits = []
        self.assertEqual(hub(fake, sleep=waits.append).update(7, "head1"), ("updated", "head2"))
        self.assertIn(("PUT", f"repos/{REPO}/pulls/7/update-branch", {"expected_head_sha": "head1"}), fake.calls)
        self.assertEqual(len(waits), 2)

    def test_a_conflict_with_main_is_reported_not_raised(self):
        fake = self.fake(3)
        fake.on("PUT", f"repos/{REPO}/pulls/7/update-branch", (422, {"message": "merge conflict between base and head"}))
        self.assertEqual(hub(fake).update(7, "head1"), ("conflict", "head1"))

    def test_an_update_github_never_applies_fails(self):
        fake = self.fake(3)
        fake.on("PUT", f"repos/{REPO}/pulls/7/update-branch", (202, {}))
        fake.on("GET", f"repos/{REPO}/pulls/7", pull_body(sha="head1"))
        with self.assertRaises(github.Failed):
            hub(fake).update(7, "head1")


DIFF = """diff --git a/src/login.ts b/src/login.ts
index 1111111..2222222 100644
--- a/src/login.ts
+++ b/src/login.ts
@@ -10,7 +10,7 @@ export function login(user) {
   const name = user.name;
-  return greet(nmae);
+  return greet(name);
 }
"""


class IdentityTests(unittest.TestCase):
    def identities(self, *diffs):
        fake = FakeGh()
        fake.on("pr", "diff", *diffs)
        gh = hub(fake)
        found = [gh.identity(7) for _ in diffs]
        self.assertEqual(fake.calls[0], ("pr", "diff", "7", "--repo", REPO))
        return found

    def test_the_same_change_at_other_lines_and_blob_ids_keeps_its_identity(self):
        moved = DIFF.replace("index 1111111..2222222", "index 3333333..4444444").replace("@@ -10,7 +10,7 @@", "@@ -14,7 +14,7 @@")
        first, second = self.identities(DIFF, moved)
        self.assertEqual(first, second)

    def test_a_changed_line_changes_the_identity(self):
        first, second = self.identities(DIFF, DIFF.replace("greet(name)", "greet(name.trim())"))
        self.assertNotEqual(first, second)

    def test_a_diff_github_cannot_give_has_no_identity(self):
        fake = FakeGh()
        fake.on("pr", "diff", (406, "diff exceeded the maximum number of lines"))
        self.assertIsNone(hub(fake).identity(7))


class MergeTests(unittest.TestCase):
    def test_a_merge_squashes_only_the_commit_that_was_checked(self):
        fake = FakeGh()
        fake.on("PUT", f"repos/{REPO}/pulls/7/merge", {"merged": True, "sha": "m1", "message": "Pull Request successfully merged"})
        self.assertEqual(hub(fake).merge(7, "head2", "M30: Task 4 (#7)"), "m1")
        self.assertEqual(fake.calls, [("PUT", f"repos/{REPO}/pulls/7/merge",
                                       {"merge_method": "squash", "sha": "head2", "commit_title": "M30: Task 4 (#7)"})])

    def test_a_merge_github_refuses_is_a_failure_with_its_reason(self):
        fake = FakeGh()
        fake.on("PUT", f"repos/{REPO}/pulls/7/merge", (405, {"message": "Required status check \"acceptance\" is expected."}))
        with self.assertRaises(github.Failed) as caught:
            hub(fake).merge(7, "head2", "M30: Task 4 (#7)")
        self.assertEqual(caught.exception.status, 405)
        self.assertIn("acceptance", str(caught.exception))


WANTED_SETTINGS = {"allow_squash_merge": True, "allow_merge_commit": False, "allow_rebase_merge": False,
                   "delete_branch_on_merge": True, "allow_update_branch": True, "allow_auto_merge": False}
WANTED_PROTECTION = {"required_status_checks": {"strict": True, "checks": [{"context": "acceptance"}, {"context": "t3/review"}]},
                     "enforce_admins": True, "required_pull_request_reviews": {"required_approving_review_count": 0},
                     "restrictions": None, "allow_force_pushes": False, "allow_deletions": False}


class SetupTests(unittest.TestCase):
    def test_a_new_repo_gets_squash_only_settings_and_protected_main(self):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}", {**WANTED_SETTINGS, "allow_merge_commit": True, "delete_branch_on_merge": False})
        fake.on("PATCH", f"repos/{REPO}", {})
        fake.on("GET", f"repos/{REPO}/branches/main/protection", (404, {"message": "Branch not protected"}))
        fake.on("PUT", f"repos/{REPO}/branches/main/protection", {})
        changed = hub(fake).setup("main", ["acceptance"])
        self.assertEqual(changed, ["allow_merge_commit", "delete_branch_on_merge", "protection of main"])
        self.assertIn(("PATCH", f"repos/{REPO}", WANTED_SETTINGS), fake.calls)
        self.assertIn(("PUT", f"repos/{REPO}/branches/main/protection", WANTED_PROTECTION), fake.calls)

    def test_a_repo_already_set_up_is_left_alone(self):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}", WANTED_SETTINGS)
        fake.on("GET", f"repos/{REPO}/branches/main/protection", {
            "required_status_checks": {"strict": True, "contexts": ["t3/review", "acceptance"],
                                       "checks": [{"context": "t3/review", "app_id": None}, {"context": "acceptance", "app_id": 15368}]},
            "enforce_admins": {"enabled": True}, "required_pull_request_reviews": {"required_approving_review_count": 0},
            "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}})
        self.assertEqual(hub(fake).setup("main", ["acceptance"]), [])
        self.assertEqual([c for c in fake.calls if c[0] != "GET"], [])


CHECKS_PATH = f"repos/{REPO}/branches/main/protection/required_status_checks"


class RequiredChecksTests(unittest.TestCase):
    """CI off and on: every required check but t3/review leaves main's required checks, and comes back as it was."""

    def test_ci_off_drops_every_required_check_but_the_review_and_returns_them_as_they_were(self):
        fake = FakeGh()
        fake.on("GET", CHECKS_PATH, {"strict": True, "contexts": ["t3/review", "acceptance", "postgres-stores"], "checks": [
            {"context": "t3/review", "app_id": None}, {"context": "acceptance", "app_id": 15368},
            {"context": "postgres-stores", "app_id": 15368}]})
        fake.on("PATCH", CHECKS_PATH, {})
        changed, removed = hub(fake).drop_ci_checks("main")
        self.assertEqual(changed, ["required checks of main"])
        self.assertEqual(removed, [{"context": "acceptance", "app_id": 15368}, {"context": "postgres-stores", "app_id": 15368}])
        self.assertEqual(fake.calls[-1], ("PATCH", CHECKS_PATH, {"strict": True, "checks": [{"context": "t3/review"}]}))

    def test_ci_on_puts_the_checks_back_with_their_apps_beside_the_rest(self):
        fake = FakeGh()
        fake.on("GET", CHECKS_PATH, {"strict": True, "contexts": ["t3/review"], "checks": [{"context": "t3/review", "app_id": None}]})
        fake.on("PATCH", CHECKS_PATH, {})
        back = [{"context": "postgres-stores", "app_id": 15368}, {"context": "acceptance"}, {"context": "t3/review"}]
        self.assertEqual(hub(fake).restore_ci_checks("main", back), ["required checks of main"])
        self.assertEqual(fake.calls[-1], ("PATCH", CHECKS_PATH, {"strict": True, "checks": [
            {"context": "t3/review"}, {"context": "postgres-stores", "app_id": 15368}, {"context": "acceptance"}]}))

    def test_a_branch_that_requires_no_checks_or_already_matches_is_left_alone(self):
        fake = FakeGh()
        fake.on("GET", CHECKS_PATH, (404, {"message": "Required status checks not enabled"}))
        self.assertEqual(hub(fake).drop_ci_checks("main"), ([], []))
        self.assertEqual(hub(fake).restore_ci_checks("main", [{"context": "acceptance"}]), [])
        fake.on("GET", CHECKS_PATH, {"strict": True, "contexts": ["t3/review"], "checks": [{"context": "t3/review", "app_id": None}]})
        self.assertEqual(hub(fake).drop_ci_checks("main"), ([], []))
        self.assertEqual(hub(fake).restore_ci_checks("main", [{"context": "t3/review"}]), [])
        self.assertEqual([c for c in fake.calls if c[0] != "GET"], [])


class SelfCheckingGitHubTests(unittest.TestCase):
    def test_passed_checks_lists_latest_successful_check_runs_without_t3_review(self):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}/commits/s1/check-runs?per_page=100", {"check_runs": [
            run("lint", conclusion="failure", started="2026-11-10T10:00:00Z"),
            run("lint", conclusion="success", started="2026-11-10T11:00:00Z"),
            run("tests", conclusion="success"),
            run("t3/review", conclusion="success"),
            run("build", conclusion="failure"),
        ]})
        self.assertEqual(hub(fake).passed_checks("s1"), ["lint", "tests"])

    def test_label_posts_the_label_on_the_pr(self):
        fake = FakeGh()
        fake.on("POST", f"repos/{REPO}/issues/7/labels", [{"name": "ci-off: checked locally"}])
        hub(fake).label(7, "ci-off: checked locally")
        self.assertEqual(fake.calls, [("POST", f"repos/{REPO}/issues/7/labels", {"labels": ["ci-off: checked locally"]})])

    def test_trigger_ci_dispatches_ci_yml_on_branch(self):
        fake = FakeGh()
        fake.on("POST", f"repos/{REPO}/actions/workflows/ci.yml/dispatches", "")
        self.assertEqual(hub(fake).trigger_ci("main"), {"status": "dispatched", "workflow": "ci.yml"})
        self.assertEqual(fake.calls, [("POST", f"repos/{REPO}/actions/workflows/ci.yml/dispatches", {"ref": "main"})])

    def test_trigger_ci_falls_back_to_failed_run_or_rerun_or_unavailable(self):
        fake = FakeGh()
        fake.on("POST", f"repos/{REPO}/actions/workflows/ci.yml/dispatches",
                (422, {"message": "Workflow does not have workflow_dispatch trigger"}))
        fake.on("GET", f"repos/{REPO}/actions/runs?branch=main&per_page=5",
                {"workflow_runs": [{"id": 55, "name": "CI", "status": "completed", "conclusion": "failure",
                                    "html_url": f"https://github.com/{REPO}/actions/runs/55"}]})
        self.assertEqual(hub(fake).trigger_ci("main")["status"], "failed")

        fake2 = FakeGh()
        fake2.on("POST", f"repos/{REPO}/actions/workflows/ci.yml/dispatches", (404, {"message": "Not Found"}))
        fake2.on("GET", f"repos/{REPO}/actions/runs?branch=main&per_page=5",
                 {"workflow_runs": [{"id": 77, "name": "CI", "status": "completed", "conclusion": "success"}]})
        fake2.on("POST", f"repos/{REPO}/actions/runs/77/rerun", {})
        self.assertEqual(hub(fake2).trigger_ci("main"), {"status": "rerun", "workflow": "CI", "runId": 77})

        fake3 = FakeGh()
        fake3.on("POST", f"repos/{REPO}/actions/workflows/ci.yml/dispatches", (404, {"message": "Not Found"}))
        fake3.on("GET", f"repos/{REPO}/actions/runs?branch=main&per_page=5", {"workflow_runs": []})
        self.assertEqual(hub(fake3).trigger_ci("main")["status"], "unavailable")

    def test_branch_ci_reads_required_checks_or_latest_workflow_run(self):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}/commits/main/check-runs?per_page=100", {"check_runs": [run("check", conclusion="failure")]})
        fake.on("GET", f"repos/{REPO}/commits/main/status", {"statuses": []})
        self.assertEqual(hub(fake).branch_ci("main", ["check"]), {"status": "failed", "failed": ["check"]})

        fake2 = FakeGh()
        fake2.on("GET", f"repos/{REPO}/actions/runs?branch=main&per_page=5",
                 {"workflow_runs": [{"id": 9, "name": "CI", "status": "completed", "conclusion": "success"}]})
        self.assertEqual(hub(fake2).branch_ci("main", []), {"status": "passed", "failed": []})

    def test_merge_checks_use_the_sha_and_keep_the_actions_run_and_failed_log_tail(self):
        fake = FakeGh()
        url = f"https://github.com/{REPO}/actions/runs/52"
        fake.on("GET", f"repos/{REPO}/commits/abc123/check-runs?per_page=100", {"check_runs": [
            {**run("unit", conclusion="failure"), "details_url": url + "/job/72"}]})
        fake.on("GET", f"repos/{REPO}/commits/abc123/status", {"statuses": []})
        fake.on("run", "view", "x" * 3000 + "failed")
        result = hub(fake).branch_ci("main", ["unit"], sha="abc123")
        self.assertEqual(result["url"], url)
        self.assertEqual(result["tail"], "x" * 1994 + "failed")
        self.assertEqual(fake.calls[-1], ("run", "view", "52", "--repo", REPO, "--log-failed"))

    def test_actions_run_links_with_a_query_or_fragment_keep_the_run_id(self):
        url = f"https://github.com/{REPO}/actions/runs/52"
        for suffix in ("?check=unit", "#summary"):
            self.assertEqual(hub(FakeGh()).failure_details({"html_url": url + suffix}), {"url": url})

    def test_merge_without_named_checks_only_reads_workflows_for_that_commit(self):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}/actions/runs?branch=main&head_sha=abc123&per_page=100", {"workflow_runs": [
            {"head_sha": "other", "name": "CI", "status": "completed", "conclusion": "success"},
            {"head_sha": "abc123", "name": "Docs", "status": "completed", "conclusion": "success"},
            {"head_sha": "abc123", "id": 12, "name": "CI", "status": "completed", "conclusion": "failure"}]})
        self.assertEqual(hub(fake).branch_ci("main", sha="abc123"), {
            "status": "failed", "failed": ["CI"], "url": f"https://github.com/{REPO}/actions/runs/12"})

    def test_branch_exists_returns_true_on_200_false_on_404_and_raises_on_other_errors(self):
        fake = FakeGh()
        fake.on("GET", f"repos/{REPO}/branches/t3/w1", {"name": "t3/w1"})
        self.assertTrue(hub(fake).branch_exists("t3/w1"))
        self.assertFalse(hub(fake).branch_exists("t3/missing"))
        fake.on("GET", f"repos/{REPO}/branches/t3/broken", (500, {"message": "Internal Server Error"}))
        with self.assertRaises(github.Failed) as caught:
            hub(fake).branch_exists("t3/broken")
        self.assertEqual(caught.exception.status, 500)


if __name__ == "__main__":
    unittest.main()
