# Shared engineering rules

Quality comes from deterministic checks (types, lint, format, tests, and CI), not agent judgment.

- **Avoid over-engineering. Simpler design comes first.** Build the simplest design that meets the task; add layers, options, or abstractions only when a real need calls for them.
- **Every rule becomes a test.** If a requirement, invariant, or boundary matters, prove it with an automated test.
- **Bug fixes ship with a regression test.** Every bug fix adds a test that fails before the fix and passes after it.
- **Never delete, skip, or weaken tests.** Fix the code or update tests only when the intended behavior itself changed and the task calls for it.
- **Never loosen public types silently.** Do not widen parameter types, return types, or exported interfaces without calling it out explicitly in the PR.
- **Strict types.** Keep strict type-checking enabled; avoid escape hatches (`any`, unchecked casts, suppression comments) unless unavoidable and explained.
- **Module boundaries.** Respect each module's public surface and ownership; do not reach into internals or bypass abstractions.
- **Delete dead code.** Remove unused code, exports, flags, and stale paths instead of leaving them behind.
- **Same input, same result.** Keep behavior deterministic; avoid hidden global state, wall-clock or random dependencies without injection.
- **Exact match first; loosen only as fallback.** Match strictly first, and only broaden matching as an explicit, tested fallback.
- **Store own copies of registered data.** Never keep mutable aliases to caller-owned objects or collections; copy on registration and return safe copies or immutable views.
- **Standalone code tested standalone.** Unit-test pure logic and standalone modules directly without needing full-stack harnesses.
- **Docs state every rule the plan defines.** Keep project docs (`README.md`, `AGENTS.md`, and guides) aligned with every rule a plan introduces or changes.
- **Agent judgment only where no tool can decide.** Automate everything a compiler, linter, formatter, or test can check; reserve human/agent judgment for architecture, naming, and UX.
