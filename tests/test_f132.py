"""F-132 acceptance tests — seat prompts are trimmed only where the eval
shows no loss, on cost as well as recall.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f132.py::test_ac_N``
means a test function with exactly that name. Every seat and the grader are
scripted (``tests/_support/f132.py``); everything they are judged over is
real — git, the case store, the eval's own runner, the bench's real replay
path, the registry's resolver and the prompt files this repository ships.
Nothing here can spend and nothing here runs a paid session.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import threading
import warnings
from collections import Counter
from pathlib import Path

import pytest
from _support import f125, f132

from factory.gates import run_command

REPO = Path(__file__).resolve().parent.parent
LEDGER = REPO / ".factory" / "prompt-evals.json"
IMPL, REV, VER, GRA = (f132.IMPLEMENTER, f132.REVIEWER,
                       f132.VERIFIER, f132.GRADER)
approx = pytest.approx


def _sha(text) -> str:
    return hashlib.sha256(text.encode() if isinstance(text, str)
                          else text).hexdigest()


def _copy(value):
    return json.loads(json.dumps(value))


@pytest.fixture(autouse=True)
def _no_peak_window(monkeypatch):
    """The bench tests run with the peak window disabled, as
    tests/test_f104.py does: the owner's default window would otherwise
    refuse every replay whenever the suite runs inside it."""
    import dataclasses

    import factory.bench as bench_module
    import factory.cli as cli_module

    # One literal seam per module (F-55's seam guard fails closed on a
    # target held in a loop variable).
    monkeypatch.setattr(
        bench_module, "load_config",
        lambda path, _real=bench_module.load_config: dataclasses.replace(
            _real(path), peak_window=None))
    monkeypatch.setattr(
        cli_module, "load_config",
        lambda path, _real=cli_module.load_config: dataclasses.replace(
            _real(path), peak_window=None))


@pytest.fixture(autouse=True)
def _no_real_session(monkeypatch):
    """No test in this file may reach the real sandboxed session runner.
    The CLI paths below go through the real ``bench_run`` and the real
    eval; a refusal that failed to refuse must fail here, loudly, before
    any session could start."""
    import factory.bench as bench_module
    import factory.eval as eval_module
    import factory.orchestrator as orchestrator_module
    import factory.session as session_module

    def refused(*_args, **_kwargs):
        raise AssertionError("a real session was about to start")

    # One literal seam per module, in the loop's order (F-55's seam guard
    # fails closed on a target held in a loop variable).
    monkeypatch.setattr(bench_module, "run_session_sandboxed", refused,
                        raising=False)
    monkeypatch.setattr(eval_module, "run_session_sandboxed", refused,
                        raising=False)
    monkeypatch.setattr(orchestrator_module, "run_session_sandboxed", refused,
                        raising=False)
    monkeypatch.setattr(session_module, "run_session_sandboxed", refused,
                        raising=False)
    monkeypatch.setattr(
        "factory.pipeline.acceptrecovery.run_session_sandboxed", refused, raising=False)



# ------------------------------------------------------------------ AC-1 ---

KEPT_KINDS = ("factory_fact", "parser_format", "sandbox_boundary")
CUT_KINDS = ("ritual", "contradiction", "tool_duplicate")


def test_ac_1(tmp_path):
    """AC-1: the committed audit — the ``audit`` block of
    ``.factory/prompt-evals.json`` — holds every seat prompt at its
    CURRENT hash, classifies every instruction line as kept (with its
    reason), a proven cut (with its evidence and the proposed deletion)
    or a cut to measure (with the proposed deletion), and every cited
    line matches the prompt file at that hash."""
    from factory.eval import audit_violations, load_prompt_evals
    from factory.prompts import SEAT_PROMPT_FILES, load_prompt

    ledger = load_prompt_evals(LEDGER)
    # The audit is recorded at the hash of each file's BYTES. The hash a
    # record covers is another figure, over the shared text the assembly
    # builds (review round 2): ``test_shared_text_moves_the_certified_hash``.
    hashes = {name: _sha(load_prompt(name)) for name in SEAT_PROMPT_FILES}
    # Four seat prompt files, each audited by its content hash.
    assert set(SEAT_PROMPT_FILES) == {IMPL, REV, VER, GRA}
    assert audit_violations(ledger, hashes) == []

    # One block per seat prompt, at the hash of the file as it ships.
    blocks = {block["file"]: block for block in ledger["audit"]}
    assert set(blocks) == set(SEAT_PROMPT_FILES)
    kinds: Counter = Counter()
    for name, block in blocks.items():
        assert block["hash"] == hashes[name], name
        lines = load_prompt(name).split("\n")
        covered: Counter = Counter()
        for entry in block["entries"]:
            start, end = entry["line"], entry["end"]
            assert 1 <= start <= end < len(lines), (name, entry)
            # Every cited line, checked against the file at its hash.
            assert entry["quote"] == "\n".join(lines[start - 1:end]), (name, start)
            assert entry["reason"].strip(), (name, start)
            kinds[(entry["decision"], entry["kind"])] += 1
            if entry["decision"] == "kept":
                assert entry["kind"] in KEPT_KINDS, (name, start)
                assert "deletion" not in entry or not entry["deletion"]
            else:
                # A cut names what it deletes; a proven cut shows its
                # evidence; a cut to measure says its run is still owed.
                assert entry["deletion"].strip(), (name, start)
                if entry["decision"] == "cut":
                    assert entry["kind"] in CUT_KINDS, (name, start)
                    assert entry["evidence"].strip(), (name, start)
                else:
                    assert entry["decision"] == "measure"
                    assert entry["kind"] == "default_behaviour", (name, start)
            for number in range(start, end + 1):
                covered[number] += 1
        # Every instruction line (not blank, not a heading) is classified
        # by exactly one entry: the audit cannot skip a line.
        instruction = [number for number, line in enumerate(lines, 1)
                       if line.strip() and not line.startswith("#")]
        assert instruction, name
        assert [n for n in instruction if covered[n] != 1] == [], name
    assert kinds, "the audit classifies nothing"
    # Each kind the contract names is used where it applies.
    assert any(k[0] == "kept" and k[1] == "parser_format" for k in kinds)
    assert any(k[0] == "kept" and k[1] == "sandbox_boundary" for k in kinds)

    # The audit lists what a reading of the prompts finds: the implementer
    # scope paragraph restates its own tool's description.
    assert any(entry["decision"] == "cut" and entry["kind"] == "tool_duplicate"
               and "request_scope" in entry["reason"]
               for entry in blocks[IMPL]["entries"])

    # ---- Audit drift: each doctored copy is refused, naming the prompt.
    def problems(mutate) -> list[str]:
        doctored = _copy(ledger)
        mutate(doctored["audit"])
        return audit_violations(doctored, hashes)

    def requote(audit):
        audit[0]["entries"][0]["quote"] += " (one word changed)"

    def relocate(audit):
        audit[0]["entries"][0]["end"] = 10 ** 6

    def drop_entry(audit):
        dropped = audit[0]["entries"].pop(3)
        assert dropped["decision"] == "kept"

    def overlap(audit):
        # A second, well-formed entry over the first entry's own lines.
        block = audit[0]
        block["entries"][1] = {**block["entries"][0],
                               "reason": "the same lines, classified twice"}

    def unnamed(audit):
        audit[0]["entries"][0]["reason"] = "  "

    def evidenceless(audit):
        entry = next(e for b in audit for e in b["entries"]
                     if e["decision"] == "cut")
        entry["evidence"] = " "

    def deletionless(audit):
        entry = next(e for b in audit for e in b["entries"]
                     if e["decision"] in ("cut", "measure"))
        entry["deletion"] = ""

    def misfiled(audit):
        entry = next(e for b in audit for e in b["entries"]
                     if e["decision"] == "kept")
        entry["kind"] = "vibes"

    def alien_deletion(audit):
        entry = next(e for b in audit for e in b["entries"]
                     if e["decision"] in ("cut", "measure"))
        entry["deletion"] = "text that is not in the prompt"

    def unknown_decision(audit):
        audit[0]["entries"][0]["decision"] = "shrug"

    def unknown_kind(audit):
        entry = next(e for b in audit for e in b["entries"]
                     if e["decision"] == "cut")
        entry["kind"] = "vibes"

    def measure_without_kind(audit):
        entry = next(e for b in audit for e in b["entries"]
                     if e["decision"] == "measure")
        entry["kind"] = "ritual"

    for mutate, needle in (
            (requote, "quote"), (relocate, "line"), (drop_entry, "covers"),
            (overlap, "more than one"), (unnamed, "reason"),
            (evidenceless, "evidence"), (deletionless, "deletion"),
            (misfiled, "kind"), (unknown_decision, "decision"),
            (unknown_kind, "kind"), (measure_without_kind, "measure"),
            (alien_deletion, "deletion")):
        found = problems(mutate)
        assert found and needle in found[0], (mutate.__name__, found)
        assert IMPL in found[0], (mutate.__name__, found)

    found = problems(lambda audit: audit.append(_copy(audit[0])))
    assert any("twice" in line for line in found), found
    found = problems(lambda audit: audit.pop(0))
    assert any(IMPL in line and "audit" in line for line in found), found
    found = problems(lambda audit: audit[0].__setitem__("hash", "0" * 64))
    assert any(IMPL in line and "hash" in line for line in found), found
    found = problems(lambda audit: audit[0]["entries"].clear())
    assert any(IMPL in line for line in found), found

    # The file moved under the audit: its hash no longer matches.
    moved = dict(hashes)
    moved[REV] = _sha(load_prompt(REV) + "\nOne more line.\n")
    found = audit_violations(ledger, moved)
    assert found and REV in found[0] and moved[REV] in found[0], found

    # No ledger at all is no audit.
    assert audit_violations({"audit": []}, hashes)
    assert audit_violations({}, hashes)


# ------------------------------------------------------------------ AC-2 ---

#: The seat prompts ``factory eval`` runs — the ones the record demand
#: covers (the 2026-12-09 amendment, #232). implementer.md is frozen.
MEASURED = (f132.REVIEWER, f132.VERIFIER, f132.GRADER)
FAILED_NONE = {"before": 0, "after": 0}
ACCEPTED = {"by": "Anthony", "note": "the recall gain is worth the dollars"}
#: Review round 2 (A1): the hash the FROZEN prompt shipped with, as a
#: LITERAL of this protected file. It is not the ledger's to move: no
#: record is ever made for a frozen file, so a pin there would never
#: expire and a session that edits the prompt could carry the pin along
#: with the edit. ``factory eval`` hands nothing here; the CI check takes
#: it from this line, and moving it is a reviewed change to a protected
#: file. It is ``factory.prompts.seat_prompt_hashes()["implementer.md"]``
#: as the prompt shipped: the file's text and the ``## This project``
#: template the assembly wraps the project's mechanics in.
FROZEN = {IMPL: "4065ad09a63ef6f1be4ec886a403b8378b4c83ab6f6a819794f16cfe275889c4"}
VERDICTS = {"no regression", "regression", "no spread", "nothing to compare",
            "grader failed"}

#: Review round 3 (A5): the ROOT of each measured seat prompt's chain —
#: the certified hash it shipped with, as LITERALS of this protected file.
#: A baseline record (before == after) anchors only there. Given any
#: other rule, an honest path certified any edit: baseline the shipped
#: prompt, edit it, run the eval twice on the edit and record that pair.
#: The owner's paid baseline compares confirm these figures at the hash
#: they name; nothing covers them automatically, and a pin stays the
#: pending mechanism until then. Moving a root is a reviewed change here.
BASELINE_AT = {
    REV: "7019715eb2828f97c35c2713e8113893f4705fcffa22afb3cdae167ddfeee37a",
    VER: "20ddcf2ff8face66f8bd9a9d289445443d0e1331de5191d11dffa59e08714250",
    GRA: "7cbc258403307660f8872397003284e9560e1ec509cc3437ed63751e0e278770",
}


def _measure(before, after, spread) -> dict:
    return {"before": before, "after": after, "spread": spread}


def _measures(**replace) -> dict:
    """Every measure known, each with a spread: the accepting shape."""
    base = {
        "recall.raw": _measure(0.8, 0.8, 0.1),
        "recall.verified": _measure(0.7, 0.75, 0.1),
        "recall.final": _measure(0.7, 0.7, 0.1),
        "dollars": _measure(1.0, 1.05, 0.2),
        "tokens": _measure(1000.0, 1010.0, 50.0),
        "cache_hit_rate": _measure(0.5, 0.5, 0.05),
    }
    base.update(replace)
    return base


def test_ac_2(tmp_path, capsys):
    """AC-2: ``compare`` reports tokens, cache-hit rate and dollars per
    case beside recall, each with its run-to-run spread, on the test
    split, on the profile's stack; a change is accepted only when recall
    and dollars are not worse beyond their spread, a cost rise beyond it
    needs the owner's recorded acceptance, one repeat accepts nothing;
    the record carries both report ids and content hashes; and an
    unmeasured edit to any seat prompt file fails the CI check."""
    from factory.eval import (
        REQUIRED_MEASURES,
        UNMEASURED_BY_EVAL,
        EvalError,
        compare_costs,
        compare_reports,
        load_prompt_evals,
        prompt_eval_record,
        prompt_eval_verdict,
        prompt_eval_violations,
        record_prompt_eval,
        record_prompt_evals,
        render_comparison,
    )
    from factory.prompts import SEAT_PROMPT_FILES, load_prompt, seat_prompt_hashes

    verdict = prompt_eval_verdict
    committed = LEDGER.read_bytes()

    # ---- 1. The measures: per case, per repeat, with a spread ----------
    before, after = f132.cost_pair([1.0, 1.2, 0.8], [1.1, 1.3, 1.0])
    costs = compare_costs(before, after)
    assert costs["split"] == "test" and costs["compared"] == 2
    assert set(costs["measures"]) == {"tokens", "cache_hit_rate", "cost_usd"}
    dollars = costs["measures"]["cost_usd"]
    # By hand: each repeat's two cases cost the same, so the per-repeat
    # means ARE the lists: before 1.0, 1.2, 0.8 (mean 1.0, stdev 0.2);
    # after 1.1, 1.3, 1.0 (mean 1.133, stdev 0.153).
    assert dollars["before"] == approx(1.0)
    assert dollars["after"] == approx((1.1 + 1.3 + 1.0) / 3)
    assert dollars["spread"] == approx(0.2), "the larger of the two stdevs"
    assert dollars["delta"] == approx((1.1 + 1.3 + 1.0) / 3 - 1.0)
    assert dollars["unknown_before"] == 0 == dollars["unknown_after"]
    tokens = costs["measures"]["tokens"]
    assert tokens["before"] == approx(1050.0) and tokens["spread"] == 0.0
    hit = costs["measures"]["cache_hit_rate"]
    assert hit["before"] == approx(0.9) and hit["after"] == approx(0.9)
    assert hit["spread"] == 0.0
    assert costs["stack"] == {"before": f132.STACK, "after": f132.STACK}

    # Only the shared TEST rows count: a train case and a case only one
    # report holds move nothing.
    extra_before = _copy(before)
    extra_before["cases"]["escapes"] += [
        f132.escape_run("esc-train", 1, usage=f132.usage_block(cost=99.0),
                        split="train"),
        f132.escape_run("esc-only-before", 1, usage=f132.usage_block(cost=50.0))]
    extra_after = _copy(after)
    extra_after["cases"]["escapes"] += [
        f132.escape_run("esc-only-after", 1, usage=f132.usage_block(cost=70.0))]
    assert compare_costs(extra_before, extra_after)["measures"] == \
        costs["measures"]

    # A run whose session died has an UNKNOWN cost: it leaves the mean
    # and is counted — never a 0, never dropped silently.
    unknown = _copy(after)
    unknown["cases"]["escapes"][0]["usage"] = f132.usage_block(cost=1.0)
    unknown["cases"]["escapes"][1]["usage"] = f132.unknown_usage(sessions=6)
    dollar_rows = compare_costs(before, unknown)["measures"]
    assert dollar_rows["cost_usd"]["unknown_after"] == 1
    assert dollar_rows["cost_usd"]["unknown_before"] == 0
    assert dollar_rows["tokens"]["unknown_after"] == 1
    # By hand: repeat 1 keeps its one known run (1.0); repeats 2 and 3
    # are unchanged (1.3, 1.0) — mean 1.1, stdev 0.173.
    assert dollar_rows["cost_usd"]["after"] == approx((1.0 + 1.3 + 1.0) / 3)
    assert dollar_rows["cost_usd"]["spread"] == approx(0.2)
    # ... counted: the run leaves every measure's mean, on each measure;
    # shown: the page names how many runs left each mean and says why;
    # never a 0: the unknown run contributes nothing, to no figure.
    for measure in ("cost_usd", "tokens", "cache_hit_rate"):
        assert dollar_rows[measure]["unknown_after"] == 1
        assert dollar_rows[measure]["unknown_before"] == 0
    page = render_comparison(compare_reports(before, unknown),
                             compare_costs(before, unknown))
    dollars_line = next(line for line in page.splitlines()
                        if line.startswith("- dollars per case:"))
    note = page[page.index("- dollars per case:"):].splitlines()[1]
    assert "after $1.1000" in dollars_line, dollars_line   # (1.0 + 1.3 + 1.0) / 3
    assert "0 before and 1 after run(s) left the means" in note, note
    assert "a session died before reporting usage" in note
    assert "an unknown cost, never a 0" in note

    # A report from before F-132 carries no usage: nothing to measure.
    bare = _copy(before)
    for run in bare["cases"]["escapes"]:
        run.pop("usage")
        run.pop("stack")
    empty = compare_costs(bare, after)
    assert empty["measures"]["cost_usd"]["before"] is None
    assert empty["measures"]["cost_usd"]["spread"] is None
    assert empty["measures"]["cost_usd"]["delta"] is None
    assert empty["stack"] == {"before": None, "after": f132.STACK}

    # ---- 2. The verdict rule, on numbers -------------------------------
    assert set(REQUIRED_MEASURES) == {
        "recall.raw", "recall.verified", "recall.final", "dollars",
        "tokens", "cache_hit_rate"}
    assert verdict(_measures(), FAILED_NONE) == "no regression"

    # Cost regression hidden by recall: recall equal, dollars per case up
    # beyond the spread — a regression, unless the owner accepted it.
    cost_up = _measures(dollars=_measure(1.0, 1.5, 0.2))
    assert verdict(cost_up, FAILED_NONE) == "regression"
    assert verdict(cost_up, FAILED_NONE, owner_acceptance=ACCEPTED) == \
        "no regression"
    for hollow in ({"by": "", "note": "worth it"},
                   {"by": "Anthony", "note": " "},
                   {"note": "worth it"}, {"by": "Anthony"},
                   "Anthony accepted it", True, {"by": "Anthony", "note": 7}):
        assert verdict(cost_up, FAILED_NONE,
                       owner_acceptance=hollow) == "regression", hollow
    # The owner's word covers a cost rise only — never a recall loss.
    recall_down = _measures(**{"recall.final": _measure(0.7, 0.5, 0.1)},
                            dollars=_measure(1.0, 1.5, 0.2))
    assert verdict(recall_down, FAILED_NONE, owner_acceptance=ACCEPTED) == \
        "regression"
    # A rise within the spread passes; at the spread exactly is still
    # within ("not worse beyond its spread").
    assert verdict(_measures(dollars=_measure(1.0, 1.2, 0.2)),
                   FAILED_NONE) == "no regression"
    assert verdict(_measures(dollars=_measure(1.0, 1.21, 0.2)),
                   FAILED_NONE) == "regression"

    # Recall regression hidden by cost: dollars fall, recall drops beyond
    # its spread — at any stage.
    for stage in ("recall.raw", "recall.verified", "recall.final"):
        assert verdict(_measures(**{stage: _measure(0.7, 0.5, 0.1)},
                                 dollars=_measure(1.0, 0.5, 0.2)),
                       FAILED_NONE) == "regression", stage
    assert verdict(_measures(**{"recall.final": _measure(0.7, 0.6, 0.1)}),
                   FAILED_NONE) == "no regression"
    # Better recall for more dollars is still a cost question.
    assert verdict(_measures(**{"recall.final": _measure(0.7, 0.9, 0.1)},
                             dollars=_measure(1.0, 1.5, 0.2)),
                   FAILED_NONE) == "regression"
    # Tokens and cache hits are reported, not judged: fewer cache hits
    # alone is no regression.
    assert verdict(_measures(cache_hit_rate=_measure(0.9, 0.1, 0.05)),
                   FAILED_NONE) == "no regression"

    # One repeat has no spread and accepts nothing — not an equal run,
    # not an owner's word.
    one = {name: _measure(row["before"], row["after"], None)
           for name, row in _measures().items()}
    assert verdict(one, FAILED_NONE) == "no spread"
    assert verdict(one, FAILED_NONE, owner_acceptance=ACCEPTED) == "no spread"
    # One measure without a spread is enough to accept nothing.
    for name in REQUIRED_MEASURES:
        assert verdict(_measures(**{name: _measure(1.0, 1.0, None)}),
                       FAILED_NONE) == "no spread", name
    # Nothing measured is no verdict; a failed grading is no verdict.
    assert verdict(_measures(tokens=_measure(None, 1000.0, 10.0)),
                   FAILED_NONE) == "nothing to compare"
    assert verdict(_measures(cache_hit_rate=_measure(0.5, None, 0.1)),
                   FAILED_NONE) == "nothing to compare"
    assert verdict(_measures(), {"before": 1, "after": 0}) == "grader failed"
    assert verdict(_measures(), {"before": 0, "after": 2}) == "grader failed"
    # Every verdict the rule emits is one the ledger knows.
    assert VERDICTS == {"no regression", "regression", "no spread",
                        "nothing to compare", "grader failed"}

    # ---- 3. Records come out of two reports ----------------------------
    def record(pair, prompt=REV, **kw):
        first, second = pair
        return prompt_eval_record(
            first, second, prompt,
            before_source=f132.source(first, "before.json"),
            after_source=f132.source(second, "after.json"), **kw)

    regressing = f132.cost_pair([1.0, 1.0, 1.0], [1.5, 1.5, 1.5])
    regressed = record(regressing)
    assert regressed["verdict"] == "regression"
    assert regressed["prompt"] == REV
    assert regressed["before"]["hash"] == f132.HASHES[REV] == \
        regressed["after"]["hash"]
    assert regressed["before"]["report"] == {
        "id": "f132-before",
        "sha256": _sha(json.dumps(regressing[0], sort_keys=True))}
    assert regressed["after"]["report"]["id"] == "f132-after"
    assert set(regressed["after"]["report"]) == {"id", "sha256"}
    assert regressed["stack"] == f132.STACK
    assert regressed["repeats"] == 3 and regressed["cases"] == 2
    assert regressed["failed"] == FAILED_NONE
    assert set(regressed["measures"]) == set(REQUIRED_MEASURES)
    assert regressed["measures"]["dollars"] == {
        "before": 1.0, "after": 1.5, "delta": 0.5, "spread": 0.0,
        "unknown_before": 0, "unknown_after": 0}
    assert regressed["measures"]["recall.raw"]["after"] == 1.0
    assert regressed["measures"]["tokens"]["spread"] == 0.0
    assert regressed["owner_acceptance"] is None

    # The owner's recorded acceptance turns the cost rise into a pass and
    # is on the record.
    accepted = record(regressing, owner_acceptance=ACCEPTED)
    assert accepted["verdict"] == "no regression"
    assert accepted["owner_acceptance"]["by"] == "Anthony"
    assert accepted["owner_acceptance"]["note"] == ACCEPTED["note"]
    assert {k: v for k, v in accepted.items() if k != "verdict"} != \
        {k: v for k, v in regressed.items() if k != "verdict"}

    assert record(f132.cost_pair([1.0, 1.2, 0.8], [1.1, 1.3, 1.0]))["verdict"] \
        == "no regression"
    one_repeat = record(f132.cost_pair([1.0], [1.0]))
    assert one_repeat["verdict"] == "no spread"
    # The record's repeat count is what BOTH reports share: three before
    # and one after is a one-repeat measurement, and accepts nothing.
    short = record(f132.cost_pair([1.0] * 3, [1.0], run_ids=("f132-three", "f132-one")))
    assert short["repeats"] == 1 and short["verdict"] == "no spread"
    hidden = record(f132.cost_pair([1.0] * 3, [0.5] * 3,
                                   caught_after=[False] * 3))
    assert hidden["verdict"] == "regression"
    assert hidden["measures"]["dollars"]["delta"] == approx(-0.5)

    # The same on a record: the unknown run rides every measure as a
    # count, the figures stay the known runs', and the page says it.
    died = f132.cost_pair([1.0] * 3, [1.0] * 3)
    died[1]["cases"]["escapes"][0]["usage"] = f132.unknown_usage(sessions=6)
    died_record = record(died)
    assert died_record["verdict"] == "no regression"
    assert died_record["measures"]["dollars"]["after"] == 1.0
    for measure in ("dollars", "tokens", "cache_hit_rate"):
        assert died_record["measures"][measure]["unknown_after"] == 1
        assert died_record["measures"][measure]["unknown_before"] == 0
    died_page = render_comparison(compare_reports(*died), compare_costs(*died))
    assert "0 before and 1 after run(s) left the means" in died_page
    assert died_page.count("never a 0") == 3     # once per cost measure

    # A prompt change is recorded from its old hash to its new one.
    cut_pair = f132.cost_pair([1.0, 1.0, 1.0], [1.0, 1.0, 1.0])
    cut_hash = _sha("reviewer.md, one ritual cut")
    cut_pair[1]["cases"]["run"]["prompt_hashes"] = f132.other_hashes(
        **{REV: cut_hash})
    cut = record(cut_pair)
    assert cut["before"]["hash"] == f132.HASHES[REV]
    assert cut["after"]["hash"] == cut_hash
    assert cut["verdict"] == "no regression"

    # The refusals: nothing shared, another prompt changed in the same
    # pair, the two reports ran different stacks, a report too old.
    def nothing_pair():
        return (f132.eval_report([f132.escape_run("esc-a", 1)], run_id="a"),
                f132.eval_report([f132.escape_run("esc-b", 1)], run_id="b"))

    with pytest.raises(EvalError, match="share no test case"):
        record(nothing_pair())
    two_changes = f132.cost_pair([1.0] * 3, [1.0] * 3)
    two_changes[1]["cases"]["run"]["prompt_hashes"] = f132.other_hashes(
        **{VER: _sha("verifier.md changed too")})
    with pytest.raises(EvalError, match=r"verifier\.md.*one change at a time"):
        record(two_changes, prompt=REV)
    swapped = _copy(f132.STACK)
    swapped["roles"]["reviewer.hunt"]["model"] = "claude-opus-5-5"
    other_stack = f132.cost_pair([1.0] * 3, [1.0] * 3)
    for run in other_stack[1]["cases"]["escapes"]:
        run["stack"] = swapped
    with pytest.raises(EvalError, match="stack"):
        record(other_stack)
    mixed = f132.cost_pair([1.0] * 3, [1.0] * 3)
    mixed[0]["cases"]["escapes"][1]["stack"] = swapped
    with pytest.raises(EvalError, match="stack"):
        record(mixed)
    # Review round 2 (A3): a report that ran with --role overrides makes
    # no record, on either side — the stack a record names must be the
    # profile's own, and an override moves seats onto models the profile
    # never chose. An override can leave the stack NAME the profile's
    # (another model of the same stack), which is why a name cannot show
    # it: the report's own `role_overrides` does.
    for side in (0, 1):
        overridden = f132.cost_pair([1.0] * 3, [1.0] * 3)
        overridden[side]["cases"]["run"]["role_overrides"] = {
            "verifier": "glm-4.5-air"}
        with pytest.raises(EvalError, match="role overrides") as info:
            record(overridden)
        assert "verifier" in str(info.value), info.value
        assert "without --role" in str(info.value), info.value
        moved_seats = {**f132.STACK, "roles": {
            **f132.STACK["roles"], "verifier": {
                "kind": "zai", "model": "glm-4.5-air"}}}
        for report in overridden:
            for run in report["cases"]["escapes"]:
                run["stack"] = moved_seats
        with pytest.raises(EvalError, match="role overrides"):
            record(overridden)
    old = f132.cost_pair([1.0] * 3, [1.0] * 3)
    old[0]["cases"].pop("run")
    with pytest.raises(EvalError, match="run"):
        prompt_eval_record(
            *old, REV, before_source={"id": None, "sha256": "0" * 64},
            after_source=f132.source(old[1], "after.json"))
    with pytest.raises(EvalError, match="notes.md"):
        record(f132.cost_pair([1.0] * 3, [1.0] * 3), prompt="notes.md")

    # A record cites two report files by id AND content hash: a source
    # without either is refused, on either side.
    sound = f132.cost_pair([1.0] * 3, [1.0] * 3)
    for hollow in ({"id": None, "sha256": "0" * 64},
                   {"id": "", "sha256": "0" * 64},
                   {"id": "f132-after", "sha256": "deadbeef"},
                   {"id": "f132-after"}, "f132-after"):
        with pytest.raises(EvalError, match="report"):
            prompt_eval_record(
                *sound, REV, before_source=f132.source(sound[0], "b.json"),
                after_source=hollow)
        with pytest.raises(EvalError, match="report"):
            prompt_eval_record(
                *sound, REV, before_source=hollow,
                after_source=f132.source(sound[1], "a.json"))
    assert record(sound)["verdict"] == "no regression"
    # A report that names no stack for its runs cannot be recorded — on
    # one side or on both (two reports that both name none agree with
    # each other, and still measured nothing identifiable).
    for sides in ((0,), (1,), (0, 1)):
        unstacked = f132.cost_pair([1.0] * 3, [1.0] * 3)
        for side in sides:
            for run in unstacked[side]["cases"]["escapes"]:
                run.pop("stack")
        with pytest.raises(EvalError, match="did not run one and the same model stack"):
            record(unstacked)

    # A pair whose shared rows carry no usage measured nothing: the
    # tokens and dollars of one whole side are unknown, so no record.
    unmeasured = f132.cost_pair([1.0] * 3, [1.0] * 3)
    for run in unmeasured[0]["cases"]["escapes"]:
        run["usage"] = f132.unknown_usage(sessions=6)
    with pytest.raises(EvalError, match="usage"):
        record(unmeasured)

    # A failed grading is recorded as what it is and accepts nothing.
    ungraded = f132.cost_pair([1.0] * 3, [1.0] * 3)
    for run in ungraded[1]["cases"]["escapes"][:1]:
        run["stages"] = {"raw": None, "verified": None, "final": None}
        run["grading"] = "failed"
    ungraded_record = record(ungraded)
    assert ungraded_record["verdict"] == "grader failed"
    assert ungraded_record["failed"] == {"before": 0, "after": 1}

    # ---- 4. The render names the dollars for what they are ------------
    page = render_comparison(compare_reports(*regressing),
                             compare_costs(*regressing))
    assert "total_cost_usd" in page
    assert "regression" in page and "dollars" in page
    for needle in ("tokens", "cache-hit"):
        assert needle in page, needle

    # ---- 5. The CI check over the ledger -------------------------------
    # What the check is handed (review round 2): per seat prompt its hash
    # as it ships — for the frozen prompt the LITERAL this file carries
    # (FROZEN), for the rest the scripted figures — and the name of this
    # repository's own model stack.
    shipped = {**f132.HASHES, IMPL: FROZEN[IMPL]}
    assert shipped[IMPL] != f132.HASHES[IMPL]

    # Review round 3 (A5): the root of each scripted prompt's chain is the
    # hash it ships with in this world — as BASELINE_AT is the real one.
    roots = {name: f132.HASHES[name] for name in MEASURED}

    def violations(ledger, hashes=None, **kw):
        kw.setdefault("baseline_at", roots)
        return prompt_eval_violations(
            ledger, shipped if hashes is None else hashes,
            frozen=FROZEN, stack=f132.STACK_NAME, **kw)

    def moved(hash_of: str) -> str:
        return ("0" if hash_of[0] != "0" else "1") + hash_of[1:]

    def ledger_of(*pins, records=()) -> dict:
        """A ledger with no audit: the named measured prompts pinned at
        the hash they ship with — a frozen file is never pinned — and
        the given records."""
        assert not set(pins) & {IMPL}
        return {"version": 1, "audit": [], "records": list(records),
                "baseline_pending": {"hashes": {
                    name: shipped[name] for name in pins}}}

    # The ledger before any compare: every measured prompt owes its
    # baseline (a record for a file goes to the ledger with that file's
    # pin removed — the pin and the record never sit side by side).
    path = tmp_path / "prompt-evals.json"
    path.write_text(json.dumps(ledger_of(VER, GRA)))
    assert record_prompt_evals(path, [accepted]) == load_prompt_evals(path)
    ledger = load_prompt_evals(path)
    assert ledger["records"] == [accepted]
    # `accepted` is the BASELINE record: two runs of the prompt as it ships,
    # at the hash it ships with, so
    # before == after (review round 2, A2: every later cut stands on it).
    assert accepted["before"]["hash"] == accepted["after"]["hash"] == \
        f132.HASHES[REV]
    # reviewer.md is covered; the two prompts the eval runs beside it owe
    # their baseline and say so. implementer.md is FROZEN, not pending
    # (the 2026-12-09 amendment, #232): at the hash it shipped with it
    # owes nothing.
    assert set(MEASURED) == {REV, VER, GRA}
    assert violations(ledger) == ([], [VER, GRA])
    # Recording the same compare again is the same one record.
    record_prompt_eval(path, _copy(accepted))
    assert load_prompt_evals(path)["records"] == [accepted]

    # Attack 1 — an unmeasured edit: one word moved in reviewer.md and
    # only the test_f09 pin updated. The hash is new, no record covers it.
    edited = {**shipped, REV: _sha(load_prompt(REV).replace(
        "Default verdict FAIL", "Default verdict PASS"))}
    assert edited[REV] != f132.HASHES[REV]
    problems, pending = violations(ledger, edited)
    assert len(problems) == 1, problems
    assert REV in problems[0] and edited[REV] in problems[0], problems[0]
    assert "unmeasured" in problems[0] and pending == [VER, GRA]
    # Before any record existed, the pending pin caught the edit too (the
    # ledger as it stood before the compare: reviewer.md pinned).
    fresh = ledger_of(REV, VER, GRA)
    problems, pending = violations(fresh, edited)
    assert len(problems) == 1 and REV in problems[0], problems
    assert edited[REV] in problems[0] and "unmeasured" in problems[0]
    assert pending == [VER, GRA]
    # ... while the untouched prompts only owe their baseline.
    assert violations(fresh) == ([], [REV, VER, GRA])
    # The pin covers the pinned HASH, never the file: with every measured
    # prompt pinned and none recorded, an edit to ANY seat prompt changes
    # its hash and fails, naming the file and that hash — and only it.
    assert set(f132.SEAT_FILES) == set(SEAT_PROMPT_FILES)
    for name in SEAT_PROMPT_FILES:
        problems, pending = violations(fresh, {**shipped, name: moved(shipped[name])})
        assert len(problems) == 1, (name, problems)
        assert name in problems[0] and moved(shipped[name]) in problems[0], problems[0]
        assert pending == [other for other in (REV, VER, GRA) if other != name]
        if name == IMPL:
            # Frozen (amendment #232): no compare can measure the
            # implementer — fail closed and name the missing measure,
            # never a command that cannot be run.
            assert UNMEASURED_BY_EVAL == (IMPL,)
            assert "runs no implementer session" in problems[0], problems[0]
            assert "naming the missing measure, until one exists" in problems[0]
            assert "--record" not in problems[0]
        else:
            assert "unmeasured" in problems[0]
            assert f"--record {name}" in problems[0], problems[0]

    # A file without a pin and without a record is unmeasured, not pending.
    unpinned = ledger_of(REV, VER)
    problems, pending = violations(unpinned)
    assert GRA in problems[0] and "unmeasured" in problems[0]
    assert pending == [REV, VER]

    # ---- A1 (review round 2): the frozen hash is not the ledger's to move
    # The round-1 bypass: edit implementer.md AND set its ledger pin to the
    # new hash. Refused twice over — the pin, and the edit against the
    # literal this file carries.
    edited_impl = moved(shipped[IMPL])
    carried = _copy(fresh)
    carried["baseline_pending"]["hashes"][IMPL] = edited_impl
    problems, pending = violations(carried, {**shipped, IMPL: edited_impl})
    assert len(problems) == 2, problems
    [pin] = [line for line in problems if "which is frozen" in line]
    assert IMPL in pin and "remove the pin" in pin, pin
    [edit] = [line for line in problems if "frozen prompt edited" in line]
    assert edited_impl in edit and shipped[IMPL] in edit, edit
    assert pending == [REV, VER, GRA]
    # A pin for the frozen file is refused at ANY hash — shipped (as the
    # round-1 ledger carried it), moved, or malformed.
    for value in (shipped[IMPL], edited_impl, "0" * 64, "no", None):
        pinned = ledger_of(REV, VER, GRA)
        pinned["baseline_pending"]["hashes"][IMPL] = value
        problems, pending = violations(pinned)
        assert len(problems) == 1, (value, problems)
        assert IMPL in problems[0] and "which is frozen" in problems[0], problems
        assert pending == [REV, VER, GRA]
    # No frozen hash, or none that is a sha256: a problem — the check
    # fails closed when it cannot judge the frozen file.
    for hollow in ({}, None, "x", {IMPL: "no"}, {IMPL: None}, {GRA: "0" * 64}):
        problems, _ = prompt_eval_violations(
            fresh, shipped, frozen=hollow, stack=f132.STACK_NAME,
            baseline_at=roots)
        assert any("no frozen hash was given" in line and IMPL in line
                   for line in problems), (hollow, problems)
    # ... as is a measured prompt whose current hash was not handed over:
    # never read as pending (a missing pin and a missing hash are both
    # None, and None is not a figure).
    for name in SEAT_PROMPT_FILES:
        absent = {key: value for key, value in shipped.items() if key != name}
        expected = ("frozen prompt edited" if name == IMPL
                    else "no current hash was given")
        for base in (fresh, ledger_of()):      # pinned, and not pinned
            problems, pending = violations(base, absent)
            assert any(name in line and expected in line for line in problems), (
                name, problems)
            assert name not in pending, (name, pending)

    # Attack 2 — a forged record. No real report ids; numbers that do not
    # produce the verdict; a spread at one repeat; a hollow acceptance.
    # Each doctored ledger gains a problem its clean form did not have.
    regressed_ledger = _copy(ledger)
    regressed_ledger["records"] = [_copy(regressed)]

    def gained(base: dict, mutate, hashes=None) -> list[str]:
        clean = violations(base, hashes)[0]
        doctored = _copy(base)
        mutate(doctored["records"][-1])
        after = violations(doctored, hashes)[0]
        return [line for line in after if line not in clean]

    def typed_pass(record):
        record["verdict"] = "no regression"

    for mutate in (
            typed_pass,
            lambda r: r.__setitem__("verdict", "no spread"),
            lambda r: r["measures"].__setitem__("dollars", _measure(1.0, 1.0, 0.0)),
            lambda r: r.__setitem__("owner_acceptance", ACCEPTED),
            lambda r: r["failed"].__setitem__("after", 1),
            lambda r: r.__setitem__("repeats", 1),
            lambda r: r["after"].__setitem__("hash", "not a hash"),
            lambda r: r["after"].__setitem__("hash", f132.HASHES[VER]),
            # The delta alone is wrong: before, after and verdict agree.
            lambda r: r["measures"]["dollars"].__setitem__("delta", 9.0),
            lambda r: r["measures"]["dollars"].__setitem__("delta", -0.5),
            lambda r: r["measures"]["tokens"].pop("delta"),
            lambda r: r["measures"]["dollars"].__setitem__("delta", True),
            lambda r: r["measures"]["dollars"].__setitem__("delta", "0.5"),
            lambda r: r["measures"]["dollars"].__setitem__("before", -1.0),
            lambda r: r.pop("before"),
            lambda r: r.pop("stack"),
            lambda r: r["stack"].__setitem__("roles", {}),
            lambda r: r["stack"].__setitem__("name", ""),
            lambda r: r.__setitem__("prompt", "notes.md"),
            lambda r: r.__setitem__("prompt", VER),
            lambda r: r.__setitem__("prompt", IMPL),
            lambda r: r.__setitem__("repeats", "3"),
            lambda r: r.__setitem__("repeats", 0),
            lambda r: r["measures"].pop("tokens"),
            lambda r: r["measures"].__setitem__("cache_hit_rate", {}),
            lambda r: r["measures"]["dollars"].pop("spread"),
            lambda r: r["measures"]["dollars"].__setitem__("spread", "0"),
            # A3 (review round 2): measured on another stack by name.
            lambda r: r["stack"].__setitem__("name", "another-stack"),
            lambda r: r["stack"].__setitem__("name", None),
    ):
        assert gained(regressed_ledger, mutate), mutate
    for field, value in (("id", ""), ("id", None), ("sha256", "deadbeef"),
                         ("sha256", "g" * 64), ("sha256", 7)):
        for side in ("before", "after"):
            assert gained(regressed_ledger, lambda r, s=side, f=field, v=value:
                          r[s]["report"].__setitem__(f, v)), (side, field, value)
            assert gained(regressed_ledger, lambda r, s=side, f=field:
                          r[s]["report"].pop(f)), (side, field)
    for mutate in (
            lambda r: r.pop("owner_acceptance"),
            lambda r: r.__setitem__("owner_acceptance", {**ACCEPTED, "note": ""}),
            lambda r: r.__setitem__("owner_acceptance", {**ACCEPTED, "by": ""}),
            lambda r: r.__setitem__("owner_acceptance", "Anthony accepted it"),
            lambda r: r.__setitem__("verdict", "regression"),
            lambda r: r["measures"].__setitem__("dollars", _measure(1.0, 3.0, 0.0)),
            lambda r: r["measures"]["recall.raw"].__setitem__("after", 0.0),
            # A3 is pinned above by name; here a record's BEFORE is moved
            # to a hash nothing certifies (review round 2, A2): it is off
            # its anchor and covers nothing.
            lambda r: r["before"].__setitem__("hash", cut_hash),
    ):
        assert gained(ledger, mutate), mutate
    assert violations(ledger)[0] == []
    # The clean regressed ledger has exactly one problem of its own — the
    # regression on record — and every doctored copy above added another.
    [standing] = violations(regressed_ledger)[0]
    assert "a recorded compare is a regression" in standing and REV in standing

    # A regression on record at the current hash blocks it, whatever
    # another record says: a pass re-rolled on fresh runs until it came
    # out right is not a pass.
    both = _copy(ledger)
    both["records"].append(_copy(regressed))
    problems, pending = violations(both)
    assert problems and REV in problems[0] and "regression" in problems[0]
    assert pending == [VER, GRA]

    # Two compares of one prompt on different reports are two records;
    # only the SAME compare replaces its record (the accepted record
    # above replaced regressed: same prompt, same two report files). And
    # the writer itself refuses a record the check would refuse —
    # nothing typed lands.
    # It is a compare that FELL on every measure: negative deltas are
    # figures like any other, not a malformed record.
    assert hidden["verdict"] == "regression"
    assert hidden["measures"]["recall.final"]["delta"] == approx(-1.0)
    assert hidden["measures"]["dollars"]["delta"] == approx(-0.5)
    hidden_ledger = ledger_of(records=[_copy(hidden)])
    problems = violations(hidden_ledger)[0]
    assert not any("record 1:" in problem for problem in problems), problems
    assert any("a recorded compare is a regression" in problem and REV in problem
               for problem in problems), problems
    both_path = tmp_path / "both.json"
    record_prompt_eval(both_path, _copy(accepted))
    record_prompt_eval(both_path, _copy(hidden))
    assert [(r["prompt"], r["verdict"])
            for r in load_prompt_evals(both_path)["records"]] == [
        (REV, "no regression"), (REV, "regression")]
    assert hidden["after"]["report"] != accepted["after"]["report"]
    forged_path = tmp_path / "forged.json"
    for mutate in (typed_pass,
                   lambda r: r.pop("after"),
                   lambda r: r["after"]["report"].__setitem__("id", ""),
                   lambda r: r.__setitem__("repeats", 1)):
        bad = _copy(regressed)
        mutate(bad)
        with pytest.raises(EvalError, match="record"):
            record_prompt_eval(forged_path, bad)
    assert load_prompt_evals(forged_path)["records"] == []

    # Pending is one-way: once a file holds a record its pin is refused,
    # and a pin may name a seat prompt file only.
    stale = _copy(ledger)
    stale["baseline_pending"]["hashes"][REV] = "0" * 64
    problems, _ = violations(stale)
    assert any(REV in line and "pin" in line for line in problems), problems
    foreign = _copy(fresh)
    foreign["baseline_pending"]["hashes"]["notes.md"] = "0" * 64
    problems, _ = violations(foreign)
    assert any("notes.md" in line for line in problems), problems
    bad_pin = _copy(fresh)
    bad_pin["baseline_pending"]["hashes"][REV] = "no"
    # (its own problem — and reviewer.md is no longer pending at a pin
    # that is not a hash, so it is unmeasured beside it.)
    shape = [line for line in violations(bad_pin)[0] if "not a sha256" in line]
    assert shape == [f"baseline_pending: the hash pinned for {REV} is not a sha256"], shape
    assert len(violations(bad_pin)[0]) == 2, violations(bad_pin)[0]

    # A malformed ledger refuses, naming the shape.
    for broken in ({"records": {}}, {"records": [accepted]}, [],
                   "x", {"records": ["x"], "audit": []}):
        assert violations(broken)[0], broken
    unwritable = tmp_path / "not-json.json"
    unwritable.write_text("{not json")
    with pytest.raises(EvalError, match="prompt-evals"):
        load_prompt_evals(unwritable)

    # ---- A2 (review round 2): a cut stands on a prompt the ledger certifies
    # `cut` (above) is reviewer.md from the hash it ships with to cut_hash,
    # no regression. Its BEFORE must be a prompt a no-regression record
    # already certified: the baseline (before == after), or another
    # anchored cut's after. A pin anchors nothing.
    assert cut["before"]["hash"] == f132.HASHES[REV] != cut_hash
    assert cut["after"]["hash"] == cut_hash
    # With no baseline on the ledger the writer refuses the cut, naming
    # what to record first; nothing lands.
    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps(ledger_of(REV, VER, GRA)))
    with pytest.raises(EvalError, match="not anchored") as info:
        record_prompt_eval(bare, _copy(cut))
    assert f132.HASHES[REV] in str(info.value), info.value   # the before nothing certifies
    assert ("record the baseline first (two runs of the prompts as they "
            "shipped, at the hash they shipped with), then the change "
            "against it") in str(info.value), info.value
    assert load_prompt_evals(bare)["records"] == []
    # ... and the check refuses one written by hand: it covers nothing,
    # and the hash it names is unmeasured. (No pin can stand in for the
    # baseline: a pin beside a record is its own problem, below.)
    loose = ledger_of(VER, GRA, records=[_copy(cut)])
    problems, pending = violations(loose, {**shipped, REV: cut_hash})
    assert len(problems) == 2, problems
    assert any("not anchored" in line and "certified by no no-regression "
               "record" in line for line in problems), problems
    assert any("unmeasured" in line and cut_hash in line
               for line in problems), problems
    assert pending == [VER, GRA], pending
    # A pin for reviewer.md at the cut's hash beside that record is
    # refused like any pin beside a record — it anchors nothing.
    loose["baseline_pending"]["hashes"][REV] = cut_hash
    problems, pending = violations(loose, {**shipped, REV: cut_hash})
    assert len(problems) == 3, problems
    assert any("still pins" in line and REV in line for line in problems), problems
    assert any("unmeasured" in line for line in problems), problems
    assert pending == [VER, GRA], pending       # never "pending" beside a record
    # On the baseline, the cut stands and covers its hash.
    record_prompt_eval(path, _copy(cut))
    chained = load_prompt_evals(path)
    assert [r["after"]["hash"] for r in chained["records"]] == [
        f132.HASHES[REV], cut_hash]
    assert violations(chained, {**shipped, REV: cut_hash}) == ([], [VER, GRA])
    # A chain: the second cut stands on the first, to any depth.
    cut2_hash = _sha("reviewer.md, a second ritual cut")
    cut2 = record(f132.cost_pair(
        [1.0] * 3, [1.0] * 3, hashes=f132.other_hashes(**{REV: cut_hash}),
        after_hashes=f132.other_hashes(**{REV: cut2_hash}),
        run_ids=("f132-cut1-run", "f132-cut2-run")))
    record_prompt_eval(path, _copy(cut2))
    chained = load_prompt_evals(path)
    at_cut2 = {**shipped, REV: cut2_hash}
    assert violations(chained, at_cut2) == ([], [VER, GRA])
    # The order the records sit in is no evidence either way: the writer
    # moves a re-recorded compare to the end, so every order reads alike.
    for order in itertools.permutations(range(3)):
        shuffled = _copy(chained)
        shuffled["records"] = [chained["records"][index] for index in order]
        assert violations(shuffled, at_cut2) == ([], [VER, GRA]), order
    # Without the baseline beneath it the chain stands on nothing: a ring
    # of cuts anchors none of its records, at any of its hashes.
    back = record(f132.cost_pair(
        [1.0] * 3, [1.0] * 3, hashes=f132.other_hashes(**{REV: cut2_hash}),
        after_hashes=f132.HASHES, run_ids=("f132-cut2-run", "f132-back-run")))
    assert (back["before"]["hash"], back["after"]["hash"]) == (cut2_hash, f132.HASHES[REV])
    ring = ledger_of(VER, GRA, records=[cut, cut2, back])
    for current in (f132.HASHES[REV], cut_hash, cut2_hash):
        problems, pending = violations(ring, {**shipped, REV: current})
        assert any("not anchored" in line and current in line
                   for line in problems), (current, problems)
        assert any("unmeasured" in line for line in problems), (current, problems)
        assert pending == [VER, GRA], pending
    # Certified for ONE file: reviewer.md's baseline does not anchor a
    # record of verifier.md that starts from reviewer.md's hash.
    cross = _copy(cut)
    cross["prompt"] = VER
    cross_ledger = _copy(chained)
    cross_ledger["records"].append(cross)
    problems, pending = violations(cross_ledger, {**shipped, VER: cut_hash})
    assert any("not anchored" in line and VER in line for line in problems), problems
    assert any("unmeasured" in line and VER in line for line in problems), problems
    # (verifier.md's pin names the hash it SHIPS with, not this one.)
    assert pending == [GRA], pending
    # A baseline that FAILED certifies nothing above it: the same compare
    # recorded again without the owner's word replaces the baseline, and
    # every cut that stood on it is off its anchor.
    record_prompt_eval(path, _copy(regressed))
    off = load_prompt_evals(path)
    # (the re-recorded compare moves to the end of the list)
    assert [r["verdict"] for r in off["records"]] == [
        "no regression", "no regression", "regression"]
    # (one line for the record AT that hash — the first cut sits at
    # another hash and is judged there — and the hash left uncovered)
    problems, pending = violations(off, at_cut2)
    assert len(problems) == 2, problems
    assert sum("not anchored" in line for line in problems) == 1, problems
    off_anchor = violations(off, {**shipped, REV: cut_hash})[0]
    assert sum("not anchored" in line for line in off_anchor) == 1, off_anchor
    assert any("a recorded compare is a regression" in line
               for line in violations(off)[0]), "the failed baseline still blocks"
    assert any("unmeasured" in line and cut2_hash in line for line in problems)
    assert pending == [VER, GRA], pending
    record_prompt_eval(path, _copy(accepted))       # ... and back on.
    assert violations(load_prompt_evals(path), at_cut2) == ([], [VER, GRA])

    # A batch stands or falls together: judged against the ledger as a
    # whole, then written once. A baseline and the first cut may be
    # recorded together; a cut with nothing to stand on takes the rest
    # of its batch down with it.
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps(ledger_of(VER, GRA)))
    with pytest.raises(EvalError, match="not anchored"):
        record_prompt_evals(batch, [_copy(accepted), cross])
    assert load_prompt_evals(batch)["records"] == []
    record_prompt_evals(batch, [_copy(cut), _copy(accepted)])
    assert violations(load_prompt_evals(batch), {**shipped, REV: cut_hash}) == (
        [], [VER, GRA])
    # ... and a record the batch REPLACES is not there to anchor anything.
    # The baseline recorded again as a regression, with the next cut in
    # the same write: after it nothing would hold the chain, so nothing
    # of it lands.
    cut3_hash = _sha("reviewer.md, a third ritual cut")
    cut3 = record(f132.cost_pair(
        [1.0] * 3, [1.0] * 3, hashes=f132.other_hashes(**{REV: cut_hash}),
        after_hashes=f132.other_hashes(**{REV: cut3_hash}),
        run_ids=("f132-cut1-run", "f132-cut3-run")))
    with pytest.raises(EvalError, match="not anchored"):
        record_prompt_evals(batch, [_copy(regressed), _copy(cut3)])
    assert [r["verdict"] for r in load_prompt_evals(batch)["records"]] == [
        "no regression", "no regression"]
    # The same two records one after the other say the same thing: the
    # baseline gone, the next cut has nothing to stand on.
    record_prompt_eval(batch, _copy(regressed))
    with pytest.raises(EvalError, match="not anchored"):
        record_prompt_eval(batch, _copy(cut3))
    with pytest.raises(EvalError, match="no record was given"):
        record_prompt_evals(batch, [])

    # ---- A5 (review round 3): the root of a chain is a protected literal --
    # An HONEST path that certified any edit: baseline the shipped prompt,
    # edit it, run the eval twice on the edit and record that pair — recall
    # 0 on both sides, so "no regression" — and the edit, never compared
    # with what shipped, was covered (a baseline anchored at ANY hash). A
    # baseline now anchors only at the hash the prompt SHIPPED with: the
    # root, a literal of this file (BASELINE_AT; `roots` is this scripted
    # world's).
    edit_hash = _sha("reviewer.md, weakened, then baselined against itself")
    edit_pair = f132.cost_pair(
        [1.0] * 3, [1.0] * 3, caught_before=[False] * 3,
        caught_after=[False] * 3,
        hashes=f132.other_hashes(**{REV: edit_hash}),
        after_hashes=f132.other_hashes(**{REV: edit_hash}),
        run_ids=("f132-edit-a", "f132-edit-b"))
    self_base = record(edit_pair)
    assert self_base["verdict"] == "no regression"
    assert self_base["before"]["hash"] == self_base["after"]["hash"] == edit_hash
    at_edit = {**shipped, REV: edit_hash}
    honest = ledger_of(VER, GRA, records=[_copy(accepted)])

    # (a) The check. Beside the honest baseline, written by hand, the
    # edit's self-baseline is named and covers nothing: the edit stays
    # unmeasured, and what shipped stays covered.
    self_based = ledger_of(VER, GRA, records=[_copy(accepted), _copy(self_base)])
    problems, pending = violations(self_based, at_edit)
    assert len(problems) == 2, problems
    off_root = [line for line in problems if "not at the root" in line]
    assert len(off_root) == 1, problems
    assert REV in off_root[0] and edit_hash in off_root[0], off_root[0]
    assert f132.HASHES[REV] in off_root[0], off_root[0]
    assert "recorded once" in off_root[0], off_root[0]
    assert "reviewed change to the protected contract test" in off_root[0], off_root[0]
    assert any("unmeasured" in line and edit_hash in line for line in problems), problems
    assert pending == [VER, GRA], pending
    # ... with the ledger's pin moved to the edit too: a pin is no root.
    carried = _copy(self_based)
    carried["baseline_pending"]["hashes"][REV] = edit_hash
    problems, pending = violations(carried, at_edit)
    assert len(problems) == 3, problems
    assert any("still pins" in line for line in problems), problems
    assert pending == [VER, GRA], pending
    assert violations(honest) == ([], [VER, GRA])
    # The chain rule itself, asked directly. On the honest path it is
    # asked twice — a baseline off the root is named and set aside before
    # the chain is computed, and it anchors nothing in the chain either —
    # so each layer is killed on its own.
    from factory.eval import _anchored

    def anchored_at(records: list, at: dict) -> set:
        return {record["after"]["hash"] for record in records
                if id(record) in _anchored(records, at)[1]}

    off_cut = _copy(cut)                       # a cut standing on the edit's baseline
    off_cut["before"] = dict(off_cut["before"], hash=edit_hash)
    assert anchored_at([accepted, cut, cut2], roots) == {
        f132.HASHES[REV], cut_hash, cut2_hash}
    # A baseline anchors only where the root says — at ANY other hash,
    # its own included, it and everything on it stand on nothing.
    assert anchored_at([self_base, off_cut], roots) == set()
    assert anchored_at([self_base, off_cut], {**roots, REV: edit_hash}) == {
        edit_hash, cut_hash}
    # ... and a root that is not where the baseline stands anchors nothing.
    assert anchored_at([accepted, cut, cut2], {**roots, REV: edit_hash}) == set()
    # No root at all: only a cut that stands on another anchored record —
    # there is none — so nothing anchors.
    assert anchored_at([accepted, cut, cut2], {}) == set()
    # No root, a malformed one, or one moved to the edit: a problem where
    # it is missing, and nothing anchors — the honest baseline itself
    # then covers nothing (fail closed, as for a frozen prompt).
    moved = {**roots, REV: edit_hash}
    for hollow in ({}, None, "x", {REV: "no"}, {VER: roots[VER], GRA: roots[GRA]}, moved):
        problems, pending = prompt_eval_violations(
            honest, shipped, frozen=FROZEN, baseline_at=hollow,
            stack=f132.STACK_NAME)
        expected = "not at the root" if hollow == moved else "no baseline root was given"
        assert any(expected in line and REV in line for line in problems), (hollow, problems)
        assert any("unmeasured" in line and REV in line for line in problems), (hollow, problems)
        assert pending == [VER, GRA], (hollow, pending)

    # (b) The writer stops the honest path early; the check is the guard.
    once = tmp_path / "once.json"
    once.write_text(json.dumps(ledger_of(VER, GRA)))
    record_prompt_eval(once, _copy(accepted))          # the baseline, once
    again = record(f132.cost_pair([1.0] * 3, [1.0] * 3,
                                  run_ids=("f132-again-a", "f132-again-b")))
    with pytest.raises(EvalError, match="recorded once") as info:
        record_prompt_eval(once, _copy(again))
    assert f"{REV} already holds a record anchored on its baseline" in str(info.value)
    with pytest.raises(EvalError, match="recorded once"):
        record_prompt_eval(once, _copy(self_base))     # the edit's self-baseline
    assert len(load_prompt_evals(once)["records"]) == 1
    # The SAME compare recorded again is the same baseline: an
    # acceptance added to it is not a second one.
    record_prompt_eval(once, _copy(regressed))
    record_prompt_eval(once, _copy(accepted))
    assert [r["verdict"] for r in load_prompt_evals(once)["records"]] == [
        "no regression"]
    # ... and before any baseline, while the pin stands, the writer takes
    # a baseline only at the pin's hash.
    pinned = tmp_path / "pinned.json"
    pinned.write_text(json.dumps(ledger_of(REV, VER, GRA)))
    with pytest.raises(EvalError, match="baseline_pending pin") as info:
        record_prompt_eval(pinned, _copy(self_base))
    assert edit_hash in str(info.value), info.value
    assert f132.HASHES[REV] in str(info.value), info.value
    assert load_prompt_evals(pinned)["records"] == []
    record_prompt_eval(pinned, _copy(accepted))
    # What the writer cannot see: with neither pin nor baseline on the
    # ledger it has no root, so it writes a self-baseline — and the
    # check refuses it.
    unchecked = tmp_path / "unchecked.json"
    unchecked.write_text(json.dumps(ledger_of(VER, GRA)))
    record_prompt_eval(unchecked, _copy(self_base))
    problems, pending = violations(load_prompt_evals(unchecked), at_edit)
    assert any("not at the root" in line and edit_hash in line for line in problems), problems
    assert pending == [VER, GRA], pending

    # (c) Nothing tells an owner to baseline "the same prompts".
    old_words = "(or the baseline of the same prompts)"
    [unmeasured] = violations(fresh, edited)[0]
    assert old_words not in unmeasured, unmeasured
    assert ("the baseline is recorded once, at the hash the prompt shipped "
            "with") in unmeasured, unmeasured
    spec = (REPO / "VALIDATOR-SPEC.md").read_text()
    assert old_words not in spec and "recorded once" in spec
    assert old_words not in LEDGER.read_text()

    # (d) The writer judges a record against records measured on ITS stack.
    abroad = _copy(accepted)
    abroad["stack"]["name"] = "another-stack"
    stacked = tmp_path / "stacked.json"
    stacked.write_text(json.dumps(ledger_of(VER, GRA, records=[abroad])))
    with pytest.raises(EvalError, match="not anchored"):
        record_prompt_eval(stacked, _copy(cut))
    assert load_prompt_evals(stacked)["records"] == [abroad]

    # By the CLI, the honest path: the baseline is recorded, then the
    # edit's own pair is refused and nothing lands.
    root_cli = tmp_path / "root-cli" / "prompt-evals.json"
    root_cli.parent.mkdir()
    files = {}
    for label, pair in (("base", f132.cost_pair([1.0] * 3, [1.0] * 3)),
                        ("edit", edit_pair)):
        files[label] = [tmp_path / f"{label}-a.json", tmp_path / f"{label}-b.json"]
        files[label][0].write_text(json.dumps(pair[0]))
        files[label][1].write_text(json.dumps(pair[1]))
    assert f132.eval_cli(["compare", *map(str, files["base"]), "--record", REV,
                          "--prompt-evals", str(root_cli)]) == 0
    assert f132.eval_cli(["compare", *map(str, files["edit"]), "--record", REV,
                          "--prompt-evals", str(root_cli)]) == 2
    err = capsys.readouterr().err
    assert "recorded once" in err and REV in err, err
    assert "Traceback" not in err, err
    assert len(load_prompt_evals(root_cli)["records"]) == 1

    # ---- A3 (review round 2): measured on the profile's own stack ----
    # The check is handed the profile's `model_stack`. A record naming
    # any other stack — a pass or a regression — is a problem and covers
    # nothing: it neither certifies nor blocks a hash.
    assert f132.STACK_NAME and f132.STACK["name"] == f132.STACK_NAME
    for record_in, verdict in ((accepted, "no regression"), (regressed, "regression")):
        for name in ("another-stack", f"{f132.STACK_NAME},another-stack"):
            abroad = ledger_of(VER, GRA, records=[_copy(record_in)])
            abroad["records"][0]["stack"]["name"] = name
            problems, pending = violations(abroad)
            assert any("measured on stack" in line and REV in line
                       and name in line for line in problems), (name, problems)
            assert any("unmeasured" in line and REV in line for line in problems), (
                name, problems)
            assert not any("a recorded compare is a regression" in line
                           for line in problems), (verdict, name, problems)
            assert pending == [VER, GRA], pending
    # A stack with no name is no stack: the record is malformed — whatever
    # its verdict.
    for record_in in (accepted, regressed):
        nameless = ledger_of(VER, GRA, records=[_copy(record_in)])
        nameless["records"][0]["stack"]["name"] = ""
        problems, pending = violations(nameless)
        assert any("record 1" in line and REV in line
                   and "stack is not named" in line for line in problems), problems
        assert not any("a recorded compare is a regression" in line
                       for line in problems), problems
        assert pending == [VER, GRA], pending
    # No stack handed over: nothing can be judged, and nothing is.
    problems, pending = prompt_eval_violations(
        ledger_of(VER, GRA, records=[_copy(accepted)]), shipped,
        frozen=FROZEN, baseline_at=roots, stack=None)
    assert any("measured on stack" in line for line in problems), problems
    assert pending == [VER, GRA]

    # ---- 6. The committed ledger, as CI reads it -----------------------
    real = load_prompt_evals(LEDGER)
    hashes = seat_prompt_hashes()
    assert real["version"] == 1
    problems, pending = prompt_eval_violations(
        real, hashes, frozen=FROZEN, baseline_at=BASELINE_AT,
        stack=f132.STACK_NAME)
    assert problems == [], problems
    # The roots are three well-formed hashes, one per measured prompt. A
    # root is the hash its prompt SHIPPED with: after a recorded cut the
    # current hash moves past it and the root stays, so it is never
    # compared with the current hash here.
    assert set(BASELINE_AT) == set(MEASURED)
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in BASELINE_AT.values())
    # The frozen prompt owes nothing: never pending, never pinned, and at
    # the hash this file carries. A measured prompt owes its baseline
    # exactly while it is pinned at its current hash and holds no
    # record — today all three are; the owner's paid compares turn each
    # pin into a baseline record, and this reads the same the day they do.
    assert FROZEN == {IMPL: hashes[IMPL]}
    assert IMPL not in pending and IMPL not in real["baseline_pending"]["hashes"]
    holds = {record.get("prompt") for record in real["records"]
             if isinstance(record, dict)}
    pins = real["baseline_pending"]["hashes"]
    for name in MEASURED:
        assert (name in pending) == (pins.get(name) == hashes[name]
                                     and name not in holds), name
        # A prompt still waiting for its baseline is pinned at its root.
        if name in pins and name not in holds:
            assert pins[name] == BASELINE_AT[name], name
    if pending:
        warnings.warn(
            "F-132: baseline compare pending for "
            f"{', '.join(pending)} — the owner's paid run", UserWarning,
            stacklevel=2)

    # ---- 7. ``factory eval compare --record`` --------------------------
    first, second = tmp_path / "before.json", tmp_path / "after.json"
    first.write_text(json.dumps(regressing[0]))
    second.write_text(json.dumps(regressing[1]))
    cli_ledger = tmp_path / "cli" / "prompt-evals.json"
    cli_ledger.parent.mkdir()
    # A cost rise beyond the spread is recorded as the regression it is.
    assert f132.eval_cli(["compare", str(first), str(second),
                          "--record", REV,
                          "--prompt-evals", str(cli_ledger)]) == 0
    out = capsys.readouterr().out
    assert "verdict: regression" in out and "no regression" not in out
    assert "a cost regression" in out and "total_cost_usd" in out
    [only] = load_prompt_evals(cli_ledger)["records"]
    assert only["verdict"] == "regression" and only["prompt"] == REV
    assert only["before"]["report"]["sha256"] == _sha(first.read_bytes())
    assert only["after"]["report"]["id"] == "f132-after"
    # The owner's acceptance needs the owner's name, and vice versa.
    assert f132.eval_cli(["compare", str(first), str(second),
                          "--record", REV, "--prompt-evals", str(cli_ledger),
                          "--accept-cost", "worth it"]) == 2
    err = capsys.readouterr().err
    assert "--accepted-by" in err and "Traceback" not in err
    assert f132.eval_cli(["compare", str(first), str(second),
                          "--record", REV, "--prompt-evals", str(cli_ledger),
                          "--accepted-by", "Anthony"]) == 2
    assert "--accept-cost" in capsys.readouterr().err
    # Re-recording the same compare with the acceptance replaces its record.
    assert f132.eval_cli(["compare", str(first), str(second),
                          "--record", REV, "--prompt-evals", str(cli_ledger),
                          "--accept-cost", "worth it",
                          "--accepted-by", "Anthony"]) == 0
    out = capsys.readouterr().out
    assert "no regression" in out and "accepted" in out.lower()
    [only] = load_prompt_evals(cli_ledger)["records"]
    assert only["verdict"] == "no regression"
    assert only["owner_acceptance"]["by"] == "Anthony"
    # One repeat: a record that can never accept.
    lone_first, lone_second = tmp_path / "one-a.json", tmp_path / "one-b.json"
    lone = f132.cost_pair([1.0], [1.0])
    lone_first.write_text(json.dumps(lone[0]))
    lone_second.write_text(json.dumps(lone[1]))
    assert f132.eval_cli(["compare", str(lone_first), str(lone_second),
                          "--record", REV,
                          "--prompt-evals", str(cli_ledger)]) == 0
    out = capsys.readouterr().out
    assert "no spread" in out and "within noise" not in out
    assert len(load_prompt_evals(cli_ledger)["records"]) == 2
    # Refusals name the offender, exit 2 and write nothing.
    assert f132.eval_cli(["compare", str(first), str(second),
                          "--record", "notes.md",
                          "--prompt-evals", str(cli_ledger)]) == 2
    assert "notes.md" in capsys.readouterr().err
    assert f132.eval_cli(["compare", str(first), str(second), "--record", REV,
                          "--prompt-evals", str(tmp_path / "nowhere" / "l.json")]) == 2
    err = capsys.readouterr().err
    # Refused for ITS reason, not because the write happened to fail.
    assert "does not exist" in err and "no check reads" in err, err
    assert not (tmp_path / "nowhere").exists()
    assert len(load_prompt_evals(cli_ledger)["records"]) == 2
    # Review round 2 (A2): a cut with no baseline behind it is refused by
    # the CLI, naming what to record first — and recorded once it is.
    cut_first, cut_second = tmp_path / "cut-a.json", tmp_path / "cut-b.json"
    cut_first.write_text(json.dumps(cut_pair[0]))
    cut_second.write_text(json.dumps(cut_pair[1]))
    anchored = tmp_path / "anchored" / "prompt-evals.json"
    anchored.parent.mkdir()
    count = len(load_prompt_evals(cli_ledger)["records"])
    assert f132.eval_cli(["compare", str(cut_first), str(cut_second),
                          "--record", REV, "--prompt-evals", str(anchored)]) == 2
    err = capsys.readouterr().err
    assert "not anchored" in err and "record the baseline first (two runs of the " \
        "prompts as they shipped, at the hash they shipped with), then the " \
        "change against it" in err, err
    assert "Traceback" not in err
    assert load_prompt_evals(anchored)["records"] == []
    assert len(load_prompt_evals(cli_ledger)["records"]) == count
    assert f132.eval_cli(["compare", str(first), str(second), "--record", REV,
                          "--prompt-evals", str(anchored), "--accept-cost",
                          "worth it", "--accepted-by", "Anthony"]) == 0
    assert f132.eval_cli(["compare", str(cut_first), str(cut_second),
                          "--record", REV, "--prompt-evals", str(anchored)]) == 0
    assert [r["after"]["hash"] for r in load_prompt_evals(anchored)["records"]] == [
        f132.HASHES[REV], cut_hash]
    # Review round 2 (A3): a report that ran with --role overrides makes
    # no record, by CLI as by API.
    for side, name in ((0, cut_first), (1, cut_second)):
        report = json.loads(name.read_text())
        report["cases"]["run"]["role_overrides"] = {"reviewer.hunt": "glm-4.5-air"}
        name.write_text(json.dumps(report))
        assert f132.eval_cli(["compare", str(cut_first), str(cut_second),
                              "--record", REV, "--prompt-evals", str(anchored)]) == 2
        err = capsys.readouterr().err
        assert "role overrides" in err and "without --role" in err, err
        assert "Traceback" not in err
        assert len(load_prompt_evals(anchored)["records"]) == 2
        report["cases"]["run"]["role_overrides"] = {}
        name.write_text(json.dumps(report))
    # Without --record nothing is written and the page still shows cost.
    assert f132.eval_cli(["compare", str(first), str(second)]) == 0
    out = capsys.readouterr().out
    assert "dollars" in out and "total_cost_usd" in out
    assert f132.eval_cli(["compare", "--help"]) == 0
    out = capsys.readouterr().out
    assert "--record" in out and "--accept-cost" in out
    assert "--accepted-by" in out and "--prompt-evals" in out
    assert "frozen" in out and "implementer.md" in out
    # (argparse re-wraps the help: compare it with its whitespace collapsed)
    flat = " ".join(out.split())
    assert "(or the baseline of the same prompts)" not in flat
    assert "The baseline is recorded once, at the hash the prompt shipped with" in flat

    # ---- The frozen prompt cannot be recorded at all (amendment #232) --
    # No eval runs `implementer.md`, so no compare ever measured it: a
    # record for it would cover an edit with numbers that never moved
    # with it. The writer refuses, by API and by CLI; the check refuses
    # such a record written by hand; and an edit to the prompt fails
    # beside it, naming the missing measure.
    with pytest.raises(EvalError, match="frozen") as info:
        record(f132.cost_pair([1.0] * 3, [1.0] * 3), prompt=IMPL)
    assert "no implementer session" in str(info.value)
    forged_frozen = _copy(accepted)
    forged_frozen["prompt"] = IMPL
    forged_frozen["after"] = dict(forged_frozen["after"], hash=edited_impl)
    with_forged = ledger_of(REV, VER, GRA, records=[forged_frozen])
    problems, pending = violations(with_forged, {**shipped, IMPL: edited_impl})
    assert len(problems) == 2, problems          # the record, the edit
    assert any("no eval runs that prompt" in problem for problem in problems), problems
    assert any(IMPL in problem and edited_impl in problem
               and "naming the missing measure" in problem
               for problem in problems), problems
    assert pending == [REV, VER, GRA]
    # ... and with NO edit: the forged record still stands for nothing,
    # so it is a problem on its own.
    [alone] = violations(with_forged)[0]
    assert "no eval runs that prompt" in alone, alone
    count = len(load_prompt_evals(cli_ledger)["records"])
    assert f132.eval_cli(["compare", str(first), str(second), "--record", IMPL,
                         "--prompt-evals", str(cli_ledger)]) == 2
    err = capsys.readouterr().err
    assert "frozen" in err and "no implementer session" in err, err
    assert "Traceback" not in err
    assert len(load_prompt_evals(cli_ledger)["records"]) == count
    # Nothing in this test wrote the committed ledger.
    assert LEDGER.read_bytes() == committed


def test_usage_is_recorded_per_case(tmp_path):
    """The measuring half of AC-2: the eval's stored-case runs carry
    what their sessions reported — tokens, cache reads, the reported
    ``total_cost_usd`` — and the stack each case ran on, read off the
    real ``run_stored_cases`` path with metered scripted seats."""
    from factory.contract import load_profile
    from factory.escapes import load_cases
    from factory.eval import run_stored_cases, usage_summary
    from factory.models import resolve_grader, resolve_role
    from factory.session import SessionRecord

    # usage_summary: every session counted once; an unknown is never a 0.
    def session(cost, usage=True, status="completed"):
        return SessionRecord(
            seat="reviewer", status=status, num_turns=1,
            usage=({"input": 100, "cache_read": 900, "cache_write": 0,
                    "output": 10} if usage else None),
            total_cost_usd=cost)

    full = usage_summary([session(0.10), session(0.20)])
    assert full == {"sessions": 2, "unknown_sessions": 0, "input": 200,
                    "cache_read": 1800, "cache_write": 0, "output": 20,
                    "tokens": 2020, "cache_hit_rate": approx(0.9),
                    "cost_usd": 0.30, "cost_known_usd": 0.30,
                    "cost_sessions": 2}
    dead = usage_summary([session(0.10), session(None, usage=False,
                                                 status="failed")])
    assert dead["unknown_sessions"] == 1 and dead["tokens"] is None
    assert dead["cost_usd"] is None and dead["cost_known_usd"] == 0.10
    half = usage_summary([session(0.10, usage=False)])
    assert half["tokens"] is None and half["cost_usd"] == 0.10
    # A count one session left unknown makes the sum unknown, not smaller.
    partial = session(0.05)
    partial.usage = {"input": 50, "cache_read": None, "cache_write": 0,
                     "output": 5}
    mixed = usage_summary([session(0.10), partial])
    assert mixed["input"] == 150 and mixed["cache_read"] is None
    assert mixed["tokens"] is None and mixed["cache_hit_rate"] is None
    assert mixed["cost_usd"] == 0.15
    assert usage_summary([]) == {
        "sessions": 0, "unknown_sessions": 0, "input": 0, "cache_read": 0,
        "cache_write": 0, "output": 0, "tokens": 0, "cache_hit_rate": None,
        "cost_usd": None, "cost_known_usd": 0.0, "cost_sessions": 0}
    # A forged cost (a bool, a string) is no cost.
    lying = session(0.10)
    lying.total_cost_usd = True
    assert usage_summary([lying])["cost_usd"] is None
    # Cache hits are read over EVERY prompt token — a cache write counts.
    writing = session(0.10)
    writing.usage = {"input": 100, "cache_read": 900, "cache_write": 1000,
                     "output": 10}
    assert usage_summary([writing])["cache_hit_rate"] == approx(0.45)
    assert usage_summary([writing])["tokens"] == 2010

    # The real path: one escape case, two repeats, metered seats.
    world = f125.World.build(tmp_path)
    run = f125.publish(world)
    assert f132.eval_cli([
        "add-escape", run.run_id, "--answer", f125.ANSWER, "--file",
        f125.BILLING, "--line", str(f125.DEFECT_LINE),
        "--factory-root", str(world.root)]) == 0
    cases = load_cases(world.root)
    assert len(cases) == 1 and cases[0]["kind"] == "escape"
    inner = f125.Seats({f125.TASK_ID: [[f125.ANSWER_FINDING]] * 2},
                       grader=f125.StrictGrader(keys=f125.ANSWER_KEYS))
    seats = f132.MeteredSeats(inner)
    result = run_stored_cases(
        cases, factory_root=world.root, command_runner=run_command,
        session_runner=seats, reviewers=2, repeats=2, config=world.config())
    assert [r["repeat"] for r in result["escapes"]] == [1, 2]
    profile = load_profile(world.repo / ".factory" / "project.yaml")
    config = world.config()

    def resolved(role: str) -> dict:
        spec = (resolve_grader(profile, config) if role == "grader"
                else resolve_role(profile, config, role))
        return {"kind": spec.kind, "model": spec.model}

    stack = {"name": "graded", "roles": {
        role: resolved(role) for role in (
            "reviewer.conformance", "reviewer.hunt", "verifier", "grader")}}
    for record in result["escapes"]:
        assert record["stages"] == {"raw": True, "verified": True,
                                    "final": True}
        # By hand: two reviewers at $0.10 (1000 tokens each), two
        # verifiers at $0.20 (a blocking finding gets two; 2000 each),
        # two grader passes at $0.30 (3000 each) — half of each read
        # from cache, ten tokens out.
        assert record["usage"] == {
            "sessions": 6, "unknown_sessions": 0,
            "input": 2 * (500 + 1000 + 1500),
            "cache_read": 2 * (500 + 1000 + 1500), "cache_write": 0,
            "output": 60, "tokens": 2 * (1000 + 2000 + 3000) + 60,
            "cache_hit_rate": approx(0.5),
            "cost_usd": approx(0.2 + 0.4 + 0.6),
            "cost_known_usd": approx(1.2), "cost_sessions": 6}
        assert record["stack"] == stack
    # Every session of both runs was counted exactly once: per run one
    # seat per lens, two verifiers, two grader passes.
    assert Counter(role for _, role in seats.calls) == {
        "reviewer.conformance": 2, "reviewer.hunt": 2, "verifier": 4,
        "grader": 4}
    assert all(type(record["usage"][name]) is int
               for record in result["escapes"]
               for name in ("input", "cache_read", "cache_write", "output",
                            "tokens")), "token counts are counts"
    # The recall record is what it was: usage rides beside it.
    assert result["recall"]["all"]["raw"]["caught"] == 2

    # A session that died leaves the run's usage unknown, and is counted.
    dead_seats = f132.MeteredSeats(
        f125.Seats({f125.TASK_ID: [[f125.ANSWER_FINDING]]},
                   grader=f125.StrictGrader(keys=f125.ANSWER_KEYS)),
        dead=("verifier",))
    result = run_stored_cases(
        cases, factory_root=world.root, command_runner=run_command,
        session_runner=dead_seats, reviewers=2, repeats=1, config=config)
    usage = result["escapes"][0]["usage"]
    assert usage["sessions"] == 6 and usage["unknown_sessions"] == 2
    assert usage["cost_usd"] is None and usage["tokens"] is None
    assert usage["cost_known_usd"] == approx(0.2 + 0.6)
    assert usage["cost_sessions"] == 4

    # A seat that reports nothing at all (the pre-F-132 scripted shape).
    plain_seats = f125.Seats(
        {f125.TASK_ID: [[f125.ANSWER_FINDING]]},
        grader=f125.StrictGrader(keys=f125.ANSWER_KEYS))
    result = run_stored_cases(
        cases, factory_root=world.root, command_runner=run_command,
        session_runner=plain_seats, reviewers=2, repeats=1, config=config)
    usage = result["escapes"][0]["usage"]
    assert usage["sessions"] == 6 and usage["unknown_sessions"] == 6
    assert usage["cost_usd"] is None and usage["cost_known_usd"] == 0.0
    assert result["escapes"][0]["stack"] == stack

    # A seat whose verdict fails to parse is re-run once: both of its
    # sessions count. The hunt seat always answers with prose, so the
    # union is an invalid FAIL; what the conformance seat raised is still
    # graded (recall's raw stage counts it), so the two grader passes run
    # too and no verifier does. By hand: three reviewer sessions at $0.10
    # and two grader passes at $0.30.
    retry_seats = f132.MeteredSeats(f125.Seats(
        {f125.TASK_ID: [[f125.ANSWER_FINDING]]}, garbage_second=True,
        grader=f125.StrictGrader(keys=f125.ANSWER_KEYS)))
    result = run_stored_cases(
        cases, factory_root=world.root, command_runner=run_command,
        session_runner=retry_seats, reviewers=2, repeats=1, config=config)
    retried = result["escapes"][0]
    usage = retried["usage"]
    assert retried["stages"] == {"raw": True, "verified": False,
                                 "final": False}
    assert usage["sessions"] == 5 and usage["unknown_sessions"] == 0
    assert usage["cost_usd"] == approx(0.3 + 0.6)
    assert usage["cost_sessions"] == 5
    assert len(retry_seats.calls) == usage["sessions"]
    assert Counter(role for _, role in retry_seats.calls) == {
        "reviewer.conformance": 1, "reviewer.hunt": 2, "grader": 2}

    # A review a quota hit voids still spent what its sessions spent: the
    # review is voided (no verdict), and its usage is on the record.
    class QuotaSeats(f132.MeteredSeats):
        def __call__(self, seat, prompt, run_dir, profile, **kwargs):
            if kwargs.get("role") == "reviewer.hunt":
                return SessionRecord(
                    seat=seat, status="failed",
                    reason="the provider refused: quota", api_status=429)
            return super().__call__(seat, prompt, run_dir, profile, **kwargs)

    quota_seats = QuotaSeats(f125.Seats(
        {f125.TASK_ID: [[f125.ANSWER_FINDING]]},
        grader=f125.StrictGrader(keys=f125.ANSWER_KEYS)))
    result = run_stored_cases(
        cases, factory_root=world.root, command_runner=run_command,
        session_runner=quota_seats, reviewers=2, repeats=1, config=config)
    voided = result["escapes"][0]
    assert voided["voided"] is True and voided["void_reason"] == "verifier_quota"
    assert voided["usage"]["sessions"] == 2
    assert voided["usage"]["unknown_sessions"] == 1
    assert voided["usage"]["cost_usd"] is None
    assert voided["usage"]["cost_known_usd"] == approx(0.10)
    assert result["recall"]["all"]["raw"]["judged"] == 0

    # The system prompt a seat ran with does not vary by case or repeat:
    # one text per seat across both repeats of the case (AC-3 on the
    # real review path). The verifier fan-out names no role kwarg: its
    # seat is its role.
    ran_with = {
        role: [call.kwargs["system_prompt"] for call in inner.calls
               if call.role == role]
        for role in ("reviewer.conformance", "reviewer.hunt")}
    ran_with["verifier"] = [call.kwargs["system_prompt"]
                            for call in inner.calls
                            if call.seat == "verifier" and call.role is None]
    for role, prompts in ran_with.items():
        assert len(prompts) >= 2 and len(set(prompts)) == 1, role


def test_a_full_eval_names_its_run_and_prompts(tmp_path, monkeypatch):
    """``factory eval`` writes ``cases.run``: the report's id and the
    certified hash of every seat prompt it ran with — what a record
    cites."""
    from factory.prompts import seat_prompt_hashes

    world = f125.World.build(tmp_path)
    seats = f132.MeteredSeats(f125.Seats())
    seen: dict = {}

    import factory.cli as cli
    real = cli.run_on_demand_eval

    def scripted(factory_root, out_path, *, reviewers, repeats,
                 keep_fixture, config=None):
        result = real(factory_root, out_path, reviewers=reviewers,
                      repeats=repeats, keep_fixture=keep_fixture,
                      session_runner=seats, command_runner=run_command,
                      config=config)
        seen["path"] = result["report_path"]
        return result

    monkeypatch.setattr(cli, "run_on_demand_eval", scripted)
    assert f132.eval_cli(["--factory-root", str(world.root),
                          "--repeats", "1"]) == 0
    report = json.loads(seen["path"].read_text())
    run = report["cases"]["run"]
    assert re.fullmatch(r"\d{8}T\d{6}Z", run["id"])
    assert seen["path"].name == f"seeded-eval-{run['id']}.json"
    assert run["prompt_hashes"] == seat_prompt_hashes()
    assert run["role_overrides"] == {}
    assert report["repeats"] == 1


def test_shared_text_moves_the_certified_hash():
    """Review round 2 (A4): the certified hash of a seat prompt covers
    the SHARED text a seat reads, not only its file — the blocks the
    assembly adds (the severity rubric, the defect-hunt lens) and the
    template it writes per-project content into — so no edit to what
    ``factory/prompts.py`` tells a seat leaves that figure standing.

    The figure is the seat's prompts as the REAL assemblers build them
    for a fixed set of canary profiles; nothing in it is typed beside the
    canaries' own values. So the proof is mechanical: every string
    literal the assembly can hand a seat is edited, one at a time, in the
    module's own source (parsed, edited and run in a fresh namespace —
    the committed file is never touched), and each edit must move the
    certified hash of exactly the seats that read that literal."""
    from factory.prompts import (
        CANARY_JOIN,
        DEFECT_HUNT_LENS,
        SEAT_PROMPT_FILES,
        SEVERITY_RUBRIC,
        load_prompt,
        prompt_hash,
        seat_prompt_hashes,
        seat_prompt_texts,
    )

    hashes = seat_prompt_hashes()
    assert list(hashes) == list(SEAT_PROMPT_FILES)
    # One figure, whatever temporary directory the canaries were written
    # to: the same result twice.
    assert seat_prompt_hashes() == hashes
    assert re.fullmatch(r"[0-9a-f]{64}", FROZEN[IMPL])
    assert FROZEN[IMPL] == hashes[IMPL]

    # What it is built from: per seat prompt file, the DISTINCT prompts
    # its seats read for the canary profiles — the implementer's alone
    # and with the project's mechanics; the conformance seat's and the
    # hunt seat's, without standards and with two standards files; the
    # verifier's without and with; the grader's file and nothing else.
    texts = seat_prompt_texts()
    assert {name: len(seen) for name, seen in texts.items()} == {
        IMPL: 2, REV: 4, VER: 2, GRA: 1}
    assert hashes == {name: prompt_hash(CANARY_JOIN.join(seen))
                      for name, seen in texts.items()}
    files = {name: _sha(load_prompt(name)) for name in SEAT_PROMPT_FILES}
    # The grader's prompt IS its file; every other seat reads more.
    assert hashes[GRA] == files[GRA]
    assert {name for name in hashes if hashes[name] != files[name]} == {
        IMPL, REV, VER}
    conformance = [t for t in texts[REV] if DEFECT_HUNT_LENS not in t]
    hunt = [t for t in texts[REV] if DEFECT_HUNT_LENS in t]
    assert len(conformance) == len(hunt) == 2
    assert all(SEVERITY_RUBRIC in t for t in texts[REV] + texts[VER])
    assert not any(SEVERITY_RUBRIC in t for t in texts[IMPL] + texts[GRA])
    # Only the canary STANDS for what varies by project: no path of the
    # temporary directory reaches a text.
    assert not any("factory-canary-" in t for seen in texts.values() for t in seen)

    # ---- The two blocks the round-1 hash missed ------------------------
    rubric = f132.certified_hashes_with("SEVERITY_RUBRIC", SEVERITY_RUBRIC)
    assert {name for name in hashes if rubric[name] != hashes[name]} == {REV, VER}
    lens = f132.certified_hashes_with("DEFECT_HUNT_LENS", DEFECT_HUNT_LENS)
    assert {name for name in hashes if lens[name] != hashes[name]} == {REV}

    # ---- Every literal the assembly can hand a seat --------------------
    # (where, literal): the assembler's own constants and the shared
    # blocks it adds — never its docstring, the profile keys it reads,
    # what a lens is compared with, the file names it selects or the
    # text of a `raise`.
    literals = f132.prompt_literals()
    assert len(literals) >= 18, literals
    for site in (("assemble_implementer_prompt", "\n\n## This project\n\n"),
                 ("assemble_implementer_prompt", "- The project's tests run with: `"),
                 ("assemble_reviewer_prompt", "### "),
                 ("assemble_reviewer_prompt", "\n\n## Project standards\n\n"),
                 ("assemble_verifier_prompt", "\n\n## Project standards\n\n"),
                 ("reviewer_seat_prompts", "\n\n"),
                 ("SEVERITY_RUBRIC", SEVERITY_RUBRIC),
                 ("DEFECT_HUNT_LENS", DEFECT_HUNT_LENS)):
        assert site in literals, site
    keys = {"commands", "test", "test_ref", "paths", "protected",
            "standards", "repo", "path", *SEAT_PROMPT_FILES, "conformance"}
    assert not [site for site in literals if site[1] in keys], "a key read as text"

    # Which seats read what: the assembler that writes a literal, and
    # only the seats whose prompt carries it.
    readers = {
        "assemble_implementer_prompt": {IMPL},
        "assemble_reviewer_prompt": {REV},
        "reviewer_seat_prompts": {REV},
        "DEFECT_HUNT_LENS": {REV},
        "assemble_verifier_prompt": {VER},
        "SEVERITY_RUBRIC": {REV, VER},
    }
    assert {where for where, _ in literals} <= set(readers), "an assembler ASSEMBLERS does not list"
    for where, literal in literals:
        edited = f132.certified_hashes_with(where, literal)
        moved_seats = {name for name in hashes if edited[name] != hashes[name]}
        assert moved_seats == readers[where], (where, literal, moved_seats)
    # The edit helper edits what it says and nothing else: a literal that
    # is not there is refused, never silently "edited".
    with pytest.raises(AssertionError, match="holds no string literal"):
        f132.certified_hashes_with("assemble_grader_prompt", "- no such line")
    # ... and its exclusions are the three that reach no seat, pinned on
    # a module of the same shape: a docstring, a profile key (a `.get`
    # argument and a subscript) and the text of a `raise` are left out;
    # what a prompt is built from — a concatenation, an f-string's parts
    # and a block an assembler ADDS — is in.
    shaped = (
        "BLOCK = 'block text'\n"
        "FILE = 'file.md'\n"
        "def assemble_implementer_prompt(profile=None):\n"
        "    " + '"""' + "A docstring: no seat reads it." + '"""' + "\n"
        "    if profile.get('commands')['test']:\n"
        "        return f'- line {profile}' + '- tail ' + BLOCK\n"
        "    return ''\n"
        "def assemble_reviewer_prompt(profile=None):\n"
        "    return ''\n"
        "def reviewer_seat_prompts(profile=None, reviewers=2):\n"
        "    return ['']\n"
        "def assemble_verifier_prompt(profile=None):\n"
        "    raise PromptError('raised text ' + 'reaches no seat')\n"
        "def assemble_grader_prompt(profile=None):\n"
        "    return ''\n")
    assert sorted(f132.prompt_literals(shaped)) == sorted([
        ("assemble_implementer_prompt", "- line "),
        ("assemble_implementer_prompt", "- tail "),
        ("BLOCK", "block text")])


def test_a_prompt_edited_during_the_eval_leaves_a_report_no_record_names(
        tmp_path, monkeypatch, capsys):
    """Review round 2 (N1): ``factory eval`` hashes the seat prompts
    BEFORE its first session and again after its last, and writes the
    hashes a record cites only when the two agree. A seat prompt that
    changed while the eval ran leaves a report that names no prompts:
    the results are kept (they were paid for), the page and the command
    say why, the command exits non-zero, and no prompt-eval record can
    be made from that report — by its own reason, not by a missing
    block's."""
    import shutil

    import factory.cli as cli
    import factory.prompts as prompts_module
    from factory.eval import EvalError, prompt_eval_record, render_report
    from factory.prompts import SEAT_PROMPT_FILES, seat_prompt_hashes

    # The prompts as this eval reads them: a COPY of the shipped
    # directory, so the edit below cannot touch a committed file.
    shipped_dir = prompts_module.PROMPTS_DIR
    before_bytes = {name: (shipped_dir / name).read_bytes()
                    for name in SEAT_PROMPT_FILES}
    prompts_dir = tmp_path / "prompts"
    shutil.copytree(shipped_dir, prompts_dir)
    monkeypatch.setattr(prompts_module, "PROMPTS_DIR", prompts_dir)
    unchanged = seat_prompt_hashes()

    world = f125.World.build(tmp_path)
    metered = f132.MeteredSeats(f125.Seats())
    lock, seen, edited = threading.Lock(), {}, []

    def seats(seat, prompt, run_dir, profile, **kwargs):
        with lock:
            first = not edited
            if first:
                edited.append(seat)
                # One seat prompt changes while the eval runs — after the
                # hashes were taken, before most sessions read it.
                with (prompts_dir / VER).open("a", encoding="utf-8") as handle:
                    handle.write("\nOne more line.\n")
        return metered(seat, prompt, run_dir, profile, **kwargs)

    def scripted(factory_root, out_path, *, reviewers, repeats,
                 keep_fixture, config=None):
        result = real(factory_root, out_path, reviewers=reviewers,
                      repeats=repeats, keep_fixture=keep_fixture,
                      session_runner=seats, command_runner=run_command,
                      config=config)
        seen["path"] = result["report_path"]
        return result

    real = cli.run_on_demand_eval
    monkeypatch.setattr(cli, "run_on_demand_eval", scripted)
    assert f132.eval_cli(["--factory-root", str(world.root),
                          "--repeats", "1"]) == 2
    out, err = capsys.readouterr()
    assert edited, "no seat ran: the edit never happened"
    report = json.loads(Path(seen["path"]).read_text())
    # The report stands — every seed's result is in it — but names no
    # prompts.
    assert report["per_seed"] and report["repeats"] == 1, "the paid results were dropped"
    assert "run" not in report["cases"]
    refused = report["cases"]["run_refused"]
    assert set(refused) == {"before", "after"}
    assert refused["before"] == unchanged
    assert set(refused["after"]) == set(SEAT_PROMPT_FILES)
    assert [name for name in SEAT_PROMPT_FILES
            if refused["after"][name] != unchanged[name]] == [VER]
    # Said where the owner reads: the page, and the command.
    assert "NO prompt hashes for this report" in out
    assert "the eval ran (verifier.md), so no prompt-eval record" in out, out
    assert "a seat prompt changed while the eval ran" in err
    assert "re-run the eval" in err and "Traceback" not in err
    assert "NO prompt hashes for this report" in render_report(report)
    # No record can be made from it — refused for ITS reason, whichever
    # side it is on.
    other = f132.cost_pair([1.0] * 3, [1.0] * 3)[1]
    for order in ((report, other), (other, report)):
        with pytest.raises(EvalError, match="changed while its eval ran") as info:
            prompt_eval_record(
                *order, VER, before_source={"id": "a", "sha256": "1" * 64},
                after_source={"id": "b", "sha256": "2" * 64})
        assert "verifier.md" in str(info.value), info.value
        assert "no record can be made from it" in str(info.value)
    # The control: the same world, the prompt put back, no edit — the
    # report names its prompts and the command succeeds
    # (test_a_full_eval_names_its_run_and_prompts holds the block's shape).
    shutil.copy2(shipped_dir / VER, prompts_dir / VER)
    edited.append("already")
    assert f132.eval_cli(["--factory-root", str(world.root),
                          "--repeats", "1"]) == 0
    capsys.readouterr()
    clean = json.loads(Path(seen["path"]).read_text())
    assert clean["cases"]["run"]["prompt_hashes"] == unchanged
    assert "run_refused" not in clean["cases"]
    # And nothing here touched a committed prompt.
    assert {name: (shipped_dir / name).read_bytes()
            for name in SEAT_PROMPT_FILES} == before_bytes


def test_an_unknown_role_cost_stays_unknown():
    """Review round 2 (N2): the per-role usage of a cheap-first replay
    (``_merge_by_role``, every session of every pass counted once) reads
    a cost no session reported as UNKNOWN — ``None`` — never as $0.00,
    as the replay's own ``cost_usd`` does (F-110 B7). A role priced by
    some sessions and not others is marked partial beside what they did
    report."""
    from factory.bench import _merge_by_role

    def bucket(sessions: int, *, cost=0.0, cost_sessions=None) -> dict:
        """One pass's bucket for a role, in the trace reader's shape
        (``_trace_roles``): ``cost_usd`` 0.0 beside ``cost_sessions`` 0
        when nothing reported a cost."""
        return {"sessions": sessions, "turns": sessions,
                "input_tokens": 100 * sessions, "output_tokens": 10 * sessions,
                "cost_usd": cost,
                "cost_sessions": sessions if cost_sessions is None else cost_sessions,
                "models": ["glm-5.3"]}

    def cost_of(merged: dict, role: str):
        return merged[role].get("cost_usd"), merged[role].get("cost_partial", False)

    priced = {"by_role": {"implementer": bucket(2, cost=6.0),
                          "verifier": bucket(1, cost=0.5)}}
    # A pass whose sessions of a role reported no cost is spend of an
    # unknown size. Unknown alone: no figure at all, and no "partial" —
    # nothing is known to be part of it. The sessions themselves count.
    [merged] = _merge_by_role([{"by_role": {
        "implementer": bucket(3, cost_sessions=0)}}]).values()
    assert cost_of({"implementer": merged}, "implementer") == (None, False)
    assert merged["sessions"] == 3 and merged["turns"] == 3
    assert merged["input_tokens"] == 300
    # Two such passes are still unknown — 0 + 0 is not a measurement.
    merged = _merge_by_role([{"by_role": {"implementer": bucket(2, cost_sessions=0)}},
                             {"by_role": {"implementer": bucket(1, cost_sessions=0)}}])
    assert cost_of(merged, "implementer") == (None, False)
    # Beside a pass that did report: what the priced pass reported, and
    # marked partial — the sum is a lower bound, never the whole spend.
    merged = _merge_by_role([priced, {"by_role": {
        "implementer": bucket(3, cost_sessions=0)}}])
    assert cost_of(merged, "implementer") == (6.0, True)
    assert merged["implementer"]["sessions"] == 5
    assert merged["implementer"]["cost_sessions"] == 2
    # A role the unpriced pass never ran is untouched by it.
    assert cost_of(merged, "verifier") == (0.5, False)
    # Within ONE pass: some of a role's sessions priced, some not.
    merged = _merge_by_role([{"by_role": {
        "implementer": bucket(2, cost=3.0, cost_sessions=1)}}])
    assert cost_of(merged, "implementer") == (3.0, True)
    # Priced passes only: the sum, and no mark.
    merged = _merge_by_role([priced, {"by_role": {
        "implementer": bucket(1, cost=2.0)}}])
    assert cost_of(merged, "implementer") == (8.0, False)
    assert cost_of(merged, "verifier") == (0.5, False)
    # A pass that ran no session of the role at all has no bucket for
    # it: nothing to add, nothing unknown.
    merged = _merge_by_role([priced, {"by_role": {"grader": bucket(1, cost=0.1)}},
                             {"by_role": {}}])
    assert cost_of(merged, "implementer") == (6.0, False)
    assert cost_of(merged, "grader") == (0.1, False)


# ------------------------------------------------------------------ AC-3 ---

# seat prompt file -> (is the rubric shared text here?, the per-project
# heading or None when the seat assembles nothing per project)
SHARED = {IMPL: (False, "## This project\n"),
          REV: (True, "## Project standards\n"),
          VER: (True, "## Project standards\n"),
          GRA: (False, None)}


def _seat_file(seat: str) -> str:
    return {"implementer": IMPL, "verifier": VER, "grader": GRA}.get(
        seat, REV if seat.startswith("reviewer-") else None)


def _real_profiles(tmp_path: Path) -> "list[dict | None]":
    """The profiles this repository ships — its own (it names two
    standards files) and the two project adapters — plus a synthetic
    project with two standards and every mechanic the implementer prompt
    carries, and no profile at all."""
    from factory.contract import load_profile

    own = load_profile(REPO / ".factory" / "project.yaml")
    assert len(own.get("standards") or []) == 2
    assert (own.get("commands") or {}).get("test")
    # Its standards are read from THIS checkout, whatever machine runs.
    profiles: "list[dict | None]" = [
        {**own, "repo": {**own["repo"], "path": str(REPO)}}]
    for name in ("jobfinderos.project.yaml",
                 "soloadventurer-web.project.yaml"):
        loaded = load_profile(REPO / "projects" / name)
        assert not loaded.get("standards")
        profiles.append(loaded)
    repo = tmp_path / "synthetic"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "ONE.md").write_text("# One\n\nFirst standard.\n")
    (repo / "docs" / "TWO.md").write_text("# Two\n\nSecond standard.\n")
    profiles.append({
        "name": "synthetic", "repo": {"path": str(repo)},
        "commands": {"test": "pytest -q", "test_ref": "pytest -q -k {}"},
        "paths": {"protected": ["a/**", "b.py"]},
        "standards": ["docs/ONE.md", "docs/TWO.md"]})
    profiles.append(None)
    return profiles


def test_ac_3(tmp_path, monkeypatch):
    """AC-3: every assembled seat prompt puts the shared seat text first
    and the per-project content after it — with ONE named exception, the
    defect-hunt lens — and nothing run-specific (time, run id, attempt
    number) is in any system prompt: every seat's prompt is built twice
    from two different runs' values fed through every input the
    assemblers take, under two different clocks, and must come out
    byte-identical.

    The exception (the reviewer's ruling of 2026-12-09; an owner
    decision, an amendment of the wording with the owner): the lens
    FOLLOWS the project standards, so a hunt seat's prompt is the
    conformance seat's whole prompt plus the lens — a strict extension,
    and the longest prefix two reviewer seats share. It holds only while
    the hunt prompt is exactly that.
    """
    import contextlib
    import datetime as datetime_module
    import inspect
    import time

    from factory.prompts import (
        DEFECT_HUNT_LENS,
        SEAT_PROMPT_FILES,
        SEVERITY_RUBRIC,
        assemble_grader_prompt,
        assemble_implementer_prompt,
        assemble_reviewer_prompt,
        assemble_verifier_prompt,
        assembled_seat_prompts,
        load_prompt,
        reviewer_seat_lens,
        reviewer_seat_prompts,
    )

    # The assemblers' ONLY inputs are a profile and, for the fan-out, a
    # seat count: no run id, time or attempt number can reach a system
    # prompt except through the profile.
    for assembler in (assemble_implementer_prompt, assemble_reviewer_prompt,
                      assemble_verifier_prompt, assemble_grader_prompt):
        assert list(inspect.signature(assembler).parameters) == ["profile"], \
            assembler.__name__
    assert list(inspect.signature(reviewer_seat_prompts).parameters) == [
        "profile", "reviewers"]
    assert list(inspect.signature(assembled_seat_prompts).parameters) == [
        "profile", "reviewers"]
    assert set(SEAT_PROMPT_FILES) == {IMPL, REV, VER, GRA}

    # Two runs that differ in every run-specific value a factory has.
    run_a = {"run_id": "20261209T093500Z-9f1c2b", "attempt": 1, "round": 1,
             "now": "2026-12-09T09:35:00+00:00", "timestamp": "1796801700",
             "time": "09:35:00", "task_id": "T-f132-a", "slice_id": "S-a"}
    run_b = {"run_id": "20261210T111111Z-0a1b2c", "attempt": 4, "round": 3,
             "now": "2026-12-10T11:11:11+00:00", "timestamp": "1796892671",
             "time": "11:11:11", "task_id": "T-f132-b", "slice_id": "S-b"}

    @contextlib.contextmanager
    def frozen(epoch: int):
        """The wall clock stopped at ``epoch``, for anything an
        assembler could read: the ``time`` module, and ``datetime``'s
        classes through its module."""
        moment = datetime_module.datetime.fromtimestamp(
            epoch, datetime_module.timezone.utc)

        class Clock(datetime_module.datetime):
            @classmethod
            def now(cls, tz=None):
                return moment if tz is None else moment.astimezone(tz)

            @classmethod
            def utcnow(cls):
                return moment.replace(tzinfo=None)

            @classmethod
            def today(cls):
                return moment

        class Day(datetime_module.date):
            @classmethod
            def today(cls):
                return moment.date()

        with monkeypatch.context() as patch:
            patch.setattr(time, "time", lambda: float(epoch))
            patch.setattr(time, "localtime",
                          lambda *args: time.struct_time(moment.timetuple()))
            patch.setattr(time, "gmtime",
                          lambda *args: time.struct_time(moment.utctimetuple()))
            patch.setattr(time, "strftime", lambda fmt, *args: moment.strftime(fmt))
            patch.setattr(datetime_module, "datetime", Clock)
            patch.setattr(datetime_module, "date", Day)
            yield

    timestamp = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
    run_id = re.compile(r"\b\d{8}T\d{6}Z-[0-9a-f]{6}\b")
    profiles = _real_profiles(tmp_path)
    for profile in profiles:
        label = (profile or {}).get("name") or "no profile"
        plain = assembled_seat_prompts(profile, reviewers=3)
        with frozen(1796801700):
            first = assembled_seat_prompts(
                {**(profile or {}), **run_a}, reviewers=3)
            other_run = assembled_seat_prompts(
                {**(profile or {}), **run_b}, reviewers=3)
        with frozen(1796892671):
            other_clock = assembled_seat_prompts(
                {**(profile or {}), **run_b}, reviewers=3)
            bare_other_clock = assembled_seat_prompts(profile, reviewers=3)
        later = assembled_seat_prompts(profile, reviewers=3)
        # Two runs' values, two clocks, the real clock twice: one text
        # per seat — by identity, not by the absence of words.
        assert first == other_run == other_clock == bare_other_clock \
            == later == plain, label
        # (The identity above is the proof. A bare "a run's value is not
        # in the text" check would mean nothing for a value as short as
        # an attempt number, so only the distinctive ones are looked for.)
        for seat, text in plain.items():
            for value in (*run_a.values(), *run_b.values()):
                if len(str(value)) >= 8:
                    assert str(value) not in text, (seat, value)

        lens_seats = 0
        for reviewers in (1, 2, 3):
            prompts = assembled_seat_prompts(profile, reviewers=reviewers)
            assert set(prompts) == {
                "implementer", "verifier", "grader",
                *{f"reviewer-{n}" for n in range(1, reviewers + 1)}}
            for seat, text in prompts.items():
                name = _seat_file(seat)
                rubric, heading = SHARED[name]
                assert text.startswith(load_prompt(name)), (seat, label)
                # The shared blocks this seat carries, in the order it
                # carries them: the rubric, and — a hunt seat only —
                # the lens.
                shared = ([SEVERITY_RUBRIC] if rubric else [])
                hunts = DEFECT_HUNT_LENS in text
                if hunts:
                    number = int(seat.split("-")[1])
                    assert name == REV and reviewer_seat_lens(
                        number, reviewers) != "conformance", (seat, label)
                    lens_seats += 1
                    shared.append(DEFECT_HUNT_LENS)
                assert text.count(SEVERITY_RUBRIC) == (1 if rubric else 0), seat
                assert text.count(DEFECT_HUNT_LENS) == (1 if hunts else 0), seat
                positions = [text.find(block) for block in shared]
                assert all(pos >= 0 for pos in positions), (seat, label)
                where = text.find(heading) if heading else -1
                if where >= 0:
                    assert where > 0, (seat, label)
                    # Shared text AFTER the project section: nothing —
                    # except the lens, in a hunt seat (the exception
                    # above, and the only one).
                    late = [block for block, pos in zip(shared, positions)
                            if pos > where]
                    assert late == ([DEFECT_HUNT_LENS] if hunts else []), (seat, label)
                    head = text[:where]
                # A reviewer or verifier always ends with its standards
                # section; the implementer has a project section exactly
                # when the profile gives it a mechanic to carry; the
                # grader assembles nothing per project.
                elif heading and name != IMPL:
                    raise AssertionError((seat, label))
                elif heading:
                    commands = (profile or {}).get("commands") or {}
                    assert not (commands.get("test") or commands.get("test_ref")
                                or ((profile or {}).get("paths") or {}).get(
                                    "protected")), label
                    head = text
                # No timestamp or run id in the shared text (a standards
                # file may date its own rules).
                assert not timestamp.search(head) and not run_id.search(head), seat
        # The hunt seats over 1, 2 and 3 reviewers: the single seat of a
        # one-seat fan-out, then seat 2 and seat 2 again — three in all.
        assert lens_seats == 3, lens_seats

        # The exception's own pin: a hunt seat's prompt is seat 1's
        # prompt, a blank line, the lens — byte for byte. The moment it
        # stops being that strict extension, the exception is gone.
        base = assemble_reviewer_prompt(profile)
        assert DEFECT_HUNT_LENS not in base
        seats = reviewer_seat_prompts(profile, 4)
        assert seats[0] == base == seats[2] == assemble_reviewer_prompt(profile)
        assert seats[1] == seats[3] == base + "\n\n" + DEFECT_HUNT_LENS
        assert reviewer_seat_prompts(profile, 1) == [base + "\n\n" + DEFECT_HUNT_LENS]
        assert assemble_implementer_prompt(profile) == assemble_implementer_prompt(profile)
        assert assemble_verifier_prompt(profile) == assemble_verifier_prompt(profile)

    # A profile that documents standards: both reviewer seats end with
    # the same standards section, the lens after it.
    base, hunt = reviewer_seat_prompts(profiles[0], 2)
    standards_at = base.index("## Project standards\n")
    tail = base[standards_at:]
    assert tail.startswith("## Project standards\n\n### CLAUDE.md\n")
    assert "### REVIEW.md\n" in tail
    assert hunt == base + "\n\n" + DEFECT_HUNT_LENS
    assert hunt.index(DEFECT_HUNT_LENS) > hunt.index(tail[:40])
    # The grader assembles nothing per project.
    assert assembled_seat_prompts(profiles[0])["grader"] == load_prompt(GRA)


# ------------------------------------------------------------------ AC-4 ---

CHEAP, OWN = f132.CHEAP_MODEL, "glm-5.3"


def _newest_report(root: Path) -> Path:
    return max((root / "bench" / "fixture" / "reports").glob("bench-*.json"),
               key=lambda path: path.stat().st_mtime)


def test_ac_4(tmp_path, capsys, monkeypatch):
    """AC-4: ``factory bench run --cheap-first <alias>`` runs each task's
    implementer first on the named cheaper model and re-runs only the
    failures on the stack's own implementer; the report's pass rate and
    cost count every attempt once, the failed cheap attempt included,
    against the plain run on the same tasks; an alias outside the
    project's approved providers is refused by name."""
    from factory.bench import BenchError, bench_add, bench_run, render_report

    env = f132.Env132(tmp_path)
    env.write_config(aliases={f132.CHEAP_ALIAS: CHEAP})
    for task in env.TASKS:
        bench_add(env.factory_root, "fixture", task)
    root = env.factory_root

    # The plain run on the same three tasks: 3 of 3, by hand $6 each
    # (implementer $5 + two reviewers at $0.50).
    plain = bench_run(root, "fixture", session_runner=f132.BenchSeats())
    plain_totals = plain["report"]["totals"]
    assert {k: v for k, v in plain_totals.items() if k != "wall_sec"} == {
        "clean": 3, "judged": 3, "errored": 0, "cost_usd": 18.0,
        "input_tokens": 900, "output_tokens": 360}
    assert "cheap_first" not in plain["report"]

    # Low effort passes two of three; the stack's own implementer passes
    # the third. Every write the run makes is captured: a failed cheap
    # attempt must be on disk BEFORE its stack pass starts (an interrupt
    # then leaves the report owing that pass, and the cheap attempt is
    # never paid for twice).
    import factory.bench as bench_module

    writes: list[dict] = []
    real_write = bench_module._write_report_files

    def _spy_write(report_path_, rendered_path_, report_):
        writes.append(json.loads(json.dumps(report_)))
        return real_write(report_path_, rendered_path_, report_)

    monkeypatch.setattr(bench_module, "_write_report_files", _spy_write)
    seats = f132.BenchSeats(fail_cheap=("BENCH-03",))
    result = bench_run(root, "fixture", session_runner=seats,
                       cheap_first=f132.CHEAP_ALIAS,
                       against=plain["report_path"])
    monkeypatch.setattr(bench_module, "_write_report_files", real_write)
    report = result["report"]
    cheap = report["cheap_first"]
    assert cheap["alias"] == f132.CHEAP_ALIAS and cheap["model"] == CHEAP
    assert report["role_overrides"] == {}
    assert [p["slot"] for p in cheap["passes"]] == [
        "BENCH-01", "BENCH-02", "BENCH-03"]
    assert [p["slot"] for p in cheap["passes"] if p["cheap"]["clean"]] == [
        "BENCH-01", "BENCH-02"]
    assert [p["slot"] for p in cheap["passes"]
            if p["fallback"] is not None] == ["BENCH-03"]
    assert all(p["final_clean"] for p in cheap["passes"])
    # Only the failure re-ran on the stack's own implementer.
    assert Counter(call["model"] for call in seats.of_seat("implementer")) == {
        CHEAP: 3, OWN: 1}
    # By hand: a cheap replay is $1 + 2 x $0.50 = $2; a stack replay $6.
    # BENCH-03 cost $2 (failed, still counted) + $6.
    assert [p["cheap"]["cost_usd"] for p in cheap["passes"]] == [2.0, 2.0, 2.0]
    assert [p["fallback"]["cost_usd"] if p["fallback"] else None
            for p in cheap["passes"]] == [None, None, 6.0]
    assert [p["cost_usd"] for p in cheap["passes"]] == [2.0, 2.0, 8.0]
    assert cheap["passes"][2]["cheap"]["clean"] is False
    assert cheap["passes"][2]["fallback"]["clean"] is True
    assert cheap["passes"][0]["fallback"] is None
    assert cheap["passes"][0]["cheap"]["model"] == CHEAP
    assert cheap["passes"][2]["fallback"]["model"] == OWN
    assert cheap["passes"][2]["cheap"]["rounds"] == 1
    assert cheap["passes"][2]["fallback"]["rounds"] == 1
    assert cheap["totals"] == {
        "items": 3, "replays": 3, "first_pass_clean": 2, "clean": 3,
        "judged": 3, "errored": 0, "pass_rate": 1.0,
        "first_pass_rate": approx(2 / 3), "fallbacks": 1,
        "fallbacks_owed": 0, "cost_usd": 12.0, "cheap_cost_usd": 6.0,
        "fallback_cost_usd": 6.0, "no_cost_replays": 0}
    # 2 + 2 + (2 + 6): the failed cheap attempt exactly once.
    assert cheap["totals"]["cost_usd"] == approx(2.0 + 2.0 + 2.0 + 6.0)
    # The report's own totals are the same accounting.
    assert report["totals"]["cost_usd"] == 12.0
    assert report["totals"]["clean"] == 3 == report["totals"]["judged"]
    assert report["totals"]["input_tokens"] == 4 * 300
    assert [item["clean"] for item in report["items"]] == [1, 1, 1]
    third = report["items"][2]["repeats"][0]
    assert third["clean"] is True and third["cost_usd"] == 8.0
    assert third["input_tokens"] == 600 and third["turns"] == 6
    assert third["rounds"] == 2        # one review round in each pass
    assert report["items"][0]["repeats"][0]["rounds"] == 1
    assert third["cheap_first"]["cheap"]["clean"] is False
    assert "cheap_first" in report["items"][0]["repeats"][0]
    # Against the plain run on the same tasks.
    assert cheap["against"]["path"] == str(plain["report_path"])
    assert cheap["against"]["compared"] == [
        "BENCH-01", "BENCH-02", "BENCH-03"]
    assert cheap["against"]["plain"] == {
        "replays": 3, "clean": 3, "judged": 3, "errored": 0,
        "pass_rate": 1.0, "cost_usd": 18.0}
    assert cheap["against"]["cheap_first"] == {
        "replays": 3, "clean": 3, "judged": 3, "errored": 0,
        "pass_rate": 1.0, "cost_usd": 12.0}
    # The page says it in dollars and rates.
    text = render_report(report)
    cheap_part = text[text.lower().index("cheap-first"):]
    assert f132.CHEAP_ALIAS in cheap_part and "$12.00" in cheap_part
    assert "$18.00" in cheap_part and "3/3" in cheap_part
    assert "2/3" in cheap_part and "BENCH-03" in cheap_part
    # The existing --against diff still reads on the final outcome.
    assert report["against"]["regressions"] == []

    # What the run wrote, in order: every write but the last two is
    # marked unfinished, and the write that follows BENCH-03's failed
    # cheap attempt says the report owes one stack pass.
    assert len(writes) == 5, [sorted(w) for w in writes][:1]
    assert [bool(w.get("incomplete")) for w in writes] == [
        True, True, True, False, False]
    owed_write = writes[2]
    assert owed_write["cheap_first"]["totals"]["fallbacks_owed"] == 1
    assert owed_write["cheap_first"]["totals"]["cost_usd"] == 6.0
    assert "in progress" in owed_write["incomplete"]
    assert "stack pass(es)" in owed_write["incomplete"]

    # Against a plain run that shares only part of the tasks, the figures
    # are over the shared ones on both sides (by hand: BENCH-01 $2 +
    # BENCH-03 $8 against $6 + $6).
    from types import SimpleNamespace

    from factory.bench import _cheap_first_report, cheap_first_spec

    plain_two = json.loads(plain["report_path"].read_text())
    plain_two["items"] = [item for item in plain_two["items"]
                          if item["slot"] != "BENCH-02"]
    recs = {item["slot"]: item["repeats"] for item in report["items"]}
    shared = _cheap_first_report(
        recs,
        [SimpleNamespace(slot=slot)
         for slot in ("BENCH-01", "BENCH-02", "BENCH-03")],
        cheap_first_spec(root, "fixture", f132.CHEAP_ALIAS),
        plain_two, "plain-two.json")
    assert shared["against"]["compared"] == ["BENCH-01", "BENCH-03"]
    # Over all three tasks: $2 + $2 + $2 on the cheap model, $6 on the
    # stack's — the two sums are read apart.
    assert shared["totals"]["cheap_cost_usd"] == 6.0
    assert shared["totals"]["fallback_cost_usd"] == 6.0
    assert shared["totals"]["cheap_cost_usd"] + \
        shared["totals"]["fallback_cost_usd"] == shared["totals"]["cost_usd"]
    # Two tasks, both sums non-zero and different: $2 + $2 cheap, $6 stack.
    two = _cheap_first_report(
        {slot: recs[slot] for slot in ("BENCH-01", "BENCH-03")},
        [SimpleNamespace(slot=slot) for slot in ("BENCH-01", "BENCH-03")],
        cheap_first_spec(root, "fixture", f132.CHEAP_ALIAS), None, None)
    assert (two["totals"]["cheap_cost_usd"], two["totals"]["fallback_cost_usd"],
            two["totals"]["cost_usd"]) == (4.0, 6.0, 10.0)
    assert two["against"] is None
    assert shared["against"]["plain"] == {
        "replays": 2, "clean": 2, "judged": 2, "errored": 0,
        "pass_rate": 1.0, "cost_usd": 12.0}
    assert shared["against"]["cheap_first"] == {
        "replays": 2, "clean": 2, "judged": 2, "errored": 0,
        "pass_rate": 1.0, "cost_usd": 10.0}

    # An infrastructure error on the cheap pass is not a failure of the
    # model: nothing re-runs, the replay is errored (it judges nothing),
    # and the rates say so instead of reading 0/1. Scripted the way the
    # pipeline has one — a quota hit on the cheap model (F-110's closed
    # list); a seat that merely raises is a failed session, which the
    # model answer for.
    import dataclasses

    class Quota(f132.BenchSeats):
        def __call__(self, seat, prompt, run_dir, profile, **kwargs):
            record = super().__call__(seat, prompt, run_dir, profile,
                                      **kwargs)
            if seat == "implementer" and record.model == CHEAP:
                return dataclasses.replace(
                    record, status="failed",
                    reason="the provider's quota is exhausted", api_status=429)
            return record

    quota = Quota()
    errored = bench_run(root, "fixture", items=["BENCH-03"],
                        session_runner=quota,
                        cheap_first=f132.CHEAP_ALIAS)
    block = errored["report"]["cheap_first"]
    assert errored["report"]["errors"] == ["BENCH-03"]
    assert block["totals"]["errored"] == 1 and block["totals"]["judged"] == 0
    assert block["totals"]["pass_rate"] is None
    assert block["totals"]["first_pass_rate"] is None
    assert block["totals"]["fallbacks"] == 0
    assert block["totals"]["fallbacks_owed"] == 0
    assert block["passes"][0]["cheap"]["errored"] is True
    assert block["passes"][0]["cheap"]["factory_outcome"] == \
        "escalated:quota_exhausted"
    assert block["passes"][0]["fallback"] is None
    assert Counter(call["model"] for call in quota.of_seat("implementer")) == {
        CHEAP: 1}
    # The page says the replay errored; the cheap-first section gives no
    # rate over nothing judged.
    page = render_report(errored["report"])
    assert "1 errored" in page
    cheap_page = page[page.lower().index("cheap-first"):]
    assert "pass rate: 0/0" in cheap_page and CHEAP in cheap_page

    # ---- Refusals, each before any replay ------------------------------
    bare = f132.Env132(tmp_path / "bare")           # no items, no spend
    bare.write_config(aliases={f132.CHEAP_ALIAS: CHEAP,
                               "claude-lite": "claude-haiku-5-5"})
    quiet = f132.BenchSeats()
    # Not a registry alias.
    with pytest.raises(BenchError) as info:
        bench_run(bare.factory_root, "fixture", session_runner=quiet,
                  cheap_first="glm-cheapster")
    assert "glm-cheapster" in str(info.value)
    # A registry alias whose provider the project did not approve.
    bare.forbid("anthropic")
    with pytest.raises(BenchError) as info:
        bench_run(bare.factory_root, "fixture", session_runner=quiet,
                  cheap_first="claude-lite")
    message = str(info.value)
    assert "claude-lite" in message and "providers_allowed" in message
    # ... while the project's own kind passes the guard.
    assert _cheap_resolution_error(bare, f132.CHEAP_ALIAS) is None
    # The cheap model is named once.
    with pytest.raises(BenchError, match="cheap-first.*implementer"):
        bench_run(bare.factory_root, "fixture", session_runner=quiet,
                  cheap_first=f132.CHEAP_ALIAS,
                  role_overrides={"implementer": "glm-5.4"})
    # A plain report is not resumed as a cheap-first one.
    with pytest.raises(BenchError, match="cheap-first"):
        bench_run(root, "fixture", session_runner=quiet,
                  cheap_first=f132.CHEAP_ALIAS, resume=plain["report_path"])
    assert quiet.calls == []

    # The stack's own implementer is judged on its own. When IT cannot
    # resolve, the refusal names it: the alias is not blamed for the
    # stack's failure. No loadable profile reaches this today (a
    # restriction that refuses the stack's provider refuses the profile
    # at load), so the resolver is stood in to fail for the stack's own
    # role alone — the alias itself resolves first.
    from factory import models as models_module
    from factory.provider import ProviderError

    real_resolve = models_module.resolve_role
    real_load = bench_module.load_profile
    loaded = {"done": False}

    def marking_load(*args, **kwargs):
        profile_ = real_load(*args, **kwargs)
        loaded["done"] = True        # the profile loaded; the next
        return profile_              # un-overridden resolve is the stack's own

    def own_role_fails(profile_, config_, role, *args, **kwargs):
        if (loaded["done"] and role == "implementer"
                and "implementer" not in (
                    getattr(config_, "role_overrides", None) or {})):
            raise ProviderError("the stack's implementer: no such model")
        return real_resolve(profile_, config_, role, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(models_module, "resolve_role", own_role_fails)
        scoped.setattr(bench_module, "load_profile", marking_load)
        with pytest.raises(BenchError) as info:
            bench_run(bare.factory_root, "fixture", session_runner=quiet,
                      cheap_first=f132.CHEAP_ALIAS)
    message = str(info.value)
    assert "the stack's own implementer does not resolve" in message, message
    assert f132.CHEAP_ALIAS not in message and "is refused" not in message, message
    assert quiet.calls == []
    # Through the CLI: the flag exists; its refusal exits 2 and names the alias.
    assert f132.bench_cli([
        "run", "fixture", "--factory-root", str(bare.factory_root),
        "--cheap-first", "glm-cheapster"]) == 2
    err = capsys.readouterr().err
    assert "glm-cheapster" in err and "Traceback" not in err
    assert f132.bench_cli(["run", "--help"]) == 0
    assert "--cheap-first" in capsys.readouterr().out

    # ---- An interrupt between the two passes resumes what is owed ------
    class Stumbling(f132.BenchSeats):
        """The first stack pass is cut off mid-run (a Ctrl-C)."""

        strike = 1

        def __call__(self, seat, prompt, run_dir, profile, **kwargs):
            record = super().__call__(seat, prompt, run_dir, profile, **kwargs)
            if seat == "implementer" and self.strike and record.model == OWN:
                self.strike -= 1
                raise KeyboardInterrupt()
            return record

    with pytest.raises(KeyboardInterrupt):
        bench_run(root, "fixture", session_runner=Stumbling(
            fail_cheap=("BENCH-03",)), cheap_first=f132.CHEAP_ALIAS, keep=True)
    partial_path = _newest_report(root)
    partial = json.loads(partial_path.read_text())
    assert partial["incomplete"] and "interrupted" in partial["incomplete"]
    assert partial["cheap_first"]["totals"]["fallbacks_owed"] == 1
    assert partial["cheap_first"]["totals"]["cost_usd"] == 6.0
    # Nothing has run on the stack's implementer yet: every dollar so far
    # is a cheap pass's.
    assert partial["cheap_first"]["totals"]["cheap_cost_usd"] == 6.0
    assert partial["cheap_first"]["totals"]["fallback_cost_usd"] is None
    assert partial["cheap_first"]["against"] is None
    records = [r for item in partial["items"] for r in item["repeats"]]
    assert [(r.get("clean"), "cheap_first" in r) for r in records] == [
        (True, True), (True, True), (False, True)]
    assert "no plain run" in render_report(partial).lower()

    resumed_seats = f132.BenchSeats(fail_cheap=("BENCH-03",))
    resumed = bench_run(root, "fixture", session_runner=resumed_seats,
                        cheap_first=f132.CHEAP_ALIAS, resume=partial_path)
    final = resumed["report"]
    assert "incomplete" not in final
    assert final["cheap_first"]["alias"] == f132.CHEAP_ALIAS
    assert final["cheap_first"]["totals"]["cost_usd"] == 12.0
    assert final["cheap_first"]["totals"]["fallbacks_owed"] == 0
    assert final["cheap_first"]["totals"]["fallbacks"] == 1
    assert [item["clean"] for item in final["items"]] == [1, 1, 1]
    assert final["totals"]["cost_usd"] == 12.0
    # The resume ran the owed fallback alone: one stack pass, and the
    # cheap passes are never re-run.
    assert Counter(call["model"]
                   for call in resumed_seats.of_seat("implementer")) == {OWN: 1}
    assert resumed["report_path"] == partial_path

    # Resuming a finished cheap-first report runs nothing more.
    again = f132.BenchSeats()
    done = bench_run(root, "fixture", session_runner=again,
                     resume=partial_path)
    assert done["report"]["cheap_first"]["totals"]["cost_usd"] == 12.0
    assert again.calls == []


def _cheap_resolution_error(env: f132.Env132, alias: str) -> str | None:
    """The refusal text if ``alias`` does not resolve inside the
    project's approved providers, else None (the bench's own resolver)."""
    from factory.bench import cheap_first_spec

    try:
        cheap_first_spec(env.factory_root, "fixture", alias, config=None)
    except Exception as exc:  # noqa: BLE001 - the refusal is the answer
        return str(exc)
    return None
