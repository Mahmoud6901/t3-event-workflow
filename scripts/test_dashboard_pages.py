"""Tests for the dashboard pages (strings, CSP hygiene, package data) and an in-memory demo runner.

Run the demo server with sample data (no T3 needed, never touches real state):
    python -B test_dashboard_pages.py --demo
"""
import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dashboard  # noqa: E402
import homes  # noqa: E402

CODE = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = CODE / "dashboard"

ARABIC_PLURAL_FORMS = {"zero", "one", "two", "few", "many", "other"}
ENGLISH_PLURAL_FORMS = {"one", "other"}
JS_KEY_PATTERN = re.compile(r"""\b(?:t|tp|tn|tpn)\(\s*["']([^"']+)["']""")


def sample_catalog():
    """Sample model catalog with approved and unapproved models across several providers."""
    return {
        "known": True,
        "providers": {
            "Claude": "ready",
            "Codex": "ready",
            "Antigravity": "ready",
            "goose": "ready",
        },
        "models": [
            {"model": "claude-opus-5-6", "provider": "Claude", "efforts": ["low", "medium", "high", "xhigh", "max"],
             "approved": True, "roles": ["implementer"]},
            {"model": "claude-opus-5-5", "provider": "Claude", "efforts": ["low", "medium", "high", "xhigh", "max"],
             "approved": True, "roles": ["implementer", "reviewer", "devops", "lead", "docs"]},
            {"model": "claude-sonnet-5-5", "provider": "Claude", "efforts": ["low", "medium", "high", "max"],
             "approved": True, "roles": ["implementer", "reviewer", "devops", "docs"]},
            {"model": "claude-fable-5-2", "provider": "Claude", "efforts": ["low", "medium", "high"],
             "approved": True, "roles": ["lead"]},
            {"model": "claude-haiku-4-5", "provider": "Claude", "efforts": ["low", "medium"],
             "approved": False, "roles": []},
            {"model": "gpt-6.3-astra", "provider": "Codex", "efforts": ["low", "medium", "high", "xhigh"],
             "approved": True, "roles": ["implementer"]},
            {"model": "gpt-6.2-astra", "provider": "Codex", "efforts": ["low", "medium", "high", "xhigh"],
             "approved": True, "roles": ["implementer", "reviewer"]},
            {"model": "gpt-6.2-sol", "provider": "Codex", "efforts": ["low", "medium", "high"],
             "approved": True, "roles": ["implementer"]},
            {"model": "gpt-5-mini-preview", "provider": "Codex", "efforts": ["low", "medium"],
             "approved": False, "roles": []},
            {"model": "gemini-4-neon", "provider": "Antigravity", "efforts": ["low", "medium", "high", "xhigh"],
             "approved": True, "roles": ["implementer", "reviewer", "devops", "docs"]},
            {"model": "gemini-4-experimental", "provider": "Antigravity", "efforts": [],
             "approved": False, "roles": []},
            {"model": "moonshotai/kimi-k3.1-pro", "provider": "goose", "efforts": ["low", "medium", "high"],
             "approved": True, "roles": ["implementer", "docs"]},
            {"model": "vendor/custom-coder", "provider": "goose", "efforts": ["low", "high"],
             "approved": False, "roles": []},
        ],
    }


def sample_projects():
    """Three sample projects: active (with tasks and working workers), paused (with differing values), and unresponsive."""
    return {
        "proj-app": {
            "name": "app",
            "answered": True,
            "settings": {
                "ok": True,
                "projectId": "proj-app",
                "control": "active",
                "workingWorkers": 3,
                "fixed": {
                    "repo": "owner/app",
                    "branch": "main",
                    "requiredChecks": ["ci / test", "ci / lint"],
                    "checks": [
                        {"name": "unit tests", "argv": ["python", "-m", "unittest"], "cwd": ".", "timeoutSeconds": 120},
                    ],
                    "noChecksReason": None,
                },
                "models": {
                    "orchestrator": {"model": "set in T3", "modelSource": "default", "effort": None, "effortSource": "default"},
                    "lead": {"model": "claude-fable-5-2", "modelSource": "default", "effort": "high", "effortSource": "default"},
                    "implementer": {
                        "models": ["gpt-6.3-astra", "claude-opus-5-6"],
                        "efforts": {"gpt-6.3-astra": "xhigh", "claude-opus-5-6": "high"},
                        "modelSource": "default",
                        "effort": "xhigh",
                        "effortSource": "default",
                        "shippedPair": ["gpt-6.3-astra", "claude-opus-5-6"],
                        "pair": {
                            "gpt-6.3-astra": {"effort": "xhigh", "effortSource": "default", "ownEffort": False},
                            "claude-opus-5-6": {"effort": "high", "effortSource": "pick", "ownEffort": True},
                        },
                    },
                    "reviewer": {"model": "gemini-4-neon", "modelSource": "default", "effort": "xhigh", "effortSource": "default"},
                    "devops": {"model": "claude-sonnet-5-5", "modelSource": "default", "effort": "high", "effortSource": "default"},
                    "docs": {"model": "moonshotai/kimi-k3.1-pro", "modelSource": "default", "effort": "high", "effortSource": "default"},
                },
                "switches": {"lead": True, "reviewer": True, "devops": True, "docs": True, "ci": True},
                "docsPaths": ["README.md", "CHANGELOG.md", "AGENTS.md"],
                "guarded": ["db/migrations/"],
                "quietMinutes": 30,
                "plans": [
                    {"name": "M30", "status": "open", "devops": True, "docs": True, "skipDocs": False, "canChangeDocs": True},
                    {"name": "M29", "status": "done", "devops": True, "docs": True, "skipDocs": False, "canChangeDocs": False},
                ],
                "tasks": [
                    {
                        "id": "t1",
                        "name": "Add password reset",
                        "plan": "M30",
                        "state": "implementing",
                        "kind": "task",
                        "pr": None,
                        "worker": {"role": "implementer", "model": "claude-opus-5-6", "effort": "xhigh"},
                        "waitingOn": [],
                        "skips": [],
                        "picks": {"reviewer": {"model": "gemini-4-neon", "effort": "medium"}},
                        "canChange": {"skipReviewer": True, "skipDevops": True, "implementer": True, "reviewer": True},
                    },
                    {
                        "id": "t2",
                        "name": "Fix checkout rounding",
                        "plan": "M30",
                        "state": "merging",
                        "kind": "task",
                        "pr": 184,
                        "worker": {"role": "devops", "model": "claude-sonnet-5-5", "effort": "high"},
                        "waitingOn": [],
                        "skips": ["reviewer"],
                        "picks": {},
                        "canChange": {"skipReviewer": True, "skipDevops": False, "implementer": True, "reviewer": True},
                    },
                    {
                        "id": "t3",
                        "name": "Update M30 docs",
                        "plan": "M30",
                        "state": "waiting",
                        "kind": "docs",
                        "pr": None,
                        "worker": None,
                        "waitingOn": ["Add password reset", "Fix checkout rounding"],
                        "skips": [],
                        "picks": {},
                        "canChange": {"skipReviewer": True, "skipDevops": True, "implementer": False, "reviewer": True},
                    },
                    {
                        "id": "t4",
                        "name": "Initial setup",
                        "plan": "M29",
                        "state": "merged",
                        "kind": "task",
                        "pr": 152,
                        "worker": None,
                        "waitingOn": [],
                        "skips": [],
                        "picks": {},
                        "canChange": {"skipReviewer": False, "skipDevops": False, "implementer": False, "reviewer": False},
                    },
                ],
            },
        },
        "proj-shop": {
            "name": "shop",
            "answered": True,
            "settings": {
                "ok": True,
                "projectId": "proj-shop",
                "control": "paused",
                "workingWorkers": 0,
                "fixed": {
                    "repo": "owner/shop",
                    "branch": "main",
                    "requiredChecks": ["build"],
                    "checks": [],
                    "noChecksReason": "Runs in CI only",
                },
                "models": {
                    "orchestrator": {"model": "claude-opus-5-5", "modelSource": "pick", "effort": "high", "effortSource": "pick"},
                    "lead": {"model": "claude-fable-5-2", "modelSource": "default", "effort": "high", "effortSource": "default"},
                    "implementer": {
                        "models": ["gpt-6.3-astra", "claude-opus-5-6"],
                        "modelSource": "default",
                        "effort": "xhigh",
                        "effortSource": "default",
                        "shippedPair": ["gpt-6.3-astra", "claude-opus-5-6"],
                        "pair": {
                            "gpt-6.3-astra": {"effort": "xhigh", "effortSource": "default", "ownEffort": False},
                            "claude-opus-5-6": {"effort": "xhigh", "effortSource": "default", "ownEffort": False},
                        },
                    },
                    "reviewer": {"model": "gemini-4-neon", "modelSource": "pick", "effort": "high", "effortSource": "pick"},
                    "devops": {"model": "claude-sonnet-5-5", "modelSource": "default", "effort": "high", "effortSource": "default"},
                    "docs": {"model": "moonshotai/kimi-k3.1-pro", "modelSource": "default", "effort": "high", "effortSource": "default"},
                },
                "switches": {"lead": False, "reviewer": True, "devops": False, "docs": True, "ci": False},
                "docsPaths": ["README.md", "AGENTS.md"],
                "guarded": [],
                "quietMinutes": 45,
                "plans": [
                    {"name": "M12", "status": "open", "devops": False, "docs": True, "skipDocs": True, "canChangeDocs": True},
                ],
                "tasks": [
                    {
                        "id": "t1",
                        "name": "Add cart discount",
                        "plan": "M12",
                        "state": "blocked",
                        "kind": "task",
                        "pr": 67,
                        "worker": None,
                        "waitingOn": [],
                        "skips": ["devops"],
                        "picks": {},
                        "canChange": {"skipReviewer": True, "skipDevops": True, "implementer": True, "reviewer": True},
                    },
                ],
            },
        },
        "proj-docs-site": {
            "name": "docs-site",
            "answered": False,
            "error": "The project's own workflow did not answer (exit 2)",
        },
    }


def sample_flow(settings):
    """An active project and a paused one, with sparse daily history in the same UTC window as the engine."""
    pid = settings["projectId"]
    today = datetime.now(timezone.utc).date()
    counts = [2, 1, 0, 4, 3, 1, 0, 0, 2, 5, 2, 3, 0, 1, 2, 0, 3, 4, 1, 0, 3, 1, 2, 5, 4, 0, 2, 1, 3, 2]
    if pid == "proj-shop":
        counts = [1, 0, 3, 0, 0]
    daily = {(today - timedelta(days=i)).isoformat(): n for i, n in enumerate(reversed(counts)) if n}
    result = {"ok": True, "projectId": pid, "queue": [], "running": [], "waitingOnUser": [], "alerts": [],
              "shipped": {"daily": daily, "total": sum(counts)}, "lessons": {"count": 0, "latest": []}}
    if pid == "proj-shop":
        result["alerts"].append({"id": "t1", "title": "Add cart discount", "plan": "M12", "type": "feature",
                                 "kind": "blocked"})
        return result

    def item(key, title, kind="task"):
        return {"id": key, "title": title, "type": kind, "plan": "M30"}

    result["queue"] = [item("t3", "Update M30 docs"), item("t5", "Remember the last filter", "feature"),
                       item("t6", "Fix the empty search result", "bug"), item("t7", "Check session expiry", "ask")]
    for task in settings["tasks"]:
        if task["worker"]:
            worker = task["worker"]
            model = worker["model"] if settings["control"] == "active" else None
            result["running"].append({**item(task["id"], task["name"], "feature" if task["id"] == "t1" else "bug"),
                                      "role": worker["role"], "step": worker["role"], "state": task["state"],
                                      "model": model, "startedAt": None})
    review = item("t8", "Validate the reset link", "bug")
    result["running"].append({**review, "role": "reviewer", "step": "reviewerChecks", "state": "reviewing",
                              "model": None, "startedAt": None})
    result["alerts"].append({**review, "kind": "checks"})
    result["waitingOnUser"] = [
        {**item("spec:M31", "Account recovery"), "plan": "M31", "kind": "plan", "link": None},
        {**item("t9", "Add sign-in history", "feature"), "kind": "pr", "link": "https://github.com/owner/app/pull/183"},
    ]
    lessons = ["Cover expired links in the reset tests.", "Round prices only after applying discounts."]
    result["lessons"] = {"count": len(lessons), "latest": lessons}
    return result


class DemoBackend:
    """In-memory backend for the --demo runner: mirrors Flow.settings / Flow.dashboard with warnings and refusals."""

    DEFAULTS = {
        "lead": ("claude-fable-5-2", "high"),
        "implementer": (["gpt-6.3-astra", "claude-opus-5-6"], "xhigh"),
        "reviewer": ("gemini-4-neon", "xhigh"),
        "devops": ("claude-sonnet-5-5", "high"),
        "docs": ("moonshotai/kimi-k3.1-pro", "high"),
    }

    def __init__(self, t3_running=True, empty=False, unknown_catalog=False, wake_error=None):
        self.t3_running = t3_running
        self.projects = {} if empty else sample_projects()
        self.catalog_data = (
            {"known": False, "providers": {}, "models": [],
             "reason": "T3's model lists are not on this computer, so nothing can be checked or picked."}
            if unknown_catalog else sample_catalog()
        )
        self.wake_error = wake_error
        self.lock = threading.Lock()

    def _catalog_model(self, model_id):
        if not self.catalog_data.get("known"):
            return None
        for entry in self.catalog_data.get("models") or []:
            if entry["model"] == model_id:
                return entry
        return None

    @staticmethod
    def _family(model_id):
        low = str(model_id or "").lower()
        if low.startswith(("claude-", "anthropic/")):
            return "Anthropic"
        if low.startswith(("gpt-", "openai/")):
            return "OpenAI"
        if low.startswith(("gemini-", "google/")):
            return "Google"
        return low.split("/", 1)[0]

    def call_copy(self, home, payload):
        with self.lock:
            pid = payload.get("projectId")
            entry = self.projects.get(pid)
            if not entry or not entry.get("answered"):
                return {"ok": False, "error": (entry or {}).get("error", "No answer")}
            action = payload.get("do")
            if action == "flow":
                return sample_flow(entry["settings"])
            if action == "settings":
                return copy.deepcopy(entry["settings"])
            if action == "apply":
                dry_run = bool(payload.get("dryRun", False))
                changes = payload.get("changes") or []
                snap = copy.deepcopy(entry["settings"])
                results = []
                any_wake = False
                for item in changes:
                    before = copy.deepcopy(snap)
                    res, wake = self._apply_one(snap, item)
                    if not res.get("ok"):
                        snap = before
                    else:
                        any_wake = any_wake or wake
                    results.append(res)
                if not dry_run:
                    entry["settings"] = snap
                out = {"ok": True, "results": results, "wake": any_wake}
                if any_wake and not dry_run:
                    out["orchestrator"] = f"orch-{pid}"
                return out
            return {"ok": False, "error": f"Unknown action: {action}"}

    def _apply_one(self, snap, item):
        op = item.get("op")
        if op == "control":
            act = item.get("action")
            if act not in {"activate", "pause", "resume", "stop"}:
                return {"ok": False, "error": "action is activate, pause, resume or stop"}, False
            if act == "stop":
                cancelled = snap["workingWorkers"] if snap["control"] != "stopped" else 0
                snap["control"] = "stopped"
                snap["workingWorkers"] = 0
                return {"ok": True, "control": "stopped", "cancelled": cancelled}, cancelled > 0
            snap["control"] = "paused" if act == "pause" else "active"
            return {"ok": True, "control": snap["control"]}, act in {"activate", "resume"}

        if op in {"lead", "reviewer", "devops"}:
            on = item.get("on")
            if not isinstance(on, bool):
                return {"ok": False, "error": "on is true or false"}, False
            snap["switches"][op] = on
            return {"ok": True, op: on}, False

        if op == "ci":
            on = item.get("on")
            if not isinstance(on, bool):
                return {"ok": False, "error": "on is true or false"}, False
            # Demonstrate a realistic per-project refusal on shop when turning CI back on.
            if snap["projectId"] == "proj-shop" and on is True:
                return {"ok": False, "error": "GitHub Actions billing is locked on owner/shop; cannot re-enable CI"}, False
            snap["switches"]["ci"] = on
            return {"ok": True, "ci": on, "changed": [], "freed": []}, False

        if op == "docs":
            on = item.get("on")
            paths = item.get("paths")
            if on is None and paths is None:
                return {"ok": False, "error": "Give on, paths or both"}, False
            if paths is not None:
                err = self._validate_paths(paths, allow_empty=False, name="docs")
                if err:
                    return {"ok": False, "error": err}, False
                clean = [p.strip().replace("\\", "/") for p in paths]
                if "AGENTS.md" not in clean:
                    clean.append("AGENTS.md")
                snap["docsPaths"] = list(dict.fromkeys(clean))
            if on is not None:
                snap["switches"]["docs"] = bool(on)
            return {"ok": True, "docs": snap["switches"]["docs"], "paths": snap["docsPaths"], "keep": []}, False

        if op == "guarded":
            paths = item.get("paths")
            err = self._validate_paths(paths, allow_empty=True, name="guarded")
            if err:
                return {"ok": False, "error": err}, False
            snap["guarded"] = list(dict.fromkeys(p.strip().replace("\\", "/") for p in paths))
            return {"ok": True, "guarded": snap["guarded"]}, False

        if op == "quiet":
            minutes = item.get("minutes")
            if type(minutes) is not int or minutes < 1:
                return {"ok": False, "error": "quietMinutes must be a whole number of minutes"}, False
            snap["quietMinutes"] = minutes
            return {"ok": True, "quietMinutes": minutes}, False

        if op == "skip":
            role = item.get("role")
            on = bool(item.get("on"))
            if role == "docs":
                plan = next((p for p in snap["plans"] if p["name"] == item.get("plan")), None)
                if not plan:
                    return {"ok": False, "error": f"No plan {item.get('plan')} is queued"}, False
                if not plan["canChangeDocs"]:
                    return {"ok": False, "error": f"Plan {plan['name']} docs cannot change now"}, False
                plan["skipDocs"] = on
                return {"ok": True, "plan": plan["name"], "role": "docs", "on": on, "skipDocs": on}, False
            task = next((t for t in snap["tasks"] if item.get("task") in {t["id"], t["name"]}), None)
            if not task:
                return {"ok": False, "error": f"No single task is named {item.get('task')}"}, False
            can_key = "skipReviewer" if role == "reviewer" else "skipDevops"
            if not task["canChange"].get(can_key):
                return {"ok": False, "error": f"{task['id']} cannot change {role} skip now"}, False
            skips = [r for r in task["skips"] if r != role]
            if on:
                skips.append(role)
            task["skips"] = skips
            return {"ok": True, "task": task["id"], "name": task["name"], "plan": task["plan"], "role": role, "on": on, "skips": skips}, False

        if op == "pick":
            res = self._apply_pick(snap, item)
            wake = bool(res.get("ok")) and (
                (item.get("role") == "orchestrator" and res.get("modelSource") == "pick")
                or bool(res.get("restarting"))
            )
            return res, wake

        return {"ok": False, "error": f"The dashboard cannot run {op}"}, False

    @staticmethod
    def _validate_paths(paths, allow_empty, name):
        if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
            return f"{name} lists paths in the project, like a plan's owns"
        if not allow_empty and not paths:
            return "docs lists at least one path; false turns the docs worker off"
        for raw in paths:
            p = raw.strip().replace("\\", "/")
            if p.startswith("/") or re.match(r"[A-Za-z]:", p) or ".." in p.split("/"):
                return f"A {name} path is inside the project, relative to its root"
        return None

    def _restarting_for_pick(self, snap, role, task_id=None):
        if snap.get("control") != "active" or role == "orchestrator":
            return []
        restarting = []
        role_info = snap["models"].get(role) or {}
        for t in snap.get("tasks") or []:
            w = t.get("worker")
            if not w or w.get("role") != role:
                continue
            if task_id is not None and t["id"] != task_id:
                continue
            tp = (t.get("picks") or {}).get(role) or {}
            if role == "implementer" and not tp.get("model") and role_info.get("models"):
                pair = role_info.get("pair") or {}
                pair_models = role_info.get("models") or list(pair.keys())
                if w["model"] in pair_models:
                    new_model = w["model"]
                    new_effort = tp.get("effort") or (pair.get(w["model"]) or {}).get("effort") or role_info.get("effort")
                else:
                    new_model = pair_models[0]
                    new_effort = tp.get("effort") or (pair.get(new_model) or {}).get("effort") or role_info.get("effort")
            else:
                new_model = tp.get("model") or role_info.get("model")
                new_effort = tp.get("effort") or role_info.get("effort")
            if (new_model, new_effort) != (w.get("model"), w.get("effort")):
                restarting.append({
                    "id": f"w-{t['id']}", "role": role, "task": t["name"],
                    "oldModel": w.get("model"), "oldEffort": w.get("effort"),
                    "newModel": new_model, "newEffort": new_effort,
                })
        return restarting

    def _apply_pick(self, snap, item):
        role = item.get("role")
        warns = []
        if item.get("task") is not None:
            task = next((t for t in snap["tasks"] if item.get("task") in {t["id"], t["name"]}), None)
            if not task:
                return {"ok": False, "error": f"No single task is named {item.get('task')}"}
            if not task["canChange"].get(role):
                return {"ok": False, "error": f"{task['id']} cannot change {role} pick now"}
            picks = task.setdefault("picks", {})
            cur = dict(picks.get(role) or {})
            if "model" in item:
                if item["model"] in (None, "", "default"):
                    cur.pop("model", None)
                else:
                    entry = self._catalog_model(item["model"])
                    if not entry:
                        return {"ok": False, "error": f"T3 cannot run {item['model']}"}
                    cur["model"] = item["model"]
            if "effort" in item:
                if item["effort"] in (None, "", "default"):
                    cur.pop("effort", None)
                else:
                    cur["effort"] = item["effort"]
            if cur.get("model"):
                entry = self._catalog_model(cur["model"])
                offered = entry["efforts"] if entry else []
                eff = cur.get("effort") or snap["models"][role]["effort"]
                if offered and eff not in offered:
                    return {"ok": False, "error": f"{cur['model']} takes the effort {', '.join(offered)}, not {eff}"}
            if cur:
                picks[role] = cur
            else:
                picks.pop(role, None)
            # Same-family warning when reviewer shares a maker with the task's implementer.
            rev_model = (picks.get("reviewer") or {}).get("model") or snap["models"]["reviewer"].get("model")
            impl_model = (picks.get("implementer") or {}).get("model")
            impl_models = [impl_model] if impl_model else (snap["models"]["implementer"].get("models") or [snap["models"]["implementer"].get("model")])
            for im in impl_models:
                if im and rev_model and self._family(im) == self._family(rev_model):
                    alt = "gpt-6.2-astra" if self._family(im) != "OpenAI" else "gemini-4-neon"
                    warns.append(f"{task['name']} ({task['plan']}): {rev_model} is the same family ({self._family(rev_model)}) as its implementer ({im}), so {alt} will review it instead.")
            return {"ok": True, "task": task["id"], "name": task["name"], "plan": task["plan"], "role": role,
                    "warn": warns, "restarting": self._restarting_for_pick(snap, role, task_id=task["id"])}

        if role == "orchestrator":
            info = snap["models"].setdefault(
                "orchestrator",
                {"model": "set in T3", "modelSource": "default", "effort": None, "effortSource": "default"},
            )
            if "model" in item:
                if item["model"] in (None, "", "default"):
                    info.update({"model": "set in T3", "modelSource": "default", "effort": None, "effortSource": "default"})
                    return {"ok": True, "role": "orchestrator", **copy.deepcopy(info), "warn": [], "restarting": []}
                entry = self._catalog_model(item["model"])
                if not entry:
                    return {"ok": False, "error": f"T3 cannot run {item['model']}"}
                info["model"] = item["model"]
                info["modelSource"] = "pick"
                if "effort" not in item and info.get("effort") and info["effort"] not in (entry.get("efforts") or []):
                    info["effort"] = None
                    info["effortSource"] = "default"
            if "effort" in item:
                if item["effort"] in (None, "", "default"):
                    info["effort"] = None
                    info["effortSource"] = "default"
                else:
                    if info.get("modelSource") != "pick":
                        return {"ok": False, "error": "Pick a model for the orchestrator before setting its effort"}
                    entry = self._catalog_model(info["model"])
                    offered = entry["efforts"] if entry else []
                    if not offered:
                        return {"ok": False, "error": f"{info['model']} takes no effort setting"}
                    if item["effort"] not in offered:
                        return {"ok": False, "error": f"{info['model']} takes the effort {', '.join(offered)}, not {item['effort']}"}
                    info["effort"] = item["effort"]
                    info["effortSource"] = "pick"
            return {"ok": True, "role": "orchestrator", **copy.deepcopy(info), "warn": [], "restarting": []}

        if role not in self.DEFAULTS:
            return {"ok": False, "error": f"Unknown role: {role}"}
        info = snap["models"][role]
        default_model, default_effort = self.DEFAULTS[role]
        if "models" in item:
            if role != "implementer" or not all(self._catalog_model(m) for m in item["models"]):
                return {"ok": False, "error": f"T3 cannot run {', '.join(item['models'])} for the {role}"}
            info.pop("model", None)
            info["models"], info["modelSource"] = list(item["models"]), "pick"
        if "model" in item:
            if item["model"] in (None, "", "default"):
                info["modelSource"] = "default"
                if role == "implementer":
                    info.pop("model", None)
                    info["models"] = list(default_model)
                else:
                    info["model"] = default_model
            else:
                entry = self._catalog_model(item["model"])
                if not entry:
                    return {"ok": False, "error": f"T3 cannot run {item['model']}"}
                info.pop("models", None)
                info["model"] = item["model"]
                info["modelSource"] = "pick"
        if "effort" in item:
            if item["effort"] in (None, "", "default"):
                info["effort"] = default_effort
                info["effortSource"] = "default"
            else:
                info["effort"] = item["effort"]
                info["effortSource"] = "pick"
        if info.get("modelSource") == "pick" and info.get("model"):
            entry = self._catalog_model(info["model"])
            offered = entry["efforts"] if entry else []
            if offered and info["effort"] not in offered:
                return {"ok": False, "error": f"{info['model']} takes the effort {', '.join(offered)}, not {info['effort']}"}
        if role == "implementer":
            info["pair"] = {m: info["pair"].get(m) or {"effort": info["effort"], "effortSource": info["effortSource"],
                                                       "ownEffort": False} for m in info.get("models") or default_model}
        if "efforts" in item and role == "implementer":
            for pm, val in (item["efforts"] or {}).items():
                if pm not in info.get("pair", {}):
                    return {"ok": False, "error": f"efforts only accepts the implementer pair, not {pm}"}
                if val in (None, "", "default"):
                    info["pair"][pm] = {"effort": info["effort"], "effortSource": info["effortSource"], "ownEffort": False}
                else:
                    entry = self._catalog_model(pm)
                    offered = entry["efforts"] if entry else []
                    if offered and val not in offered:
                        return {"ok": False, "error": f"{pm} takes the effort {', '.join(offered)}, not {val}"}
                    info["pair"][pm] = {"effort": val, "effortSource": "pick", "ownEffort": True}
        if role in {"implementer", "reviewer"}:
            rev_model = snap["models"]["reviewer"].get("model")
            impl_models = snap["models"]["implementer"].get("models") or [snap["models"]["implementer"].get("model")]
            for im in impl_models:
                if im and rev_model and self._family(im) == self._family(rev_model):
                    alt = "gpt-6.2-astra" if self._family(im) != "OpenAI" else "gemini-4-neon"
                    warns.append(f"{rev_model} is the same family ({self._family(rev_model)}) as {im}, so {alt} will review its PRs instead.")
        return {"ok": True, "role": role, **copy.deepcopy(info), "warn": warns,
                "restarting": self._restarting_for_pick(snap, role)}


def create_demo_server(state_dir, backend, port=0):
    """Build a DashboardServer backed by DemoBackend and serving the real dashboard/ files."""
    state_dir = Path(state_dir)
    homes_root = state_dir / "homes"
    homes_root.mkdir(parents=True, exist_ok=True)
    for idx, (pid, meta) in enumerate(backend.projects.items(), 1):
        home_dir = homes_root / f"{idx:02d}-{meta['name']}"
        home_dir.mkdir(parents=True, exist_ok=True)
        (home_dir / homes.INFO).write_text(
            json.dumps({"project": pid, "workspace": str(state_dir / "work" / meta["name"])}),
            encoding="utf-8",
        )

    def send_wake(thread_id, text):
        if backend.wake_error:
            raise RuntimeError(backend.wake_error)
        return {"ok": True}

    return dashboard.create_server(
        state_dir=state_dir,
        homes_root=homes_root,
        static_dir=DASHBOARD_DIR,
        port=port,
        t3_running_fn=lambda: backend.t3_running,
        send_wake_fn=send_wake,
        catalog_fn=lambda: copy.deepcopy(backend.catalog_data),
        call_copy_fn=backend.call_copy,
    )


class DashboardPagesTests(unittest.TestCase):
    def test_flow_moves_only_between_observed_stages_of_the_same_project(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not on PATH")
        source = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")
        # Run the pure function without the browser bootstrap or a second implementation.
        diff = re.search(r"^  function diffFlow\(.*?^  }", source, re.M | re.S).group()
        done = subprocess.run([node], input=diff + """
            const assert = require("node:assert/strict");
            const rows = (...ids) => ids.map(id => ({ id }));
            const before = { projectId: "app", queue: rows("a"), running: rows("b", "c", "d", "e"),
                             waitingOnUser: rows("f", "spec:next"), alerts: [], shipped: {total: 5} };
            const after = { projectId: "app", queue: rows("e"), running: rows("a"), waitingOnUser: rows("b"),
                            alerts: rows("d"), shipped: {total: 7} };
            const moves = [
              {id: "a", from: "queue", to: "loop"},
              {id: "b", from: "loop", to: "gate"},
              {id: "c", from: "loop", to: "shipped"},
              {id: "f", from: "gate", to: "shipped"},
            ];
            assert.deepEqual(diffFlow(before, after), moves);
            assert.deepEqual(diffFlow(before, {...after, shipped: before.shipped}), moves.slice(0, 2));
            assert.deepEqual(diffFlow(before, before), []);
            assert.deepEqual(diffFlow(null, before), []);
            assert.deepEqual(diffFlow(before, {...after, projectId: "shop"}), []);
        """, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_open_page_notes_a_new_build_from_the_server_and_its_quiet_poll_reloads_it(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not on PATH")
        source = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")
        note = re.search(r"^  function noteBuild\(.*?^  function noteBuildId\(.*?^  }", source, re.M | re.S).group()
        done = subprocess.run([node], input="const app = {};\n" + note + """
            const assert = require("node:assert/strict");
            const answer = (build) => ({ headers: { get: (name) => name === "X-Dashboard-Build" ? build : null } });
            noteBuild(answer(null));
            noteBuildId("");
            assert.deepEqual(app, {});
            noteBuild(answer("aaaa"));
            noteBuild(answer("aaaa"));
            assert.deepEqual(app, { build: "aaaa" });
            noteBuildId("aaaa");
            assert.equal(app.newBuild, undefined, "the Flow stream sends the same build");
            noteBuildId("bbbb");
            assert.equal(app.newBuild, true);
        """, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        refresh = re.search(r"^  async function quietRefresh\(.*?^  }", source, re.M | re.S).group()
        self.assertRegex(refresh, r"if \(!quiet\(\)\) return;\s*if \(app\.newBuild\) \{\s*window\.location\.reload\(\);",
                         "only a quiet page reloads: unsaved edits, dialogs and focused fields wait")

    def test_flow_page_in_chromium(self):
        chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
        if not chrome and sys.platform == "win32":
            chrome = shutil.which(str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"))
        if not chrome and sys.platform == "darwin":
            chrome = shutil.which("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if not chrome:
            self.skipTest("Chrome or Chromium is needed to exercise the page")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static = shutil.copytree(DASHBOARD_DIR, root / "dashboard")
            # Only this temporary copy loads the browser assertions. Keep the real CSP and API.
            shutil.copyfile(Path(__file__).with_name("test_dashboard_flow.js"), static / "test.js")
            index = static / "index.html"
            index.write_text(index.read_text(encoding="utf-8").replace(
                '<script src="app.js"', '<script src="test.js" defer></script><script src="app.js"'
            ), encoding="utf-8")
            srv = create_demo_server(root / "state", DemoBackend())
            srv.static_dir = static
            thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                for reduced in (False, True):
                    with self.subTest(reduced=reduced):
                        args = [chrome, "--headless", "--disable-gpu", "--no-first-run", "--disable-background-networking",
                                "--window-size=1440,900", "--virtual-time-budget=20000", "--dump-dom",
                                f"--user-data-dir={root / str(reduced)}"]
                        if sys.platform.startswith("linux"):
                            # CI containers often lack user namespaces and a large /dev/shm.
                            args += ["--no-sandbox", "--disable-dev-shm-usage"]
                        # Both ways by flag: the computer's own setting may be reduced, as on GitHub's Windows and macOS.
                        args.append("--force-prefers-reduced-motion" if reduced else "--force-prefers-no-reduced-motion")
                        unlock = dashboard.unlock_url(srv.server_address[1], srv.secret)
                        args.append(unlock)
                        try:
                            run = subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace", timeout=120)
                        except subprocess.TimeoutExpired:
                            # Keep the one-use ticket out of unittest's traceback.
                            raise self.failureException("Headless Chrome timed out loading the demo") from None
                        title = re.search(r"<title>(.*?)</title>", run.stdout, re.S)
                        detail = run.stderr.replace(unlock, "<unlock>").replace(srv.secret, "<secret>")[-2000:]
                        self.assertIsNotNone(title, f"Browser exited with code {run.returncode}: {detail}")
                        self.assertEqual(title.group(1), "Flow passed " + ("reduced" if reduced else "normal"))
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=5)

    def test_strings_json_has_identical_non_empty_keys_valid_plurals_and_covers_all_js_keys(self):
        strings_path = DASHBOARD_DIR / "strings.json"
        data = json.loads(strings_path.read_text(encoding="utf-8"))
        self.assertEqual(set(data.keys()), {"en", "ar"})
        en, ar = data["en"], data["ar"]
        self.assertEqual(set(en.keys()), set(ar.keys()), "English and Arabic must have the exact same keys")
        self.assertTrue(en, "strings.json must not be empty")

        for key in sorted(en.keys()):
            ev, av = en[key], ar[key]
            self.assertEqual(type(ev), type(av), f"{key} must have the same value type in en and ar")
            if isinstance(ev, str):
                self.assertTrue(ev.strip(), f"en.{key} must not be empty")
                self.assertTrue(av.strip(), f"ar.{key} must not be empty")
            elif isinstance(ev, dict):
                self.assertTrue(ENGLISH_PLURAL_FORMS.issubset(ev.keys()), f"en.{key} missing plural forms")
                self.assertEqual(set(av.keys()), ARABIC_PLURAL_FORMS, f"ar.{key} must define all 6 Arabic plural forms")
                for form, val in ev.items():
                    self.assertIsInstance(val, str, f"en.{key}.{form}")
                    self.assertTrue(val.strip(), f"en.{key}.{form} must not be empty")
                for form, val in av.items():
                    self.assertIsInstance(val, str, f"ar.{key}.{form}")
                    self.assertTrue(val.strip(), f"ar.{key}.{form} must not be empty")
            else:
                self.fail(f"Unexpected value type for {key}: {type(ev)}")

        # Every key referenced in dashboard/*.js must exist in strings.json.
        used_keys = set()
        for js_file in sorted(DASHBOARD_DIR.glob("*.js")):
            text = js_file.read_text(encoding="utf-8")
            used_keys.update(JS_KEY_PATTERN.findall(text))
        self.assertTrue(used_keys, "Expected JS to reference string keys")
        missing = sorted(used_keys - set(en.keys()))
        self.assertEqual(missing, [], f"Keys used in JS missing from strings.json: {missing}")
        unused = sorted(set(en.keys()) - used_keys)
        self.assertEqual(unused, [], f"Unused keys in strings.json: {unused}")

    def test_the_page_scripts_parse(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not on PATH, so nothing here can parse JavaScript")
        for script in sorted(DASHBOARD_DIR.glob("*.js")):
            done = subprocess.run([node, "--check", str(script)], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, f"{script.name}: {done.stderr.strip()[-300:]}")

    def test_pages_comply_with_strict_csp_and_make_no_external_requests(self):
        html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
        # No inline <script> (every <script must carry src=).
        for tag in re.findall(r"<script\b[^>]*>", html, flags=re.IGNORECASE):
            self.assertRegex(tag, r'\bsrc=["\'][^"\']+["\']', f"Inline script violates CSP: {tag}")
        # No <style> tags, no style= attributes, no on*= inline event handlers.
        self.assertNotRegex(html, r"<style\b", "Inline <style> violates CSP")
        self.assertNotRegex(html, r"""\sstyle\s*=""", "Inline style attribute violates CSP")
        self.assertNotRegex(html, r"""\son[a-z]+\s*=""", "Inline event handler violates CSP")

        # No network URLs (no CDN, no external fonts, no analytics) in any page asset.
        for path in sorted(DASHBOARD_DIR.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in {".html", ".css", ".js", ".json"}:
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"https?://", f"External URL found in {path.name}")
            self.assertNotRegex(text, r"\b(?:alert|confirm|prompt)\s*\(", f"Blocking browser dialog in {path.name}")

    def test_demo_server_serves_real_pages_with_csp_and_applies_refusal_and_warning_in_memory(self):
        import test_dashboard

        with tempfile.TemporaryDirectory() as tmp:
            backend = DemoBackend()
            srv = create_demo_server(Path(tmp) / "state", backend, port=0)
            thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                port = srv.server_address[1]
                # Static files load without a cookie and carry the strict CSP.
                for path in ("/", "/styles.css", "/theme.js", "/app.js", "/strings.json", "/mark.svg"):
                    status, headers, _ = test_dashboard.raw_request(port, "GET", path)
                    self.assertEqual(status, 200, path)
                    self.assertEqual(headers.get("Content-Security-Policy"), dashboard.CSP, path)

                # API still needs the unlock cookie.
                status, _, _ = test_dashboard.raw_request(port, "GET", "/api/state")
                self.assertEqual(status, 403)

                ticket = dashboard.ticket(srv.secret)
                status, headers, _ = test_dashboard.raw_request(port, "GET", f"/unlock?ticket={ticket}")
                self.assertEqual(status, 303)
                cookie = headers["Set-Cookie"].split(";", 1)[0]

                status, _, body = test_dashboard.raw_request(port, "GET", "/api/state", headers={"Cookie": cookie})
                self.assertEqual(status, 200)
                state = json.loads(body)
                self.assertTrue(state["t3Running"])
                self.assertEqual([p["name"] for p in state["projects"]], ["app", "shop", "docs-site"])

                # Dry-run apply tests refusal (quiet=0) and same-family warning without mutating state.
                hdrs = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}",
                        "Cookie": cookie, "Content-Type": "application/json"}
                status, _, body = test_dashboard.raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
                    "dryRun": True,
                    "requests": [
                        {"projectId": "proj-app", "changes": [
                            {"op": "pick", "task": "t1", "role": "reviewer", "model": "claude-sonnet-5-5", "effort": "high"},
                            {"op": "quiet", "minutes": 0},
                            {"op": "control", "action": "stop"},
                        ]},
                    ],
                }))
                self.assertEqual(status, 200)
                res = json.loads(body)["results"][0]["results"]
                self.assertTrue(res[0]["ok"])
                self.assertTrue(res[0]["warn"], "same-family warning expected")
                self.assertFalse(res[1]["ok"])
                self.assertTrue(res[2]["ok"])
                self.assertEqual(res[2]["cancelled"], 3)
                self.assertEqual(backend.projects["proj-app"]["settings"]["control"], "active", "dryRun mutates nothing")

                # Orchestrator pick and allProjects fan-out work through the demo server.
                status, _, body = test_dashboard.raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
                    "dryRun": True,
                    "requests": [
                        {"allProjects": True, "changes": [
                            {"op": "pick", "role": "orchestrator", "model": "claude-opus-5-5", "effort": "xhigh"},
                        ]},
                    ],
                }))
                self.assertEqual(status, 200)
                fan = json.loads(body)["results"]
                by_id = {e["projectId"]: e for e in fan}
                self.assertTrue(by_id["proj-app"]["ok"])
                self.assertTrue(by_id["proj-app"]["wake"])
                self.assertTrue(by_id["proj-shop"]["ok"])
                self.assertFalse(by_id["proj-docs-site"]["ok"])

                # Changing implementer model in dryRun reports restarting running workers per project.
                status, _, body = test_dashboard.raw_request(port, "POST", "/api/apply", headers=hdrs, body=json.dumps({
                    "dryRun": True,
                    "requests": [
                        {"allProjects": True, "changes": [
                            {"op": "pick", "role": "implementer", "model": "gpt-6.2-sol", "effort": "high"},
                        ]},
                    ],
                }))
                self.assertEqual(status, 200)
                fan_restart = {e["projectId"]: e for e in json.loads(body)["results"]}
                self.assertEqual(len(fan_restart["proj-app"]["results"][0]["restarting"]), 1)
                self.assertTrue(fan_restart["proj-app"]["wake"])
                self.assertEqual(fan_restart["proj-shop"]["results"][0]["restarting"], [], "paused project restarts nothing")
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=5)


def run_demo(args):
    backend = DemoBackend(
        t3_running=not args.t3_stopped,
        empty=args.empty,
        unknown_catalog=args.unknown_catalog,
        wake_error="OSError: T3 CLI unreachable" if args.wake_fail else None,
    )
    with tempfile.TemporaryDirectory() as tmp:
        srv = create_demo_server(Path(tmp) / "state", backend, port=args.port)
        port = srv.server_address[1]
        print(f"Dashboard demo listening on {dashboard.plain_url(port)}", flush=True)
        print(f"Unlock URL (one-time ticket): {dashboard.unlock_url(port, srv.secret)}", flush=True)
        print("Press Ctrl+C to stop.", flush=True)

        def on_signal(signum, frame):
            threading.Thread(target=srv.shutdown, daemon=True).start()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, on_signal)
            except (OSError, ValueError):
                pass
        try:
            srv.serve_forever(poll_interval=0.2)
        finally:
            srv.server_close()
    return 0


if __name__ == "__main__":
    if "--demo" in sys.argv[1:]:
        parser = argparse.ArgumentParser(description="Serve the dashboard pages with sample in-memory data.")
        parser.add_argument("--demo", action="store_true")
        parser.add_argument("--port", type=int, default=0)
        parser.add_argument("--t3-stopped", action="store_true")
        parser.add_argument("--empty", action="store_true")
        parser.add_argument("--unknown-catalog", action="store_true")
        parser.add_argument("--wake-fail", action="store_true")
        sys.exit(run_demo(parser.parse_args()))
    unittest.main()
