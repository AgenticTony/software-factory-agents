# Software Factory — repo guide

This repo IS the factory: a Python CLI that turns approved task contracts into
reviewed PRs via sandboxed agent sessions. Humans approve specs and merge;
agents do the volume. Architecture and reasoning: `DESIGN-LOCAL-FACTORY.md`.

## Read in this order

1. `TASK-CONTRACT.md` — the task record, statuses, picker (what the factory consumes)
2. `VALIDATOR-SPEC.md` — validation layers L0–L4, how "done" is proven
3. `BUILD-ORDER.md` + `.factory/tasks.json` — the queue; this repo's own build plan
4. `factory/data/schema/` — `tasks.schema.json`, `project.schema.json` (shipped in the package, F-51)
5. `projects/` — draft adapters for the target projects

## Rules that outlive this file

- **Never hand-edit `.factory/tasks.json`.** The orchestrator (F-03+) is its only
  writer. Changes go through a PR a human reviews.
- **Record each finished work order** in `.factory/BOOTSTRAP.md`, with evidence
  per acceptance criterion. After merge, the owner reconciles it into `tasks.json`.
- **Contract test names are exact:** an acceptance ref `tests/test_fNN.py::test_ac_N`
  means a test function with exactly that name.
- **Schema-validate on load.** Code touching `tasks.json` or `project.yaml`
  validates against `factory/data/schema/` first (F-02; the schemas ship in the package, F-51). Invalid state refuses to run.
- **Acceptance criteria become failing tests before code** (red-first,
  VALIDATOR-SPEC L1). A work-order session writes the tests first.
- **Mechanical rules are linters/tests, not prose.** If a rule can be checked,
  check it in CI instead of writing it here.
- `ruff check .`, `pyright` and `pytest -q -n auto` must pass before any commit
  (CI runs all three, pyright with `--warnings`).
- **Git:** never commit to `main`. One branch + PR per work order
  (`feat/fNN-<slug>`). Conventional commits (`feat:` / `fix:` / `chore:` / `docs:`),
  with the WO id in the subject, e.g. `feat: contract loading (F-02)`. **Never add
  `Co-Authored-By` or any AI attribution trailer.** The author **and** committer of
  every commit must be the owner, never `Claude` or `noreply@anthropic.com` (GitHub
  lists a commit's author as a PR participant even without a trailer). Cloud
  sessions may start with Claude as the git identity, so check
  `git var GIT_AUTHOR_IDENT` and `git var GIT_COMMITTER_IDENT` before the first
  commit. If either names Claude, unset any `GIT_AUTHOR_*` / `GIT_COMMITTER_*`
  variables and set `user.name` to `AgenticTony` and `user.email` to
  `214885287+AgenticTony@users.noreply.github.com` in the clone (`git config`).
  CI's `attribution` job (`scripts/check_commit_attribution.py`) fails a PR that
  breaks this.

## Working here

- Python >= 3.11; CI tests 3.11 and 3.13. CLI: `factory --help`.
- Tests run in parallel: `pytest -q -n auto` (pytest-xdist, pinned in the
  `[dev]` extra). Plain `pytest -q` still works. The two real-session tests in
  `tests/test_f06.py` (`test_ac_3`/`test_ac_4`) run their live halves only when
  `FACTORY_LIVE_TESTS=1` is set explicitly (F-51): without the opt-in they skip
  with a reason naming the variable, with the opt-in and no `factory-zai`
  credential they fail loudly, and a credential alone never turns them on — so
  no `--deselect` is needed anywhere.
- Setup: `pip install -e ".[dev]"` **and** `npm ci` (installs the pinned sandbox
  runtime `srt` from `package-lock.json`; needs Node >= 22.12). Supported hosts
  (exactly these — `tests/test_f58.py::test_ac_6` pins the list against CI):
  macOS — the factory's own host, verified by the owner's local gate (CI has no
  macOS job), no system deps; Ubuntu 24.04 — CI's `test (ubuntu-24.04)` host,
  needs `bubblewrap socat ripgrep` plus `sudo sysctl -w
  kernel.apparmor_restrict_unprivileged_userns=0`.
  Ubuntu 26.04 is NOT supported (srt nested-userns failure, PR #97) — deferred
  to the proposed F-61 work order (`.factory/BOOTSTRAP.md` §F-58). Without the
  deps the F-05 sandbox tests fail (never skip) — see README "Setup".
- One work order per session (BUILD-ORDER.md).
- CI (`.github/workflows/ci.yml`) runs ruff, pyright, pytest, a wheel build and the
  live-network tests on every PR.
