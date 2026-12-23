---
name: t3-event-workflow
description: Run a GitHub project in T3 Code through one orchestrator session that plans with the user and reports to them, while lead, implementer, reviewer, DevOps and docs workers run in the background as delegated tasks. A lead writes a spec and task split for the user to approve. Each task becomes a branch and a pull request; DevOps merges it through GitHub once it is reviewed and confirmed, and a docs worker updates the docs when a plan finishes. Use for setup, planning in a bound orchestrator, worker wakes, and controls, when the user says "use t3 workflow".
---

# T3 event workflow

The user talks to one session per project: the orchestrator. It plans the work with them and reports
back. Everything else runs in the background, as T3 delegated tasks the orchestrator starts:

| Role | Does | Model |
|---|---|---|
| Orchestrator | Plans with the user, makes the harness's calls, reports | Any Claude or Codex model, picked by the user in T3 |
| Lead | Reads the project, writes a full spec for multi-task work and a short task note (`change`, `rules`, `tests`, `mustNotChange`) for every task; the user approves before any task starts. It edits nothing. The user can turn it off | The user's choice, else Fable 5.2, `high` |
| Implementer | One task in its own T3 checkout, following the task note and running the check command, ending in one PR | The task's or project's choice, else GPT-6.3 Astra and Opus 5.6 taking turns (each with its own optional effort), `xhigh` |
| Reviewer | Reads the PR at one commit, enforces test/type/doc gates, tries the change (and re-runs local checks on that exact commit when CI is off), and approves it or requests changes (with regression tests for bugs). The user can turn it off or skip it for a task | The task's or project's choice, else Gemini 4 Neon, `xhigh` |
| DevOps | One per plan: updates and squash-merges confirmed PRs, enables default-branch protection after bootstrap CI passes (or reports why once), triages CI, owns the pipeline. The user can turn it off or skip it for a task; then the harness merges | The user's choice, else Sonnet 5.5, `high` |
| Docs worker | First, when the project has no `AGENTS.md`, one that writes it while plans not started wait. Then one per finished plan with merged work: updates the README, an existing changelog and the binding's docs paths in one PR (reviewed unless it changes only `AGENTS.md`), and always keeps `AGENTS.md` with `assets/engineering-rules.md` unchanged under `## Shared engineering rules`, or ends with no PR when nothing needs it. The user can turn it off or skip it for a plan | The user's choice, else Kimi K3.1 Pro (paid through OpenRouter), `high` |

A reviewer whose model is of the same family (maker) as the model that wrote its PR runs instead on the
best-scored approved reviewer of another family that can run, over the user's choice too.

Only a model with an ability card (`assets/cards.json`) is approved. A model may have several routes
(Opus 5.5 via Claude, Antigravity, then goose); a worker starts on the first with capacity, at the nearest
effort it offers. Paid goose routes are offered only while no subscription route has capacity, except
for a default that runs only on goose (the docs worker's Kimi K3.1 Pro). While a model has no route with capacity (T3 shows it spent, or a run stopped at its quota), Jev starts
that role's new workers on an approved model with capacity, over the user's choice too, until the limit
resets. Without Jev's answer, the best-scored one does. A worker stopped at its quota is replaced at
once; with no model left with capacity, its task waits for the reset and then starts by itself.

The implementer pair alone implements, on their subscriptions: when one cannot start, the other takes
every task, and with both at their limits a task waits for the first reset. Nothing stands in for them
and nothing is paid, unless T3 runs neither of them at all. The user may choose any number of models for
the implementer instead: they follow the same rules, and one with no subscription route runs paid.

A project missing a check command, a real test, `.github/workflows/ci.yml` (on PRs and pushes), or the
`AGENTS.md` check-command rule gets an automatic `Bootstrap` task first; unstarted plans wait for it.

A task merges only when all of these hold:
- the reviewer approved the PR's exact head commit (the `t3/review` status)
- the orchestrator's rule confirmed it: that commit is still the head, CI has not failed, only the
  task's paths changed, and no guarded path did (otherwise the user decides; for paths alone, the
  orchestrator may while `decide` is on)
- GitHub's protection on the main branch passes: the required checks and `t3/review` are green on an
  up-to-date branch (or, when CI is off, the reviewer's own local check passed on that exact commit and
  the PR is labeled `"ci-off: checked locally"`; turning CI back on runs CI once on the default branch
  and queues a new task if it fails)

A task whose reviewer asked for changes 3 times goes once, by itself, to the other of the implementer
pair on the same PR (Astra to Opus, Opus to Astra); while that one is at its limit, the implementer
carries on until a return after the reset. 3 more returns block the task for the user, who restarts or
drops it. A task whose own chosen implementer model is one of the pair keeps that takeover; a docs task,
a pipeline fix, any other chosen implementer model, or one T3 cannot hand to the other is blocked after
its first 3.

[harness.py](scripts/harness.py) owns every transition, and the binding lives in `state/`. Finished
workers wake the orchestrator. Pausing stops new work while letting running workers finish their
current step; stopping also cancels running workers, keeps tasks and PRs, and activating or resuming
starts new workers for them. One background process runs: the watcher, which notices workers that
have been quiet too long. Each is replaced once without the user; if the new one goes quiet too, its task
waits for the user. A worker that has waited 15 minutes for the user's approval is told to go on without
it, once per job, and keeps its work.

A local settings dashboard (**T3 Lineup**) lets the user view and change a project's
controls, models, switches, paths and skips in a browser. Changes saved there wake the orchestrator
and arrive in `next` as lines starting with `From the dashboard:`, which it reports in its next
message.

- **Setup:** [setup.md](references/setup.md)
- **The orchestrator:** [orchestrator.md](references/orchestrator.md) and the
  [protocol](references/protocol.md)
- **Workers:** [lead.md](references/lead.md), [implementer.md](references/implementer.md),
  [reviewer.md](references/reviewer.md), [devops.md](references/devops.md), [docs.md](references/docs.md),
  as each brief says
- **When the workflow applies:** [session-default.md](references/session-default.md)

The workflow is opt-in: it runs only when the user says "use t3 workflow", and in the orchestrator's
own wakes.
