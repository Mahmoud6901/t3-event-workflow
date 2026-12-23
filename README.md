# T3 event workflow

Run a GitHub project in [T3 Code](https://github.com/pingdotgg/t3code) through one session. You plan
with the orchestrator and it reports to you. A lead, implementers, reviewers, a DevOps worker and a
docs worker run in the background as T3 delegated tasks. For work of more than one task, the lead reads the project and writes a full spec and task split, and
nothing starts until you approve it; every task (single or multi-task) gets a short task note naming
what should change, rules to keep, proving tests, and what must not change. A project missing a check
command, a real test, `.github/workflows/ci.yml` (on PRs and pushes), or the `AGENTS.md` check-command
rule gets an automatic `Bootstrap` task first, and unstarted plans wait for it; once CI passes on that
PR, DevOps enables branch protection on the default branch (or reports why it could not, once). Each
task becomes a branch and a pull request. A reviewer approves the exact commit it read (enforcing test,
regression-test, type, and docs gates), the orchestrator confirms it, and DevOps merges it through
GitHub, where CI and branch protection have the last word. When a plan's tasks are finished, the docs
worker updates the README, the other docs and `AGENTS.md` (always embedding `assets/engineering-rules.md`
unchanged under `## Shared engineering rules`, with project-specific rules below), creating `AGENTS.md`
when the project has none, in one more pull request, reviewed unless it changes only `AGENTS.md`. A
project with no `AGENTS.md` gets it first: plans that have not started wait for it. Whenever the default
branch moves or the shared rules change, the workflow compares that section with
`assets/engineering-rules.md`; when it differs or is missing, one task updates it, given to the docs worker
when it is on and to an implementer when it is off. That task also updates any file that copies the old
section, such as a test that checks it word for word; such a task goes to an implementer. You can turn the
lead, reviewer, DevOps or docs worker off for the project, or skip the reviewer or DevOps for one task
or docs for one plan; with DevOps off or skipped, the workflow merges confirmed PRs itself, with no
model. When GitHub cannot run CI, as when its billing stops Actions, you can turn CI off: implementers
run the check command before every commit and paste the result in the PR, reviewers re-run it themselves
on the exact commit they approve, PRs merge only after the reviewer's local check passed on that exact
commit and are labeled `"ci-off: checked locally"`, and turning CI back on runs CI once on the default
branch and queues a new task if it fails.

**Nothing small waits for you.** An approved PR whose checks pass merges without your word. The
orchestrator answers a small open point itself (a stuck worker's question, or a PR outside its task's
paths, that a decision of yours already settles or that is easy to undo), then tells you it decided
and gives one line that undoes it. A spec, a change under a guarded path, a dropped task, anything
that costs money and anything that touches a live system or real data still ask you. The `decide`
switch (on by default; on the dashboard, or say "ask me everything") turns this off. Every open
question is settled before building starts, and a project keeps its settled answers in
`docs/decisions.md`, which wins over a spec, a task note and older plans: every worker reads it first,
and the docs worker adds each plan's decisions to it. Reviewers judge real cases only, and send a PR
back only for a broken rule, something worse than before the PR, or a fault that shows when the
project runs; the rest goes under `Follow-ups` for one later task. DevOps gives a time-out, or a
failure in a file the PR does not touch, one rerun for each separate failure. Before it reports a
task as in progress, the orchestrator checks that a live worker holds it, and restarts one that has
none, once, by itself. A private repo can run its checks on your own computer, with a second runner
for the PR that is merging: `references/setup.md` has the steps.

Website: [mahmoud6901.github.io/t3-event-workflow](https://mahmoud6901.github.io/t3-event-workflow/)
([العربية](https://mahmoud6901.github.io/t3-event-workflow/ar/)).

## Install (Windows, macOS, Linux)

Requirements: Python 3.11+, [uv](https://docs.astral.sh/uv/) (or pipx), Git, the GitHub CLI (`gh`,
signed in), and T3 Code with at least one of Claude, Codex, goose (for OpenRouter) or Antigravity signed in. The
orchestrator runs on Claude Code (`claude`) or Codex (`codex`), so one of them must be on PATH.

Only a model with an ability card in `assets/cards.json` is approved. The card says what the model is
good and weak at in coding-agent work, from independent boards where they exist and from its maker
otherwise, with the date its sources were read. Every approved model except Fable 5.2 can implement.
GPT-6.2 Astra, Opus 5.5, Sonnet, Neon and Gemini 4 Carbon can review. Sonnet, Opus 5.5 and Neon can
run DevOps. Fable 5.2 and Opus 5.5 can lead. Kimi K3.1 Pro, Neon, Sonnet and Opus 5.5 can write the docs.

By default, GPT-6.3 Astra and Opus 5.6 take turns as implementers at `xhigh` effort. Each new task goes
to the model with fewer unfinished tasks, so concurrent tasks split between them and sequential tasks
alternate. The pair uses subscription routes only. When one model cannot start, the other takes every
task. When both reach their limits, tasks wait for the first reset. Other models can stand in only
if T3 runs neither model at all.
The other defaults are Gemini 4 Neon for reviewers at `xhigh`, Sonnet 5.5 for DevOps at `high`, Fable 5.2
for the lead at `high`, and Kimi K3.1 Pro for the docs worker at `high`. You can choose each role's
model, its effort, or both, at setup or later: any model your T3 runs, at any effort T3 offers for it.
You can also choose a model or effort for one task's implementer or reviewer.

For the project's implementer you can choose as many models as you like, and they replace the pair: they
take turns, cover for each other at limits and take tasks over by the pair's rules, each at its own
effort. "The pair" below means them. A model you choose that has no subscription route runs paid. If you
choose only one model, nothing takes turns and nothing takes its tasks over.
Setup checks which models your T3 can run, and asks you to pick one for any role it cannot start.

GPT-6.3 Astra runs through Codex. Opus 5.6 and Sonnet 5.5 try Claude first, then Antigravity.
Opus 5.5 also has a third route through goose on OpenRouter. GPT-6.2 Astra and Neon can use goose
after Codex and Antigravity respectively. A worker starts on the first available route at the nearest
effort that route offers at or below the one asked for. Its start line names any alternate route.
Goose routes, and the models that run only on goose, are paid per token. They are offered
only while no subscription route of an approved model for the role has capacity, never to the
implementer pair, and the start line then says so. One goose model is chosen paid on purpose: Kimi K3.1 Pro. As the docs worker's default
it runs whenever T3 runs it and it has capacity, and the start line says it is paid through OpenRouter.
When it cannot start, another docs model stands in. A model you pick runs as you picked it.

Each role runs on your choice or the default. While that model has no route with capacity, Jev picks a
stand-in among the role's models with capacity. For each option it reads the card, the model's record
in your projects, its [LiveBench 2.0](https://livebench.ai/) scores and whether it is a subscription or
paid. It sizes the change from the task, fits the strengths and weaknesses to it, and lets the record
outweigh scores and claims once it holds several tasks of that size. Without Jev's answer (no key, Jev
unreachable, an invalid reply, or a model it was not offered), the best-scored option stands in. New
workers go back to your model or the default when the limit resets. For the implementer pair, Jev
stands in only while T3 runs neither Astra nor Opus. Jev sets no effort unless you turn on its effort
choice.

**Jev's effort choice** (off by default; the `jevEffort` switch on the dashboard, or ask the
orchestrator) lets Jev size each task as small, medium or large when its implementer or reviewer starts,
and pick the effort that worker runs at: usually medium for small, high for medium and xhigh for large
(`JEV_EFFORT_MAP` in `scripts/flow.py`). Jev is asked once per task and role, and every later worker of
the task runs at the same effort, so a fix round or a new review keeps it; a worker taking a task over
never runs below the last one. A reviewer never runs below high, and a task whose name, note or paths
touch security, data loss, migrations, auth, sync or money is always large. Your own effort pick for the
task, the role or a pair model wins. When Jev gives no valid answer, the worker starts at the effort it
would have without it, and status counts the failure. The start line names Jev's effort and the level.

When the reviewer asks for changes on an implementer's task for the third time, the other of the pair
takes it over by itself, on the same PR: Opus from Astra, Astra from Opus (with more than two models, the
one whose turn it is). Its new implementer is told why
and reads the PR's comments, and you get one line saying so. While the other is at its limit, the
implementer carries on, and the takeover comes at the first return after that limit resets. A task
takes over once: 3 more returns block it, and you say restart (it starts afresh) or drop. A task whose
own chosen implementer model is one of the pair keeps that takeover. A docs task, a pipeline fix, any
other chosen implementer model, or a task T3 cannot hand to the other is blocked after its first 3.

A reviewer is never of the same family as the model that wrote its PR. The family is the model's maker,
whichever provider runs it: Anthropic for Claude, OpenAI for GPT, Google for Gemini. When the reviewer's
model, your choice included, is of the implementer's family, the reviewer runs on the best-scored approved
reviewer of another family that T3 runs and that has capacity. When there is none, it runs as before.

A limit counts when T3 shows it as spent, or when a worker's run stopped at the model's quota, as
in "Individual quota reached… Resets in 4h11m25s". It holds for that route alone. That worker is not
asked to finish, since it would stop the same way. A new one takes over its task at once, on the
model's next route or on Jev's choice among the models with capacity; an implementer's goes to the
other of the pair, on the same PR. When no model the role can run
on has capacity, the task waits for the reset, and the watcher wakes the orchestrator to start it
then. A quota that names no reset is tried again after 30 minutes. An account's limit, such as
Claude's "You've hit your 5-hour limit", keeps every model on that route out, not only the one that
hit it.

The orchestrator can stop at the same limit, when it runs on the same account as the workers. Then it
takes no step until the limit resets, and the watcher wakes it then. To switch workers to another
model while a limit holds, run the orchestrator on a model of another provider.

```bash
uv tool install git+https://github.com/Mahmoud6901/t3-event-workflow
```

```bash
t3-workflow install
```

With pipx instead: `pipx install git+https://github.com/Mahmoud6901/t3-event-workflow`. To upgrade later:
`uv tool upgrade t3-event-workflow`, then `t3-workflow upgrade`, which brings each project's own copy to the
new version (see [Each project apart](#each-project-apart)).

Then:

1. **Jev key (optional):** put the raw TypeSafe key on one line in
   `~/.t3-workflow/secrets/typesafe-api-key.txt`, or set `TYPESAFE_API_KEY`. Without it, every role runs on
   the chosen or default model, and the best-scored model with capacity stands in for one at its limit.
2. **GitHub's `workflow` scope (optional):** run `gh auth refresh -s workflow` if git on this computer
   signs in through `gh` (`gh auth setup-git`). Without that scope, GitHub refuses pushes that change
   files in `.github/workflows/`, such as DevOps's pipeline fixes. With Git Credential Manager, pushes
   already work, and the scope only matters when DevOps updates a branch where it and main changed the
   same workflow file.
3. **Codex (optional):** to run the orchestrator on a Codex model, run `codex`, type `/hooks` and trust
   the three `t3-workflow hook` hooks. Codex skips a hook it has not trusted, and asks again after an
   install changes one.
4. **Quit and reopen T3 Code.** If T3 was running during the install, run `t3-workflow install`
   again while it is closed, so goose gets the OpenRouter models T3 does not list.
5. **In a T3 project on GitHub,** open a Claude or Codex session and say "use t3 workflow: set up this
   project". It becomes the orchestrator, and the binding starts paused until you activate it. Pausing
   lets running workers finish their current step; stopping also cancels running workers while keeping
   tasks and PRs, and activating or resuming starts new workers for them. You can move that thread
   between Claude and Codex models in T3 at any time.

`t3-workflow status` shows what is installed, the dashboard's address and whether it is running, each
project's own copy and whether it is at this version, the workers' worktrees the watcher removed or
keeps, and any background part that keeps failing; it exits 1 if one does. `t3-workflow uninstall`
stops the dashboard server and removes it all again. Every file it edits is backed up to
`~/.t3-workflow/state/backups/` first.

## What the installer changes

| File | Change |
|---|---|
| `~/.claude/settings.json` | Hooks that keep each project's sessions inside it, guard the orchestrator and record its workers' wakes |
| `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md` | A marked block pointing to `references/session-default.md` |
| `~/.codex/hooks.json` | The same hooks, for an orchestrator on a Codex model |
| `~/.t3/userdata/settings.json` | Goose `customModels` for OpenRouter models T3 does not list |
| Windows Startup folder | `t3-workflow-watch.cmd`, which starts the watcher at logon |
| `~/Library/LaunchAgents/com.t3-workflow.watch.plist` (macOS) | The same, as a LaunchAgent |
| `~/.config/systemd/user/t3-workflow-watch.service` (Linux) | The same, as a systemd user unit, enabled with `systemctl --user enable` |
| Desktop and Start menu Programs (Windows) | `T3 Lineup.lnk`, a shortcut that opens the settings dashboard with no console window |
| `~/Applications/T3 Lineup.app` (macOS) | The same, as an app bundle |
| `~/.local/share/applications/t3-workflow-dashboard.desktop` (Linux) | The same, as a desktop entry (plus an executable copy on the desktop when a desktop folder exists) |

The hooks record a worker's end from T3's notice of it. If they miss one, as they did once when T3 reworded
its notice, the watcher records it 10 minutes after the notice and wakes the orchestrator once. T3 leaves no
notice when a worker is stopped, by you or by an agent, so the watcher also reads that from T3 after 10 minutes. The
stopped worker is not started again: its task is blocked until you say restart or drop it.

The watcher also wakes the orchestrator for a worker quiet for the binding's quiet minutes (30 by
default, and you can change them later), which is replaced once, and for a worker that has waited 15
minutes for your approval of a command (or a file change). That worker is told to go on without it,
once per job: it keeps its thread and its work, says what it left undone, and you are told in one
line. A paused binding only tells you.

The watcher also removes the git worktrees T3 made for the workers, once nobody uses them: each worker
in it is done (its task finished; for DevOps, its plan; for the lead, its spec), none of their runs is
going, and none has moved for an hour. It looks every 30 minutes, whether the binding is active, paused
or stopped, and it never removes a worktree where something would be lost. It keeps:

- the project folder, and any worktree a thread of your own works in;
- a locked worktree, and one with submodules;
- one with uncommitted changes, untracked files included;
- one on no branch whose commits are not on GitHub (on a branch there, or the head of one of the project's
  PRs).

Ignored files such as `node_modules` and build output go with the folder. The branch stays, with every
commit on it, pushed or not.
`t3-workflow status` says how many worktrees it removed, and why each unused one it keeps stays.
`t3-workflow sweep` removes them now, by the same rules, and `t3-workflow sweep --dry-run` only shows
which would go and which would stay, and why.

The shared watcher also keeps one local dashboard server (`scripts/dashboard.py`, with its own lock
`state/dashboard.lock`) running in the background, whether or not T3 is running.

The workflow has only been tried on Windows so far. The macOS and Linux parts are covered by tests, not
yet by a real login; reports are welcome.

Everything else stays in `~/.t3-workflow/`: `state/` (logs, health, backups, the dashboard's
`dashboard.json` and `dashboard.lock`, and each project's own copy in `state/homes/`) and `secrets/`
belong to each computer. A clone that already has its own `state/` folder keeps using it instead.

## The record

When a task merges or is dropped, the workflow adds its counts to one record per computer:
`~/.t3-workflow/state/record.sqlite3`, beside the installed copy's data and never inside a project.
It keeps counts alone, by model, role and size: tasks finished, merged, approved at the first review,
review rounds, blocked, replaced for being quiet, stopped at a quota, and dropped. It holds no names,
paths, ids or dates. A task's size comes from its PR: small is at most 3 changed files and 100 changed
lines (added plus deleted), large is more than 12 files or more than 600 lines, and the rest is medium.
A dropped task counts under its PR's size when it was last seen, or as unknown without a PR. Jev reads
each model's record as a line such as "small: 12 tasks, 10 approved first time, 1.2 review rounds on
average, 1 blocked". A record that cannot be written fails nothing; `t3-workflow status` reports it.

A second table, `effort`, counts the same outcomes by model, role, size, the level Jev sized the task at
(`unsized` while its effort choice was off) and the effort the worker ran at. The author's row also
counts Jev's calls on the task and the input and output tokens Jev reported; a call that reported none
counts as unknown usage, never as zero. Comparing tasks of the same sizes before and after turning
Jev's effort choice on shows whether quality held and what Jev's own calls cost.

## Cards and scores

Cards are written by hand from public sources. To add a model, give it a card in `assets/cards.json`
(maker, the date read, two to four phrases each of good and weak, marked "(maker's claim)" where only
its maker says so, and the sources) and an entry in `MODELS` in `scripts/flow.py`. Refresh a card when
its sources change, and when a model is approved.

`python scripts/scores.py` refreshes the scores. Jev sees the Coding and Long Agentic suites;
`--suites coding,long_agentic,browser` adds others (`design`, `research`, `data_analysis`,
`reasoning` too), and later refreshes keep the choice. A model the board does not list stays unknown.
Another board can join LiveBench when its maintainers run every model on tasks they do not publish and
its data can be read without a key: it gets a reader in `BOARDS` in `scripts/scores.py`.

## Each project apart

Each bound project runs its own copy of the workflow, with its own data: `state/homes/<project>/` holds
the code it runs and its own `state/` (its binding, logs and watcher). Setup makes the copy. Nothing one
project's sessions run or change reaches another project's copy or data.

The hooks also keep every T3 session of a bound project, the orchestrator and its workers, inside that
project, in every turn:

- they change files only in the project's folder, its git worktrees and the temporary folder;
- they never read another bound project's folders, the workflow's data or T3's own database, which holds
  every project's conversations;
- they read only the workflow's published code, and never change it.

Shell commands are judged by the paths they name. That stops mistakes and plain attempts, not a
determined program. Goose and Antigravity workers run no hooks, and every session still runs as you: only separate user
accounts would be a hard wall.

After `uv tool upgrade t3-event-workflow`, run `t3-workflow upgrade`. It moves each binding an older
version kept in the shared data into its own copy, and brings every copy to the new version. `t3-workflow status` names a copy that
is older. Workers that started before keep working, and each project's watcher restarts on the new code.

## The dashboard

The dashboard opens on **Flow**, a read-only view of one project. It remembers your choice and
the server pushes each change to it as it happens, while visible. An open page reloads itself after an update changes the
dashboard, once you have no unsaved changes. Follow queued tasks, active workers and alerts, open
the review gate for plans and pull requests waiting on you, and see daily merges and recent lessons.

Flow reads the count and latest three lessons from the project's `docs/lessons.md` without keeping a
copy. Bootstrap or the next docs task creates the file. Reviewers record a lesson for each rejection
or bug. The fix PR includes the lesson and its regression test. After merges, the docs worker summarizes
distinct rules under **Lessons** in `AGENTS.md` and marks those enforced by tests or lint. Every worker
reads that section before starting work.

After each merge the workflow checks CI on that commit. With CI off, the watcher runs local checks
in a clean temporary checkout. Failures on the same default branch share one open bug in Flow.
You hear about each failure and approve the lead's task note when the lead is on. The fix goes
through the usual review and merge rules and includes a regression test and a new lesson.

To change settings, open one project under **Projects** or **Edit several projects** together (fields where chosen
projects differ show **Mixed** and keep each project's own value unless you change them).

- **Controls:** **Activate**, **Pause**, **Resume** and **Stop**. Activate, pause and resume act right
  away; Stop also cancels running workers, so it goes through **Save**.
- **Models:** **Model** and **Effort** for each worker (Lead, Implementer, Reviewer, DevOps and Docs
  worker), one or more models for the implementer with an effort each, and per-task implementer and
  reviewer choices under **Plans and tasks**. The orchestrator's model is not set here; change it in T3 Code's own model picker.
- **Switches and other settings:** Lead, Reviewer, DevOps, Docs worker, CI, Jev's effort choice and
  **Decide small points** switches, plus **Docs paths**, **Guarded paths** and **Quiet minutes**.
- **Skips:** **Skip reviewer** or **Skip DevOps** for a task, and **Skip docs worker for this plan**.
- **One Save:** clicking **Save** opens **Review changes** first to show what will change (and any
  warnings or refused changes) before **Confirm and save**.

Open it from the **T3 Lineup** shortcut, by running `t3-workflow dashboard`, or at the
address `t3-workflow status` shows once your browser is unlocked. It is available in English and
Arabic (`العربية`) with light and dark themes, runs only on this computer, and everything it does can
also be done by telling the orchestrator.

## The dashboard server

The shared install runs one local background server per computer (`scripts/dashboard.py`), bound only
to `127.0.0.1` on a fixed default port (falling back to a free port when that one is taken, and keeping
the chosen port across restarts). The shared watcher keeps it alive whether or not T3 is running, its
lock (`state/dashboard.lock`) keeps a second copy from starting, and it ends by itself when its code
changes so the next start runs the new code. It never opens a project's database itself: every read and
every change for a bound project goes through that project's own copy. Run `t3-workflow dashboard` to
start it and open it in your default browser, `t3-workflow status` to see its address and state, and
`t3-workflow uninstall` to stop it and remove its files; it stays stopped until the next install.

The server is locked so agent sessions cannot change their own settings. One secret per computer is
created on first need and kept beside the port in `state/dashboard.json`, inside the fenced `state/`
folder, and nothing ever prints or logs it or puts it in an address. `t3-workflow dashboard` opens an
unlock address that carries a ticket made from that secret; the ticket works once, for two minutes, so
the address your browser keeps in its history opens nothing later. It sets a long-lived `HttpOnly`,
`SameSite=Strict` cookie derived from the secret with HMAC. The app's own static files under `dashboard/`
are public in this repository and hold no project data, so they are served without the cookie; when the
browser is not unlocked, the page itself shows the unlock instructions once the API answers 403. Every
`/api/` route requires that cookie, every request checks `Host`, every `POST` checks `Origin` and a JSON
body, and every response carries a strict `Content-Security-Policy` (`default-src 'self'; frame-ancestors
'none'; base-uri 'none'; form-action 'self'`). The hooks deny fenced T3 sessions from reading
`state/dashboard.json`, running the dashboard commands or contacting the server's address.

## Alerts on your phone

The workflow sends no notifications of its own. T3 Code's mobile app can alert you when the
orchestrator's thread finishes a turn, fails, needs an approval or asks for input. It needs T3 Connect
on the desktop (Settings → Sharing & access) and Device Notifications in the mobile app. A connection
over your local network alone gives no alerts. See T3's
[mobile notifications](https://github.com/pingdotgg/t3code/blob/main/docs/user/mobile-notifications.md)
and [remote access](https://github.com/pingdotgg/t3code/blob/main/docs/user/remote-access.md) docs.

## Read next

- [SKILL.md](SKILL.md): the workflow on one page
- [references/setup.md](references/setup.md): setting up a project
- [references/protocol.md](references/protocol.md): every operation and worker command

## License

MIT, see [LICENSE](LICENSE).
