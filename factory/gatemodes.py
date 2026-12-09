"""Gate rule modes (F-126) — a new refusal rule starts in observe mode.

Every refusal rule used to block from the day it merged, so a rule that was
wrong false-failed good work until someone noticed — and that costs rounds,
attempts and money on every project. From F-126 a rule can be registered as
OBSERVABLE: it runs, records what it would have refused, and changes nothing
else until the owner promotes it, after reading ``factory gates report``
against what really happened to the work.

**One registry.** :data:`RULES` lists every observable rule by id, each a
:class:`Rule` added through :func:`register`. It ships EMPTY on purpose:
this work order builds the seam; F-128, F-129 and F-131 register their rules.
Nothing here converts an existing rule. A rule registers when the module
that owns it is imported, so such a module is named in
:data:`RULE_MODULES`, and :func:`_ensure_registered` imports them all
before the registry is read anywhere (:func:`rules`, :func:`mode_for`,
:func:`gates_problems`): the profile loader, ``factory doctor``,
``factory approve`` and a run all see the same registry, whatever each of
them happened to import. A module that fails to import refuses, naming
itself — never a registry quietly missing a rule.

**One function decides.** At its refusal point a rule asks :func:`decide`
— ``decide(profile, rule_id, reason, context)`` — and only an ``"enforce"``
answer refuses. An ``"observed"`` answer hands the record to ``context``
and does nothing else. No other code reads a rule's mode to act on it: a
second place that reads the mode is a second place that can disagree.

**Inert means identical.** In observe mode the outcome, every layer verdict,
every finding list, the fix list and the PR body are those of a run without
the rule. The record goes to the context alone — the run state, which
stores it beside the layers and traces it — never into a layer's report,
because the implementer must not "fix" what nobody enforces and the PR's
reader must not see it as a finding. For a rule with a ``scan``
(:func:`scan_findings`) that holds under a scan that raises too: an
observing rule's error is recorded and the gate goes on; an enforcing one's
error fails the gate like any other.

**Never observable.** :data:`NEVER_OBSERVABLE` names, by id, the factory's
safety floor: the credential, sandbox, protected-path and scope rules, the
checks the owner answers, attribution, and the rules that keep the tests
honest. Observing one of those is switching it off, so :func:`register`
refuses the id, :func:`mode_for` refuses it however it reached the
registry, and a profile that names one in ``gates.modes`` refuses at load.

**Fail closed on config.** ``project.yaml`` ``gates.modes`` maps a rule id
to ``observe`` or ``enforce``. An id the registry does not list, an id on
the floor, or any other spelling refuses the profile at load
(:func:`gates_violations`, the F-02 pattern) and again wherever a mode is
read (:exc:`GateModeError`): a bad map never silently enforces or observes.
A registered rule the map omits runs in ``observe``.
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

# Nothing else of the package is imported at module level, on purpose: a
# module that owns a rule (factory.sentinels, factory.l0, …) imports this
# one to register it, so the dependency may run only one way. factory.gates
# is the shared primitives (it imports factory.runs alone).
from factory.gates import Finding

OBSERVE = "observe"
ENFORCE = "enforce"
MODES = (OBSERVE, ENFORCE)

# What :func:`decide` answers an observing rule (an enforcing one is told
# ``ENFORCE`` itself: the answer and the mode it names are one word).
OBSERVED = "observed"

# A rule id: lower-case letters, digits and underscores. The project schema
# spells the same shape for ``gates.modes`` keys.
RULE_ID = re.compile(r"[a-z][a-z0-9_]*")

# The safety floor, by the id each rule carries in the code. These are
# never observable: each one exists to stop something nobody may waive by
# reading a report later — a published credential, a session past its
# sandbox, a protected path or a declared scope rewritten. Observing one is
# switching it off.
NEVER_OBSERVABLE: "frozenset[str]" = frozenset({
    # Credential: the built-in credential sentinel (factory.sentinels), and
    # the publish fences' class — the push and PR-text fences refuse a
    # credential in what a push or a PR would publish.
    "credential_added",
    "publish_refused",
    # Sandbox: the session boundary's own refusals — the hook's denial
    # classes (factory.session: a sandbox-bypassing Bash call, an undeclared
    # install, a web search) and the escape it reports.
    "sandbox_bypass",
    "sandbox_escapee",
    "undeclared_install",
    "web_search",
    # Protected path (factory.l0's diff policy; the park class).
    "protected_path_touched",
    # Scope: the declared-scope finding and its two park classes.
    "out_of_scope",
    "scope_missing",
    "scope_change_needed",
    # The checks the owner answers (factory.state's park classes): a risk
    # path, a new dependency, a failing project sentinel.
    "risk_path_touched",
    "new_dependency",
    "sentinel_failed",
    # Attribution: no AI trailer in a branch's own commits.
    "attribution_trailer",
    # Test integrity: the four other built-in sentinels, and a deleted test
    # — the cheapest way to empty a suite.
    "assertion_removed",
    "skip_marker_added",
    "lint_suppression_added",
    "runner_exit_forgery",
    "test_deleted",
})

_FLOOR = ("these rules are the factory's safety floor — credential, sandbox, "
          "protected path, scope, the checks the owner answers, attribution "
          "and test integrity: observing one would switch it off")


class GateModeError(ValueError):
    """A registry entry, a rule id or a ``gates.modes`` map cannot stand.
    The message is for humans and names the rule at fault."""


#: What a rule's ``scan`` is: ``(profile, changes, task)`` over the round's
#: diff, returning the :class:`~factory.gates.Finding` list it would refuse
#: on — each carrying the rule's own id.
Scan = Callable[[dict, Sequence[Any], dict], Iterable[Finding]]


@dataclass(frozen=True)
class Rule:
    """One observable rule.

    Attributes:
        id: The rule's id — the id its refusal carries (an enforcing scan's
            finding id, the ``rule`` of its stored records) and its key in
            ``gates.modes``.
        description: One line saying what the rule refuses, for the report.
        layer: The validator layer the rule refuses in (``"L0"`` for a scan
            rule), recorded beside each would-refuse. ``None`` for a rule
            that refuses outside the layers.
        scan: For a rule judged from the diff alone: the scan
            :func:`scan_findings` runs inside L0. ``None`` for a rule that
            refuses at its own point and asks :func:`decide` there.
    """

    id: str
    description: str
    layer: "str | None" = None
    scan: "Scan | None" = None


# The registry. Written only through register(), at import of a module that
# owns a rule; read only through rules(), mode_for() and gates_problems(),
# and each of those first imports every module in RULE_MODULES.
RULES: "dict[str, Rule]" = {}

# The modules that own a rule and register it when imported. F-128, F-129
# and F-131 add theirs here, in the change that adds the register() call
# (tests/test_f126.py fails on a register() call anywhere else under
# factory/). Empty today: the registry ships empty. A rule registers when
# its module is imported, so without this list the registry would depend on
# import order — the profile loader, which imports nothing else of the
# package, would refuse a rule a run knows.
RULE_MODULES: "tuple[str, ...]" = ("factory.verify",)

_LOADED: "set[str]" = set()


def _ensure_registered() -> None:
    """Import every module in :data:`RULE_MODULES` that has not been
    imported yet, so the registry is whole wherever it is read.

    Idempotent, and a set lookup per module after the first call. A module
    that fails to import — missing, or raising while registering — is not
    skipped: the registry would then be quietly missing a rule, and a
    profile naming it would refuse as unknown in one process and load in
    another.

    Raises:
        GateModeError: A rule module could not be imported; the module and
            the cause are named.
    """
    for name in RULE_MODULES:
        if name in _LOADED:
            continue
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 — any failure refuses, named
            raise GateModeError(
                f"the rule module {name!r} could not be imported, so the "
                f"registry is not whole: {type(exc).__name__}: {exc} (F-126)"
            ) from exc
        _LOADED.add(name)


def register(rule: Rule) -> Rule:
    """Add one observable rule to the registry.

    Args:
        rule: The rule to register.

    Returns:
        The same rule, for a module-level ``RULES``-building line.

    Raises:
        GateModeError: The id is not shaped like a rule id, it is on
            :data:`NEVER_OBSERVABLE`, it is already registered, the
            description is empty, or ``scan`` is neither a callable nor
            ``None``. Raised where the module registers its rules, so a
            bad entry fails its import.
    """
    if not isinstance(rule.id, str) or not RULE_ID.fullmatch(rule.id):
        raise GateModeError(
            f"a rule id is lower-case letters, digits and underscores "
            f"starting with a letter, got {rule.id!r} (F-126)")
    if rule.id in NEVER_OBSERVABLE:
        raise GateModeError(
            f"rule {rule.id!r} is never observable — {_FLOOR} (F-126)")
    if rule.id in RULES:
        raise GateModeError(
            f"rule {rule.id!r} is already registered — one registry entry "
            "per id (F-126)")
    if not isinstance(rule.description, str) or not rule.description.strip():
        raise GateModeError(
            f"rule {rule.id!r} carries no description — the report names "
            "what each rule refuses (F-126)")
    if rule.scan is not None and not callable(rule.scan):
        raise GateModeError(
            f"rule {rule.id!r} carries a scan that is not callable (F-126)")
    RULES[rule.id] = rule
    return rule


def rules() -> "tuple[Rule, ...]":
    """Every registered rule, by id in sorted order — the whole registry:
    the modules that own rules are imported first."""
    _ensure_registered()
    return tuple(RULES[rule_id] for rule_id in sorted(RULES))


def gates_problems(gates: Any) -> "list[str]":
    """Why a profile's ``gates`` block cannot stand, each naming the id or
    the key at fault. An empty list when it can.

    Total over shapes (the F-66 R2 rule): the project schema types the
    block first, and this refuses the same things without it, so a
    hand-built profile — a fixture, a test — cannot slip a bad map past the
    loader. A block that is absent is not judged here (the caller decides
    what an absent key means); one that is present and null is refused.

    Args:
        gates: The value under the profile's ``gates`` key.

    Returns:
        Every problem, in the order the block spells them. The registry is
        read whole: every module in :data:`RULE_MODULES` is imported first,
        so an id is unknown the same way in every process.
    """
    _ensure_registered()
    if gates is None:
        return ["gates is null — omit the key, or declare gates.modes: "
                "{<rule id>: observe | enforce}"]
    if not isinstance(gates, dict):
        return [f"gates must be a mapping holding modes, got "
                f"{type(gates).__name__}"]
    out = [f"gates.{key!r} is not a known key — gates holds only modes"
           for key in gates if key != "modes"]
    modes = gates.get("modes")
    if "modes" not in gates or modes is None:
        out.append("gates declares no modes — give gates.modes: "
                   "{<rule id>: observe | enforce}, or omit gates")
        return out
    if not isinstance(modes, dict):
        out.append(f"gates.modes must be a mapping of rule id to observe "
                   f"or enforce, got {type(modes).__name__}")
        return out
    for rule_id, mode in modes.items():
        if not isinstance(rule_id, str) or not RULE_ID.fullmatch(rule_id):
            out.append(f"gates.modes names {rule_id!r}, which is not a "
                       "rule id (lower-case letters, digits and "
                       "underscores, starting with a letter)")
            continue
        if rule_id in NEVER_OBSERVABLE:
            out.append(f"gates.modes names {rule_id!r}, which is never "
                       f"observable — {_FLOOR}")
            continue
        if rule_id not in RULES:
            out.append(f"gates.modes names {rule_id!r}, which is not a "
                       "registered rule (registered: "
                       f"{', '.join(sorted(RULES)) or 'none'})")
        if not isinstance(mode, str) or mode not in MODES:
            out.append(f"gates.modes[{rule_id!r}] is {mode!r} — a mode is "
                       "exactly 'observe' or 'enforce'")
    return out


def gates_violations(data: dict, origin: str) -> "list[str]":
    """The profile's ``gates`` refusals for the load, ``origin`` first.

    The one hook the profile loader calls (:func:`factory.contract.
    _profile_semantic_violations`): a ``gates`` block that cannot stand
    refuses the profile at load with the id or key named.

    Args:
        data: The parsed profile mapping.
        origin: The profile's path, for the message.

    Returns:
        One message per problem; empty when the profile declares no
        ``gates`` or declares one that stands. A rule module that cannot
        be imported is one of the problems (the module named): a profile
        is not judged against a registry that is not whole.
    """
    if "gates" not in data:
        return []
    try:
        problems = gates_problems(data["gates"])
    except GateModeError as exc:
        problems = [str(exc)]
    return [f"{origin}: {problem} (F-126)" for problem in problems]


def _checked_modes(profile: dict) -> dict:
    """The profile's ``gates.modes`` once every entry is proven to stand
    (``{}`` when it declares none). The load refused the block already;
    this is the same rule for a profile no loader saw."""
    if "gates" not in profile:
        return {}
    problems = gates_problems(profile["gates"])
    if problems:
        raise GateModeError(problems[0] + " (F-126)")
    return profile["gates"]["modes"]


def mode_for(profile: dict, rule_id: str) -> str:
    """The mode ``rule_id`` runs under for this profile.

    A registered rule the profile's ``gates.modes`` omits runs in
    ``observe``: a new rule never blocks before the owner has read what it
    would have done.

    Args:
        profile: The loaded profile mapping.
        rule_id: A registered rule's id.

    Returns:
        ``"observe"`` or ``"enforce"``.

    Raises:
        GateModeError: ``rule_id`` is not registered, is on
            :data:`NEVER_OBSERVABLE` (however it reached the registry),
            or the profile's ``gates.modes`` holds anything that cannot
            stand (an unknown id, a never-observable id, another spelling
            than the two modes) — the map is refused whole, so a bad
            entry beside a good one is never skipped.
    """
    _ensure_registered()
    if not isinstance(rule_id, str) or rule_id not in RULES:
        raise GateModeError(
            f"{rule_id!r} is not a registered rule — a rule is registered "
            "before anything asks its mode (F-126)")
    if rule_id in NEVER_OBSERVABLE:
        # The floor holds HERE, where every refusal is decided: a floor
        # id that reached the registry by any road at all still never
        # gets an observing answer, map or no map.
        raise GateModeError(
            f"rule {rule_id!r} is never observable — {_FLOOR} (F-126)")
    return _checked_modes(profile).get(rule_id, OBSERVE)


def would_refuse(rule_id: str, reason: str, **detail: Any) -> dict:
    """The record of one refusal an observing rule would have made.

    ``detail`` rides beside the id and the reason when it is not ``None``
    (a scan rule's ``layer``, ``file`` and ``line``). The run adds the
    ``run_id``, ``attempt`` and ``head_sha`` it was made under
    (:func:`stamped`).

    A reason is text about a diff a session wrote, and a rule may echo
    the line it objects to — so the reason is built with its credential
    shapes redacted, at birth and on every path (the round and the accept
    round alike). The record is for a report a person reads; it never
    refuses anything, so nothing is lost.
    """
    # Imported here, never at module level: factory.sentinels is where a
    # rule owner (F-129) registers its rule, so it imports this module.
    from factory.sentinels import redact_credentials

    record = {"rule": rule_id, "reason": redact_credentials(reason)}
    record.update({key: value for key, value in detail.items()
                   if value is not None})
    return record


def stamped(records: "Iterable[dict]", run_id: str, attempt: int,
            head_sha: "str | None") -> "list[dict]":
    """``records`` with the run, the attempt and the head they were made
    under — the form the stored report keeps."""
    return [{**record, "run_id": run_id, "attempt": attempt,
             "head_sha": head_sha} for record in records]


def decide(profile: dict, rule_id: str, reason: str,
           context: "Callable[[dict], None] | None" = None,
           **detail: Any) -> str:
    """THE one question an observable rule asks at its refusal point.

    Args:
        profile: The loaded profile mapping.
        rule_id: The asking rule's id.
        reason: Why the rule would refuse — what its refusal would say.
        context: Where an observed refusal is recorded (the run state's
            ``observe``). ``None`` records nothing: the caller only wants
            the answer.
        **detail: Carried on the record (``layer``, ``file``, ``line``).

    Returns:
        ``"enforce"`` — the caller refuses exactly as it did before the
        rule was observable — or ``"observed"`` — the record went to
        ``context`` and the caller changes nothing.

    Raises:
        GateModeError: The rule is not registered or the profile's mode
            map cannot stand (:func:`mode_for`). A bad map never answers.
    """
    if mode_for(profile, rule_id) == ENFORCE:
        return ENFORCE
    if context is not None:
        context(would_refuse(rule_id, reason, **detail))
    return OBSERVED


def scan_findings(profile: dict, changes: "Sequence[Any]",
                  task: dict) -> "tuple[list[Finding], list[dict]]":
    """Run every registered scan rule over the round's diff and ask
    :func:`decide` about each thing one would refuse.

    L0 calls this once beside its diff policy. An enforcing rule's
    findings go back to refuse; an observing rule's records come back
    beside them for the run to store, and nothing of them reaches a
    finding list.

    An observing rule whose scan raises changes nothing either: the error
    is its record (``error`` true) and the gate goes on. An enforcing
    rule's scan that raises fails the gate like any other gate error — a
    rule that cannot run cannot pass. That too is :func:`decide`'s
    answer, never a second reading of the mode.

    Args:
        profile: The loaded profile mapping.
        changes: The ``FileChange`` list of ``git diff <base>...<head>``.
        task: The task record.

    Returns:
        ``(findings, would_refuse)`` — the findings to refuse on, and the
        unstamped records of the refusals observed.

    Raises:
        GateModeError: A scan returns a finding under another id (a rule's
            refusal carries its own), or the mode map cannot stand.
    """
    findings: "list[Finding]" = []
    observed: "list[dict]" = []
    for rule in rules():
        if rule.scan is None:
            continue  # the rule refuses at its own point and asks there
        try:
            found = list(rule.scan(profile, changes, task))
        except Exception as exc:  # noqa: BLE001 — see the docstring
            # The same one question, asked of the failure itself.
            failed = f"the rule's scan raised {type(exc).__name__}: {exc}"
            if decide(profile, rule.id, failed, observed.append,
                      layer=rule.layer, error=True) == ENFORCE:
                raise
            continue
        for finding in found:
            if finding.id != rule.id:
                raise GateModeError(
                    f"rule {rule.id!r}'s scan returned a finding under "
                    f"{finding.id!r} — a rule's refusal carries its own id "
                    "(F-126)")
            if decide(profile, rule.id, finding.text, observed.append,
                      layer=rule.layer, file=finding.file,
                      line=finding.line) == ENFORCE:
                findings.append(finding)
    return findings, observed
