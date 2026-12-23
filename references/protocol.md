# Protocol

Every workflow call prints one JSON object: `{"ok": true, ...}`, or `{"ok": false, "error": "..."}`
with a reason to act on.

The orchestrator runs `t3-workflow '<JSON>'` from its shell; its hook adds the project and thread.

## Orchestrator operations

| Operation | Example | Result |
|---|---|---|
| next | `{"op":"next"}` | `calls`, `tell`, `ask` |
| done | `{"op":"done","results":[{"call":"w1-start","taskId":"…","childThreadId":"…"}]}` | `recorded`, `tell` |
| queue_set | `{"op":"queue_set","plans":[{"plan":"M30","owns":["src/login/"],"dependsOn":[],"tasks":[{"task":"Fix the login typo","brief":"…"},{"task":"Add the login test","brief":"…","after":["Fix the login typo"]}]}]}` | `plans` |
| queue_edit | `{"op":"queue_edit","plan":"M30","tasks":[{"task":"…","brief":"…"}]}`, `{"op":"queue_edit","plans":[…]}`, `{"op":"queue_edit","drop":"Fix the login typo"}`, `{"op":"queue_edit","task":"Add the login test","after":[],"why":"…"}`, `{"op":"queue_edit","task":"Add the login test","owns":["src/login/","tests/"],"why":"…"}` | `plans`, `tasks`, `dropped`, `relinked`, `owns` |
| spec | `{"op":"spec","plan":"M31","request":"<the user's words>"}` (add `"single":true` for a one-task note), `{"op":"spec","plan":"M31","drop":true}` | `spec`, `state` |
| answer | `{"op":"answer","ask":"a7","answer":"merge"}` (yours: add `"own":"<why>"`) | `task` or `spec`, `state` |
| restart | `{"op":"restart","task":"Fix the login typo","authorization":"<the user's words>"}` (or `"own":"<what you saw>"`) | `task` or `spec`, `state` |
| control | `{"op":"control","action":"activate","authorization":"<the user's words>"}` | `control` (`cancelled` on `stop`) |
| status | `{"op":"status"}` | plans with `dependsOn`, tasks with `after`, specs, each role's model (`models`: the implementer pair in turns), switches, each working task's `worker`, quiet minutes, skips, guarded paths, working workers, open asks, problems, `dashboard` address |
| setup_github | `{"op":"setup_github","authorization":"<the user's words>"}` | `repo`, `changed` |
| models | `{"op":"models","search":"qwen"}` | `providers`, `defaults` (each with `runs`), `models` (each with `provider`, `efforts`) |
| pick | `{"op":"pick","role":"reviewer","model":"…","effort":"xhigh","authorization":"<the user's words>"}` (or `role:"orchestrator"`, optional `task`, or `efforts` for the pair) | `model`, `effort`, sources, `warn`, `restarting` |
| lead | `{"op":"lead","on":false,"authorization":"<the user's words>"}` | `lead` |
| reviewer | `{"op":"reviewer","on":false,"authorization":"<the user's words>"}` | `reviewer` |
| devops | `{"op":"devops","on":false,"authorization":"<the user's words>"}` | `devops`, `keep` |
| docs | `{"op":"docs","on":false,"authorization":"<the user's words>"}` | `docs`, `paths`, `keep` |
| skip | `{"op":"skip","task":"Fix the login typo","role":"reviewer","on":true,"authorization":"<the user's words>"}` (or `plan` for `docs`) | `skips` or `skipDocs` |
| quiet | `{"op":"quiet","minutes":45,"authorization":"<the user's words>"}` | `quietMinutes` |
| ci | `{"op":"ci","on":false,"authorization":"<the user's words>"}` | `ci`, `changed`, `freed` |
| jevEffort | `{"op":"jevEffort","on":true,"authorization":"<the user's words>"}` | `jevEffort` |
| guarded | `{"op":"guarded","paths":["db/migrations/"],"authorization":"<the user's words>"}` | `guarded` |
| decide | `{"op":"decide","on":false,"authorization":"<the user's words>"}` | `decide` |

- **next** returns:
  - `calls`: each one has `call` (its id), `worker`, `tool` (`delegate_task`, `t3_thread_send`,
    `task_cancel` or `t3_thread_configure`) and `arguments`. Each carries a `clientRequestId`, so making a call again is safe.
    A call stays in `calls` until `done` records it.
  - `tell`: lines for the user.
  - `ask`: questions for the user, each with an `id`, a `question` and, if it has them, `options`.
- **queue_set** and **queue_edit** refuse a call that adds more than one task, across its plans, while
  the lead is on, unless it carries the user's own words to skip the spec as `noSpec`.
- **queue_set** starts a queue when none is running. Rules for its tasks:
  - `owns` lists the paths a plan's tasks may change; a task can narrow it with its own `owns`.
  - Every task may carry `note` (`change`, `rules`, `tests`, `mustNotChange`), shown to implementer and
    reviewer.
  - A fix task may carry a `lesson` (format below).
  - A project missing a check command, a real test, `.github/workflows/ci.yml`, or the `AGENTS.md`
    check-command rule gets an automatic `Bootstrap` task first; unstarted plans wait for it.
  - A task waits for its `after` tasks to merge and its plan's `dependsOn` plans to finish. The rest
    start at once, with no cap.
- **queue_edit** changes a running queue: it adds plans, adds tasks to a plan (a finished plan opens
  again), drops a task, or relinks. Dropping leaves the task's PR open on GitHub and counts as finished
  for the tasks after it.
  - **Relinking:** `task` with `after`, or `plan` with `dependsOn`, replaces that list; `[]` waits for
    nothing. A task's links change only while it is `waiting`, a loop is refused, and taking off a link
    to unfinished work needs `why`.
  - **New paths:** `task` with `owns` and `why` replaces an open task's paths; `tell` reports it.
- **spec** starts a lead for a new plan, on an active binding; `single:true` asks for a one-task note
  with no full spec; `drop` ends an open spec. A spec's text holds at most 4000 characters.
- **answer** answers an `ask`:
  - A spec takes `approve` (its plan joins the queue), `drop`, or the user's words, sent to its lead.
  - A PR outside its task's paths or under a guarded path takes `merge`, `back` (to its implementer)
    or `drop`.
  - A stuck implementer's question takes the user's own words, sent to it.
  - With `own`, the answer is yours and `tell` reports it: only while `decide` is on, and never for a
    spec, a guarded path or `drop`.
- **restart** gives a task a new worker in the role of the one that holds it; with `spec` (a plan), a new lead.
  With `own` in place of `authorization`: once per task, while `decide` is on, never past an open question.
- **control**: `activate`, `pause`, `resume` or `stop`. All but `pause` need the user's own words.
  Workers start only while the binding is active. `pause` lets running workers finish their current
  step. `stop` also cancels running workers (through `next`) and withdraws unmade starts, while
  keeping tasks, specs and PRs; activating or resuming starts new workers for the open work.
- **setup_github** applies the repo settings and protection in [setup](setup.md#4-protect-the-branch),
  and needs the user's own words.
- **pick** sets a role's model (from `models`), its effort, or both; the other stays. An effort is one of
  the model's `efforts`, or low to max alone. `"default"` puts one back. With `task`, it sets one task's
  `implementer` or `reviewer` (task, then project, then default; no `implementer` on a docs task). With
  `models` on `implementer`, those replace the pair; `efforts` sets each one's. With `role:"orchestrator"`, it queues
  `t3_thread_configure` for your next turn; `"default"` clears the pick and keeps your current model.
  `warn` names a reviewer of another family that will run instead of a same-family pick. Any working worker
  whose effective model or effort changed is listed in `restarting` and replaced: branch-writing roles
  (implementer, docs, DevOps) save via `worker saved` (or after 10 minutes / turn end), and reviewers and
  leads replace at once.
- **lead** off lets `queue_set` and `queue_edit` add several tasks without `noSpec` and refuses new
  `spec` calls; an open spec carries on.
- **reviewer** off approves accepted PRs (pipeline fixes included) with `t3/review` and no review
  recorded; a reading reviewer finishes.
- **devops** turns DevOps on or off for plans that start later; `keep` lists running plans that stay as
  they are. Off, `next` merges each confirmed PR itself, one at a time, with DevOps's update and merge
  checks; the watcher wakes you when CI finishes. Every CI failure goes to the implementer.
- **docs** sets the docs worker `on` and its `paths` for plans that start later. A finished plan with
  merged work gets a docs task, and is done after it. A missing `AGENTS.md` is written first, including
  `assets/engineering-rules.md` unchanged under `## Shared engineering rules`.
  Docs always owns `docs/lessons.md` too.
- **skip** skips (`on:true`) or restores (`on:false`) `reviewer` or `devops` for one `task`, or `docs`
  for one `plan`, before that step starts.
- **quiet** sets `quietMinutes` (a whole number of minutes, at least 1) from the watcher's next pass.
- **ci** off, as when GitHub billing stops Actions: PRs merge only after the reviewer's local check
  passes on that exact head commit (labeled `"ci-off: checked locally"`), main requires only `t3/review`,
  and `freed` tasks go on. Turning CI back on restores required checks, triggers CI once on the default
  branch, and queues a new task if that run fails.
  Each merge checks that commit too, in a temporary checkout with CI off. Failures on the same
  default branch share one open bug until merged or dropped, even if different checks fail.
  With the lead on, its single-task note waits for approval. The usual PR gates apply.
- **guarded** replaces the guarded paths, written as in `owns`; `[]` for none.
- **decide** off refuses `own`: every `ask` goes to the user. `status` gives each working task's
  `worker` (`id`, `role`, `state`, `thread`, `quietSince`), or none when no worker holds it.

The hook runs `ended` for each "Delegated task …" notice; you never do.

## Task states

| State | Meaning | What moves it |
|---|---|---|
| `waiting` | Its `after` tasks or `dependsOn` plans are not merged | `next` starts an implementer, or wakes the one that ran `worker waits` |
| `implementing` | Its implementer works, or fixes what a follow-up names | `worker pr`, `worker stuck`, `worker waits` |
| `review_needed` | A PR commit waits for review | `next` starts a reviewer |
| `reviewing` | A reviewer reads it | `worker review` |
| `approved` | `t3/review` is on the approved commit | `next` applies the rule below |
| `asking` | The PR changes files outside its paths or under a guarded path | Your `answer` |
| `ci_failed` | CI failed on the approved commit | DevOps triages it |
| `confirmed` | Ready to merge | `worker take` |
| `merging` | DevOps holds it (or `next`, without DevOps) | `worker merge`, `worker failed`, `worker update` |
| `pipeline_wait` | Waits for DevOps's pipeline fix to merge | That fix's merge |
| `blocked` | A question for the user, its worker twice went quiet or ended early, or was stopped, or review rounds ran out | `answer`, `restart`, or a drop |
| `merged`, `dropped`, `unchanged` | Finished | |

**The confirmation rule**, which `next` applies to each approved task:
- If the PR's head is not the approved commit, the task goes back to its implementer.
- If the PR changes files outside the task's paths or under a guarded path, the task waits for your
  answer.
- If a required check failed, the task goes to `ci_failed`.
- Otherwise the task is `confirmed`.

A review asking for changes, a conflict, a failed CI check in the task's code, or your `back` sends
the task back to its implementer, with a follow-up naming the fix. The third gives it once to the other
of the implementer pair, same PR (once its limit resets), including when the task's own chosen model is
one of the pair. 3 more block it; so do the first 3 for a docs task, a pipeline fix, any other chosen
implementer model, or no other T3 runs. `restart` starts it afresh.

**A worker that ends without its closing command** gets one follow-up asking it to finish. If it ends
that way again, its task is `blocked`, and `tell` says so. One stopped at its quota is replaced at
once on a model with capacity, or waits for the reset.

**A worker quiet for `quietMinutes`** is replaced once while the binding is active. If the new one goes
quiet before that work reports, the task is `blocked`.

**A worker that waited 15 minutes for an approval** gets, once per job while the binding is active, a
`t3_thread_send` with `"mode": "restart"`: it interrupts the turn and says to go on without it. Make it
exactly as given, `mode` included.

## Worker commands

```text
<python> <install>/scripts/harness.py worker <command> --worker <id> --token <token> [arguments]
```

| Worker | Command | What it does |
|---|---|---|
| Implementer | `worker pr --pr N` | Checks PR N (Decisions, task paths, secrets) and this checkout, then runs the project's checks here. A failed check refuses, with the output; on success it goes to review, unless a docs PR changes only `AGENTS.md`. |
| Implementer | `worker stuck --why "…"` | Blocks the task with a question for the user |
| Implementer | `worker waits --on "<task>" --why "…"` | Waits for that task's code; the same implementer carries on once it merges |
| Implementer, Docs, DevOps | `worker saved [--branch B]` | After a model-change save prompt, checks B on GitHub (optional for DevOps with no branch), records it, and hands over |
| Reviewer | `worker review --verdict approve\|changes --sha S [--lesson "…"]` | `approve` posts `t3/review` on S, which must still be the PR's head (when CI is off, re-runs local checks on S first and labels the PR `"ci-off: checked locally"`). `changes` sends the task back to its implementer. |
| DevOps | `worker take` | Gives the oldest confirmed or CI-failed task of its plan, or nothing while another merge runs |
| DevOps | `worker update` | Brings the PR up to date through GitHub. If the task's own change is unchanged, the approval carries to the new head (unless CI is off, where a new head needs a fresh reviewer local check); otherwise the task goes back to its implementer. |
| DevOps | `worker protect` | Once CI passes on a bootstrap PR, enables default-branch protection or records the exact refusal reason once |
| DevOps | `worker merge` | Squash-merges the approved head once its required checks and `t3/review` are green (or reviewer's local check passed on that exact commit while CI is off), then fast-forwards the project folder when it is on the branch. |
| DevOps | `worker failed --cause task\|pipeline --detail "…"` | `task` sends the failure to the implementer. `pipeline` holds the task until DevOps's own fix merges. |
| DevOps | `worker pipeline --pr N` | Registers DevOps's pipeline-fix PR as a task, which a reviewer then reads |
| Docs worker | `worker unchanged --why "…"` | Ends its task with no PR |
| Lead | `worker submit --file F` | Checks the plan in F (each task needs `type` of `bug`, `feature` or `ask`), then asks the user |

A refused command changes nothing. Its error says what to do.

### Lessons

A bug or rejection gets one top-level line in `docs/lessons.md`.

`- <what went wrong>. Rule: <rule>. Enforced by: <test or check>.`

Pass the text without the bullet (400 characters max). Repeat `--lesson` per bug. Required for `changes`.

## The binding

`init` creates a binding, paused, and returns its `dashboard` address; [setup](setup.md#3-bind-it) lists its fields.

Jev picks stand-ins at a limit, not for the implementer pair. No answer: the best-scored. With `jevEffort` on, it also
picks the implementer's and reviewer's effort per task; the user's effort pick wins.

**Problems:** `status` lists any background part (watcher scan, its sends, hooks, Jev, GitHub, a
checkout, the record) that failed three times in a row, until it next succeeds.
