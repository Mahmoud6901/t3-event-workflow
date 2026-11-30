"""The workflow's worktrees, removed once nobody uses them, and never with work in them that would be lost.

T3 gives each implementer, docs worker and DevOps worker a git worktree of the bound repository, and nothing else
removes it. The watcher sweeps each binding at most once every SWEEP_MINUTES (and on its first pass), whatever its
control state; `t3-workflow sweep` runs one now, and with --dry-run only says what it would do.
A worktree other than the project folder is the workflow's when a thread of one of the binding's workers works in it
(T3's worktreePath) and no other thread T3 keeps does: one the user's own thread works in is never touched. It is unused
when every worker on it is done with it (cancelled, or resting with its task finished; a DevOps worker once its plan is
done, a lead once its spec is settled), no run of theirs is still going, the latest moved SWEEP_GRACE_MINUTES ago, and no
unfinished task or its worker names the folder. An unused worktree is removed only when nothing in it would be lost: it
is not locked, has no submodules, git status shows nothing (untracked files included), and its commits stay: it is on
a branch, which stays with its commits, or its detached HEAD is on GitHub (in origin's branch, in another of origin's
branches, or the recorded head of one of the binding's PRs). Otherwise it stays, and status says why. Ignored files
(node_modules, build output) go with the folder; its branch stays.
A folder is written down before anything in it is deleted, so a deletion that stopped half-way is finished by the next
sweep without being checked again. A DevOps worker whose folder goes is let go: a plan that opens again gets a new one.
Standard library only.

    python sweep.py [--db DB] [--dry-run]   one sweep of every binding in DB now; prints the result as JSON
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flow  # noqa: E402
import health  # noqa: E402
import watcher  # noqa: E402

SWEEP_MINUTES = 30
SWEEP_GRACE_MINUTES = 60
SWEEP_BATCH = 2  # The most worktrees one of the watcher's sweeps removes, so its other work never waits long.
LOCK = "sweep.lock"  # One sweep at a time per data folder: the watcher's and the user's.
THREADS = "orchestration_v2_projection_threads"


def norm(path):
    """A folder as this system compares them: case and separators as Windows reads them."""
    return os.path.normcase(os.path.realpath(path))


def inside(path, root):
    """Whether the normalized path is the normalized root or under it."""
    return path == root or path.startswith(root.rstrip("\\/") + os.sep)


def git(cwd, *args, timeout=120):
    """(exit code, output, error) of a git command that never waits for a password and opens no window."""
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, "", str(error)
    return done.returncode, done.stdout.strip(), done.stderr.strip()


def threads(native):
    """{thread: {"folder": its worktree, normalized, or None, "deleted": bool}} for each thread T3 keeps. None when T3's
    database names no thread's worktree (an older T3), or names none for a thread not deleted: then whose folder is
    whose cannot be told."""
    if native is None or not native.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (THREADS,)).fetchone():
        return None
    found = {}
    for thread, deleted, payload in native.execute(f"SELECT thread_id, deleted_at, payload_json FROM {THREADS}"):
        try:
            data = json.loads(payload or "")
        except ValueError:
            data = None
        if not isinstance(data, dict) or "worktreePath" not in data:
            if deleted:
                continue
            return None
        folder = data["worktreePath"]
        found[thread] = {"folder": norm(folder) if isinstance(folder, str) and folder else None, "deleted": bool(deleted)}
    return found


def done_with(state, worker):
    """Whether the worker is done with its worktree: cancelled, or resting with its task finished. A resting DevOps
    worker waits for its plan's next merge until the plan is done; a lead, until its spec is approved or dropped."""
    if worker["state"] == "cancelled":
        return True
    if worker["state"] == "working":
        return False
    task = state["tasks"].get(worker.get("task"))
    if task:
        return task["state"] in flow.FINISHED
    if worker["role"] == "devops":
        plan = state["plans"].get(worker.get("plan"))
        return not plan or plan["status"] == "done" and all(
            t["state"] in flow.FINISHED for t in state["tasks"].values() if t["plan"] == worker["plan"])
    if worker["role"] == "lead":
        spec = (state.get("specs") or {}).get(worker.get("spec"))
        return not spec or spec["state"] not in flow.SPEC_OPEN
    return False


def unused(config, state, threads, now):
    """The normalized folders of the workflow's worktrees that nobody uses (the module's rule). `threads` is T3's
    {thread: {"folder", "deleted"}}, with "running" and "since" (watch.activity) for each of the binding's workers'
    threads that has a folder. Reads no git and no T3."""
    workers = {w["childThreadId"]: w for w in state["workers"].values() if w.get("childThreadId")}
    unfinished = {t["id"] for t in state["tasks"].values() if t["state"] not in flow.FINISHED}
    named = {norm(t["worktree"]) for t in state["tasks"].values() if t["id"] in unfinished and t.get("worktree")}
    named |= {norm(w["path"]) for w in state["workers"].values()
              if w.get("path") and w["state"] != "cancelled" and (w.get("task") in unfinished or not done_with(state, w))}
    home = norm(config["workspace"])
    on = {}
    for thread, fact in threads.items():
        if fact.get("folder"):
            on.setdefault(fact["folder"], []).append(thread)
    found = []
    for folder, ids in sorted(on.items()):
        ours = [t for t in ids if t in workers]
        if not ours or inside(home, folder) or folder in named \
                or any(t not in workers and not threads[t]["deleted"] for t in ids):  # The user's own thread works there.
            continue
        if not all(done_with(state, workers[t]) for t in ours) or any(threads[t].get("running") for t in ours):
            continue
        moved = [flow.instant(threads[t]["since"]) for t in ours if threads[t].get("since")]
        if None in moved or (moved and now - max(moved) < timedelta(minutes=SWEEP_GRACE_MINUTES)):
            continue
        found.append(folder)
    return found


def listed(workspace):
    """The repository's worktrees: ({folder: (its path in this system's form, locked)} for each linked one, every folder
    normalized with the main worktree first). The main worktree and a bare one are never in the first."""
    code, out, error = git(workspace, "worktree", "list", "--porcelain")
    if code:
        raise OSError(f"git worktree list failed in {workspace}: {error[:300]}")
    trees, folders = {}, []
    for number, block in enumerate(b for b in out.replace("\r\n", "\n").split("\n\n") if b.strip()):
        lines = block.splitlines()
        path = next((line[len("worktree "):] for line in lines if line.startswith("worktree ")), None)
        if not path:
            continue
        folders.append(norm(path))
        if number and "bare" not in lines:
            trees[norm(path)] = (os.path.normpath(path), any(line == "locked" or line.startswith("locked ") for line in lines))
    return trees, folders


def keeps(config, state, path, locked, folders):
    """Why the unused worktree at `path` must stay, or None when nothing in it would be lost."""
    folder = norm(path)
    if locked:
        return "locked"
    if any(inside(other, folder) for other in folders if other != folder):
        return "holds another worktree"
    if os.path.lexists(os.path.join(path, ".gitmodules")):
        return "has submodules"
    code, out, _ = git(path, "status", "--porcelain", "--untracked-files=normal")  # Whatever the user's git config says.
    if code:
        return "its git status cannot be read"
    if out:
        return "uncommitted changes"
    if git(path, "symbolic-ref", "-q", "HEAD")[0] == 0:
        return None  # On a branch: the branch stays, and its commits with it.
    code, head, _ = git(path, "rev-parse", "--verify", "HEAD")
    if code:
        return "commits that are not pushed"
    if git(path, "merge-base", "--is-ancestor", head, f"origin/{config['branch']}")[0] == 0 \
            or git(path, "for-each-ref", "--contains", head, "--format=%(refname)", "refs/remotes/origin")[1]:
        return None
    if head in {t.get("head") for t in state["tasks"].values() if t.get("pr")}:  # GitHub keeps a PR's head.
        return None
    return "commits that are not pushed"


def long_path(path):
    """The path with Windows' long-path prefix, so deep node_modules trees can be deleted; elsewhere as it is."""
    path = os.path.abspath(path)
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def writable(function, path, _):
    """rmtree's second try at a read-only file or folder."""
    os.chmod(path, stat.S_IWRITE)
    function(path)


def rmtree(path):
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(long_path(path), onexc=writable)
        else:
            shutil.rmtree(long_path(path), onerror=writable)
    except OSError:
        pass  # What stays is tried again by the next sweep.


def delete(workspace, path, folders):
    """Remove the worktree at `path`: git's own removal (never forced), else the folder deleted here and git's record
    of it pruned. Never the project folder, a folder that holds it, the main worktree or a folder that holds another
    worktree. True once the folder is gone."""
    folder, home = norm(path), norm(workspace)
    if not os.path.isabs(path) or inside(home, folder) or (folders and folder == folders[0]) \
            or any(inside(other, folder) for other in folders if other != folder):
        raise ValueError(f"{path} is the project folder, holds it, or holds another worktree: it is not removed")
    code = git(workspace, "worktree", "remove", path, timeout=900)[0]
    if os.path.lexists(path):
        rmtree(path)
    if code or os.path.lexists(path):
        git(workspace, "worktree", "prune")
    return not os.path.lexists(path)


def activity_of(native, thread):
    import watch  # Not at the top: the watcher imports this module.
    return watch.activity(native, thread)


def run(engine, native, project, now=None, dry_run=False, activity=None, limit=None):
    """One sweep of the project's worktrees: {"removed": paths, "kept": [{"path", "why"}], "unfinished": paths, and
    "unknown": True when T3 does not say which thread works where}. With dry_run, what it would remove and keep, and
    nothing changes. With `limit`, at most that many are removed, and "more": True says others wait for the next sweep.
    {"busy": True} while another sweep of this data runs."""
    lock = watcher.hold(engine.path.parent, LOCK)
    if not lock:
        return {"busy": True}
    try:
        return sweep(engine, native, project, now or datetime.now(timezone.utc), dry_run, activity or activity_of, limit)
    finally:
        lock.close()


def sweep(engine, native, project, now, dry_run, activity, limit=None):
    config, state = engine.load(project)
    workspace = config["workspace"]
    if not Path(workspace).is_dir():  # A binding whose project folder is gone has nothing to sweep.
        return {"removed": [], "kept": [], "unfinished": []}
    if not dry_run:
        git(workspace, "fetch", "origin")  # Best effort: refs left stale only keep more.
    trees, folders = listed(workspace)
    removing = list((state.get("sweep") or {}).get("removing") or [])
    found = threads(native)
    mine = {w["childThreadId"] for w in state["workers"].values() if w.get("childThreadId")}
    for thread, fact in (found or {}).items():
        if thread in mine and fact["folder"]:
            fact["running"], fact["since"] = activity(native, thread)
    pending = {norm(p) for p in removing}
    kept, ready = [], []
    for folder in unused(config, state, found, now) if found is not None else []:
        if folder in trees and folder not in pending:
            path, locked = trees[folder]
            why = keeps(config, state, path, locked, folders)
            if why:
                kept.append({"path": path, "why": why})
            else:
                ready.append(path)
    unknown = {"unknown": True} if found is None else {}
    if limit and not dry_run and len(ready) > limit:
        ready, unknown = ready[:limit], {**unknown, "more": True}
    if dry_run:
        left = [p for p in removing if os.path.lexists(p) or norm(p) in trees]
        return {"removed": [*left, *ready], "kept": kept, "unfinished": [], **unknown}

    def write_down(config, state):
        """The folders about to go are written down first, if they are still unused; a DevOps worker on one is let go."""
        chosen = [p for p in ready if norm(p) in set(unused(config, state, found, now))]
        going = {norm(p) for p in chosen}
        record = state.setdefault("sweep", {})
        record["removing"] = [*(record.get("removing") or []), *chosen]
        for worker in state["workers"].values():
            if worker["role"] == "devops" and worker["state"] != "cancelled" \
                    and (found.get(worker.get("childThreadId")) or {}).get("folder") in going:
                engine.retire(state, worker, "its worktree was removed")
                if (state["devops"].get(worker["plan"]) or {}).get("worker") == worker["id"]:
                    state["devops"][worker["plan"]] = {"worker": None, "state": "none"}
        return {"removing": chosen}
    chosen = engine.transact(project, write_down, "sweep")["removing"] if ready else []
    removed, unfinished, errors = [], [], []
    for path in [*removing, *chosen]:
        try:
            if not os.path.lexists(path) and norm(path) not in trees:
                continue  # Gone already: dropped from the list.
            (removed if delete(workspace, path, folders) else unfinished).append(path)
        except Exception as error:  # noqa: BLE001 - one folder's failure leaves the others to go
            errors.append(f"{path}: {type(error).__name__}: {error}")
            if not isinstance(error, ValueError):
                unfinished.append(path)

    def written(config, state):
        record = state.setdefault("sweep", {})
        record.update(at=now.isoformat(timespec="seconds"), removed=record.get("removed", 0) + len(removed), kept=kept,
                      removing=unfinished)
        return {"removed": removed, "kept": kept, "unfinished": unfinished}
    if removed or unfinished != removing or kept != ((state.get("sweep") or {}).get("kept") or []):
        engine.transact(project, written, "sweep")  # A sweep that changed nothing writes nothing.
    if unfinished or errors:
        health.failed(engine.path.parent, "worktree", "; ".join(errors) or
                      f"could not delete all of {', '.join(unfinished)} (a file in use?); the next sweep tries again")
    elif removed:
        health.ok(engine.path.parent, "worktree")
    return {"removed": removed, "kept": kept, "unfinished": unfinished, **unknown}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(flow.DEFAULT_DB))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    results = {}
    if Path(args.db).exists():
        engine = flow.Flow(Path(args.db))
        try:
            native = sqlite3.connect(Path(flow.T3_STATE).resolve().as_uri() + "?mode=ro", uri=True, timeout=10) \
                if Path(flow.T3_STATE).exists() else None
        except sqlite3.Error:
            native = None
        try:
            for project, config, _ in engine.projects():
                try:
                    results[project] = {"workspace": config["workspace"], **run(engine, native, project, dry_run=args.dry_run)}
                except Exception as error:  # noqa: BLE001 - one project's failure is named; the others are swept
                    results[project] = {"workspace": config["workspace"], "error": f"{type(error).__name__}: {error}"}
        finally:
            if native is not None:
                native.close()
            engine.close()
    print(json.dumps(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
