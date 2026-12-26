"""The attempt's bookkeeping: quota, spend and turns, the reason a round
ended, and the publish follow-up draft.

Moved whole from ``factory/orchestrator.py`` (F-55), except that
:func:`_record_publish_followup` is split at its first block into
:func:`_followup_findings` — the same statements, in order, behind a call —
so that no function here is over 150 lines. This module imports only from
the modules below it, never from the orchestrator.

The attempt's record itself, the reason builder and the decider behind it
(:func:`attempt_record`, :func:`_attempt_reason`, :func:`_decider_layer`)
moved later in the same slice. They read the registry's validated layer
names, so they take the built-in layers' callables as ``builtin_runs`` — a
required keyword-only argument, as the stored report does — and the
round's context and run state stand unannotated: they are the
orchestrator's, and cannot be named from here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, NamedTuple, Sequence, cast

from factory.contract import ContractError, budget_floor
from factory.egress import escape_approval_text, scrub_session_text
from factory.gates import GateError
from factory.l2 import L2Finding
from factory.pipeline.gatelayers import gate_layer_names
from factory.pipeline.progress import _progress_best_effort
from factory.pipeline.report import _numbered_findings
from factory.progress import ProgressLog
from factory.runs import now_iso
from factory.session import SessionRecord
from factory.siblings import followup_scope_refusal, normalise_path, tracked_paths
from factory.state import ConcurrentWriteError, StateError, TaskQueue, TransitionError

# F-122: the provider HTTP statuses that end a run as QUOTA, as data.
# A failed session whose ``api_status`` is one of these is quota whatever
# its ``reason`` says; one with any OTHER status is not quota, whatever
# its reason says; only a record with no status falls back to the text
# match below. Members, each from the provider's own error documentation
# (read 2026-12-04; .factory/BOOTSTRAP.md §F-122):
#   429 — rate limit, quota and an empty balance alike: Z.ai answers an
#         out-of-balance call as business code 1113 on HTTP 429
#         (docs.z.ai/api-reference/api-code), as it does its rate-limit
#         (1302), overload (1305) and plan-limit (1308..1321) codes;
#         Anthropic's ``rate_limit_error``, spend caps included
#         (platform.claude.com/docs/en/api/errors).
#   402 — payment: Anthropic's ``billing_error`` (the same page).
#   529 — Anthropic's ``overloaded_error`` (the same page): the API
#         cannot serve right now, and a run that carries on only spends
#         sessions against it.
# Deliberately NOT here: 503 (proxies and misconfigured endpoints answer
# 503 too — a broken setup must escalate, not requeue as quota), 500 and
# every other 5xx, timeouts, and every other 4xx. A quota error a
# provider reports on 400 (Bedrock's ServiceQuotaExceededException,
# Anthropic's organisation spend limit) therefore stays an ordinary
# failure: admitting 400 would requeue every malformed request as quota.
QUOTA_API_STATUSES = frozenset({402, 429, 529})

# The TEXT match, F-122's fallback for a record with no ``api_status``:
# a failed session whose reason names HTTP 429, a rate limit, a quota or
# a provider throttle (F-59: Bedrock's ThrottlingException — so F-64's
# quota requeue still works on the SAME provider, never as a fallback to
# another one). (?<!\d)429(?!\d), not \b429\b: the runner's reason is
# "api_error_429", and "_" is a word character. Never widened: a real
# failure (max turns, a crash) requeued as quota never escalates, which
# costs more than the attempts an unrecognised error burns.
_QUOTA = re.compile(
    r"(?<!\d)429(?!\d)|rate[ _-]?limit|quota|throttl", re.IGNORECASE)

# The reviewer seat's fixed parent-granted turn cap (F-64): sized and
# discussed with the other caps, which stay in factory/orchestrator.py.
REVIEWER_TURN_CAP = 40

# F-92 AC-2: the classes _keep_work writes IN PLACE of the class the run
# escalated on (the fence or gh refused the escalation PR). Their attempt
# carries ``original_escalation``; every recovery reads the park class
# through factory.state.park_class (original first).
KEEP_WORK_REPLACED = frozenset({"pr_create_failed", "publish_refused"})

def _followup_findings(l2, carried_siblings: "list[dict] | None", outside_diff,
                       repo: Path, base_ref: str, profile: dict, egress_secrets,
                       trace_append) -> "list[dict]":
    """The findings the publish's follow-up draft carries: the round's
    still-open L2 findings and the carried siblings their rulings keep.

    The first block of :func:`_record_publish_followup`, behind a call so
    that neither function is over 150 lines (F-55): the same statements in
    the same order, and that function's docstring says what each entry
    holds. A sibling the final diff now changes is dropped and traced."""
    def esc(value: str) -> str:
        return escape_approval_text(
            scrub_session_text(value, egress_secrets))

    carried: list = list(l2.findings if l2 is not None else [])
    seen = {f.key for f in carried
            if isinstance(f, L2Finding) and f.key}
    stale: list[dict] = []
    for stored in carried_siblings or []:
        if (isinstance(stored, dict) and stored.get("sibling") is True
                and stored.get("key") and stored["key"] not in seen):
            if (outside_diff is not None
                    and not outside_diff(stored.get("file"))):
                # Round 5: the final diff now changes this file — the
                # old ruling is stale, the final review judged the file
                # as diff, and the follow-up must not carry it.
                stale.append({"id": stored.get("id"),
                              "file": stored.get("file"),
                              "key": stored.get("key")})
                continue
            carried.append(L2Finding(
                id=str(stored.get("id") or ""),
                text=str(stored.get("text") or ""),
                severity=stored.get("severity"),
                file=stored.get("file"),
                line=stored.get("line") if isinstance(
                    stored.get("line"), int) else None,
                key=stored.get("key"),
                sibling=True,
            ))
    if stale:
        trace_append({
            "type": "followup_sibling_stale",
            "reason": "the final diff now changes the file — the old "
                      "sibling ruling does not hold at publish",
            "stale": stale,
        })
    findings: list = []
    base_tracked: "frozenset | None" = None
    for finding in carried:
        if not isinstance(finding, L2Finding):
            continue
        entry: dict[str, Any] = {
            key: esc(value)
            for key in ("id", "severity", "file", "text")
            if isinstance(value := getattr(finding, key, None), str) and value
        }
        if not entry.get("text"):
            continue  # nothing carries; the report still holds the raw finding
        line = getattr(finding, "line", None)
        if isinstance(line, int):
            entry["line"] = line
        if finding.sibling:
            # F-94 AC-4: a sibling's file joins the draft's scope only
            # when the PARENT admits it — a clean path tracked on the
            # base branch, no protected or risk glob; otherwise the
            # criterion says why it was left out. Judged on the raw
            # file, before any escape.
            if base_tracked is None:
                try:
                    base_tracked = frozenset(tracked_paths(repo, base_ref))
                except GateError:
                    base_tracked = frozenset()  # nothing provable: admit none
            entry["sibling"] = True
            refusal = followup_scope_refusal(finding.file, base_tracked,
                                             profile)
            if refusal is None:
                entry["scope_path"] = normalise_path(finding.file)
            else:
                entry["scope_refusal"] = refusal
        findings.append(entry)
    return findings


def _record_publish_followup(queue: TaskQueue, task_id: str, l2, profile: dict,
                             log: ProgressLog, trace_append, egress_secrets,
                             run_id: str, *, repo: Path, base_ref: str,
                             carried_siblings: "list[dict] | None" = None,
                             outside_diff=None,
                             ) -> "tuple[str, int] | None":
    """F-82 AC-2/AC-3: write the publish's follow-up draft — or remove,
    or keep, the one an earlier round left — then narrate it in the
    task's progress log.

    The findings are the round's still-open L2 findings, each string
    field through the SAME egress escape every queue-bound session text
    gets (scrub, then visible control escapes — the queue refuses raw
    controls at load). The writer's memory of what it last wrote is the
    last ``followup`` entry in the task's own log: the record it named
    is the only draft a later round may replace, so an owner edit or a
    foreign task of the same id is kept, never clobbered — and the log
    entry says which.

    Best-effort by design: the publish is already durable (PR open or
    updated, attempt recorded, links saved, ``in_review``), and the
    findings still ride the PR body — a write failure is traced and
    logged, never an escalation.

    F-94 AC-4: a sibling finding (flagged by the reviewer, its file
    proven outside the diff — :func:`factory.l2.mark_siblings`) is
    carried like any open finding, plus the parent's scope ruling —
    ``scope_path`` when :func:`factory.siblings.followup_scope_refusal`
    admits its file (tracked on ``base_ref`` in ``repo``, no protected
    or risk glob), ``scope_refusal`` (the reason) otherwise.

    F-96 AC-5, round 4: ``carried_siblings`` is the attempt-wide pool of
    parent-ruled siblings every settled review kept (key-deduped stored
    finding dicts, harvested round by round) — not only the last
    round's report, which the next round overwrites. Since F-96 each
    delta review KEEPS a parent-ruled sibling instead of dropping it as
    out of delta; carrying only the latest report would lose every
    sibling an earlier round kept and later ones never re-raised (the
    final is authoritative for BLOCKING; a sibling blocks nothing, so
    carrying them adds follow-up work, never verdict weight). Deduped
    by finding key against the authoritative findings.

    Round 5: ``outside_diff`` (the parent's ruling for the FINAL
    ``base...head`` diff) re-rules every pool entry at publish — a
    sibling whose file a later round's fix went on to EDIT is no
    longer outside the diff the final review judged, so it is dropped
    from the carry and the drop is traced (``followup_sibling_stale``).
    ``None`` (or a git failure upstream) re-rules nothing: the entry
    rides the follow-up draft, which costs a draft criterion, never a
    verdict.

    Returns the RunResult's follow-up
    field: ``(followup_id, findings)`` when a draft the owner can act
    on now exists, None otherwise.
    """
    findings = _followup_findings(
        l2, carried_siblings, outside_diff, repo, base_ref, profile,
        egress_secrets, trace_append)
    remembered: "dict | None" = None
    try:
        for record in reversed(log.entries()):
            if (record.get("type") == "followup"
                    and record.get("action") in ("drafted", "replaced")):
                candidate = record.get("task")
                remembered = candidate if isinstance(candidate, dict) else None
                break
    except Exception as exc:  # noqa: BLE001 — unreadable memory keeps, never replaces
        trace_append({"type": "followup_memory_unreadable",
                      "reason": f"{type(exc).__name__}: {exc}"[:300]})
    followup_id = f"{task_id}-followup"
    try:
        outcome = queue.record_followup(
            task_id, findings=findings, floor=budget_floor(profile),
            remembered=remembered)
    except (StateError, TransitionError, ConcurrentWriteError,
            ContractError) as exc:
        trace_append({"type": "followup_write_failed",
                      "reason": f"{type(exc).__name__}: {exc}"[:300]})
        _progress_best_effort(
            log, {"run_id": run_id, "type": "followup",
                  "action": "write_failed", "id": followup_id,
                  "findings": len(findings),
                  "reason": f"{type(exc).__name__}: {exc}"[:300]},
            task_id)
        return None
    if outcome["action"] == "none":
        # No findings and no follow-up exists: nothing happened, and the
        # log says nothing (a log line per clean publish would be noise;
        # every other action — drafted, replaced, removed, kept, failed —
        # is an event the owner reads).
        return None
    entry = {"run_id": run_id, "type": "followup",
             "action": outcome["action"], "id": outcome["id"],
             "findings": outcome["count"]}
    if outcome.get("reason"):
        entry["reason"] = outcome["reason"][:300]
    if outcome.get("task") is not None:
        entry["task"] = outcome["task"]
    _progress_best_effort(log, entry, task_id)
    if outcome["action"] in ("drafted", "replaced"):
        return outcome["id"], outcome["count"]
    return None


def is_quota(record: SessionRecord) -> bool:
    """Whether a session died on the provider's QUOTA (F-64's requeue
    class) — the ONE classifier every consumer consults (the round
    review, the verifier fan-out, both repair turns, the lint repair,
    the importer's repair, the eval).

    F-122, data first: a non-completed record whose ``api_status`` is in
    :data:`QUOTA_API_STATUSES` is quota whatever its reason says, and
    one with any other status is not, whatever its reason says. Only a
    record with no status falls back to the text match over ``reason``
    (:data:`_QUOTA` — exactly the pre-F-122 rule, so every record built
    before this field classifies as it did). A completed session never
    is, whatever it carries.
    """
    if record.status == "completed":
        return False
    status = getattr(record, "api_status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status in QUOTA_API_STATUSES
    return bool(_QUOTA.search(record.reason or ""))


def _quota_reason(record) -> "str | None":
    """The note a quota abort records and prints — the session's own
    ``reason``, as before.

    F-122: when the record carries an ``api_status`` and its reason does
    not already name that number, the status is appended. Before F-122
    a quota abort's reason always held the word the text match found
    (429, rate limit, quota); a status-classified one can read
    ``error_during_execution``, and F-118's rule is that the owner reads
    WHY where the reason line is: ``error_during_execution (HTTP 402)``.
    A record with no status, or whose reason already names it
    (``api_error_402``), keeps its reason byte for byte.
    """
    reason = getattr(record, "reason", None)
    status = getattr(record, "api_status", None)
    if not isinstance(status, int) or isinstance(status, bool):
        return reason
    if isinstance(reason, str) and re.search(rf"(?<!\d){status}(?!\d)", reason):
        return reason
    return f"{reason or 'no reason given'} (HTTP {status})"


def _tokens(record: SessionRecord | None, key: str) -> int:
    usage = (record.tokens if record else None) or {}
    value = usage.get(key) or 0
    return int(value) if isinstance(value, (int, float)) else 0


def _attempt_usage(records) -> "dict | None":
    """The F-59 AC-4 usage block summed over an attempt's records.

    Session-REPORTED telemetry (validated at the record boundary by
    ``record_field_error`` / ``_usage_counts``): non-negative ints only.
    Any unknown count makes its total unknown — None, never 0 — and a
    round whose records reported no usage at all omits the block (the
    stub-runner and pre-F-59 shapes). It drives no decision."""
    blocks = [getattr(r, "usage", None) for r in records or []
              if r is not None]
    if not blocks or all(block is None for block in blocks):
        return None
    total: dict = {}
    for key in ("input", "cache_read", "cache_write", "output"):
        values = [(block or {}).get(key) for block in blocks]
        if any(v is None for v in values):
            total[key] = None
        else:
            known = [v for v in values if v is not None]
            total[key] = sum(known)
    return total


def _attempt_provider_usage(records, primary: dict) -> "list[dict]":
    """The R1-5 per-(kind, model) usage breakdown over an attempt's
    records: each record's usage is attributed to its own
    PARENT-STAMPED provider (the spec's record the F-59 transport
    stamps — never a field the session can influence in a real run); a
    record with none (stub seats, pre-F-59 records) attributes to the
    attempt's primary provider. Telemetry only, like the totals.

    F-83 AC-2: the model is the seat's RESOLVED model, never ``?`` —
    the parent-stamped block's own, else (a profile that names none,
    whose seat ran the CLI default) the session's REPORTED model,
    validated like every record field; a record with no block takes the
    primary's, else its own report. A self project with no provider
    block ran every 2026-11-14 row under the bogus ``?`` glyph. A
    record that reports nothing at all groups under ``unknown`` — the
    honest name for a session that ended before any result (a bare
    record), never a fake model."""
    groups: "dict[tuple[str, str], dict]" = {}
    order: "list[tuple[str, str]]" = []
    for record in records or []:
        if record is None:
            continue
        block = getattr(record, "provider", None)
        reported = getattr(record, "model", None)
        if isinstance(block, dict) and block.get("kind"):
            kind = str(block["kind"])
            # Never the primary's model here: the block names ANOTHER
            # provider (a seat override), and one provider's model name
            # under another's kind would misprice the row.
            model = str(block.get("model") or reported or "unknown")
        else:
            kind = str(primary.get("kind"))
            model = str(primary.get("model") or reported or "unknown")
        key = (kind, model)
        if key not in groups:
            groups[key] = {name: 0 for name in
                           ("input", "cache_read", "cache_write", "output")}
            order.append(key)
        usage = getattr(record, "usage", None) or {}
        for name in groups[key]:
            value = usage.get(name)
            if value is None or isinstance(value, bool) \
                    or not isinstance(value, int) or value < 0:
                groups[key][name] = None  # unknown poisons its column
            elif groups[key][name] is not None:
                groups[key][name] += value
    return [{"kind": kind, "model": model, "usage": groups[(kind, model)]}
            for kind, model in order]


def _session_turns(record) -> int:
    """One record's turn count as TELEMETRY (F-64 AC-1): only a non-bool
    int >= 0 counts; anything else a forged record carries renders as
    nothing (never raw) — the importer's ``_record_turns`` rule, applied
    to the attempt record's turn sum. Turn BUDGETS never read this: caps
    are the parent's constants (REVIEWER_TURN_CAP & co), so a session's
    claimed count can neither fund nor drain a seat."""
    turns = getattr(record, "num_turns", None) if record else None
    if isinstance(turns, bool) or not isinstance(turns, int) or turns < 0:
        return 0
    return turns


def _turns_by_seat(records) -> "dict[str, int]":
    """F-83 AC-1: an attempt's turns grouped by seat name, first-seen
    order — reviewer re-runs sum into their seat, and a session that
    ended before any result (a bare record, or a forged count) renders
    0 for its seat, exactly the ``_session_turns`` rule. Telemetry only:
    ``turns`` (the implementer's count, the number ``max_turns`` bounds)
    reads the same map, and no budget ever does."""
    by_seat: dict[str, int] = {}
    for record in records or []:
        if record is None:
            continue
        seat = getattr(record, "seat", None)
        if not isinstance(seat, str) or not seat:
            continue  # the record boundary refuses such a seat anyway
        by_seat[seat] = by_seat.get(seat, 0) + _session_turns(record)
    return by_seat


def _attempt_cost(records) -> "float | None":
    """F-83 AC-2: the attempt's session-REPORTED cost total. Every
    record must carry a validated non-negative number — one session
    whose cost is unknown (a bare record, a forged value) makes the
    total unknown (None), never a partial sum presented as the whole
    (the R1-6 rule the token columns follow). ``round(…, 6)`` only
    sheds float noise, never a cent."""
    costs: list[float] = []
    for record in records or []:
        if record is None:
            continue
        value = getattr(record, "total_cost_usd", None)
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or value < 0:
            return None  # one unknown poisons the whole total
        costs.append(value)
    if not costs:
        return None
    return round(sum(costs), 6)


def _attempt_cost_estimated(records, primary: dict, prices) \
        -> "tuple[float | None, bool]":
    """F-118 AC-4: the attempt's cost total, with whether any part of
    it is an ESTIMATE — ``(cost, estimated)``.

    :func:`_attempt_cost`'s rule stands: one unknown part makes the
    whole total unknown (``(None, False)``), never a partial sum
    presented as the whole. The extension: a session that reported no
    cost but did report a validated usage block under a priced
    (kind, model) contributes the table's estimate instead — the
    wall-clock abort's spend becomes visible, marked. A reported cost
    is never replaced by an estimate; a model the table does not price
    stays unknown (a cost guessed from the wrong price is worse than
    none).
    """
    from factory.models import price_usage

    total = 0.0
    estimated = False
    seen = False
    for record in records or []:
        if record is None:
            continue
        value = getattr(record, "total_cost_usd", None)
        reported = (not isinstance(value, bool)
                    and isinstance(value, (int, float)) and value >= 0)
        if reported:
            seen = True
            total += float(cast(float, value))
            continue
        provider = getattr(record, "provider", None)
        if isinstance(provider, dict) and provider.get("kind"):
            kind = provider.get("kind")
            model = provider.get("model") \
                or getattr(record, "model", None)
        else:
            kind = (primary or {}).get("kind")
            model = (primary or {}).get("model") \
                or getattr(record, "model", None)
        estimate = price_usage(kind, model,
                               getattr(record, "usage", None), prices)
        if estimate is None:
            return None, False  # one unknown poisons the whole total
        seen = True
        estimated = True
        total += estimate
    if not seen:
        return None, False
    return round(total, 6), estimated

# F-118 AC-1: the attempt reason's one-line cap. The reason is a single
# line on the queue, the CLI line and the status page — capped whole
# (suffix included), never cut mid-escape.
REASON_CAP = 300

def _reason_flat(text: Any, secrets: "Sequence[str]" = (),
                 room: int = REASON_CAP) -> str:
    """One display-safe line for session-derived reason text: the F-43
    scrub, every control character made visible (the ``_esc`` class —
    a newline becomes ``\\x0a``, so the result can never wrap a line),
    runs of whitespace collapsed, capped to ``room`` with an ellipsis.

    R1-B1: the cap is taken on the ESCAPED text, then any trailing
    PARTIAL escape (a cut landing inside ``\\x0a`` or ``\\u202e`` — or
    between the backslash and its ``x``/``u``) is backed off, repeatedly,
    until the tail is stable — the line ends in a whole escape or none,
    never ``\\x0…``."""
    flat = escape_approval_text(
        scrub_session_text(text if isinstance(text, str) else str(text),
                           secrets))
    flat = " ".join(flat.split())
    if len(flat) > room:
        cut = flat[:room - 1]
        while True:
            trimmed = re.sub(
                r"(?:\\x[0-9a-fA-F]?|\\u[0-9a-fA-F]{0,3}|\\)$", "", cut)
            if trimmed == cut:
                break
            cut = trimmed
        flat = cut.rstrip() + "…"
    return flat

def _session_decider_record(records):
    """The first non-completed session record in seat order — the
    session that ended and (when no gate ran) decided the outcome — or
    None when every session completed."""
    for record in records or []:
        if record is None:
            continue
        if getattr(record, "status", "completed") != "completed":
            return record
    return None


def _session_decider_line(records) -> "str | None":
    """The session that ended and decided the outcome: the first
    non-completed record in seat order — ``<seat> session <status>:
    <reason> after <N.N> min`` — or None when every session completed."""
    record = _session_decider_record(records)
    if record is None:
        return None
    seat = getattr(record, "seat", "?")
    status = getattr(record, "status", "?")
    reason = getattr(record, "reason", None) or "no reason given"
    duration = getattr(record, "duration_ms", None)
    after = ""
    if isinstance(duration, (int, float)) and not isinstance(
            duration, bool) and duration > 0:
        after = f" after {duration / 60_000:.1f} min"
    return f"{seat} session {status}: {reason}{after}"

def _stopped_entry(*, seat: "str | None" = None, status: "str | None" = None,
                   reason: str, secrets: "Sequence[str]" = (),
                   step: "str | None" = None,
                   api_status: "int | None" = None) -> dict:
    """F-118 AC-3: the ``stopped`` entry an all-empty stored report
    carries — which seat (or parent step) ended the round, its status
    and reason, and that no gate ran. Written only when nothing else
    did: a report with gate content never carries one (it would claim
    a gateless round the gates themselves refute).

    ``api_status`` (F-122): the provider HTTP status the session died
    on, as data, when the record carried one — a quota abort decided by
    the status says so on the stored report, not only in the trace.
    """
    entry: dict = {
        "reason": _reason_flat(reason, secrets),
        "gates": "none ran — the round ended before any gate result",
    }
    if seat is not None:
        entry["seat"] = seat
    if status is not None:
        entry["status"] = status
    if step is not None:
        entry["step"] = step
    if isinstance(api_status, int) and not isinstance(api_status, bool):
        entry["api_status"] = api_status
    return entry


class RetryFit(NamedTuple):
    """One reviewer re-run's budget fit: the turns and wall-clock
    minutes it may have, or — when the attempt's budget cannot fit one —
    ``refusal`` naming WHICH budget refused (the note a refused seat
    gets must name its refuser). Exactly one of the two shapes is
    meaningful: a fit carries no refusal, a refusal no numbers."""

    turns: int | None
    wall: float | None
    refusal: str | None = None


def _retry_budget(budget: dict, session_seconds: float) -> RetryFit:
    """The turns and wall-clock minutes ONE reviewer re-run may have, or
    the refusal that denies it (PR #90 rounds 3-5: ONE source of truth
    for the fit and the refusal's name — the two can never drift).

    Since F-64 the turns are the FIXED parent-granted reviewer cap
    (:data:`REVIEWER_TURN_CAP`): no session record funds or drains a
    seat, and a re-run is never refused on turns — the same fixed-cap
    rule the fan-out itself runs under. Only the wall clock can refuse
    one, and it is recomputed from the parent-measured
    ``session_seconds`` per re-run (re-runs are sequential; reusing the
    pre-fan-out window would let N invalid seats spend N windows).
    """
    remaining_wall = budget["wall_clock_min"] - session_seconds / 60.0
    if remaining_wall <= 0:
        return RetryFit(None, None, "wall-clock budget")
    return RetryFit(REVIEWER_TURN_CAP, remaining_wall)


def _decider_layer(reports: dict, *, builtin_runs: "Sequence[Callable]") -> "str | None":
    """The gate that DECIDED a failed round: the failing layer of the
    chain, deepest first. Among the built-ins at most one holds
    ``fail`` (a failing L0 stops the chain before L1; a failing L2
    means L0 and L1 passed, warnings or not) — but a REGISTERED layer
    may fail beside a failing built-in (its precondition is its own;
    a failing layer after a failed L2 does not un-run the L2), and the
    registered one is named: F-54 reads the registered sequence
    backwards, so a registered layer outranks the built-ins under it
    as the round's decider — its finding is the reason the owner
    reads. Never an earlier layer's noise.

    Args:
        builtin_runs: the built-in layers' callables, handed by the
            caller that owns them (the orchestrator) to the registry's
            validation (:func:`gate_layer_names`).
    """
    for layer in reversed(gate_layer_names(builtin_runs)):
        block = reports.get(layer)
        if isinstance(block, dict) and block.get("verdict") == "fail":
            return layer
    return None


def _attempt_reason(outcome, escalation, note, records, reports, extra,
                    secrets: "Sequence[str]" = (), *,
                    builtin_runs: "Sequence[Callable]") -> "str | None":
    """F-118 AC-1: the one-line reason a non-pass attempt carries —
    built from the record that DECIDED the outcome, because a wrong
    reason misleads where a missing one only costs a look in the log.

    ``fail``: the failing gate's first finding, as the SAME
    :func:`_numbered_findings` line the progress log holds (one
    formatter, no second wording), with ``+N more in the progress
    log`` counting every other line the round's entry carries. No gate
    ran or the gate recorded no finding: the session that ended
    decides (``implementer session aborted: wall_clock after 3.3
    min``), else an honest unknown.

    ``escalated`` / ``aborted``: the class and the first line of the
    note — for a park, the class IS the decision and the note its
    evidence, never the round's findings.

    One line, capped whole at :data:`REASON_CAP`, scrubbed and
    control-escaped — the queue reloads clean (F-109).

    Args:
        builtin_runs: the built-in layers' callables, handed by the
            caller that owns them (the orchestrator) to the registry's
            validation (:func:`gate_layer_names`).
    """
    if outcome == "pass":
        return None
    # An ESCALATION class decided the attempt — whatever the outcome
    # label (the setup failure records ``fail`` with a class; the quota
    # abort records ``aborted`` with one): the class and its note are
    # the decision, never a gate's findings (which, on the pre-round
    # sites, would be the PREVIOUS round's — a wrong reason).
    if escalation:
        first = next(
            (line for line in str(note or "").splitlines() if line.strip()),
            "")
        if first:
            return _reason_flat(f"{escalation}: {first}", secrets)
        line = _session_decider_line(records)
        if line:
            return _reason_flat(f"{escalation}: {line}", secrets)
        return _reason_flat(f"{escalation}: reason not recorded", secrets)
    if outcome != "fail":
        label = outcome
        if note:
            first = next(
                (line for line in str(note).splitlines() if line.strip()),
                "")
            return _reason_flat(f"{label}: {first}", secrets)
        line = _session_decider_line(records)
        if line:
            return _reason_flat(f"{label}: {line}", secrets)
        return _reason_flat(f"{label}: reason not recorded", secrets)
    layer = _decider_layer(reports, builtin_runs=builtin_runs)
    if layer is not None:
        decider_lines = _numbered_findings(
            {layer: reports.get(layer)}, [], secrets=secrets,
            builtin_runs=builtin_runs)
        if decider_lines:
            total = len(_numbered_findings(reports, extra,
                                           secrets=secrets,
                                           builtin_runs=builtin_runs))
            more = max(0, total - 1)
            suffix = (f" (+{more} more in the progress log)"
                      if more else "")
            room = REASON_CAP - len(suffix)
            # The line drops its ``N. `` list number: a reason is one
            # line, not a list item.
            line = re.sub(r"^\d+\. ", "", decider_lines[0])
            return _reason_flat(line, secrets, room) + suffix
        line = _session_decider_line(records)
        if line:
            return _reason_flat(f"failed at {layer}; {line}", secrets)
        return _reason_flat(
            f"failed at {layer} with no recorded finding", secrets)
    line = _session_decider_line(records)
    if line:
        return _reason_flat(line, secrets)
    if extra:
        return _reason_flat(extra[0], secrets)
    return _reason_flat("failed with no recorded reason", secrets)


def attempt_record(ctx, st, attempt_no, started, outcome,
                   records, report_path, *, builtin_runs: "Sequence[Callable]", **extra):
    """The attempt's record off the round's session records and the run
    state. Whatever ``extra`` carries is merged onto it, None values
    left out — which is why ``builtin_runs`` is a parameter of its own
    and never travels in ``extra``: it goes to the reason builder, not
    onto the record. ``ctx`` and ``st`` are the orchestrator's context
    and run state.

    Args:
        builtin_runs: the built-in layers' callables, handed by the
            caller that owns them (the orchestrator) to the registry's
            validation (:func:`gate_layer_names`).
    """
    # F-83 AC-1: per-seat turns, and ``turns`` is the
    # IMPLEMENTER's count — the number budget.max_turns bounds.
    # The wo21 140cfb pass recorded 92 (60 implementer + 29
    # reviewers + 3 verifier) against an 80-turn implementer
    # budget and looked nearly spent; per-seat sums end that.
    turns_by_seat = _turns_by_seat(records)
    record = {
        "run_id": st.work.run_id,
        "slice_id": st.slice_id,
        "started": started,
        "ended": now_iso(),
        "outcome": outcome,
        "rounds": attempt_no,
        # F-64 AC-1: session-REPORTED telemetry, validated the
        # importer's way (_session_turns: a forged non-int,
        # negative or bool count renders as nothing, never raw) —
        # never budget arithmetic; caps are the parent's.
        # F-83 AC-1: the implementer's alone (see turns_by_seat).
        "turns": turns_by_seat.get("implementer", 0),
        "turns_by_seat": turns_by_seat,
        "input_tokens": sum(_tokens(r, "input_tokens") for r in records),
        "output_tokens": sum(_tokens(r, "output_tokens") for r in records),
        "prompt_versions": dict(st.versions),
        # F-22 AC-8: what the round's sessions actually loaded,
        # name@content-hash, off the session records themselves.
        "skills": sorted({
            skill
            for record in records if record is not None
            for skill in (record.skills or [])
        }),
        # F-42 AC-5: Bash calls this round's sessions made with
        # dangerouslyDisableSandbox, denied by the PreToolUse hook
        # — summed off the session records so repeated bypass
        # attempts count on the attempt, not only in the trace.
        "sandbox_bypass_denials": sum(
            getattr(r, "sandbox_bypass_denials", 0) or 0
            for r in records if r is not None
        ),
        # F-84 AC-3: WebSearch calls and undeclared install
        # commands this round's sessions had refused by the
        # egress hooks — the same accounting as the bypass
        # denials, so a refused install is a visible fact, not a
        # mysterious network error.
        "egress_denials": sum(
            getattr(r, "egress_denials", 0) or 0
            for r in records if r is not None
        ),
        # F-59 AC-4: the attempt's provider record — from the
        # PARENT's resolver, never a session's claim — and the
        # summed session-reported usage (validated; unknown
        # counts stay unknown). Never a credential.
        "provider": st.provider_record,
    }
    usage = _attempt_usage(records)
    if usage is not None:
        record["token_usage"] = usage
    # R1-5: the per-(kind, model) breakdown — a reviewer on
    # another provider or model is never priced under the
    # implementer's kind+model.
    record["provider_usage"] = _attempt_provider_usage(
        records, st.provider_record)
    # F-83 AC-2/F-118 AC-4: the sessions' cost total — unknown
    # (absent) when any session reported none and nothing
    # estimateable took its place, whatever the outcome; a
    # session-less attempt (records=[]) records no cost at all.
    # An estimated part (a wall-clock abort's observed usage,
    # priced from the registry's table) marks the attempt.
    if records:
        cost, estimated = _attempt_cost_estimated(
            records, st.provider_record, ctx.config.prices)
        record["cost_usd"] = cost
        if estimated:
            record["cost_estimated"] = True
    models = [f"{r.seat}={r.model}" for r in records if r and r.model]
    if models:
        record["model"] = " ".join(models)
    if report_path:
        record["validator_report"] = str(report_path)
    if st.round_lint_repair is not None:
        # F-86 AC-3: the round's one mechanical-gate repair —
        # which commands triggered it, the turns it spent
        # (counted in turns/turns_by_seat above like any
        # implementer session) and whether the second full L0
        # passed.
        record["lint_repair"] = st.round_lint_repair
    record.update({k: v for k, v in extra.items() if v is not None})
    # F-118 AC-1: every non-pass attempt carries its reason —
    # one line from the record that decided the outcome (the
    # failing gate's finding, the session that ended, or the
    # escalation's class and note), built by the ONE reason
    # builder off the SAME numbered-finding lines the progress
    # log's entry holds.
    if outcome != "pass":
        record["reason"] = _attempt_reason(
            outcome, record.get("escalation"), record.get("note"),
            records, st.reports, st.extra_findings, st.egress_secrets,
            builtin_runs=builtin_runs)
    # F-92 AC-2: the class the run escalated on, when keeping its
    # work replaced it. Parent state only — _keep_work set it on
    # THIS call's replacement; it is consumed here, once, and only
    # onto the replaced class's attempt (never a session field:
    # nothing a session writes reaches ``kept_original``).
    original = st.kept_original.pop("escalation", None)
    if (original and record.get("escalation") in KEEP_WORK_REPLACED
            and original != record.get("escalation")):
        record["original_escalation"] = original
    return record
