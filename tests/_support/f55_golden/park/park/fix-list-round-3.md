# Task T-1: Make answer() return 42 (T-1)

The spec lives in the repo at `docs/T-1.md` — read it.

## The validation contract (approved, frozen)

```json
{
  "acceptance": [
    {
      "id": "AC-1",
      "text": "answer() returns 42",
      "check": {
        "type": "test",
        "ref": "tests/test_feature.py::test_ac_1"
      }
    }
  ],
  "out_of_scope": [],
  "scope": {
    "paths": [
      "impl.py",
      "tests/test_feature.py"
    ]
  }
}
```

## How this is judged

- Every `test` check names a test by its exact node id. Write it there, red first: L1 runs it on the base commit with only your test files (it must fail) and on your branch (it must pass).
- L0 runs the project's commands on a clean clone; an L2 reviewer reads the contract and the diff, never your account of it.
- You are on branch `factory/t-1-<RUN-ID>` in this directory. Commit as you go if you like; the orchestrator commits whatever the working tree holds when you stop.
- Never push, never run `gh`, never touch protected paths.
- Setup has already run in this clone (`true`) — the project's environment and dependencies are ready; do not rebuild or reinstall them.
- Installs come from the lock: package installs and downloads are refused in this session, and web search is refused outright. If a tool or package you need is missing, report that as a finding in your final report — do not install, download or work around it.
- Commits in this clone are made as the configured factory identity (`Software Factory <factory@localhost>`, the repo-local git config). Commit as that identity only — never set or fake another author, committer, name or email.
- You may change ONLY the files `scope.paths` above names (plus this task's own contract test files, and files the project declares generated). L0 FAILs any other changed file — added, modified, deleted, renamed or replaced — and the same out-of-scope file in two rounds parks the task on a human. A file you need that is outside the scope is a REQUEST, not an edit: call `request_scope(path, reason)` and stop; the owner widens the contract or declines.

This is attempt 3 of 3.

## Findings to fix

1. [L2 U-1] the helper is misnamed (impl.py:)
2. [L2 U-2] the magic number is unexplained (impl.py:)

Each finding above names one instance of a defect class. Fix the class, not the instance: search the codebase for sibling sites with the same defect class and fix them in this round too. The next review explicitly checks the siblings.

## Progress log (read-only; what earlier attempts did and why they failed)

### entry 1

```json
{
  "attempt": 1,
  "escalation": null,
  "findings": [
    "1. [L2 U-1] the helper is misnamed (impl.py:)",
    "2. [L2 U-2] the magic number is unexplained (impl.py:)"
  ],
  "outcome": "fail",
  "run_id": "<RUN-ID>"
}
```

### entry 2

```json
{
  "attempt": 2,
  "escalation": null,
  "outcome": "fail",
  "run_id": "<RUN-ID>"
}
```
