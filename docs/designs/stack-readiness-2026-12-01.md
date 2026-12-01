# Stack readiness audit — does the factory work beyond Python?

Date: 2026-12-01. Read against `main` at `67d23a3` (F-110). Read-only audit;
nothing here is built. Companion to `docs/designs/f111-parity-check.md`.

The factory is meant to build client projects in any stack: Python, JS,
TS, React, Flutter/Dart. JobFinderOS (Python backend, Next.js frontend) is
the pilot, not the target. This audit asks one question per component:
**what happens today when the project is Node/TS/React or Flutter?**

Legend: **works** — no change needed · **degrades** — still safe, but a
human ends up doing what a gate should · **breaks** — the gate gives a
wrong answer or cannot run · **unknown** — needs a real run to settle.

Nothing has been run against a real non-Python project yet: SoloAdventurer
Web (Next.js/Jest) is a draft profile (`projects/soloadventurer-web.project.yaml`,
F-17 draft), and there is no Flutter project at all. The rehearsal fixture
(`factory/rehearsal.py`) and the F-46 tests exercise some Jest output
shapes; nothing exercises Vitest or `flutter test`.

## Already stack-neutral

These need nothing: the task contract, approvals ledger and epochs (F-63,
F-66); the profile schema (every command is a shell string); declared
scope and protected paths (F-65); the sandbox's network model (default-deny
egress through the srt proxy — an install the lexer misses still cannot
fetch); L2 review, verifier and arbiter seats; the PR, CI fix round and
stale-base flows (F-75, F-76); the trace and dashboard.

## Findings, worst first

| # | Component | Node / TS / React | Flutter / Dart | Evidence |
|---|---|---|---|---|
| 1 | **Runner-config protection** (judge surface) | **breaks** — only pytest config is protected by default. `jest.config.*`, `vitest.config.*`, the `jest`/`vitest` keys in `package.json`, `setupTests.*` are not. An implementer can hide a contract test through config, which F-46 AC-4 exists to stop. | **breaks** — `dart_test.yaml`, `analysis_options.yaml` unprotected | `project.schema.json` `$defs.defaultRunnerConfig` names pytest files and tables only |
| 2 | **L1 default `test_ref`** | **breaks** when the profile omits it: the default is `{python} -m pytest -q {ref}`, so every contract test is "not found". The SoloAdventurer draft omits it. Nothing at load or approval requires it for a non-Python project. | **breaks**, same | `factory/l1.py:90` |
| 3 | **L1 "not collected" detection** (a red that proves nothing) | Jest: **works** (`No tests found`, `PASS/FAIL <path>` lines). Vitest: **unknown, likely breaks** — its messages (`No test files found…`) and outcome lines (`✓ path`) match none of the patterns, so a run that collected nothing and exited 1 may count as a red proof | **unknown, likely breaks** — no `flutter test` shapes | `factory/l1.py:92–115`, `not_collected_evidence` |
| 4 | **Test-file detection** `TEST_GLOBS` | **degrades** — misses `.test.jsx`, `.spec.jsx`, `.mjs/.cjs/.mts/.cts` tests, `e2e/`, `cypress/`, `*.cy.ts`, Playwright specs outside `tests/`. L1's red phase applies only test files, so a missed test file is treated as implementation. | **breaks** for `integration_test/` (Flutter's standard dir); `test/` is covered | `factory/gates.py:29` |
| 5 | **L0 test-count floor** (`min_tests`) | Jest: **works**. Vitest: **degrades** (` Tests  5 passed (5)` has no `total`, reads as unknown, a human decides each run) | **degrades** (`+5: All tests passed!` unrecognised) | `factory/l0.py:140–156`, `parse_test_count` |
| 6 | **L0 new-error lines** | **works** for Jest/TAP/node --test | **degrades** — Dart's failure lines unrecognised (the exit code still fails the command) | `factory/l0.py:120–136` |
| 7 | **Dependency parsers + declared deps** (F-71) | **degrades** — `package.json` and `package-lock.json` only. `pnpm-lock.yaml`, `yarn.lock`, `bun.lock` have no parser, so every bump escalates to a human (fails closed, safe) | **breaks** — no `pubspec.yaml`/`pubspec.lock` parser, and the task schema's `dependencies.ecosystem` is `pypi`/`npm` only: a Flutter task cannot declare a dependency at all | `factory/deps.py:507` `manifest_kind`; `tasks.schema.json` |
| 8 | **Registry checks** | npm: **works** | **breaks** — no pub.dev client | `factory/registry.py` |
| 9 | **Sandbox toolchain** | npm/npx/node: **works**. pnpm/yarn/bun installed under `$HOME`: **breaks** (home is denyRead; only `node npm npx claude git curl` are re-allowed) | **unknown, likely breaks** — the SDK under `$HOME` is unreadable, and Flutter writes into its own install dir (`bin/cache`) on every run, which is outside the run dir | `factory/sandbox.py` `TOOLCHAIN_BINS` |
| 10 | **Sentinels: skip markers** | **degrades** — misses Vitest `skipIf`/`runIf`/`todo`, Playwright `test.fixme` | **degrades** — misses Dart `skip:` arguments, `@Skip`, `solo:` | `factory/sentinels.py:244–258` |
| 11 | **Sentinels: lint suppressions** (F-105) | **works** (`eslint-disable`, `@ts-ignore`/`expect-error`); misses `@ts-nocheck`, `biome-ignore` | **degrades** — misses `// ignore:` and `// ignore_for_file:` | `factory/sentinels.py:411` |
| 12 | **Install guard** (F-84/F-87) | **works** (npm, pnpm, yarn, bun, npx) | **degrades** — `flutter pub`/`dart pub` not named, so a refused install is not legible (the egress proxy still blocks it) | `factory/session.py:1100` |
| 13 | **Bench** (F-104/F-110) | **breaks** — hidden-test pin analysis parses Python AST and refuses anything else | **breaks**, same | `factory/bench.py` (`ast.parse` in the pin analysis) |
| 14 | L1 `red_reason` | informational only: non-pytest reds read `unknown` | same | `factory/l1.py:145` |

## What this means

- **Node/TS/React is close.** Items 1, 2 and 3 are real gate holes and
  should be fixed before the first paid client run on a JS project. The
  rest degrade safely to "a human decides".
- **Flutter is not ready.** Items 7, 8 and 9 mean a Flutter project cannot
  get through setup and dependency policy without a human, and item 9 may
  stop it running at all inside the sandbox. A probe run (the F-58
  host-check pattern) settles item 9 first.
- **The bench is Python-only.** Measuring a model swap on a client's JS or
  Dart project needs a per-stack pin analysis.

## Proposed work orders (numbers assumed, nothing drafted)

1. **Node/TS stack readiness.** Items 1–5 and 10–11 for Jest and Vitest,
   with Vitest's real output shapes captured as fixtures. A non-Python
   profile with no `test_ref` refuses at load. Pilot: SoloAdventurer Web.
2. **Flutter stack readiness.** A sandbox probe for the SDK (item 9) first,
   then items 1–7 and 10–12 for `flutter test`, a `pub` ecosystem in
   `dependencies`, and pubspec parsers. Needs a small Flutter fixture project.
3. **Bench beyond Python.** Per-stack pin analysis (item 13). Later.

Each runner-specific rule (test globs, runner-config protection,
not-collected shapes, count lines, skip markers) is a table today
scattered across five modules. Each readiness WO should move its stack's
rules into one per-stack table (for example `factory/data/stacks/<stack>.json`,
schema-validated), so adding a stack is one reviewed data file plus its
fixtures, not five code edits. The parity recorders in the F-111 design
plug into the same table.
