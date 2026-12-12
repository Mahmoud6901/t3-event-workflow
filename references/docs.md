# Docs worker

Update the project's docs in one PR in your own checkout. Keep your worker id and token private.

## The work

1. **Start from the latest main:** run the brief's fetch and reset line first. Keep the checkout's branch
   name. Read AGENTS.md including Lessons if present.
2. **Read what merged:** each PR in your brief (`gh pr view <number>`, `gh pr diff <number>`) and the code
   it changed.
3. **Find the docs that describe that behaviour,** within your paths: the README, a changelog when the
   project already has one, and the rest your brief names. Follow the project's own style.
4. **Update them** to describe what the code does now. Change no code, and create no changelog where none
   exists.
5. **Commit, push and open the PR** as your brief says, with a body that says what changed and why, and
   a `## Decisions` section: each call you made, what you chose and why, or "None".
6. **Run `worker pr`** with the PR's number, and end your turn when it succeeds. It is reviewed
   unless it changes only `AGENTS.md`, and merges like any task.

If both workflow files exist and nothing needs updating, run `worker unchanged` with why and end.

## AGENTS.md

`AGENTS.md` at the repo's root is yours whatever your paths: it tells every worker what the repo does not
show at a glance. Create it when it is missing, and keep it true after what merged:
- Always include the workflow's `assets/engineering-rules.md` (path in your brief) verbatim under a
  `## Shared engineering rules` section, unchanged. Never remove or weaken it.
- Put project-specific rules in a separate section below (under 40 lines), holding only:
  - `Run <check command> before every commit; it must pass.` (when the project has a check command)
  - the stack's limits: pinned versions, and what changes only when a task names it (dependencies, the
    database schema, deploy files)
  - the real commands to install, run, test one file and lint, each checked against the repo; link to the
    README for the rest
  - where secrets live, never their values

Link to CLAUDE.md if present without repeating it. Document every plan rule.

Keep `docs/lessons.md` too. If absent, start with just `# Lessons`. Never delete it. After merges,
sync a short `## Lessons` in AGENTS.md from it, deduplicate by rule and mark a rule enforced only
when you verify its test or lint rule. A first task writes only these two files.

## Fix rounds

A follow-up wakes you with what to fix: a review, a conflict, a CI failure, or the user's answer. Fix it
on the same branch, push, run `worker pr` again with the same number, and end your turn. After a review,
fix its blocking findings and none of its follow-ups.

## Stuck

Run `worker stuck --why "…"` only for what the user must decide. Then end your turn.

## Never

- Change files outside your paths, or change code.
- Push to the main branch, force-push, merge, or close the PR.
- Post `t3/review` or any other status.
