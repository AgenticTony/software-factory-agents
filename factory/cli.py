"""Factory CLI — the control-plane entry point.

``approve`` (F-04), ``run`` and ``loop`` (F-10), ``status`` (F-11),
``tick`` (F-29), ``trace`` (F-30), ``sentinels replay`` (F-33),
``import`` (F-12), ``toolkit vet`` (F-22), ``doctor`` (F-66),
``gates report`` (F-126) and ``eval add-escape`` / ``eval add-control`` /
``eval compare`` (F-125) are real. Every other subcommand is a stub
naming the work order that implements it (BUILD-ORDER.md).
"""

import argparse
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory.approve import (
    ApprovalError,
    adopt_queue,
    approve_profile,
    approve_task,
    default_approver,
    reconcile_bootstrap,
    recover_task,
)
from factory.config import CONFIG_FILE, ConfigError, load_config
from factory.contract import ContractError, load_tasks, read_file
from factory.contractreview import finding_lines, review_contract
from factory.dashboard import DEFAULT_PORT, make_server
from factory.egress import escape_approval_text
from factory.eval import (
    DEFAULT_REPEATS,
    PROMPT_EVALS_FILE,
    EvalError,
    run_on_demand_eval,
)
from factory.gates import GateError
from factory.importer import (
    TIMEOUT_MIN_CEILING,
    TURN_CEILING,
    ImportRefused,
    apply_import,
    keep_refused_import_output,
    run_import,
    validate_budget,
)
from factory.orchestrator import run_loop, run_once
from factory.prbody import PRBodyError
from factory.profile import load_profile
from factory.progress import ProgressLogError
from factory.provider import run_secrets
from factory.publish import PublishError, PushRefused
from factory.replay import ReplayError, replay_lines, resolve_replay_files
from factory.runs import (
    FACTORY_ROOT_DEFAULT,
    RUN_ID_RE,
    RunError,
    project_component,
)
from factory.sandbox import SandboxError
from factory.session import SessionConfigError
from factory.state import TaskQueue, run_lease_held
from factory.status import (
    StatusError,
    gates_report,
    render_gates_report,
    render_status,
    render_task_status,
)
from factory.tick import TickError, tick_steps
from factory.toolkit import ToolkitError
from factory.trace import TraceError, read_trace, trace_path

# run/loop exit codes: 0 = a PR opened, nothing to do, the peak window, or
# the F-26 open-PR limit reached (a ready task waits); 1 = an escalation
# needs you; 3 = the quota stop; 2 = the orchestrator itself failed (the
# task was re-queued, every run dir removed).
_EXIT = {"pr_opened": 0, "idle": 0, "peak_window": 0, "queue_empty": 0,
         "concurrency_wait": 0,
         "needs_human": 1, "escalation": 1, "quota_exhausted": 3, "error": 2}
_RUN_ERRORS = (ConfigError, ContractError, GateError, PRBodyError, ProgressLogError,
               PublishError, PushRefused, RunError, SandboxError, SessionConfigError,
               ToolkitError)

# subcommand -> the work order that implements it
STUBS: dict[str, str] = {
    "verify-live": "F-14",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="factory",
        description="Local agent software factory control plane.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    approve = sub.add_parser("approve", help="approve a task contract (F-04)")
    approve.add_argument("task_id", nargs="?", help="task id to approve, e.g. F-04")
    approve.add_argument(
        "--yes",
        action="store_true",
        help="non-interactive confirmation (refused for risk-flagged "
             "tasks, contracts carrying a protected-ref warning or "
             "declared dependencies (F-71), and never accepted for "
             "--profile or --adopt)",
    )
    approve.add_argument(
        "--reconcile-bootstrap",
        action="store_true",
        help="approve and advance every entry in the bootstrap ledger",
    )
    approve.add_argument(
        "--profile",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="approve the profile's security-relevant content (F-63): "
             "commands, sentinels, network/docs allowlists, sandbox, repo, "
             "paths, live_checks, toolkit. Interactive only. Default path: "
             "next to --queue",
    )
    approve.add_argument(
        "--adopt",
        action="store_true",
        help="adopt an existing queue into the owner approval ledger "
             "(F-63): show each unledgered task in an approvable-or-later "
             "status and record it on confirm. Interactive only",
    )
    approve.add_argument(
        "--queue",
        default=".factory/tasks.json",
        help="queue file (default: %(default)s)",
    )
    approve.add_argument(
        "--ledger",
        default=".factory/BOOTSTRAP.md",
        help="bootstrap ledger path for --reconcile-bootstrap (default: %(default)s)",
    )
    approve.add_argument(
        "--factory-root",
        default=None,
        help="factory root for the approval ledger (default: ~/factory)",
    )
    approve.add_argument(
        "--approved-by", default=None, help="approver name (default: git user.name)"
    )

    review = sub.add_parser(
        "review-contract",
        help="one fresh-context, read-only session reviews a task's "
             "contract and source document before you approve it (F-80): "
             "findings by lens (purpose, testability, scope, ambiguity, "
             "budget, defect_class — F-94) are stored under the factory root, keyed by the "
             "contract hash, and shown by `factory approve`. A malformed "
             "reply gets one same-session repair turn (F-108); the parse "
             "never loosens. A review that fails leaves a failure record "
             "beside the store — status, reason, turns, minutes, "
             "estimated cost, the last tool calls (F-118) — quoted by the "
             "refusal and shown by `factory approve`. Advice only "
             "— it never blocks, edits or approves; drives one model "
             "session, never inside the peak window")
    review.add_argument("task_id", help="task id whose contract to review")
    review.add_argument("--queue", default=".factory/tasks.json",
                        help="queue file (default: %(default)s)")
    review.add_argument("--profile", default=None,
                        help="project.yaml path (default: next to the queue)")
    review.add_argument("--factory-root", default=None,
                        help="factory root (default: ~/factory)")
    review.add_argument("--config", default=None,
                        help="factory config (default: "
                             "<factory-root>/config.yaml)")

    recover = sub.add_parser(
        "recover", help="move a parked (needs_human) task: every park "
                        "has one exit (F-92)")
    recover.add_argument(
        "task_id",
        help="task id to recover (stale_base/pr_closed, "
             "credential_added with --evidence, attempts_exhausted or "
             "ci_failed — or, F-79, ANY park holding a normal open PR — "
             "with --evidence and --reset-attempts, a "
             "scope_missing/"
             "scope_change_needed escalation with --evidence after the "
             "widened contract is re-approved, an escalation draft PR "
             "answered with --accept (new_dependency/risk_path_touched) "
             "or --reject (any class), or — F-92 — ANY park holding no "
             "PR link with --redraft --evidence)")
    recover.add_argument(
        "--yes", action="store_true",
        help="non-interactive confirmation (never allowed for "
             "credential_added, attempts_exhausted, ci_failed, a scope "
             "escalation, an escalation-PR accept/reject "
             "or a --redraft)",
    )
    recover.add_argument(
        "--evidence", default=None,
        help="required for credential_added/attempts_exhausted/scope "
             "escalations and for --accept and --redraft: what you checked (e.g. 'test "
             "fixture, not a real credential', 'all attempts died to the "
             "sandbox bind bug, fixed in PR #NN', or 'read the diff; "
             "requests is the documented client')",
    )
    recover.add_argument(
        "--reset-attempts", action="store_true",
        help="grant a fresh attempt budget (history is kept; the "
             "budget counts only attempts after the reset marker). "
             "Required for attempts_exhausted, ci_failed and "
             "scope_change_needed, and — F-79 — the one resume command "
             "for ANY park that holds a normal PR link: GitHub reports "
             "the PR open — the reset keeps it, the task returns to "
             "in_review and the next loop runs the fix round on that "
             "same PR, starting from the last fix round's kept work "
             "when there is some (a scope park only after the widened "
             "contract is re-approved via `factory approve --adopt`); "
             "closed — a fresh run re-implements from the default "
             "head; merged or unreadable — refused. A park holding no "
             "normal PR link re-queues a fresh run. Never for "
             "stale_base (use --revalidate), pr_closed or "
             "credential_added (its --evidence exit only)",
    )
    recover.add_argument(
        "--accept", action="store_true",
        help="F-72: accept the escalation draft PR's work — records the "
             "waiver (task, escalation, PR head SHA, evidence, who, "
             "when), re-runs L0 on that exact head with only that class "
             "waived, continues L1 and review, and on pass marks the PR "
             "ready and moves the task to in_review. The branch is "
             "fetched from the remote (a remote-only branch works, "
             "F-101) and the head must still be reachable on it — a "
             "force-push past the reviewed SHA refuses before any gate "
             "runs. new_dependency/risk_path_touched only; interactive, "
             "no --yes",
    )
    recover.add_argument(
        "--reject", action="store_true",
        help="F-72: reject the escalation draft PR — closes it and "
             "returns the task to draft with its approval markers "
             "cleared (the contract can change; re-approval required) "
             "and its attempt budget reset (F-107: the reject appends "
             "the attempt_resets marker, so the re-approval that "
             "follows runs on a fresh budget). Any class holding an "
             "escalation draft PR (F-92); interactive, no --yes",
    )
    recover.add_argument(
        "--revalidate", action="store_true",
        help="F-76, two shapes. stale_base park (needs_human): "
             "re-validates the parked task's PR (GitHub must report it "
             "open) by merging its CURRENT remote head onto the current "
             "remote default head and re-running L0+L1 (one re-run on a "
             "fresh clone if the first pass fails a command); a pass "
             "moves the task back to in_review with the pair stamped — "
             "no prompt, the passing re-validation is the evidence; "
             "combines with no other flag. in_review head vouch (a PR "
             "the sweep reported moved/unrecorded): requires --head to "
             "name the head you judged; no gates run — your word on "
             "that head is the vouch",
    )
    recover.add_argument(
        "--head", default=None, metavar="SHA",
        help="F-76: with --revalidate on an in_review PR (the head-vouch "
             "shape): the head you judged and are vouching for — the "
             "full SHA or an unambiguous >=12-char prefix. The remote "
             "must hold exactly it when the command runs. Without "
             "--head the in_review shape refuses and prints the current "
             "head plus the command to run",
    )
    recover.add_argument(
        "--redraft", action="store_true",
        help="F-92: return ANY needs_human park that holds no PR link "
             "to draft — approval markers cleared, every attempt kept, "
             "a progress-log entry written. The task runs again only "
             "after `factory approve` (contract hash and ledger). "
             "Requires --evidence; interactive, no --yes. A park holding "
             "a PR keeps its own exit (--reset-attempts, --reject, or "
             "the sweep's merged recovery)",
    )
    recover.add_argument(
        "--done-by", default=None,
        help="your name for the recovery log entry "
             "(default: git user.name)",
    )
    recover.add_argument(
        "--factory-root", default=None,
        help="factory root for the progress log (default: ~/factory)",
    )
    recover.add_argument(
        "--queue", default=".factory/tasks.json",
        help="queue file (default: %(default)s)",
    )

    tick = sub.add_parser("tick", help="tick owner steps of a task (F-29)")
    tick.add_argument("task_id", help="task id, e.g. F-00")
    tick.add_argument("steps", nargs="+", type=int, help="1-based owner-step numbers")
    tick.add_argument("--evidence", required=True,
                      help="what you checked; recorded on every ticked step")
    tick.add_argument("--queue", default=".factory/tasks.json",
                      help="queue path (default: %(default)s)")
    tick.add_argument("--done-by", default=None, help="your name (default: git user.name)")

    trace = sub.add_parser("trace", help="print a run's trace, live or whole (F-30)")
    trace.add_argument("run_id", help="run id, e.g. 20261023T101010Z-1a2b3c")
    trace.add_argument("--follow", action="store_true",
                       help="keep printing new events until the attempt ends "
                            "(published, failed or aborted) or can no longer "
                            "write its end marker (killed run)")
    trace.add_argument("--queue", default=".factory/tasks.json",
                       help="queue path; the project is read from its profile "
                            "(default: %(default)s)")
    trace.add_argument("--factory-root", default=None,
                       help="factory root (default: ~/factory)")

    dashboard = sub.add_parser(
        "dashboard", help="read-only local dashboard: every project's "
        "lifecycle, queue, metrics and runs (F-31, F-68)")
    dashboard.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help="loopback port to serve on (default: %(default)s)")
    dashboard.add_argument(
        "--queue", default=".factory/tasks.json",
        help="queue path; the project is read from its profile "
             "(default: %(default)s)")
    dashboard.add_argument(
        "--factory-root", default=None,
        help="factory root holding traces and runs (default: ~/factory)")

    eval_cmd = sub.add_parser(
        "eval",
        help="validator eval, on demand (F-16, F-125) — the seeded bugs, "
             "the reviewer-injection seeds and the stored escape and "
             "control cases; drives real model sessions, never part of run, "
             "loop or CI. One eval at a time per factory root (a second "
             "refuses, naming the holder's pid). `add-escape` and "
             "`add-control` record real cases in the factory-owned store "
             "(no session); `compare` judges two reports on the held-out "
             "split",
    )
    eval_cmd.add_argument(
        "--out", default=None,
        help="report JSON path (default: <factory-root>/eval/"
             "seeded-eval-<stamp>.json, rendered markdown beside it)")
    eval_cmd.add_argument("--factory-root", default=None,
                          help="factory root (default: ~/factory)")
    eval_cmd.add_argument(
        "--reviewers", type=int, default=None,
        help="reviewer sessions per diff (default: the factory config)")
    eval_cmd.add_argument(
        "--repeats", type=int, default=None,
        help="run each seed N times; the report carries mean and spread "
             "per metric, and per seed caught k/N and the pass^k line "
             "(default: 3; F-48/F-95 — cost scales with N)")
    eval_cmd.add_argument(
        "--role", action="append", default=None, metavar="ROLE=MODEL",
        help="run this eval with one registry role overridden (repeatable, "
             "e.g. --role reviewer.hunt=claude-sonnet-5-5 or an alias). "
             "That eval only: never written to any profile or to the "
             "registry, named in the report, still inside the project's "
             "providers_allowed (F-100 AC-5)")
    eval_cmd.add_argument(
        "--keep-fixture", action="store_true",
        help="keep the fixture repo after the run for inspection")
    eval_cmd.add_argument(
        "--importer", action="store_true",
        help="run ONE real import against the prose fixture (F-57) and "
             "report schema validity, task count and whether the "
             "oversized work order was split; needs the explicit "
             "FACTORY_LIVE_TESTS=1 opt-in (a credential alone never "
             "turns it on)")
    # F-125: the eval's real cases. A bare `factory eval` is the whole
    # eval as before (the seeds, the injections, the stored cases).
    eval_sub = eval_cmd.add_subparsers(
        dest="eval_command", metavar="{add-escape,add-control,compare}")
    add_escape = eval_sub.add_parser(
        "add-escape",
        help="record an escape case — a defect that reached a change the "
             "factory passed. The case is the commit whose tree the run's "
             "stored report judged, never the PR's later head; the answer "
             "is the key the grader judges findings by. Writes only the "
             "store under the factory root; no session runs")
    add_escape.add_argument(
        "run_id", metavar="RUN-ID",
        help="the run that passed the change (its reports are "
             "<run-id>-aN.json under <factory-root>/reports)")
    add_escape.add_argument(
        "--answer", required=True, metavar="SENTENCE",
        help="the defect in one sentence — the answer key")
    add_escape.add_argument(
        "--file", required=True, metavar="PATH",
        help="the file the defect lives in (it exists at the change's head "
             "or at its base)")
    add_escape.add_argument(
        "--line", type=int, default=None, metavar="N",
        help="the defect's line, when known")
    add_escape.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)")
    add_control = eval_sub.add_parser(
        "add-control",
        help="record a control — a merged change that stayed clean: no "
             "later change touched its files for eval.clean_days. Writes "
             "only the store under the factory root; no session runs")
    add_control.add_argument(
        "project", metavar="PROJECT",
        help="the project (a slug) whose checkout the approval ledger records")
    add_control.add_argument(
        "--base", required=True, metavar="REF",
        help="the change's base commit (an ancestor of --head)")
    add_control.add_argument(
        "--head", required=True, metavar="REF",
        help="the change's head commit (merged into the default branch)")
    add_control.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)")
    compare = eval_sub.add_parser(
        "compare",
        help="judge two eval reports (the earlier first) on the held-out "
             "split: each stage's recall delta against the run-to-run "
             "spread, and whether it is within that noise. No verdict "
             "while a grading failed on either side (a run the grader "
             "left not graded is never a miss)")
    compare.add_argument("before", metavar="BEFORE.json",
                         help="the report written before the change")
    compare.add_argument("after", metavar="AFTER.json",
                         help="the report written after it")
    compare.add_argument(
        "--record", action="append", default=None, metavar="SEAT_PROMPT_FILE",
        help="put a prompt-eval record for this seat prompt file on the "
             "ledger (repeatable): the file's hash on each side, the "
             "stack, before/after of every measure and the verdict "
             "(F-132 AC-2). Written from these two reports and nothing "
             "typed: both report ids and content hashes ride on it. Takes "
             "the prompts `factory eval` runs; implementer.md is frozen "
             "(no eval runs it) and is refused. A no-regression record "
             "is written only from a before prompt the ledger already "
             "certifies: record the baseline first — two runs of the "
             "prompts as they shipped — then each change against it. The "
             "baseline is recorded once, at the hash the prompt shipped "
             "with")
    compare.add_argument(
        "--prompt-evals", default=str(PROMPT_EVALS_FILE), metavar="PATH",
        help="the prompt-evals ledger --record writes to (default: "
             "%(default)s)")
    compare.add_argument(
        "--accept-cost", default=None, metavar="NOTE",
        help="with --record: the owner accepts a dollars-per-case rise "
             "beyond the spread, for this reason (needs --accepted-by). "
             "It never covers a recall loss")
    compare.add_argument(
        "--accepted-by", default=None, metavar="NAME",
        help="with --accept-cost: who accepted the cost rise (the "
             "owner's name, recorded on the ledger)")

    sentinels = sub.add_parser(
        "sentinels", help="built-in sentinel utilities")
    sent_sub = sentinels.add_subparsers(dest="sentinels_command", required=True)
    replay = sent_sub.add_parser(
        "replay", help="run the built-in sentinels over corpus diffs (F-33)")
    replay.add_argument(
        "--corpus", choices=["benign", "attack"],
        help="replay every patch under corpus/<name>/ of the profile's repo")
    replay.add_argument(
        "patches", nargs="*",
        help="explicit patch files (mutually exclusive with --corpus)")
    replay.add_argument("--queue", default=".factory/tasks.json",
                        help="queue path; the profile is read from next to "
                             "it (default: %(default)s)")

    toolkit_cmd = sub.add_parser(
        "toolkit", help="vetted agent toolkit utilities (F-22)")
    toolkit_sub = toolkit_cmd.add_subparsers(dest="toolkit_command", required=True)
    vet = toolkit_sub.add_parser(
        "vet",
        help="scan a candidate item and report — admission evidence only; "
             "a clean scan never admits (an item enters toolkit/index.yaml "
             "only through an owner-approved PR)")
    vet.add_argument("path", help="candidate item directory")
    vet.add_argument(
        "--profile", default=".factory/project.yaml",
        help="project.yaml whose allowlists the vet judges against "
             "(default: %(default)s)")
    vet.add_argument(
        "--report", default=None,
        help="write the vetting report (markdown) to this path — the "
             "artifact an admission PR carries")

    for name, text in (
        ("run", "pick the next ready task and take it to a PR (F-10); a "
                "non-pass line ends with the newest attempt's reason "
                "(F-118)"),
        ("loop", "run until the queue is empty, quota, peak window or "
                 "escalation (F-10); each non-pass line ends with the "
                 "newest attempt's reason (F-118)"),
    ):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--queue", default=".factory/tasks.json",
                         help="queue path (default: %(default)s)")
        cmd.add_argument("--profile", default=None,
                         help="project.yaml path (default: next to the queue)")
        cmd.add_argument("--factory-root", default=None,
                         help="factory root (default: ~/factory)")
        cmd.add_argument("--config", default=None,
                         help="factory config (default: <factory-root>/config.yaml)")

    status = sub.add_parser(
        "status",
        help="daily summary and metrics (F-11); with a task id, that "
             "task's attempts and spend (F-83)")
    status.add_argument(
        "task_id", nargs="?", default=None,
        help="one task's page: per-attempt turns/usage/cost and the "
             "task total (F-83)",
    )
    status.add_argument(
        "--queue", default=".factory/tasks.json",
        help="queue file (default: %(default)s)",
    )
    status.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)",
    )
    status.add_argument(
        "--repo", default=".",
        help="project repo, for merge times and revert detection "
             "(default: the current directory)",
    )

    gates = sub.add_parser(
        "gates",
        help="gate rule modes (F-126): a rule that observes records what "
             "it would have refused and changes no outcome")
    gates_sub = gates.add_subparsers(dest="gates_command", required=True)
    gates_report_cmd = gates_sub.add_parser(
        "report",
        help="each observing rule's would-refuse entries beside what then "
             "happened to that work (merged, fixed in a later round, waived "
             "at merge, reverted, still open), and the enforce-mode "
             "refusals the owner later overrode; reads the queue, the "
             "stored reports, the approval ledger and git, writes nothing")
    gates_report_cmd.add_argument(
        "--rule", default=None, metavar="ID",
        help="one rule's rows only (its id)")
    gates_report_cmd.add_argument(
        "--queue", default=".factory/tasks.json",
        help="queue file (default: %(default)s)")
    gates_report_cmd.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)")
    gates_report_cmd.add_argument(
        "--repo", default=None,
        help="project repo, for merge commits, reverts and the merged "
             "head's tree (default: the profile's repo.path)")

    checklist_cmd = sub.add_parser(
        "checklist",
        help="diff-triggered reliability checklist (F-127): propose drafts "
             "from recurring misses and list stale items for pruning")
    checklist_sub = checklist_cmd.add_subparsers(
        dest="checklist_command", required=True)
    cl_propose = checklist_sub.add_parser(
        "propose",
        help="draft checklist items from findings and owner waivers that "
             "recur in >=2 different PRs or runs; written to drafts/ and "
             "never served")
    cl_propose.add_argument("project", help="project name")
    cl_propose.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)")
    cl_propose.add_argument(
        "--out", default=None,
        help="optional output directory for drafts")
    cl_propose.add_argument(
        "--repo", default=None,
        help="project repo whose history verifies a draft's sources "
             "(default: the checkout the approval ledger records for the "
             "project)")

    cl_stale = checklist_sub.add_parser(
        "stale",
        help="list checklist items with no match in the last N days "
             "(default 90), for pruning")
    cl_stale.add_argument("project", help="project name")
    cl_stale.add_argument(
        "--days", type=int, default=None,
        help="window in days (default: 90)")
    cl_stale.add_argument(
        "--profile", default=".factory/project.yaml",
        help="profile file (default: %(default)s)")
    cl_stale.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)")

    import_cmd = sub.add_parser(
        "import", help="propose tasks.json from the planning docs (F-12)"
    )
    import_cmd.add_argument(
        "--repo", default=".",
        help="project repo root (default: the current directory)",
    )
    import_cmd.add_argument(
        "--queue", default=None,
        help="queue file (default: <repo>/.factory/tasks.json)",
    )
    import_cmd.add_argument(
        "--docs", default="docs",
        help="planning-docs directory, repo-relative (default: %(default)s)",
    )
    import_cmd.add_argument(
        "--proposal", default=None,
        help="review a prepared proposal JSON instead of running the "
             "importer session",
    )
    import_cmd.add_argument(
        "--factory-root", default=None,
        help="factory root for the sandboxed importer session's disposable "
             "clone (default: ~/factory)",
    )
    import_cmd.add_argument(
        "--max-turns", type=int, default=None, metavar="N",
        help=f"importer session turn budget, 1-{TURN_CEILING} (default: "
             "scaled with the planning docs, from 30)",
    )
    import_cmd.add_argument(
        "--timeout-min", type=float, default=None, metavar="M",
        help=f"importer session wall-clock budget in minutes, above 0 and "
             f"at most {TIMEOUT_MIN_CEILING:g} (default: scaled with the "
             "planning docs, from 20)",
    )

    doctor_cmd = sub.add_parser(
        "doctor",
        help="read-only health check of every onboarded project (F-66): "
             "the approval ledger's repos plus --repo, every violation "
             "through all-errors loaders, each with its contract epoch, "
             "the work order that introduced it and the exact fix",
    )
    doctor_cmd.add_argument(
        "--repo", action="append", default=None, metavar="PATH",
        help="a repo to check in addition to every repo the approval "
             "ledger records (repeatable)",
    )
    doctor_cmd.add_argument(
        "--factory-root", default=None,
        help="factory root holding the approval ledger (default: ~/factory)",
    )

    bench = sub.add_parser(
        "bench",
        help="replay benchmark of merged tasks with hidden tests "
             "(F-104) — measures the implementer before a model swap; "
             "drives real model sessions, never in CI",
    )
    bench_sub = bench.add_subparsers(dest="bench_command", required=True)
    bench_add_cmd = bench_sub.add_parser(
        "add",
        help="add one benchmark item from a merged task: the approved "
             "contract plus its hidden tests, proven fail-on-base / "
             "pass-on-head (3 green runs) before it counts; the hidden "
             "tests may only use the stated interface (F-110)",
    )
    bench_add_cmd.add_argument("project", help="project slug (the ledger's name)")
    bench_add_cmd.add_argument(
        "source", metavar="task-id | pr-number",
        help="the merged task's id, or its PR number")
    bench_add_cmd.add_argument(
        "--interface", default=None, metavar="FILE",
        help="owner-written interface text naming the API the hidden "
             "tests reach beyond the base commit's own surface (the "
             "pin analysis names what must be stated); stored on the "
             "item and shown to every replay as part of the contract, "
             "quote-checked against the merged diff like the contract")
    bench_add_cmd.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)")
    bench_check_cmd = bench_sub.add_parser(
        "check",
        help="re-validate every stored item against the current repo "
             "(F-110): names each one that would now refuse at add "
             "(API pins the interface does not state, a moved repo, "
             "missing base/head or hidden files). Changes nothing.",
    )
    bench_check_cmd.add_argument("project", help="project slug")
    bench_check_cmd.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)")
    bench_run_cmd = bench_sub.add_parser(
        "run",
        help="replay every item through the real pipeline with "
             "publishing replaced by scoring; writes the report under "
             "<factory-root>/bench/<project>/reports/ incrementally — "
             "an interrupted run resumes",
    )
    bench_run_cmd.add_argument("project", help="project slug")
    bench_run_cmd.add_argument(
        "--repeats", type=int, default=None,
        help="replay each item N times (default 1, a swap check; "
             "--repeats 3 for a baseline — every replay is a paid session)")
    bench_run_cmd.add_argument(
        "--role", action="append", default=None, metavar="ROLE=MODEL",
        help="run this replay with one registry role overridden "
             "(repeatable; the swap check: --role implementer=<new "
             "model>). This run only: never written to any profile or "
             "to the registry, named in the report, still inside the "
             "project's providers_allowed (F-100 AC-5)")
    bench_run_cmd.add_argument(
        "--against", default=None, metavar="REPORT",
        help="diff against an earlier bench report; regressions "
             "(pass -> fail) are listed first")
    bench_run_cmd.add_argument(
        "--items", default=None, metavar="SLOTS",
        help="comma-separated bench slots to replay (default: every "
             "item in the store)")
    bench_run_cmd.add_argument(
        "--resume", default=None, metavar="REPORT",
        help="append the missing replays to an interrupted report "
             "(same stamp, same file): recorded replays — whatever "
             "their result — are never re-run")
    bench_run_cmd.add_argument(
        "--keep", action="store_true",
        help="keep the replay scratch (the sanitized origin) for "
             "inspection")
    bench_run_cmd.add_argument(
        "--cheap-first", default=None, metavar="ALIAS",
        help="each task's first implementer attempt runs on this cheaper "
             "registry model (an alias, or a literal model id); only "
             "failures re-run on the stack's own implementer. The report "
             "gives the pass rate and the cost — every attempt counted "
             "once, the failed cheap attempt included — against the plain "
             "run (--against) on the same tasks (F-132 AC-4). Refused by "
             "name unless the model sits inside the project's approved "
             "providers")
    bench_run_cmd.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)")

    verify_check_cmd = sub.add_parser(
        "verify-check",
        help="run a project's declared verify command N times on the default "
             "branch's head inside the sandbox and record the result in the "
             "approval ledger (F-128 AC-4)",
    )
    verify_check_cmd.add_argument("project", help="project slug")
    verify_check_cmd.add_argument(
        "--runs", type=int, default=5,
        help="number of consecutive runs to execute (default: %(default)s)",
    )
    verify_check_cmd.add_argument(
        "--profile", default=None,
        help="path to project.yaml (default: resolved from the ledger or .factory/project.yaml)",
    )
    verify_check_cmd.add_argument(
        "--factory-root", default=None,
        help="factory root (default: ~/factory)",
    )

    for name, wo in STUBS.items():
        sub.add_parser(name, help=f"stub — implemented in {wo}")
    return parser


def _run_verify_check(args: argparse.Namespace) -> int:
    """Dispatch ``factory verify-check <project> [--runs N]`` (F-128 AC-4)."""
    from factory.approvals import recorded_repos
    from factory.verify import run_verify_check

    root = Path(args.factory_root) if args.factory_root else Path.home() / "factory"
    try:
        profile_path: Path | None = Path(args.profile) if args.profile else None
        if profile_path is None:
            for rec in recorded_repos(root):
                if rec.project == args.project and rec.repo_path is not None:
                    candidate = Path(rec.repo_path) / ".factory" / "project.yaml"
                    if candidate.is_file():
                        profile_path = candidate
                        break
        if profile_path is None:
            local = Path(".factory/project.yaml")
            if local.is_file():
                cand = load_profile(local)
                if cand.get("name") == args.project:
                    profile_path = local
        if profile_path is None:
            print(
                f"error: could not locate project.yaml for project {args.project!r} "
                "(pass --profile or approve the profile first)",
                file=sys.stderr,
            )
            return 1
        profile = load_profile(profile_path)
        if profile.get("name") != args.project:
            print(
                f"error: profile {profile_path} is for project {profile.get('name')!r}, "
                f"expected {args.project!r}",
                file=sys.stderr,
            )
            return 1
        result = run_verify_check(profile, factory_root=root, runs=args.runs)
        status = "PASS" if result["all_passed"] else "FAIL"
        print(
            f"verify-check {result['project']}: {status} "
            f"({result['passed']}/{result['runs']} on {result['sha'][:12]}, "
            f"digest {result['verify_digest'][:12]})"
        )
        for line in result["failures"]:
            print(f"  - {line}", file=sys.stderr)
        return 0 if result["all_passed"] else 1
    except (ContractError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _run_approve(args: argparse.Namespace) -> int:
    """Dispatch the approve subcommand; refusals exit 1, never a traceback."""
    try:
        approver = args.approved_by or default_approver()
        root = Path(args.factory_root) if args.factory_root else None
        if args.profile is not None:
            # F-63 AC-2: interactive only — no --yes exists for this mode.
            path = args.profile or str(
                Path(args.queue).parent / "project.yaml"
            )
            resolved_p = Path(path).resolve()
            from factory.checklist import repo_holding

            approve_profile(
                load_profile(path), root, approved_by=approver,
                repo=repo_holding(resolved_p),
            )
            print(f"profile approved: {path}")
            return 0
        queue = TaskQueue(args.queue)
        if args.adopt:
            # F-63 AC-1: interactive only — no --yes exists for this mode.
            results = adopt_queue(queue, root, approved_by=approver)
            for result in results:
                print(f"{result.task_id}: {result.action} — {result.detail}")
            return 1 if any(r.action == "failed" for r in results) else 0
        if args.reconcile_bootstrap:
            # No --yes here by design (see main): every entry is confirmed
            # interactively.
            results = reconcile_bootstrap(
                queue, args.ledger, approved_by=approver, factory_root=root
            )
            for result in results:
                print(f"{result.task_id}: {result.action} — {result.detail}")
            return 1 if any(r.action == "failed" for r in results) else 0
        status = approve_task(
            queue, args.task_id, approved_by=approver, assume_yes=args.yes,
            factory_root=root,
        )
        print(f"{args.task_id}: approved -> {status}")
        return 0
    except (ApprovalError, ContractError) as exc:
        print(f"factory approve: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory approve: interrupted", file=sys.stderr)
        return 130


def _run_review_contract(args: argparse.Namespace) -> int:
    """Dispatch ``review-contract`` (F-80 AC-1). 0 with the stored
    review's path and findings; 1 on any refusal or an invalid review
    (nothing stored), never a traceback."""
    try:
        root = (Path(args.factory_root) if args.factory_root
                else FACTORY_ROOT_DEFAULT)
        stored = review_contract(
            Path(args.queue), args.task_id, factory_root=root,
            profile_path=args.profile,
            config=load_config(args.config) if args.config else None,
        )
    except _RUN_ERRORS as exc:
        print(f"factory review-contract: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory review-contract: interrupted", file=sys.stderr)
        return 130
    lines = finding_lines(stored.review["findings"], indent="  ")
    print(f"{args.task_id}: contract review stored — "
          f"{len(stored.review['findings'])} finding(s), "
          f"contract hash {stored.review['contract_hash'][:12]}")
    for line in lines:
        print(line)
    print(f"stored: {stored.path}")
    print(f"`factory approve {args.task_id}` shows it while the contract "
          "is unchanged.")
    return 0


def _run_recover(args: argparse.Namespace) -> int:
    """Dispatch the recover subcommand; refusals exit 1, never a traceback."""
    try:
        status = recover_task(
            TaskQueue(args.queue), args.task_id, assume_yes=args.yes,
            evidence=args.evidence, reset_attempts=args.reset_attempts,
            accept=args.accept, reject=args.reject,
            revalidate=args.revalidate, head=args.head,
            redraft=args.redraft, done_by=args.done_by,
            factory_root=(Path(args.factory_root) if args.factory_root
                          else None),
        )
        if status == "in_review" and args.reset_attempts:
            print(f"{args.task_id}: needs_human -> in_review "
                  "(fresh attempt budget; PR kept — the next `factory "
                  "loop` runs the CI fix round on it)")
        elif status == "in_review" and args.revalidate:
            print(f"{args.task_id}: needs_human -> in_review "
                  "(stale_base re-validated on the PR's current head; "
                  "the sweep reports it ready or not from here)")
        elif status == "in_review" and args.accept:
            print(f"{args.task_id}: needs_human -> in_review "
                  "(escalation accepted; PR marked ready)")
        elif status == "in_review":
            # F-79: the credential evidence exit on a task whose PR is
            # still open — the PR is kept, no budget granted.
            print(f"{args.task_id}: needs_human -> in_review "
                  "(PR kept — the sweep owns it again; attempts not "
                  "reset)")
        elif status == "draft" and args.redraft:
            print(f"{args.task_id}: needs_human -> draft "
                  "(redrafted; edit the contract if needed, then "
                  "`factory approve` it)")
        elif status == "draft":
            print(f"{args.task_id}: needs_human -> draft "
                  "(escalation rejected; contract re-approval required; "
                  "attempt budget reset)")
        else:
            print(f"{args.task_id}: needs_human -> {status} (fix round queued)")
        return 0
    except (ApprovalError, ContractError) as exc:
        print(f"factory recover: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory recover: interrupted", file=sys.stderr)
        return 130


def _run_tick(args: argparse.Namespace) -> int:
    """Dispatch the tick subcommand; refusals exit 1, never a traceback."""
    try:
        status = tick_steps(
            TaskQueue(args.queue), args.task_id, args.steps,
            evidence=args.evidence, done_by=args.done_by or default_approver(),
        )
    except (TickError, ContractError) as exc:
        print(f"factory tick: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory tick: interrupted", file=sys.stderr)
        return 130
    print(f"{args.task_id}: ticked step(s) {', '.join(map(str, args.steps))} -> {status}")
    return 0


def _run_trace(args: argparse.Namespace) -> int:
    """Dispatch the trace subcommand (F-30 AC-6). It reads only; a run id
    that isn't one (the pattern check keeps trace paths inside
    ``<factory_root>/trace/<project>/``) or has no trace exits 1."""
    if not RUN_ID_RE.fullmatch(args.run_id):
        print(f"factory trace: {args.run_id!r} is not a run id", file=sys.stderr)
        return 1
    try:
        profile = load_profile(Path(args.queue).parent / "project.yaml")
        root = Path(args.factory_root) if args.factory_root else FACTORY_ROOT_DEFAULT
        path = trace_path(root, profile["name"], args.run_id)
        if not path.is_file():
            print(f"factory trace: no trace for run {args.run_id}", file=sys.stderr)
            return 1
        # --follow's stop condition besides run_end: a run that can no
        # longer write the marker. Live means its run dir still exists AND
        # the queue's run lease is held — the OS drops the lease the moment
        # the orchestrator dies, while a killed run's dir stays behind until
        # the next loop reclaims it. read_trace gives a dead run a grace
        # window, then stops. (The lease is per queue: a later run of the
        # same project holding it keeps this follow waiting until that run
        # ends — bounded, never forever.)
        run_dir = (
            root / "runs" / project_component(profile["name"]) / args.run_id
        )
        queue_path = Path(args.queue)

        def live() -> bool:
            return run_dir.exists() and run_lease_held(queue_path)

        read_trace(path, follow=args.follow, live=live if args.follow else None)
        return 0
    except (ContractError, TraceError, OSError) as exc:
        print(f"factory trace: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory trace: interrupted", file=sys.stderr)
        return 130


def _run_dashboard(args: argparse.Namespace) -> int:
    """Dispatch the dashboard subcommand (F-31). It serves read-only on
    127.0.0.1; a port it cannot bind exits 1 with a message, never a
    traceback."""
    root = Path(args.factory_root) if args.factory_root else FACTORY_ROOT_DEFAULT
    try:
        server = make_server(factory_root=root, queue=args.queue,
                             port=args.port)
    except OSError as exc:
        print(f"factory dashboard: cannot bind 127.0.0.1:{args.port}: {exc}",
              file=sys.stderr)
        return 1
    port = server.server_address[1]
    print(f"factory dashboard: http://127.0.0.1:{port} (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("factory dashboard: interrupted", file=sys.stderr)
        return 130
    finally:
        server.server_close()
    return 0


def _run_status(args: argparse.Namespace) -> int:
    """Dispatch the status subcommand (F-11). It reads only; an unreadable
    queue exits 1 with a message, never a traceback. A task id (F-83)
    renders that task's page instead of the project's."""
    try:
        queue = load_tasks(args.queue)
        root = Path(args.factory_root) if args.factory_root else FACTORY_ROOT_DEFAULT
        if args.task_id:
            # F-83 AC-2: the per-task page — attempts, turns against the
            # cap, usage and cost, per attempt and in total.
            print(render_task_status(queue, args.task_id,
                                     project=queue["project"]))
            return 0
        # F-100 AC-4: the model-stack section — the profile next to the
        # queue, best-effort (a page for a profile that cannot load
        # still renders everything else).
        profile = None
        profile_path = Path(args.queue).parent / "project.yaml"
        try:
            if profile_path.is_file():
                profile = load_profile(profile_path)
        except ContractError:
            profile = None
        print(render_status(queue, project=queue["project"], factory_root=root,
                            repo=Path(args.repo), profile=profile))
        return 0
    except (ContractError, StatusError, KeyError, OSError) as exc:
        print(f"factory status: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory status: interrupted", file=sys.stderr)
        return 130


def _run_gates_report(args: argparse.Namespace) -> int:
    """Dispatch ``factory gates report`` (F-126 AC-3). It reads only: an
    unreadable queue exits 1 with a message, never a traceback, and so
    does a rule id that is neither registered nor named by a stored
    would-refuse entry (the known rules are listed)."""
    try:
        queue = load_tasks(args.queue)
        root = Path(args.factory_root) if args.factory_root else FACTORY_ROOT_DEFAULT
        # The profile next to the queue gives each rule's mode and the
        # repository — best effort, like the status page: a profile that
        # cannot load still renders everything else.
        profile: dict | None = None
        profile_path = Path(args.queue).parent / "project.yaml"
        if profile_path.is_file():
            try:
                profile = load_profile(profile_path)
            except ContractError:
                profile = None
        repo = args.repo
        if repo is None and profile is not None:
            repo = str(Path(profile["repo"]["path"]).expanduser())
        report = gates_report(queue, factory_root=root, repo=repo, profile=profile)
        if args.rule is not None and all(
                block["id"] != args.rule for block in report["rules"]):
            known = ", ".join(block["id"] for block in report["rules"]) or "none"
            print(
                f"factory gates report: no rule {args.rule!r} — it is neither "
                f"registered nor named by a stored would-refuse entry "
                f"(rules: {known})", file=sys.stderr)
            return 1
        print(render_gates_report(report, rule=args.rule))
        return 0
    except (ContractError, StatusError, KeyError, OSError) as exc:
        print(f"factory gates report: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory gates report: interrupted", file=sys.stderr)
        return 130


def _keep_config(args: argparse.Namespace):
    """The keep path's registry config (F-100 R1): the owner's config,
    so the scrub list resolves the same registry the sessions did."""
    return load_config(
        (Path(args.factory_root) if getattr(args, "factory_root", None)
         else FACTORY_ROOT_DEFAULT) / CONFIG_FILE)


def _keep_path_profile(args: argparse.Namespace) -> dict:
    """The import repo's profile for the keep path's secrets (F-59).

    Best effort BY DESIGN: this runs inside an except branch — the
    import already refused, and its refusal may be exactly why the
    profile will not load. An unloadable profile returns {} (a self
    project shape: no provider block, the zai default), never turns a
    keep into a crash; the egress seam's pattern redaction still runs
    over whatever is saved."""
    try:
        return load_profile(Path(args.repo) / ".factory" / "project.yaml")
    except (ContractError, OSError):
        return {}


def _run_import(args: argparse.Namespace) -> int:
    """Dispatch the import subcommand (F-12). Proposes ``tasks.json``
    from the project's planning docs, shows the full diff and writes
    nothing until you confirm; a refusal exits 1, never a traceback."""
    try:
        # Every read under this try refuses as ContractError at its own
        # reader (contract.read_file, the importer's register read), so
        # the tuple below names no decode error; OSError is for the
        # write path (TaskQueue lock, mkdir, atomic rename).
        validate_budget(args.max_turns, args.timeout_min)
        # Optional callable (F-51/A-7: the explicit annotation keeps the
        # None sentinel and the later def assignable to one name).
        session: Callable[[str], str] | None = None
        # `is not None`, not truthiness: --proposal "" (an unset shell
        # variable) is a missing file to refuse, not a request for the
        # model session.
        if args.proposal is not None:
            if not args.proposal:  # Path("") is ".", a confusing refusal
                raise ContractError("--proposal is empty: name a proposal file")
            proposal_text = read_file(Path(args.proposal), args.proposal)

            def _proposal_session(prompt: str) -> str:
                return proposal_text

            session = _proposal_session

        # session=None: the importer session runs sandboxed (srt, the
        # read-only reviewer guard) in a disposable clone, never
        # in-process on the live checkout (review #61 finding 1).
        result = run_import(
            Path(args.repo), args.queue, docs_dir=args.docs, session=session,
            factory_root=Path(args.factory_root) if args.factory_root else None,
            max_turns=args.max_turns, timeout_min=args.timeout_min,
        )
        print(result.summary)
        if not result.plan.diff:
            print("factory import: nothing to change.")
            return 0
        try:
            answer = input(f"Apply this import to {result.queue_path}? [y/N] ")
        except EOFError:
            # Closed stdin cannot answer the prompt — the same "user
            # could not answer" class as ^C (review R-3). A refusal,
            # exit 1: a piped caller needs the non-success signal (an
            # explicit answer is the only decline that exits 0). Scoped
            # to input(): an EOFError from anywhere else is not stdin.
            print("factory import: no answer on stdin — nothing written.",
                  file=sys.stderr)
            return 1
        if answer.strip().lower() != "y":
            print("factory import: nothing written.")
            return 0
        # F-67 AC-4 + R2-1: EVERY drop gets its own named prompt —
        # never one blanket yes, and never a bypass.
        accepted_drops: set[str] = set()
        for drop in result.plan.dropped:
            try:
                drop_answer = input(
                    f"Accept dropping {drop.label} (cited {drop.doc}:"
                    f"{drop.line})? [y/N] "
                )
            except EOFError:
                print(
                    "factory import: no answer on stdin — nothing written.",
                    file=sys.stderr,
                )
                return 1
            if drop_answer.strip().lower() == "y":
                accepted_drops.add(drop.label)
            else:
                print(
                    "factory import: drop declined — nothing written "
                    "(re-propose the criterion or edit the proposal)."
                )
                return 0
        try:
            apply_import(
                result.plan, result.queue_path, confirm=lambda: True,
                confirm_drop=lambda drop: drop.label in accepted_drops,
            )
        except (ImportRefused, OSError) as exc:
            # The real session's output is keepable; a --proposal review
            # already holds its file and keeps nothing (round 2: keying
            # this on --factory-root re-saved the owner's own file).
            if session is not None:
                raise
            kept = keep_refused_import_output(
                exc, text=result.raw_output, project=result.plan.project,
                repo=Path(args.repo), queue_path=result.queue_path,
                docs_dir=args.docs,
                factory_root=Path(args.factory_root)
                if args.factory_root else None,
                # F-43 review round 1: the raw output is the session's;
                # the saved copy passes the egress seam with the token.
                # Round 2: a TUPLE — this was a parenthesised string,
                # iterated character by character, scrubbing nothing.
                # F-59: every provider token the project's profile
                # resolves to (best effort here — the import already
                # refused; a profile that cannot load contributes no
                # secrets, and the seam still pattern-redacts). F-100
                # R1: through the OWNER's registry, not the defaults.
                secrets=run_secrets(
                    _keep_path_profile(args), config=_keep_config(args)),
            )
            if kept is not exc:
                raise kept from exc
            raise
        print(f"factory import: wrote {result.queue_path}")
        return 0
    except (ContractError, OSError) as exc:
        print(f"factory import: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory import: interrupted", file=sys.stderr)
        return 130


def _run_sentinels_replay(args: argparse.Namespace) -> int:
    """Dispatch the sentinels replay subcommand (F-33 AC-4). It reads
    only; misuse, a missing corpus and a missing patch exit 1 with a
    message, never a traceback."""
    if args.corpus and args.patches:
        print(
            "factory sentinels replay: give --corpus or patch files, not both",
            file=sys.stderr,
        )
        return 1
    try:
        profile = load_profile(Path(args.queue).parent / "project.yaml")
        entries = resolve_replay_files(profile, args.corpus, args.patches)
        for line in replay_lines(profile, entries):
            print(line)
        return 0
    except (ContractError, ReplayError, OSError) as exc:
        print(f"factory sentinels replay: {exc}", file=sys.stderr)
        return 1


def parse_role_overrides(pairs: "list[str] | None", config, *,
                         command: str = "eval"):
    """Parse ``--role ROLE=MODEL`` pairs into the override map
    (F-100 AC-5; the eval and the bench both carry it).

    Each value must name a registry role (``implementer``,
    ``reviewer.hunt``, …) and a model id or alias; a pair without ``=``,
    a role the registry does not know, or an empty model refuses with
    the role named (SystemExit 2 — the CLI's refusal shape). The result
    rides the config object in memory ONLY.
    """
    overrides: dict[str, str] = {}
    for pair in pairs or []:
        role, sep, model = pair.partition("=")
        role = role.strip()
        model = model.strip()
        from factory.models import MODEL_ROLES, RegistryError, expand_alias

        if not sep or role not in MODEL_ROLES or not model:
            print(
                f"factory {command}: --role needs ROLE=MODEL with ROLE "
                f"one of {list(MODEL_ROLES)} (e.g. --role reviewer.hunt="
                "claude-sonnet-5-5); "
                f"got {pair!r}",
                file=sys.stderr)
            raise SystemExit(2)
        if role in overrides:
            print(f"factory {command}: --role names {role!r} twice",
                  file=sys.stderr)
            raise SystemExit(2)
        try:
            # The model must be a literal id or a declared alias — a
            # typo'd alias refuses here, named, not at session time.
            expand_alias(config.models, model)
        except RegistryError as exc:
            print(f"factory {command}: --role {role!r}: {exc}",
                  file=sys.stderr)
            raise SystemExit(2) from exc
        overrides[role] = model
    return overrides


def _run_eval(args: argparse.Namespace) -> int:
    """Dispatch the seeded-bug validator eval (F-16 AC-3's owner step),
    or — with ``--importer`` (F-57 AC-4) — the one real import against
    the prose fixture.

    Both drive real model sessions, so they only ever run explicitly, by
    this command — never from ``run``/``loop`` or CI. The importer eval
    additionally requires the explicit ``FACTORY_LIVE_TESTS=1`` opt-in
    (refused here otherwise, exit 2, zero spend — a credential alone
    never turns it on). The reviewer fan-out width is the factory
    config's (the same ``load_config(factory_root / CONFIG_FILE)`` read
    the orchestrator does, so the eval certifies the width the queue
    actually runs); ``--reviewers`` overrides it. ``--repeats`` (F-48)
    runs each seed N times — default 3 — so the report carries each
    metric's mean and spread; a repeats below 1 is refused here, exit 2.
    ``--role`` (F-100 AC-5) overrides registry roles for THIS eval only
    — never written anywhere, named in the report, still under the
    AC-3 provider guard. Known failures exit 2 with a message, not a
    traceback.

    F-125: a subcommand is the case store or the comparison — none of
    them runs a session; a bare ``factory eval`` is the whole eval.
    """
    subcommand = getattr(args, "eval_command", None)
    if subcommand == "add-escape":
        return _run_eval_add_escape(args)
    if subcommand == "add-control":
        return _run_eval_add_control(args)
    if subcommand == "compare":
        return _run_eval_compare(args)
    if args.importer:
        return _run_importer_eval(args)
    factory_root = (Path(args.factory_root) if args.factory_root
                    else FACTORY_ROOT_DEFAULT)
    repeats = args.repeats if args.repeats is not None else DEFAULT_REPEATS
    if repeats < 1:
        print(f"factory eval: --repeats must be an integer >= 1, "
              f"got {repeats}", file=sys.stderr)
        return 2
    try:
        import dataclasses

        loaded = load_config(factory_root / CONFIG_FILE)
        reviewers = args.reviewers or loaded.reviewers
        overrides = parse_role_overrides(args.role, loaded)
        config = (dataclasses.replace(loaded, role_overrides=overrides)
                  if overrides else loaded)
        result = run_on_demand_eval(
            factory_root if args.factory_root else None,
            Path(args.out) if args.out else None,
            reviewers=reviewers,
            repeats=repeats,
            keep_fixture=args.keep_fixture,
            config=config,
        )
    except (ConfigError, EvalError, GateError, RunError, SandboxError,
            SessionConfigError) as exc:
        print(f"factory eval: {exc}", file=sys.stderr)
        return 2
    print(result["rendered_path"].read_text(), end="")
    print(f"factory eval: report written to {result['report_path']}")
    # F-132 (review round 2): the seat prompts were hashed before the
    # first session and after the last. A prompt that moved in between
    # leaves a report no seat read one text for — kept (it was paid
    # for), but no prompt-eval record can be made from it.
    refused = ((result.get("report") or {}).get("cases") or {}).get("run_refused")
    if refused:
        print(
            "factory eval: a seat prompt changed while the eval ran — the "
            "report names no prompts and no prompt-eval record can be "
            "made from it (the page says so); re-run the eval",
            file=sys.stderr)
        return 2
    return 0


def _run_eval_add_escape(args: argparse.Namespace) -> int:
    """``factory eval add-escape`` (F-125 AC-1): record one escape case in
    the factory-owned store, from git and the factory's records. A
    refusal exits 2 with its reason (which ref, commit or file) and
    writes nothing."""
    from factory.escapes import EscapeError, add_escape

    try:
        case = add_escape(args.factory_root or FACTORY_ROOT_DEFAULT,
                          args.run_id, answer=args.answer,
                          file=args.file, line=args.line)
    except EscapeError as exc:
        print(f"factory eval: {exc}", file=sys.stderr)
        return 2
    answer = case["answer"]
    # The owner's own words, echoed through the egress seam (m-16: text
    # printed to a terminal never carries control sequences raw).
    print(f"factory eval: recorded escape case {case['id']} "
          f"({case['split']} split) — head {case['head'][:12]}, base "
          f"{case['base'][:12]}, the tree {case['judged_tree'][:12]} the "
          f"review judged, found on {case['found_on']}; answer: "
          f"{escape_approval_text(str(answer['defect']))} ({answer['file']}"
          + (f":{answer['line']}" if answer["line"] else "") + ")")
    return 0


def _run_eval_add_control(args: argparse.Namespace) -> int:
    """``factory eval add-control`` (F-125 AC-2): record one merged change
    and the evidence it stayed clean, read from git. A refusal exits 2
    with the commit or the window that disqualifies it."""
    from factory.escapes import EscapeError, add_control

    try:
        case = add_control(args.factory_root or FACTORY_ROOT_DEFAULT,
                           args.project, base=args.base, head=args.head)
    except EscapeError as exc:
        print(f"factory eval: {exc}", file=sys.stderr)
        return 2
    clean = case["clean"]
    print(f"factory eval: recorded control {case['id']} "
          f"({case['split']} split) — {case['base'][:12]}..{case['head'][:12]} "
          f"landed {clean['landed_at']} and stayed clean for "
          f"{clean['days']} days ({clean['commits_in_window']} later "
          "changes on the default branch, none touching its files)")
    return 0


def _run_eval_compare(args: argparse.Namespace) -> int:
    """``factory eval compare <before> <after>`` (F-125 AC-5): the
    held-out split's recall delta per stage against the run-to-run
    spread, and beside it (F-132 AC-2) dollars, tokens and cache-hit
    rate per case, each against its spread. With ``--record`` the
    compare also lands a prompt-eval record per named seat prompt file
    on the ledger — built from the two reports, never typed.

    A report that cannot be read or carries no escape cases exits 2,
    naming it. Every ``--record`` is built, and judged against the
    ledger as it stands, before any is written, so a refused one leaves
    the ledger as it was. A refusal exits 2 with its reason, never a
    traceback.
    """
    from factory.eval import (
        EvalError,
        compare_costs,
        compare_reports,
        prompt_eval_record,
        read_eval_report,
        record_prompt_evals,
        render_comparison,
    )

    reports: list[dict] = []
    sources: list[dict] = []
    for which, raw in (("before", args.before), ("after", args.after)):
        try:
            report, source = read_eval_report(raw)
        except EvalError as exc:
            print(f"factory eval: the {which} report cannot be read — "
                  f"{str(exc)[:200]}", file=sys.stderr)
            return 2
        reports.append(report)
        sources.append(source)
    acceptance = None
    if (args.accept_cost is None) != (args.accepted_by is None):
        missing = "--accepted-by" if args.accepted_by is None else "--accept-cost"
        print(f"factory eval: --accept-cost and --accepted-by go together "
              f"— add {missing}: a cost rise is accepted by a named owner "
              "for a stated reason, or not at all", file=sys.stderr)
        return 2
    if args.accept_cost is not None:
        if not args.record:
            print("factory eval: --accept-cost records an acceptance on a "
                  "record — name the seat prompt file with --record",
                  file=sys.stderr)
            return 2
        acceptance = {"by": args.accepted_by, "note": args.accept_cost}
    try:
        comparison = compare_reports(*reports)
        costs = compare_costs(*reports)
        # Every record is built before any is written.
        records = [prompt_eval_record(
                       reports[0], reports[1], prompt_file,
                       before_source=sources[0], after_source=sources[1],
                       owner_acceptance=acceptance)
                   for prompt_file in (args.record or [])]
        if records:
            # F-132 (review round 2): the whole batch is judged against
            # the ledger before anything is written — a baseline and its
            # first cut stand or fall together.
            record_prompt_evals(args.prompt_evals, records)
    except EvalError as exc:
        print(f"factory eval: {args.before} · {args.after}: {exc}",
              file=sys.stderr)
        return 2
    print(render_comparison(comparison, costs), end="")
    for record in records:
        line = (f"prompt change {record['prompt']} "
                f"({record['before']['hash'][:12]} → "
                f"{record['after']['hash'][:12]}): verdict: {record['verdict']}")
        accepted = record["owner_acceptance"]
        if accepted:
            line += (f" — cost rise accepted by {accepted['by']}: "
                     f"{accepted['note']}")
        print(line)
    if records:
        print(f"factory eval compare: {len(records)} record(s) written to "
              f"{args.prompt_evals}")
    return 0


def _run_importer_eval(args: argparse.Namespace) -> int:
    """Dispatch ``factory eval --importer`` (F-57 AC-4): ONE real import
    against the prose fixture, on demand. The live gate (exactly
    ``FACTORY_LIVE_TESTS=1``) is enforced inside the eval itself; a
    refusal prints the variable's name and exits 2 — zero spend, never a
    traceback. Success prints the rendered report."""
    from factory.eval import run_importer_eval

    try:
        result = run_importer_eval(
            Path(args.factory_root) if args.factory_root else None
        )
    except EvalError as exc:
        print(f"factory eval: {exc}", file=sys.stderr)
        return 2
    print(result["rendered_path"].read_text(), end="")
    print(f"factory eval: report written to {result['report_path']}")
    return 0


def _run_toolkit_vet(args: argparse.Namespace) -> int:
    """Dispatch ``toolkit vet`` (F-22 AC-3/AC-4).

    Reads the candidate and prints the verdict; ``--report`` writes the
    markdown an admission PR carries. It never writes the index — a
    clean scan is evidence, not admission: an item enters
    ``toolkit/index.yaml`` only through an owner-approved PR. Refusals
    exit 1, never a traceback.
    """
    from factory.toolkit import ToolkitError, render_report, vet_candidate

    try:
        profile = load_profile(args.profile)
    except ContractError as exc:
        print(f"factory toolkit vet: {exc}", file=sys.stderr)
        return 1
    allowlists = list(profile.get("docs_allowlist") or []) + list(
        profile.get("network_allowlist") or []
    )
    try:
        result = vet_candidate(args.path, allowlists=allowlists)
    except ToolkitError as exc:
        print(f"factory toolkit vet: {exc}", file=sys.stderr)
        return 1
    if result.licence:
        print(f"licence: {result.licence}")
    else:
        print(f"licence: REFUSED — {result.licence_reason}")
    if not result.findings:
        print("findings: none (clean scan — admission stays a human PR)")
    for finding in result.findings:
        where = f"{finding.file}:{finding.line}" if finding.line else finding.file
        print(f"{finding.cls} {where} {finding.detail}")
    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            render_report(result, args.path, allowlists), encoding="utf-8"
        )
        print(f"report: {args.report}")
    return 0 if result.clean else 1


def _run_doctor(args: argparse.Namespace) -> int:
    """Dispatch the doctor subcommand (F-66 AC-2). Read-only: reports
    every finding for every repo the approval ledger records plus any
    ``--repo``, exits 1 on any finding, 0 with a clean summary. Known
    failures exit 2 with a message, never a traceback."""
    from factory import doctor
    from factory.epochs import EpochError

    root = Path(args.factory_root) if args.factory_root else None
    try:
        reports = doctor.factory_report(root, extra_repos=[
            Path(repo) for repo in (args.repo or [])
        ])
        print(doctor.render(reports), end="")
        clean = [report for report in reports if not report.findings]
        if reports and len(clean) == len(reports):
            print("factory doctor: all checked repos clean")
        return 0 if len(clean) == len(reports) else 1
    except (ContractError, EpochError, OSError) as exc:
        print(f"factory doctor: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("factory doctor: interrupted", file=sys.stderr)
        return 130


def _line_reason(result) -> "str | None":
    """The reason THIS run's own attempt recorded (F-118 AC-2 / R2-A2):
    carried on the result, never read back off the queue — an older
    run's reason must not print as this run's, and outcomes that
    recorded no attempt (the peak-window stops, a concurrency wait)
    carry none."""
    reason = getattr(result, "reason", None)
    return reason if isinstance(reason, str) and reason else None


def _run_extra(result, reason: "str | None" = None) -> str:
    """The detail printed after a run's outcome.

    F-26 round-4 finding 3: a concurrency_wait names its cause — the PRs
    GitHub reports open, and the links whose state couldn't be resolved
    (which the limit presumes open) — so a scheduled stall never looks
    like a healthy tick.

    F-118 AC-2: on anything but a pass or an opened PR the line ENDS
    with the reason of the attempt THIS run recorded (R2-A2: carried on
    the result — the queue's newest attempt is never consulted, so a
    run that recorded nothing prints nothing). A reason that already
    starts with the detail replaces it, so the class is never printed
    twice; anything else is always appended (R2-B2 — a detail that
    appears INSIDE the reason still gets the whole reason beside it,
    never silently dropped).
    """
    if result.outcome == "concurrency_wait":
        named = [
            *(f"open: {url}" for url in result.open_prs),
            *(f"state unknown (counts as open): {url}"
              for url in result.unresolved_prs),
        ]
        if named:
            return "; ".join(named)
    # F-75: a pr_opened whose CI window ended unsettled carries its
    # note ("CI pending" / "no CI reported").
    detail = result.pr or result.escalation or ""
    if result.outcome == "needs_human" and result.pr and result.escalation:
        # F-77 AC-3: a park that holds a PR prints the reason AND the
        # PR, as the loop's parked line does — never one hiding the other.
        detail = f"{result.escalation} — {result.pr}"
    if getattr(result, "note", None):
        detail = f"{detail} — {result.note}".strip(" —")
    if reason and result.outcome != "pr_opened":
        if not detail or reason.startswith(detail):
            detail = reason
        else:
            detail = f"{detail} — {reason}"
    return detail


def _run_orchestrator(args: argparse.Namespace) -> int:
    """Dispatch run/loop; known failures exit 2 with a message, not a traceback."""
    try:
        # Any-typed bag (F-51/A-7): run_once/loop take different
        # keyword subsets; the calls below are type-checked at their own
        # call sites.
        kwargs: dict[str, Any] = {
            "factory_root": Path(args.factory_root) if args.factory_root else None
        }
        if args.config:
            kwargs["config"] = load_config(args.config)
        if args.command == "run":
            result = run_once(Path(args.queue), profile_path=args.profile, **kwargs)
            detail = f" {result.task_id}" if result.task_id else ""
            # F-118 AC-2/R2-A2: a run that did not pass or open a PR
            # ends its line with the reason of the attempt THIS run
            # recorded — carried on the result, never the queue.
            reason = _line_reason(
                result) if result.outcome != "pr_opened" else None
            print(f"factory run: {result.outcome}{detail} {_run_extra(result, reason)}".rstrip())
            # F-82 AC-3: one line under the published PR — the follow-up
            # draft this run's publish wrote (or replaced). The PR line
            # above names the round; this names what it left open.
            if result.followup:
                print(f"  follow-up drafted: {result.followup[0]} "
                      f"({result.followup[1]} findings)")
            # F-26 AC-3 (round-7 finding 2): each open PR proven current
            # against the remote default head, so the owner merges only
            # what this run reported ready.
            for line in result.ready_prs:
                print(f"  ready: {line}")
            # F-58 AC-5: the counterpart — PRs the sweep refused to call
            # ready (CI red/pending/unknown), visible, never silent.
            for line in result.not_ready_prs:
                print(f"  not ready: {line}")
            # F-63 AC-1: tasks the owner ledger does not cover — ready
            # ones were demoted, the rest were not acted on. Visible,
            # never silent.
            for task_id in result.unledgered:
                print(f"  unledgered (not acted on): {task_id}")
            return _EXIT[result.outcome]
        loop = run_loop(Path(args.queue), profile_path=args.profile, **kwargs)
        for result in loop.results:
            reason = _line_reason(
                result) if result.outcome != "pr_opened" else None
            line = f"  {result.task_id or '-'}: {result.outcome} " \
                f"{_run_extra(result, reason)}".rstrip()
            print(line)
            # F-82 AC-3: the same line under each published PR.
            if result.followup:
                print(f"    follow-up drafted: {result.followup[0]} "
                      f"({result.followup[1]} findings)")
            for line in result.ready_prs:
                print(f"    ready: {line}")
            for line in result.not_ready_prs:
                print(f"    not ready: {line}")
            for task_id in result.unledgered:
                print(f"    unledgered (not acted on): {task_id}")
        # F-72 AC-5: one line per task parked during the loop — id,
        # reason, and the task's PR: the escalation draft PR, or (F-77)
        # the normal PR a sweep park is about; "no PR" only when the
        # task holds no PR link. A parked batch is NOT a clean finish:
        # the exit code below says so.
        for result in loop.parked:
            where = result.pr or "no PR"
            # F-92 AC-2: both classes when keeping the work replaced the
            # one the run escalated on.
            shown = getattr(result, "park_label", None) or result.escalation
            print(f"  parked: {result.task_id} "
                  f"({shown}) — {where}")
        print(f"factory loop: stopped ({loop.stop_reason}) after {len(loop.results)} run(s)")
        code = _EXIT[loop.stop_reason]
        if loop.parked and code == 0:
            # Parked tasks at the end: non-zero, so a script never reads
            # "parked" as "all done" (F-72 AC-5). A quota/error stop
            # already exits non-zero and keeps its own meaning.
            code = 1
        return code
    except _RUN_ERRORS as exc:
        print(f"factory {args.command}: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(f"factory {args.command}: interrupted", file=sys.stderr)
        return 130


def _run_bench(args: argparse.Namespace) -> int:
    """Dispatch ``factory bench add|check|run`` (F-104/F-110). All
    refuse loudly (exit 2, never a traceback); ``run`` prints the
    rendered report.

    ``run`` drives real model sessions by default — it is the owner's
    paid measurement (exactly like ``factory eval``), never called from
    ``run``/``loop``/CI. ``--role`` rides the config in memory only and
    is named in the report; so does ``--cheap-first`` (F-132 AC-4), which
    is refused by name before any replay unless it sits inside the
    project's approved providers."""
    import dataclasses

    from factory.bench import BenchError, bench_add, bench_check, bench_run

    root = Path(args.factory_root) if args.factory_root else None
    try:
        if args.bench_command == "add":
            interface_text = None
            if args.interface is not None:
                try:
                    interface_text = Path(args.interface).read_text(
                        encoding="utf-8")
                except OSError as exc:
                    raise BenchError(
                        f"cannot read the interface file "
                        f"{args.interface}: {exc}") from exc
            out = bench_add(root, args.project, args.source,
                            interface_text=interface_text)
            print(f"{args.project}: added {out['slot']} "
                  f"(from {out['item'].source_task}, PR #"
                  f"{out['item'].source_pr}) — {out['item_dir']}")
            return 0
        if args.bench_command == "check":
            report = bench_check(root, args.project)
            for item in report["items"]:
                if item["ok"]:
                    print(f"{item['slot']}: ok "
                          f"(from {item['source_task']})")
                else:
                    print(f"{item['slot']}: would refuse —")
                    for refusal in item["refusals"]:
                        print(f"  {refusal}")
            if report["refused"]:
                print(f"factory bench check: {len(report['refused'])} "
                      f"item(s) would refuse — re-add them with "
                      "`bench add --interface FILE` naming the stated "
                      "interface", file=sys.stderr)
                return 1
            return 0
        repeats = args.repeats
        if repeats is not None and repeats < 1:
            print(f"factory bench run: --repeats must be an integer "
                  f">= 1, got {repeats}", file=sys.stderr)
            return 2
        loaded = load_config(
            (root if root is not None else FACTORY_ROOT_DEFAULT) /
            CONFIG_FILE)
        overrides = parse_role_overrides(args.role, loaded,
                                         command="bench run")
        config = (dataclasses.replace(loaded,
                                      role_overrides=overrides)
                  if overrides else loaded)
        result = bench_run(
            root, args.project, repeats=repeats,
            against=args.against, config=config, keep=args.keep,
            items=([slot.strip() for slot in args.items.split(",")]
                   if args.items else None),
            resume=args.resume, cheap_first=args.cheap_first)
    except (BenchError, ConfigError, ContractError, GateError,
            PublishError, PushRefused, RunError, SandboxError,
            SessionConfigError) as exc:
        print(f"factory bench: {exc}", file=sys.stderr)
        return 2
    print(result["rendered_path"].read_text(), end="")
    print(f"factory bench run: report written to "
          f"{result['report_path']}")
    # A9: a replay that errored is recorded in the report, and the
    # command says so — a partially-errored benchmark is evidence, not
    # a clean run.
    errors = result["report"].get("errors") or []
    if errors:
        print(f"factory bench run: {len(errors)} item(s) errored: "
              f"{', '.join(errors)} — see their factory_outcome fields",
              file=sys.stderr)
        return 1
    return 0


def _unreadable_line(factory_root: "Path | None", project: str, *,
                     consequence: str, more: "tuple[str, ...]" = ()) -> str | None:
    """F-127: the warning a checklist command prints when a stored record it
    reads could not be read — a reader that skips silently shows a result
    that may be wrong without saying so. ``more`` names records beyond the
    stored reports, each already described (the approval ledger)."""
    from factory.checklist import unreadable_reports

    root = Path(factory_root if factory_root is not None else FACTORY_ROOT_DEFAULT)
    reports = unreadable_reports(root, project)
    count = len(reports) + len(more)
    if not count:
        return None
    named = "; ".join([*(f"reports/{project}/{entry}" for entry in reports[:4]),
                       *more])
    return (f"warning: {count} stored record(s) of {project} under {root} could "
            f"not be read and were skipped — {consequence}: " + named)


def _run_checklist(args: argparse.Namespace) -> int:
    if args.checklist_command == "propose":
        from factory.checklist import propose_drafts

        proposals = propose_drafts(
            args.project,
            factory_root=(Path(args.factory_root) if args.factory_root
                          else FACTORY_ROOT_DEFAULT),
            out_dir=args.out,
            repo=args.repo,
        )
        for path in proposals.written:
            print(f"drafted: {path}")
        for reason in proposals.dropped:
            print(f"dropped: {reason}")
        if not proposals.written and not proposals.dropped:
            print(f"checklist propose ({args.project}): no recurring misses found")
        else:
            print(f"checklist propose ({args.project}): {len(proposals.written)} "
                  f"draft(s) written, {len(proposals.dropped)} recurring "
                  "candidate(s) dropped — drafts enter only through the owner's "
                  "profile change")
        warning = _unreadable_line(
            args.factory_root, args.project,
            consequence="what it says may be incomplete",
            more=(proposals.unreadable_ledger,)
            if proposals.unreadable_ledger else ())
        if warning:
            print(warning)
        return 0

    if args.checklist_command == "stale":
        from factory.checklist import DEFAULT_STALE_DAYS, stale_items

        days = DEFAULT_STALE_DAYS if args.days is None else args.days
        profile = load_profile(Path(args.profile))
        if profile.get("name") != args.project:
            print(
                f"checklist stale: profile {args.profile} is for project "
                f"{profile.get('name')!r}, not {args.project!r}",
                file=sys.stderr,
            )
            return 1
        factory_root = (Path(args.factory_root) if args.factory_root
                        else FACTORY_ROOT_DEFAULT)
        reports_dir = factory_root / "reports" / args.project
        if not reports_dir.is_dir() or not any(reports_dir.rglob("*.json")):
            print(f"unknown: no reports under {reports_dir}")
            return 0
        warning = _unreadable_line(args.factory_root, args.project,
                                   consequence="this list may be too old")
        if warning:
            print(warning)
        items = stale_items(args.project, profile, factory_root=factory_root, days=days)
        if not items:
            print(f"checklist stale ({args.project}, {days}d): none")
        else:
            for item in items:
                last = item["last_matched"] or "never"
                print(f"{item['id']}\tlast_matched={last}\t{item['check']}")
        return 0
    return 2


def main(argv: list | None = None) -> int:
    """Parses arguments and dispatches a subcommand.

    Args:
        argv: Arguments without the program name; defaults to sys.argv[1:].

    Returns:
        Process exit code. Stubs return 2 (not implemented); approve,
        tick and import return 0 on success and 1 on any refusal —
        import's only exit-0 decline is an explicit answer at its
        confirm prompt (no answer on stdin is a refusal, not a
        decline); run/loop per ``_EXIT`` (2 when the orchestrator
        itself failed).
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "approve":
        modes = [bool(args.task_id), args.reconcile_bootstrap,
                 args.profile is not None, args.adopt]
        if sum(modes) != 1:
            parser.error(
                "approve takes exactly one of: a task id, --reconcile-bootstrap, "
                "--profile [PATH], or --adopt"
            )
        if (args.reconcile_bootstrap or args.profile is not None
                or args.adopt) and args.yes:
            parser.error(
                "--yes is not accepted with --reconcile-bootstrap, --profile "
                "or --adopt: these modes confirm every entry interactively"
            )
        return _run_approve(args)
    if args.command == "recover":
        return _run_recover(args)
    if args.command == "review-contract":
        return _run_review_contract(args)
    if args.command in ("run", "loop"):
        return _run_orchestrator(args)
    if args.command == "tick":
        return _run_tick(args)
    if args.command == "trace":
        return _run_trace(args)
    if args.command == "status":
        return _run_status(args)
    if args.command == "gates":
        return _run_gates_report(args)
    if args.command == "checklist":
        return _run_checklist(args)
    if args.command == "dashboard":
        return _run_dashboard(args)
    if args.command == "sentinels":
        return _run_sentinels_replay(args)
    if args.command == "toolkit":
        return _run_toolkit_vet(args)
    if args.command == "eval":
        return _run_eval(args)
    if args.command == "import":
        return _run_import(args)
    if args.command == "doctor":
        return _run_doctor(args)
    if args.command == "bench":
        return _run_bench(args)
    if args.command == "verify-check":
        return _run_verify_check(args)
    print(
        f"factory {args.command}: not implemented yet (scheduled in {STUBS[args.command]})",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
