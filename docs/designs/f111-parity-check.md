# F-111 — Parity check for behaviour-preserving contracts (design, rev 2)

Status: **design for the reviewer session**, 2026-12-01. Not a build brief,
not a work-order section; nothing in `.factory/tasks.json` or BUILD-ORDER
changes with this file. The reviewer session turns it into work-order
sections and briefs. Numbers past F-110 are assumed: nothing else is
drafted past F-110 (`tasks.json`, BUILD-ORDER, `main` at `67d23a3`).

Rev 1 was the 2026-12-01 conversation draft. Rev 2 makes three changes:

- **Language-neutral core.** The factory builds client projects in any
  stack. F-111 is now only the core: the contract item, the record format,
  normalisation, comparison, verdicts, report and gate stage. Each stack's
  recorder is its own small work order (§10). JobFinderOS is the first
  pilot, not the design target.
- **Every fix from the first review is folded in** (§11 lists each).
- **Two lessons from Anthropic's Messages API migration** (§1).

Companion: `docs/designs/stack-readiness-2026-12-01.md`. That audit is
about L0/L1, not parity, and it finds gate holes for Node/TS and Flutter
that matter before any recorder for those stacks.

---

## 1. Why

L0 runs the project's suite. L1 proves the implementer's own tests go red,
then green. Neither compares behaviour before and after a change. For a
dependency bump, a refactor or an internal migration, the old code is a
reference answer, and the factory doesn't use it.

The reference is "Migrating our Messages API to Rust" (Anthropic
Engineering, 2026-11-25). Production requests ran through both systems and
every step had to match exactly. What carries over:

- **The old code is the oracle; tests alone are not.** Their Rust port
  passed about 98% of its roughly 700 tests while about a quarter of
  production inputs matched. Tests assert a few things; parity compares
  everything at the boundary.
- **Lesson 1 — control nondeterminism at its source, never ignore it.**
  They called the model once and replayed its output into both versions.
  They rejected the usual differential-testing move (run the old code
  twice and ignore whatever varies, as Diffy does) because it hides real
  bugs too. Here: the recorder pins what it can (§6). What it can't pin is
  a visible, contract-side failure, never a silently ignored field.
- **Lesson 2 — inputs are where suite-driven parity is weakest.** The
  article's inputs were production traffic. The factory has none, and
  recorded client traffic carries personal data. The middle ground is an
  owner-curated input corpus: real, anonymised inputs that the owner
  approves with the contract (§2, `inputs`).
- **Fingerprint the difference, group by fingerprint.** One bug leaves the
  same fingerprint on every input it touches (§8).
- **A verifier rewards the cheapest match.** One of their agents made
  prompts match by copying text into files. Here, humans still approve
  the contract and merge, and §9 lists what the recorder cannot defend.

No model judges any part of this check.

## 2. Contract surface

A parity item is an acceptance item like any other, so the owner approves
each preserved boundary with the contract:

```json
{
  "id": "AC-3",
  "text": "extract_text returns the same text for the same PDF; run parity_check before you report",
  "check": {
    "type": "parity",
    "ref": "app/services/pdf_service.py#extract_text",
    "view": "tests/parity_views.py#pdf_text",
    "inputs": ["tests/parity/test_pdf_corpus.py::test_corpus"],
    "controls": ["random", "uuid"]
  }
}
```

- `check.type` gains `parity`.
- `ref` names an entry point in one stack-neutral grammar,
  `<repo-relative source path>#<symbol path>`. Examples:
  `app/services/pdf.py#extract_text`, `app/models.py#Invoice.total`,
  `src/lib/pdf.ts#extractText`, `lib/src/pdf.dart#extractText`. The core
  checks only the shape: a repo-relative path with no `..`, `#`, and a
  non-empty dotted symbol path. Resolving it is the recorder's job.
- `view` is optional, valid only with `parity`, and uses the same grammar.
  It is a pure function the check applies to each recorded value before
  comparing (§7).
- `inputs` is optional: test refs in L1's `path::name` form for
  owner-curated input tests, such as a test that calls the entry point
  over a folder of anonymised real inputs. Each must exist on the
  merge-base. For this task they are protected like contract test files,
  so the diff cannot change them.
- `controls` is optional: which sources of nondeterminism the recorder
  pins (§6). The default is `["random", "uuid"]`. `clock` is opt-in,
  because freezing time can break timeouts.

The approval-time checks join F-71's pre-spend checks. The ref, view and
input grammar must be valid, and the profile must declare a recorder
(§5). A contract with no parity item is unaffected and pays nothing.

This is a schema change to `tasks.schema.json` (`check` has
`additionalProperties: false`). It needs an `epochs.json` entry (F-66),
`tightens: false`, because it only admits more. The fingerprint test fails
without it.

## 3. The record format: the one interface between core and recorders

A recorder is a per-stack plugin that runs inside the project's own test
runner and writes **JSONL in a factory-defined, schema-validated format**
(`factory/data/schema/parity-record.schema.json`, versioned `parity/1`).
The core never sees a native value. It reads only this format.

- **Header** (first line): format version; recorder name and version;
  runtime and version; the **environment** (a list of
  `{ecosystem, name, version}` read by the recorder: installed
  distributions, resolved node packages, `package_config`/`pubspec.lock`
  entries); the controls actually applied; and per entry point,
  `{ref, resolved: bool, kind}`.
- **Call lines**: `{test, phase, entry, args, args_after, outcome}`.
  - `phase` is `call`, `setup` or `teardown` for the test's own phases,
    or `fixture:<name>@<scope>` for calls made inside a shared fixture
    (session, module or file scope). Those are keyed independently of
    whichever test happened to trigger the fixture.
  - `args` is a snapshot on entry. `args_after` is a snapshot on exit,
    because mutating an argument in place is behaviour.
  - `outcome` is `{"returned": V}` or `{"raised": {"type", "message"}}`.
    A coroutine or promise is awaited and its result recorded.
- **Footer** (last line): `{complete: true, tests: [{id, outcome}], calls: n}`.

**Values (`V`) are tagged canonical JSON:** `null`, `bool`, `int`,
`float`, `str`, `bytes`, `seq`, `map`, `set` (members sorted by canonical
encoding), `record` (`{type, fields}`) and `opaque` (`{type}`). Specifics:

- `float` is its exact shortest repr, with one canonical spelling for NaN,
  ±Infinity and -0.0.
- `bytes` is `{sha256, len}`. When the item has a view, the raw bytes also
  go to a content-addressed blob next to the recording.
- `opaque` is what a value becomes when no adapter knows its type.
- A recorder **never** falls back to `repr`/`toString`: it can carry
  memory addresses and changes between runs.

A run with no header, no footer, or a line that fails the schema is
**`parity_recorder_failed`**. That is an infrastructure error (F-110's
rule), never `parity_no_coverage` and never a pass.

## 4. Normalisation: neutral core, pluggable adapters

Normalisation has two layers. Neither hard-codes a framework.

**Recorder layer (per stack): native value → tagged value.** Each
recorder ships adapters for its language's standard types, for example:

- Python: dataclass, Enum, datetime, Decimal, UUID, Path, tuple vs list.
- JS: Date, Map, Set, typed arrays, BigInt.
- Dart: DateTime, Uint8List, Map, Set.

Framework types are **opt-in adapters**, never built in. The profile
lists them under `parity.adapters`. Each entry is a factory-shipped
adapter pack id (for example `pydantic`, `freezed`) or a project-local
adapter in the `path#symbol` grammar. A project-local adapter must
exist on the merge-base and run in base's environment, like a view (§7).
An adapter may map a type to `opaque` on purpose, for example an ORM
entity whose attributes would query a database. A type with no adapter
becomes `opaque`, and an opaque base value is `parity_uncomparable`.

**Core layer (all stacks): tagged value → canonical value.**

- **Run roots become placeholders** in every string leaf. The core knows
  each run's clone path, temp root, scratch `HOME` and venv or
  `node_modules` path, and rewrites them to `{REPO}`, `{TMP}`, `{HOME}`,
  `{ENV}`. Without this, every call that takes a path differs between
  base and head (pytest's `tmp_path` alone changes every run).
- **Memory-address shapes** (`0x` followed by 6+ hex digits) become
  `{ADDR}`.
- **Map key order is ignored and set members are sorted.** Sequence
  order is kept.
- **Exceptions** compare by type and normalised message.

## 5. Loading the recorder, and where the files live

**Injection is a per-stack profile template**, not environment variables.
The sandbox env allowlist deliberately carries no `PYTHONPATH`, and has
no `PYTEST_ADDOPTS` or `NODE_OPTIONS` (`factory/sandbox.py` ~L63). A
profile's own command can override any variable anyway; JobFinderOS's
`commands.test` sets `PYTHONPATH=.` inline. So the profile gains:

```yaml
parity:
  recorder: pytest            # pytest | vitest | jest | flutter_test (one per stack WO)
  test: cd backend && PYTHONPATH=.:{recorder} .venv/bin/python -m pytest tests/ -q -p factory_parity --parity-out={record}
  adapters: [pydantic]
```

`{recorder}` and `{record}` are literal placeholders, like `test_ref`'s
`{python}`. The template is owner-approved profile content under F-63,
and that is why a project using parity needs a profile re-approval. No
sandbox env name is added.

**Paths:**

- **The base checkout is a second run clone** (`create_run` at the
  recorded start SHA, with its own F-73 setup and its own gate settings
  and venv), not a worktree. `sandboxed_runner` refuses to run outside its
  own run dir, and worktree metadata would sit in the session clone's
  `.git`.
- **Recordings live under `<factory_root>/parity/<project>/<task>/`**,
  outside every run dir. Today the run dir *is* the clone
  (`runs.py` `create_run`), and the implementer can write anywhere in it.
  The factory root is denyRead for every session (F-47), so a session can
  neither read nor write the recordings.
- **Staging the recorder.** The orchestrator copies a fresh recorder into
  `<clone>/.factory-parity/` immediately before each recorded run. The
  run writes `{record}` there, and the orchestrator moves it out
  immediately after. A tracked path under `.factory-parity/` is
  `protected_path_touched`, the same rule as the gate venv (`l0.py`).

## 6. The runs

Four runs, each happening only when the contract has a parity item.

**Base, before the session.**

- Clone at the SHA the run clone starts on, and record that SHA.
- Run setup, then the recorded suite **twice**, including `inputs`.
- The recorder applies the item's `controls`: seeded RNG, deterministic
  UUIDs, an optionally frozen clock. It lists what it applied in the
  header (lesson 1).
- **The base recording is cached**, keyed by base SHA, setup command
  hash, recorder version, entry points, views, adapters, inputs and
  controls. Retries, fix rounds and other tasks on the same base reuse it.

**Before any token is spent**, every contract-side verdict that base alone
can show stops the task:

| Base shows | Verdict |
|---|---|
| A ref that doesn't resolve on base | `parity_entry_missing` |
| A view that doesn't resolve or isn't callable | `parity_view_invalid` |
| Zero calls to the entry | `parity_no_coverage` |
| An opaque base value with no view | `parity_uncomparable` |
| Any key whose value differs between the two base runs | `parity_nondeterministic` |

These **escalate `contract_ambiguous`** (the enum value exists and nothing
uses it today). The finding names the item and the cause. **Contract-side
verdicts never go to the implementer as findings**: today an L1
`contract_ambiguous` is an ordinary fail that `_fix_findings` hands to the
next round, which would only burn attempts.

**Head, at the gate.**

- The recorder runs in L0's clean clone, after L0's setup, so head's
  environment comes from head's manifests.
- If the recorder declares itself **transparent** (it replaces no
  binding, so identity checks and pickling behave the same), the gate
  attaches it to L0's own test run: one suite run serves both.
- Otherwise it is one extra run in the same clone.

**Confirm.** For keys that differ, one invocation per side, selecting
only the affected tests through the recorder's own select option (not one
`test_ref` call per test):

- a difference is `parity_differs` only if base agrees with base and head
  agrees with head;
- anything else is `parity_nondeterministic`.

**Base drift.** At the gate, if the merge-base differs from the recorded
start SHA (a stale-base re-validation merged a newer default branch), the
base recording is rebuilt for the new merge-base.

## 7. Views

A view is applied **in base's clone, to both sides' recorded values**, as
a separate step after recording. The recorder's `view` mode decodes
tagged values to plain native data (bytes, strings, numbers, lists, maps)
and calls the view on them. A view therefore works on data, not on live
objects; turning an object into data is an adapter's job.

- **The view code that runs is base's, by construction.** "The view's
  module must stay out of the diff" is no longer needed. It was also too
  shallow, because the view's own imports could be in the diff.
- **A view that raises is `parity_view_invalid`.**
- **Degeneracy is reported, not judged.** Rev 1's "maps every base result
  to one value" rule would wrongly fail its own motivating case: building
  the same CV twice gives different bytes (timestamp) and the same text.
  The report states distinct inputs against distinct view outputs. The
  guard against a useless view is that the owner approves it, in its own
  task, before it can be named.
- **A view must exist on the merge-base.** A project that needs a new view
  lands it in its own task first.

## 8. Comparison, verdicts and report

**Key: (test id, phase, entry, digest of normalised `args`, n)**, where `n`
counts earlier calls in the same test and phase with the same entry and
the same digest. The key ignores call order, so concurrent calls (threads,
background tasks, `gather`, `Promise.all`) can't produce false
differences, while a change in how many times something is called is
still caught. A changed argument shows as one base-only key plus one
head-only key; the report pairs them for display.

- **A key on base only fails.** The call is gone: a recorder disabled by
  a conftest or setup file, a deleted test, or an argument that changed
  upstream.
- **A key on head only, in a test that exists on base, fails.**
- **Keys from test ids absent on base** (new tests, including the
  implementer's red-first tests) are reported and not compared. There is
  no reference answer for them.
- **On a key both sides have**, `args_after` and `outcome` must match
  after normalisation and the view.

| Verdict | Meaning | Whose | When |
|---|---|---|---|
| `parity_differs` | key on one side only, or values differ, confirmed stable on both sides | change | gate |
| `parity_environment_unchanged` | see the environment guard below | change | gate |
| `parity_entry_missing` | ref doesn't resolve on base (on head only: reported as `parity_differs`, "entry missing on head") | contract | pre-session |
| `parity_view_invalid` | view doesn't resolve or isn't callable on base, or raises | contract | pre-session / gate |
| `parity_no_coverage` | no base calls to the entry | contract | pre-session |
| `parity_uncomparable` | an opaque base value with no view. A head value that becomes opaque where base was comparable is `parity_differs` (the type changed) | contract | pre-session |
| `parity_nondeterministic` | base disagrees with base, or a difference doesn't hold on confirm | contract / project | pre-session / gate |
| `parity_recorder_failed` | missing header or footer, a malformed record, or the recorder didn't load | infrastructure (F-110 error class) | either |

Rules for every verdict:

- **Everything fails closed.** A verdict not in this table is a failure.
- **Change-side verdicts** return to the implementer as findings on the
  next attempt.
- **Contract-side verdicts escalate** (§6).
- **The repo is left on head.**

**Environment guard (stack-neutral).** For every file in the diff that
matches the profile's `dependency_manifests` and has a `deps.py` parser
(`manifest_kind`), every package whose pinned version changed must appear
at its new version in head's recorded environment. Only ecosystems the
recorder reports count, so a frontend `package.json` bump never fails a
Python parity item. A manifest with no parser already escalates under
F-71.

**Report.** Differences are grouped by **fingerprint**: (entry, JSON path
of the first difference, kind of difference, length delta), largest group
first. Each group has a count and one example test id, so "17
differences" reads as "two causes". The report sits with the task's other
reports under `<factory_root>/reports/<project>/<task>/`, and goes in the
trace and the PR body. The PR body carries one evidence line per parity
item: calls compared, new-test calls (not compared), differences, the
verdict, the controls applied, and every installed version that differs
between the sides (or "none").

## 9. In-session check, security and known limits

**In-session check.**

- It is an **SDK tool, `parity_check()`**, registered only for tasks with
  a parity item. The precedent is `request_scope` (`factory/scoperequest.py`).
  The session cannot run the factory CLI because `$HOME` and the factory
  root are denyRead.
- The orchestrator runs it on the session clone's working tree and
  compares against the stored base recording. The result is the grouped
  summary.
- If the diff changes a manifest while head's environment equals base's
  (the session's venv was set up from base by F-73, and F-84 blocks
  installs unless the task declares dependencies), the result says so
  plainly: "this check cannot see your dependency change; the gate will".
- **The gate never reads the session's output.**
- The implementer learns to use it through the parity item's text, which
  the owner approves per task. A standing rule in `implementer.md` waits
  for the bench re-baseline, as in rev 1.

**Security.**

- **The recorder runs inside the process it records.** Head code can
  switch it off; that fails safely as base-only keys. Head code could also
  fake records, but only with base values, which it can learn solely from
  the examples the in-session tool shows.
- **A sentinel flags diffs that mention recorder internals**:
  `factory_parity`, `.factory-parity`, and per stack, `sys.monitoring`,
  `sys.settrace`, test-runner setup-file hooks. L2 sees the finding.
- **Recorder transparency is a declared capability**, proven by the
  recorder's own work order.

**Known limits.**

- **Coverage is the suite's plus `inputs`.** Stricter than the suite,
  because every output at the boundary is compared, not only what the
  tests assert. Not broader.
- **The implementer can see the inputs.** Closing that gap is the job of
  holdouts (F-15).
- **No database or schema parity.** Migrations need a different oracle.
- **Calls in child processes started by spawn are not recorded.** Each
  recorder states its own process model.
- **UI rendering parity is out of scope.** React components and Flutter
  widgets already have their own snapshot and golden tests; entry points
  are plain functions and methods.

## 10. Work orders

Each is red-first in its own `tests/test_fNNN.py`. Numbers are assumed.

**F-111 — Parity core (stack-neutral).** §§2–9, proven against a
**scripted fixture recorder**: a tiny factory-owned program that writes
`parity/1` records from a scripted fixture suite. The core's proof never
depends on a real stack. Depends on nothing unbuilt. The gate stage joins
the inline sequence. F-54 (the validation-pipeline seam) is what F-14 and
F-15 wait for, so the stage is built as one function with a narrow call
site that F-54 can absorb.

**F-112 — pytest recorder.**

- **Mechanism:** `sys.monitoring` (PEP 669) on the entry point's code
  object. Every call is caught however it is reached: `from x import f`,
  a framework's route registration, a dispatch dict, a decorator. Nothing
  is rebound, so it is transparent.
- **Python versions:** 3.12+. On 3.11 the recorder refuses with a named
  reason. Whether to support 3.11 through `sys.setprofile` is an owner
  decision.
- **pytest-xdist:** one file per worker, merged by the core.
- **Controls:** `random.seed`, deterministic `uuid4`, and an optional
  frozen clock.
- **Pilot:** JobFinderOS. First the fpdf2 bump with `extract_text`,
  `verify_text_layer`, and the PDF builders through an `extract_text`
  view. Then whichever other open bumps the suite reaches.

**F-113 — Node/TS stack readiness** (stack-readiness audit, items 1–5 and
10–11). This is a prerequisite: parity is meaningless on a stack whose L1
can be fooled by runner config.

**F-114 — Vitest/Jest recorder.**

- **Spike first:** ESM exports can't be rebound. The candidates are
  instrumenting the function at its definition through the runner's
  transform hook (a Vite plugin, or a Jest transform added by CLI config
  overlay), or a source rewrite in the gate's throwaway clone (§F-116).
- **Mechanism is the spike's AC** (it may split into two WOs).
- **Async** results are awaited.
- **Pilot:** SoloAdventurer Web.

**F-115 — Flutter stack readiness.** Start with a sandbox probe for the
Flutter SDK, then pub parsers, a `pub` ecosystem for declared
dependencies, and `flutter test` output shapes. It needs a small Flutter
fixture project.

**F-116 — flutter test recorder.**

- Dart cannot rebind functions at runtime, so the likely mechanism is a
  **source rewrite in the gate's throwaway clone**: rename the entry
  point, then add a recording wrapper under the original name. The same
  rewrite is applied to base and head identically.
- Spike first; a pilot project is needed.

The protocol (`parity/1`), the adapter mechanism and the profile block are
F-111's. A recorder WO adds one stack's plugin, its standard-type adapters,
its select option, its transparency claim and its fixtures. It changes
nothing in the core.

## 11. Rev 1 issues, and where rev 2 answers them

| Rev 1 problem (first review) | Rev 2 |
|---|---|
| Base recording under `runs/<project>/<run>/` is inside the session's writable clone | §5: `<factory_root>/parity/…`, outside every run dir |
| `PYTEST_ADDOPTS`/`PYTHONPATH` blocked by the sandbox env allowlist and by the profile's own inline `PYTHONPATH=.` | §5: profile `parity.test` template with placeholders |
| `factory parity` CLI can't run in the sandbox | §9: SDK tool, `request_scope` precedent |
| Contract verdicts follow L1's `contract_ambiguous`, which goes to the implementer | §6: pre-session, escalated `contract_ambiguous`, never in the fix list |
| Nondeterminism judged by "doesn't reproduce", backwards for timestamps and UUIDs | §6: controls, then base twice, then confirm on both sides |
| Run roots and addresses differ every run | §4: core placeholders |
| Wrapping when the module is first imported misses captured references | F-112: `sys.monitoring`; each recorder states its reach |
| New tests calling the entry fail by construction | §8: new test ids reported, not compared |
| Environment guard: whole-fingerprint, frontend false fail, in-session blind spot | §8 per-package and per-ecosystem; §9 says so in-session |
| Extra suite runs | §6: rides L0 when transparent, base cache, one confirm invocation per side |
| View "maps to one value" rule and shallow out-of-diff rule | §7: applied in base, degeneracy reported |
| Normalisation gaps (bytes, floats, framework objects, mutation, generators, methods) | §§3–4: tagged values, adapters, `args_after`, opaque, never `repr` |
| Call index unstable under concurrency and fixture scopes | §8 key; §3 fixture phases |
| Recorder failure looked like no coverage | §3: `parity_recorder_failed` |
| Profile re-approval had no basis | §5: the `parity` profile block is real profile content |
| Reports path | §8: `reports/<project>/<task>/` |
| No pre-session checks | §2 approval, §6 before the session |

## 12. Acceptance criteria for F-111 core (draft, red-first in `tests/test_f111.py`)

- **AC-1 Contract surface.**
  - `parity` with `ref` validates.
  - `view`, `inputs` and `controls` on a non-parity item are refused.
  - A ref, view or input that breaks the grammar is refused at approval,
    and so is a profile with no `parity.recorder`.
  - The schema change has an `epochs.json` entry (`tightens: false`), and
    the F-66 fingerprint test fails without it.
- **AC-2 Record format.**
  - Every record line is validated against `parity-record.schema.json`.
  - A missing header or footer, a malformed line, or an unknown tag gives
    `parity_recorder_failed`, never `parity_no_coverage` or a pass.
- **AC-3 Normalisation and keys.**
  - Run roots and addresses become placeholders.
  - Map order and set order are ignored.
  - Floats have one canonical form; bytes are digested.
  - Calls in reversed order within a test compare equal.
  - A doubled call fails.
  - A fixture-scope call keys by fixture, not by test.
- **AC-4 Comparison and report.**
  - A behaviour change the suite never asserts on fails `parity_differs`,
    grouped by fingerprint.
  - An internal rename with identical outputs passes.
  - A base-only key fails.
  - A new test's calls are reported and not compared.
  - The evidence line reaches the report, the trace and the PR body.
- **AC-5 Nondeterminism.**
  - Base runs twice before the session, and a key that varies is
    `parity_nondeterministic` before any session starts.
  - At the gate, a head-only flake is `parity_nondeterministic`, and a
    difference stable on both sides is `parity_differs`.
  - The controls applied are in the header and in the evidence line.
- **AC-6 Before spend.**
  - Each contract-side verdict, and each of the view's causes, is produced
    by its fixture before any session starts.
  - It escalates `contract_ambiguous`, and the next round's fix list
    never contains it.
- **AC-7 Views.**
  - The view runs in the base clone on both sides' values; a head-side
    edit to the view's module changes nothing.
  - A raising view is `parity_view_invalid`.
  - Degeneracy is reported.
- **AC-8 Environment guard.**
  - A manifest bump whose package keeps its old version in head's
    environment fails `parity_environment_unchanged`.
  - A bump in another ecosystem's manifest does not fail it.
  - The evidence line lists every differing version, or "none".
- **AC-9 Isolation.**
  - Recordings live under `<factory_root>/parity/`, outside every run
    dir, and a scripted session's attempt to write them leaves them
    byte-identical.
  - The staged recorder is re-copied before every gate run.
  - `SESSION_ENV_ALLOWLIST` and `AMBIENT_ENV_ALLOWLIST` are unchanged.
  - A tracked `.factory-parity/` path is `protected_path_touched`.
- **AC-10 Gate and cost.**
  - The stage runs only with a parity item.
  - A transparent recorder rides L0's test run (one suite run, asserted
    on the recorded commands).
  - A base cache hit runs no base suite.
  - Base drift rebuilds the base recording.
  - A contract with no parity item runs exactly the same commands as
    today.
- **AC-11 In-session tool.**
  - Registered only for parity tasks.
  - Compares the working tree with the stored base.
  - Says plainly when head's environment equals base's despite a
    manifest change.
  - The gate never reads its output.

**Mutations the reviewer should run:**

- A recorder failure counted as no coverage.
- Comparison ignores a base-only key.
- New-test keys compared.
- Nondeterminism judged on a head re-run only.
- A varying field masked instead of failed.
- The view applied in head's clone.
- A whole-fingerprint environment guard.
- A frontend-manifest false fail.
- A contract-side verdict sent to the fix list.
- Base recorded in the session clone.
- The gate reads the session tool's output.
- Run roots not normalised.
- Order-sensitive keys.
- Parity runs for a contract with no parity item.

**The unfair side** (each must pass):

- A legitimate bump whose only change is a version string, with a view.
- An internal rename.
- A red-first test added by the implementer.
- Concurrent calls reordered.
- A contract with no parity item, unchanged.

## 13. Owner decisions to confirm

1. **Split into a core (F-111) plus recorder and stack-readiness WOs**
   (F-112–F-116, numbers assumed). Built in the order
   F-111 → F-112 → F-113 → F-114, with Flutter when a Flutter client is
   on the horizon.
2. **No declared exceptions.** An intended difference leaves the contract
   visibly, or a view or adapter handles it.
3. **Views and project-local adapters exist on the merge-base and run in
   base's clone.**
4. **Contract-side verdicts are decided before spend and escalate**,
   never reaching the implementer.
5. **Default controls are `random` and `uuid`; `clock` is opt-in per
   item.**
6. **The pytest recorder requires Python 3.12+**, or the owner accepts
   the slower `sys.setprofile` fallback for 3.11.
7. **The in-session check arrives as a per-task tool now.** The standing
   `implementer.md` rule follows the bench re-baseline.
8. **The base-side cost is accepted:** one setup and two suite runs per
   new base, cached. Head usually costs nothing extra.
