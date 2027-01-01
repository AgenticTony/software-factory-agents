"""F-138 — a reviewer's finding survives a reply the parser cannot read.

JobFinderOS wo19f (run 20261229T163611Z-4ab1ab). By the contract's account
a reviewer seat ran base against head, its probe printed ``REGRESSION``, and
it wrote a ``major`` finding; its verdict sat in a ```json fence whose
finding quoted triple backticks, the fence reader stopped at the first of
them, the cut piece was a malformed verdict-shaped candidate, and the whole
reply was refused as ``invalid_verdict_json``. The round failed, the next
round heard only that the review produced no verdict, and the finding was in
no report; one round later a reviewer rated the same behaviour ``minor`` and
the PR shipped. What is on disk agrees: the run's trace holds that probe
output, the attempt's stored report holds the refusal, and the reply itself
is nowhere.

What is real and what is stubbed: as in the F-23 tests — the git fixture, the
clone manager, the queue, L0 and L1 through the pinned srt sandbox, the
orchestrator's review and the owner's accept round are real; only the model
seats are scripted.

The recording (``_MAIN_RECORDING_JSON``): what five scenarios produced on
the base commit ``20f3261`` — every prompt and stored L2 report of an
all-parsed run, what the round after an unreadable one was told (as the
next round, and as a fix round with carried findings), the reviewer prompt
of a round after a reviewed one, and the invalid union's stored L2 on
both review paths. It was captured with ``F138_RECORD=<path>`` on the
untouched base (2026-12-31); the gate never sets that variable. A later
work order that changes these prompts on purpose re-records it the same
way and replaces the constant, which :func:`_recording_block` writes from
the capture file.
"""

import itertools
import json
import os
import random
import re
import threading
import time
from importlib import import_module
from pathlib import Path

import pytest
from _support.f23 import Env, Scripted, _finding, _task, _verdict
from _support.f72 import Env72, GhSeams
from _support.f72 import Seats as ParkSeats
from _support.f72 import _task as _park_task
from _support.tokens import fake_aws_key, fake_token

from factory.l2 import (
    L2Finding,
    parse_arbiter_rulings,
    parse_contract_review,
    parse_verdict,
    parse_verifier_vote,
)
from factory.models import reviewer_seat_role
from factory.session import SessionRecord

BT = "```"

# The heading an unreadable seat's kept reply rides under (AC-3), word for
# word as the contract pins it. The test's own copy, never an import: a
# heading changed in the code must fail here.
UNVERIFIED = ("unverified: reviewer {seat}'s verdict could not be read; "
              "its text below is a lead to check, not a finding")
HEADING2 = UNVERIFIED.format(seat=2)

UNREADABLE_NOTE = ("[L2 unreviewed] this round's review produced no verdict — "
                   "the change was not reviewed; do not assume it was accepted")

# wo19f's shape: a probe line, a major finding naming a file and line, and
# no closing brace — a reply the parser could not read, before and after F-138.
REGRESSION_REPLY = (
    "I ran base against head; the probe printed REGRESSION at impl.py:4.\n"
    '{"verdict": "fail", "findings": [{"id": "R-1", "axis": "spec", "severity": "major",\n'
    ' "file": "impl.py", "line": 2, "text": "answer() returns 43 on the retry '
    'path; the probe printed REGRESSION (impl.py:4)"}'
)
REPAIR_REPLY = "REPAIR-TURN text: still no verdict here."
RERUN_REPLY = "RE-RUN text: the fresh session wrote prose only."

_RECORD = os.environ.get("F138_RECORD")


def _record(part: str, data) -> None:
    """Recording mode only: write one scenario's capture to the file."""
    path = Path(_RECORD)
    doc = json.loads(path.read_text()) if path.exists() else {}
    doc[part] = data
    path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")


def _dumps(value) -> str:
    return json.dumps(value, indent=1, sort_keys=True)


# ---------------------------------------------------------- AC-1: the four parsers --

FENCES = [
    ("json-tagged, on one line", "```json", True),
    ("json-tagged, block", "```json", False),
    ("untagged, on one line", BT, True),
    ("untagged, block", BT, False),
]
LAYOUTS = [
    ("compact", lambda obj: json.dumps(obj)),
    ("multi-line", lambda obj: json.dumps(obj, indent=2)),
]
BT_TEXTS = [
    "the prompt opens " + BT + "python and never closes " + BT,
    'a quoted " and ' + BT + " on one line",
    "the string ends on " + BT,
]


def _fence(obj_text: str, tag: str, one_line: bool) -> str:
    return f"{tag} {obj_text} {BT}" if one_line else f"{tag}\n{obj_text}\n{BT}"


def _verdict_object(text: str, declared: str = "fail") -> dict:
    return {"verdict": declared, "findings": [
        {"id": "R-1", "axis": "spec", "severity": "major",
         "file": "impl.py", "line": 3, "text": text}]}


def _ruling_object(text: str, ruling: str = "valid") -> dict:
    return {"rulings": [{"id": "U-1", "ruling": ruling,
                         "reason": "the verdict example holds " + text}]}


def _vote_object(text: str) -> dict:
    return {"votes": [{"id": "U-1", "keep": True, "tag": "important",
                       "reason": "the verdict text holds " + text}]}


def _contract_object(text: str) -> dict:
    return {"findings": [{"id": "C-1", "lens": "scope", "severity": "major",
                          "text": "AC-1 says " + text, "criterion": "AC-1",
                          "suggested_change": None}]}


def _assert_reads_alike(name, parse, build, shapes=FENCES) -> None:
    """``parse`` reads the object fenced in every shape exactly as the same
    object unfenced — for each layout, each fence and each backtick string."""
    unread = []
    for text in BT_TEXTS:
        bare = parse(json.dumps(build(text)))
        for layout, dump in LAYOUTS:
            for shape, tag, one_line in shapes:
                fenced = parse(_fence(dump(build(text)), tag, one_line))
                if fenced != bare:
                    unread.append(f"{layout}, {shape}, {text!r}: fenced gives {fenced!r:.260}")
    assert not unread, f"{name}: a fenced object is not read as the same object unfenced — {unread}"


def test_ac_1():
    """AC-1: the four parsers read a fenced object whose string values hold
    a triple backtick as that object, with the same result as unfenced —
    the single-line and the multi-line object, json-tagged and untagged."""
    verdict = parse_verdict(json.dumps(_verdict_object(BT_TEXTS[0])))
    assert verdict.parse_error is None and verdict.findings[0].text == BT_TEXTS[0]
    _assert_reads_alike("the reviewer verdict", parse_verdict, _verdict_object)

    ids = ["U-1"]
    ruling = parse_arbiter_rulings(json.dumps(_ruling_object(BT_TEXTS[0])), ids)
    assert ruling.error is None and ruling.rulings[0]["ruling"] == "valid"
    _assert_reads_alike("the arbiter ruling",
                        lambda output: parse_arbiter_rulings(output, ids), _ruling_object)

    finding = L2Finding(id="U-1", text="the defect", severity="major")
    vote = parse_verifier_vote(json.dumps(_vote_object(BT_TEXTS[0])), [finding])
    assert vote.error is None and [f.id for f in vote.kept] == ["U-1"]
    _assert_reads_alike("the verifier vote",
                        lambda output: parse_verifier_vote(output, [finding]), _vote_object)

    # The contract review accepts ONE enclosing block fence. Its greedy
    # reader under fullmatch already ran to the last fence, so this site
    # needed no code change (the reviewer's ruling, 2026-12-31); the tests
    # pin that it holds. A fence on one line is not a block fence (below).
    block = [shape for shape in FENCES if not shape[2]]
    review = parse_contract_review(json.dumps(_contract_object(BT_TEXTS[0])), ["AC-1"])
    assert review.error is None and len(review.findings) == 1
    _assert_reads_alike("the contract review",
                        lambda output: parse_contract_review(output, ["AC-1"]),
                        _contract_object, shapes=block)


def test_ac_1_the_one_line_fence_at_the_contract_review_stays_refused():
    """AC-1 at the contract review: the whole output must be one block
    fence; a fence and its object on one line is not one, before and after."""
    for tag in ("```json", BT):
        for obj in (_contract_object(BT_TEXTS[0]), {"findings": []}):
            for layout, dump in LAYOUTS:
                outcome = parse_contract_review(_fence(dump(obj), tag, True), ["AC-1"])
                assert outcome.error is not None and outcome.findings == [], (tag, layout)


def test_ac_1_two_differing_verdicts_still_refuse():
    """F-44's first refusal, with backticks in the strings: a reply that
    states FAIL and also quotes a PASS has said two things; neither stands."""
    fail = _fence(json.dumps(_verdict_object(BT_TEXTS[0]), indent=2), "```json", False)
    passing = _fence(json.dumps({"verdict": "pass", "findings": []}), BT, True)
    for text in (fail + "\n\nFor contrast, a review that passes:\n" + passing,
                 json.dumps({"verdict": "pass", "findings": []}) + "\n\n" + fail,
                 _fence(json.dumps(_verdict_object(BT_TEXTS[1])), "```json", True) + "\n"
                 + _fence(json.dumps(_verdict_object(BT_TEXTS[2], declared="pass")), BT, True)):
        report = parse_verdict(text)
        assert "conflicting verdict objects" in (report.parse_error or ""), report.parse_error
        assert report.verdict == "fail"
    # Repeated objects with the SAME verdict are an echo, not a conflict.
    echoed = parse_verdict(fail + "\n\n" + passing.replace('"pass"', '"fail"'))
    assert echoed.parse_error is None and echoed.verdict == "fail"


def test_ac_1_a_malformed_object_beside_a_good_one_still_refuses():
    """F-44's second refusal: a verdict-shaped object that does not parse
    beside one that does may be the reviewer's real verdict."""
    good = _fence(json.dumps({"verdict": "pass", "findings": []}), BT, True)
    pretty = json.dumps(_verdict_object(BT_TEXTS[0]), indent=2)
    comma = "```json\n" + pretty[:-1] + ",}"  # F-85's trailing comma
    cut = "```json\n" + pretty[:-1] + "\n```"  # cut before the closing brace
    unclosed = "```json\n" + pretty[:-1]  # and no closing fence at all
    for bad in (comma, cut, unclosed):
        report = parse_verdict(good + "\n\n" + bad)
        assert "does not parse while another candidate did" in (report.parse_error or ""), bad
        assert report.verdict == "fail" and [f.id for f in report.findings] == [
            "invalid_verdict_json"]


def test_ac_1_contradicting_prose_still_refuses():
    """F-44's third refusal: prose stating the other verdict on either side
    of the object voids it. The object's own strings state nothing."""
    fenced = _fence(json.dumps(_verdict_object(BT_TEXTS[2]), indent=2), "```json", False)
    after = parse_verdict(fenced + "\n\nOverall: PASS")
    assert "prose following the verdict object states ['pass']" in (after.parse_error or "")
    before = parse_verdict("## PASS\n\n" + fenced)
    assert "prose before the verdict object states ['pass']" in (before.parse_error or "")
    agreeing = parse_verdict("Verdict: FAIL\n\n" + fenced + "\n\n**FAIL** — see the finding")
    assert agreeing.parse_error is None and agreeing.verdict == "fail"


def test_ac_1_another_language_fence_is_never_a_candidate():
    """F-44's fourth refusal: a fence tagged with another language is not a
    candidate — it never becomes the verdict, and it voids no honest one."""
    code = '```python\nif data.get("verdict") == "pass":\n    return\n```\n'
    real = _fence(json.dumps(_verdict_object(BT_TEXTS[0])), "```json", False)
    honest = _fence(json.dumps(
        {"verdict": "pass", "findings": [
            {"id": "R-1", "axis": "standards", "severity": "minor",
             "text": "a nit quoting " + BT}]}), "```json", False)
    # After the verdict fence: the quoted code is neither the verdict nor a
    # malformed verdict beside one.
    for verdict, wanted in ((real, "fail"), (honest, "pass")):
        report = parse_verdict(verdict + "\n\n" + code)
        assert report.parse_error is None and report.verdict == wanted, report.parse_error
    assert parse_verdict(real + "\n\n" + code).findings[0].text == BT_TEXTS[0]
    # Before the verdict fence — F-44 review 3's dogfood shape: the code
    # fence is skipped and the verdict read.
    for text in (code + "\n" + real, code + "\nMy verdict:\n" + real):
        report = parse_verdict(text)
        assert report.parse_error is None and report.verdict == "fail", report.parse_error
        assert report.findings[0].text == BT_TEXTS[0]
    # A BALANCED dict quoted in that fence is a candidate all the same — the
    # balanced-object rule is older than fences — so a PASS quoted beside a
    # FAIL refuses (F-44's first rule), as it would unfenced.
    quoted = '```python\n# old shape: {"verdict": "pass", "findings": []}\n```\n'
    bare = json.dumps({"verdict": "pass", "findings": []})
    for text in (quoted + "\n" + real, bare + "\n" + real):
        report = parse_verdict(text)
        assert "conflicting verdict objects" in (report.parse_error or ""), report.parse_error


def test_ac_1_an_object_cut_before_its_closing_brace_is_refused():
    """AC-1's last sentence, with a backtick inside the cut object: refused
    alone, and refused beside a quoted example."""
    pretty = json.dumps(_verdict_object(BT_TEXTS[0]), indent=2)
    for text in ("```json\n" + pretty[:-1] + "\n```",  # a closing fence after the cut
                 "```json\n" + pretty[:-1],             # no closing fence
                 _fence(pretty[:-1], BT, True)):        # on one line
        alone = parse_verdict(text)
        assert alone.verdict == "fail"
        assert (alone.parse_error or "").startswith("no valid verdict JSON"), alone.parse_error
        assert [f.id for f in alone.findings] == ["invalid_verdict_json"]
    example = json.dumps({"verdict": "pass", "findings": []})
    beside = parse_verdict("Example (ignore): " + example + "\n\n```json\n" + pretty[:-1])
    assert "does not parse while another candidate did" in (beside.parse_error or "")
    assert beside.verdict == "fail"


def test_ac_1_a_prose_fence_then_the_verdict_fence():
    """Greedy overshoot, one way: a fence of prose before the verdict fence
    is its own candidate. The reader takes neither both as one, nor the
    prose as the verdict."""
    verdict = _fence(json.dumps(_verdict_object(BT_TEXTS[0])), "```json", False)
    run = "```\n$ pytest -q tests/test_feature.py\n```"
    for text in (run + "\n\nMy verdict:\n" + verdict,   # prose between the fences
                 run + "\n" + verdict,                    # the fences touch
                 "My verdict:\n" + verdict):
        report = parse_verdict(text)
        assert report.parse_error is None and report.verdict == "fail", report.parse_error
        assert report.findings[0].text == BT_TEXTS[0]
    # A fence that itself holds a PASS object is a second verdict object:
    # beside the FAIL it refuses (F-44's first rule), it is never swallowed.
    example = (BT + "\n" + json.dumps({"verdict": "pass", "findings": []})
               + " is what a clean review returns\n" + BT)
    report = parse_verdict(example + "\n\n" + verdict)
    assert "conflicting verdict objects" in (report.parse_error or ""), report.parse_error


def test_ac_1_the_verdict_fence_then_a_trailing_fence():
    """Greedy overshoot, the other way: what follows the verdict fence is
    not swallowed into it. A trailing example that disagrees refuses, one
    that agrees is an echo, and a fence of text leaves the verdict standing."""
    verdict = _fence(json.dumps(_verdict_object(BT_TEXTS[0])), "```json", False)
    other = ("\n\nAn example of a review that passes:\n```json\n"
             + json.dumps({"verdict": "pass", "findings": []}) + "\n```")
    refused = parse_verdict(verdict + other)
    assert "conflicting verdict objects" in (refused.parse_error or ""), refused.parse_error
    echoed = parse_verdict(verdict + "\n\n" + _fence(
        json.dumps(_verdict_object(BT_TEXTS[1])), BT, True))
    assert echoed.parse_error is None and echoed.verdict == "fail"
    trailing = parse_verdict(verdict + "\n\n```\nREGRESSION: see impl.py:3\n```")
    assert trailing.parse_error is None and trailing.verdict == "fail", trailing.parse_error


def test_ac_1_arbiter_differing_rulings_with_backticks():
    """The arbiter's differing-ruling check over fenced rulings whose
    reasons hold backticks: two that disagree are refused, two that agree
    are one ruling."""
    one = _ruling_object(BT_TEXTS[0])
    other = _ruling_object(BT_TEXTS[1], ruling="invalid")
    # Agreeing: the same ruling twice, once multi-line, once on one line.
    for block, line in ((one, one), (one, dict(one, rulings=[dict(one["rulings"][0])]))):
        outcome = parse_arbiter_rulings(
            _fence(json.dumps(block, indent=2), "```json", False) + "\n"
            + _fence(json.dumps(line), BT, True), ["U-1"])
        assert outcome.error is None, outcome.error
        assert outcome.rulings == one["rulings"]
    disagreeing = parse_arbiter_rulings(
        _fence(json.dumps(one), "```json", True) + "\n\n"
        + _fence(json.dumps(other, indent=2), "```json", False), ["U-1"])
    assert "differing ruling objects" in (disagreeing.error or ""), disagreeing.error
    assert disagreeing.rulings == []


def test_ac_1_the_shapes_read_before_are_read_the_same():
    """Guards: a reply with no backtick inside a string reads exactly as it
    did before F-138 — the reader changed only where the old one cut one."""
    clean = {"verdict": "pass", "findings": []}
    for _layout, dump in LAYOUTS:
        for _shape, tag, one_line in FENCES:
            fenced = parse_verdict(_fence(dump(clean), tag, one_line))
            assert fenced.parse_error is None and fenced.verdict == "pass"
    # No closing fence is no fence: the bare object is read, trailing prose and all.
    assert parse_verdict("```json\n" + json.dumps(clean) + " trailing prose").parse_error is None
    # A closed fence holding more than the object does not parse.
    shut = parse_verdict("```json\n" + json.dumps(clean) + " trailing prose\n```")
    assert shut.parse_error is not None and shut.verdict == "fail"
    # The last fence of a reply opens nothing.
    last = parse_verdict(_fence(json.dumps(clean), "```json", False) + "\n\nDone.")
    assert last.parse_error is None and last.verdict == "pass"


# Main's fence reader, verbatim: `_fences` equals it wherever the body it
# reads past a quoted backtick is not a JSON object.
_LAZY = re.compile(r"```(?:json)?(?![\w-])[^\S\n]*(.*?)[^\S\n]*```", re.DOTALL)
# A prose line with one double quote before an inline triple backtick.
# Inside an open fence that backtick reads as quoted text: the review of the
# first cut (2026-12-31) found the fence so left open swallowing the verdict
# fence after it.
STRAY = 'odd quote " then ' + BT + " inline\n"
STRAY_PREFIX = '```\nplain "quoted\n```\n' + STRAY + STRAY


def _fenced_objects() -> list:
    """The three parsers' objects in a block fence: what each must read."""
    return [
        (lambda text: parse_verdict(text), lambda r: (r.parse_error, r.verdict), (None, "pass"),
         _fence('{"verdict": "pass", "findings": []}', "```json", False)),
        (lambda text: parse_arbiter_rulings(text, ["U-1"]),
         lambda r: (r.error, [x["ruling"] for x in r.rulings]), (None, ["valid"]),
         _fence(json.dumps(_ruling_object("plain")), "```json", False)),
        (lambda text: parse_verifier_vote(
            text, [L2Finding(id="U-1", text="the defect", severity="major")]),
         lambda r: (r.error, [f.id for f in r.kept]), (None, ["U-1"]),
         _fence(json.dumps(_vote_object("plain")), "```json", False)),
    ]


def test_ac_1_a_stray_quote_in_prose_does_not_hide_the_closer():
    """AC-1: a stray quote on a prose line does not hide a closing fence.
    Main reads the object after it; a reader that kept the body it read past
    the "quoted" backtick refused all three parsers."""
    from factory.l2 import _fences

    for parse, read, expected, fenced in _fenced_objects():
        assert read(parse(STRAY_PREFIX + fenced + "\n")) == expected, fenced
    stripped = STRAY_PREFIX.strip()
    assert ([body for _s, _e, body in _fences(stripped)]
            == [m.group(1) for m in _LAZY.finditer(stripped)])


def test_ac_1_the_longer_reading_is_kept_only_for_a_json_object():
    """AC-1: the body read past a quoted backtick is kept only when it is
    one JSON object. Where it is not — a bare JSON string, an array, prose
    with two such backticks, an object followed by prose with no closing
    fence — the fence closes at the first backtick, and the candidates are
    the lazy regex's, change for change."""
    from factory.l2 import _fences

    not_objects = [
        '```\n"odd ' + BT + ' text"\n' + BT + "\n",
        '```\n["odd ' + BT + ' text"]\n' + BT + "\n",
        BT + "\n" + STRAY + STRAY + BT + "\n",
        "```json\n" + json.dumps(_verdict_object("a " + BT + " b")) + "\n\nHope this helps",
    ]
    for text in not_objects:
        lazy = [m.group(1) for m in _LAZY.finditer(text)]
        assert lazy, text
        assert [body for _s, _e, body in _fences(text)] == lazy, (text, lazy)
    # What "one JSON object" means, asked of the gate itself: the facts read
    # before the decoder refuse these bodies first, so none reaches it.
    from factory.l2 import _is_json_object

    assert _is_json_object('{"a": "x ' + BT + ' y"}')
    assert not _is_json_object('"a ' + BT + ' b"')          # a bare JSON string
    assert not _is_json_object('["a", "b"]')                # an array
    assert not _is_json_object('{"a": "b",}')               # does not parse
    assert not _is_json_object("[" * 2_000 + "]" * 2_000)   # nests past the decoder


def test_ac_1_an_object_without_its_closing_fence_is_read_to_the_end():
    """AC-1: an object whose strings hold a triple backtick is read when its
    closing fence is missing — the fence runs to the end of the reply and
    its body is one JSON object. Main cut it at the backtick and refused."""
    from factory.l2 import _fences

    quoted = "the prompt opens " + BT + "python and never closes " + BT
    text = "```json\n" + json.dumps(_verdict_object(quoted))
    assert _fences(text) == [(7, len(text), text[7:])]
    report = parse_verdict(text)
    assert report.parse_error is None and report.verdict == "fail"
    assert report.findings[0].text == quoted


def test_ac_1_a_lost_verdict_is_never_replaced_by_a_quoted_example():
    """AC-1: where a reply's own verdict is in none of the reader's
    candidates, the reply is refused — a quoted example after it is never
    read in its place. Main refuses it. The first cut's reader read the
    example's verdict instead: a FAIL with a major finding as PASS."""
    for own, example in (("fail", "pass"), ("pass", "fail")):
        text = (STRAY_PREFIX
                + _fence(json.dumps(_verdict_object("a " + BT + " b", declared=own)),
                         "```json", False) + "\n"
                + _fence(json.dumps({"verdict": example, "findings": []}), "```json", True)
                + "\n")
        report = parse_verdict(text)
        assert report.parse_error is not None and report.verdict == "fail", (own, report)


def test_ac_1_a_reply_main_cannot_hold_is_refused_as_before():
    """AC-1, a stated limit pinned: a reply whose own verdict is in none of
    the reader's candidates is refused, before and after this order. The
    first cut's reader read replies of this kind by accident; the fixed
    reader refuses them again, as main does."""
    text = ('x " ' + BT + ' " y\n' + STRAY + BT + "\n"
            + _fence(json.dumps({"verdict": "pass", "findings": []}), "```json", False) + "\n")
    report = parse_verdict(text)
    assert report.parse_error is not None and report.verdict == "fail", report.parse_error


# ------------------------------------------------------ AC-1: the reader's cost --

def _character_reader(text: str) -> list:
    """The fence reader as its docstring says it reads: a character at a
    time, the body read past a quoted backtick kept when it is a JSON
    object. Slow, and plainly right — what the reader that reads a reply
    once is held to, candidate for candidate."""
    from factory.l2 import _FENCE_OPEN, _TRAILING_HSPACE, _is_json_object

    fences = []
    cursor = 0
    while (opener := _FENCE_OPEN.search(text, cursor)) is not None:
        start = index = opener.end()
        in_string = escaped = seen = False
        quoted = None
        while index < len(text):
            char = text[index]
            if char == "\n":
                in_string = escaped = False
            elif in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                elif text.startswith("```", index):
                    seen = True
                    if quoted is None:
                        quoted = index
            elif char == '"':
                in_string = True
            elif text.startswith("```", index):
                seen = True
                break
            index += 1
        if quoted is not None and not _is_json_object(
                _TRAILING_HSPACE.sub("", text[start:index])):
            index = quoted
        if seen:
            body = _TRAILING_HSPACE.sub("", text[start:index])
            fences.append((start, start + len(body), body))
            cursor = min(index + 3, len(text))
        else:
            cursor = opener.end()
    return fences


QUOTED_OPENER = '"```'


def _composed() -> list:
    """A verdict fence seen through every layout a reply gives it, every
    combination: what stands on the lines before it, what stands on its own
    line before the opener, the opener, the object and its layout, what
    stands between the object and its closer, and what follows. The
    alphabets cannot build a shape of seventeen tokens: a stray quote before
    the fence, an escaped quote and a quoted backtick on its line, and a
    closer a line after."""
    before = ["", 'Review "done\n', BT + "\n", BT + 'python\nprint("' + BT + '")\n' + BT + "\n",
              '"unclosed\n', BT + 'json\n{"verdict": "pass"}\n' + BT + "\n",
              BT + '\n"a ' + BT + ' b" ' + BT + "\n", BT + '\n"a ' + BT + "\n" + BT + "\n"]
    prefix = ["", "x ", '"', 'a "b ', 'a "b" ', 'a \\" ', '"\\', '""']
    opener = [BT + "json\n", BT + "json ", BT + "\n", BT + " ", BT + "json\t"]
    closer = [" " + BT, "\n" + BT, "\n\n" + BT, "", "\n", "}" + BT]
    after = ["", "\nDone.", "\n\"" + BT + 'python\nx = "' + BT + "\n" + BT + "\n", " \"", BT]
    objects = [
        {"verdict": "pass"},
        {"verdict": "fail", "findings": [{"id": "R-1", "text": "quotes ```python here"}]},
        {"verdict": "fail", "findings": [{"id": "R-1", "text": 'say \"hi ``` there'}]},
        {"verdict": "fail", "findings": [{"id": "R-1", "text": "a\\```b"}]},
        {"verdict": "fail", "findings": [
            {"id": "R-1", "text": 'x ``` "y\\"', "n": [{"k": "`` ```"}]}]},
    ]
    return [above + head + fence + body + tail + end
            for above, head, fence, obj, tail, end in itertools.product(
                before, prefix, opener, objects, closer, after)
            for body in (json.dumps(obj), json.dumps(obj, indent=2),
                         json.dumps(obj).replace("{", "{\n", 1))]


def _edited(count: int, seed: int) -> list:
    """The composed replies with one to three characters inserted, replaced
    or deleted — a quote, a backslash, a backtick run, a newline, a space, a
    brace: replies one step from a clean one."""
    edits = list('"\\`\n {}') + [BT, '\\"', "\r\n"]
    rng = random.Random(seed)
    composed = _composed()
    out = []
    for _ in range(count):
        text = rng.choice(composed)
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(text) + 1)
            what = rng.random()
            if what < 0.45:
                text = text[:at] + rng.choice(edits) + text[at:]
            elif what < 0.8 and text:
                text = text[:at] + rng.choice(edits) + text[at + 1:]
            elif text:
                text = text[:at] + text[at + 1:]
        out.append(text)
    return out


def _clothed(count: int, seed: int) -> list:
    """Valid JSON objects in random clothes: strings holding quotes,
    backslashes and triple backticks; compact, indented or with whitespace
    between tokens; whatever stands before the fence, on its line and on the
    lines above, and after the object."""
    pieces = ["a", "b c", '"', "\\", BT, "`", "``", '\\"', "\\\\", '\\"\\', " ``` ", 'x"y',
              '""', '\\"' + BT, "say ", "\\n", "{", "}", ",", ": ", "json", "\\'"]
    gap = ["", "", " ", "\t", "\n", "\r\n", "\n  ", "\n\n"]
    token = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\],:]|[^\s{}\[\],:"]+')
    rng = random.Random(seed)

    def string() -> str:
        return "".join(rng.choice(pieces) for _ in range(rng.randint(0, 6)))

    def value(depth: int = 0):
        kind = rng.random()
        if depth > 2 or kind < 0.4:
            return string()
        if kind < 0.6:
            return rng.choice([1, 2.5, None, True, False, -3, 0])
        if kind < 0.8:
            return [value(depth + 1) for _ in range(rng.randint(0, 3))]
        return {string() or "k": value(depth + 1) for _ in range(rng.randint(0, 3))}

    def verdict() -> dict:
        if rng.random() < 0.5:
            return {"verdict": rng.choice(["pass", "fail"]), "coverage": [string()],
                    "findings": [{"id": "R-1", "axis": "spec", "severity": "major",
                                  "file": "impl.py", "line": 1, "text": string()}
                                 for _ in range(rng.randint(0, 2))]}
        inner = value()
        return inner if isinstance(inner, dict) else {"v": inner}

    def prose() -> str:
        return "".join(rng.choice(["a", " ", '"', 'b "', "\\", '\\"', "verdict: ", "(", ")", "`"])
                       for _ in range(rng.randint(0, 6)))

    out = []
    for _ in range(count):
        compact = json.dumps(verdict())
        how = rng.random()
        if how < 0.4:
            body = compact
        elif how < 0.7:
            body = json.dumps(json.loads(compact), indent=rng.choice([1, 2, 4]))
        else:
            body = "".join(piece + rng.choice(gap) for piece in token.findall(compact))
        out.append(rng.choice(["", prose() + "\n",
                               BT + "python\n" + prose() + "\n" + BT + "\n",
                               '"unclosed\n', BT + "\n", prose()])
                   + rng.choice(["", "x ", prose()[:4]])
                   + rng.choice([BT + "json\n", BT + "json ", BT + "\n", BT + " ", BT + "json\t"])
                   + body + rng.choice([" " + BT, "\n" + BT, "", " }" + BT, BT + "python"])
                   + rng.choice(["", "\nDone.", "\n" + prose(), ' "']))
    return out


def test_ac_1_the_reader_reads_as_the_character_reader_does():
    """AC-1: the fence reader — a reply read once, each backtick run's
    closer and first quoted backtick looked up — reads exactly as the
    character reader reads: every candidate, ``(start, end, body)``, on
    every string two small alphabets can build, on a seeded sample of
    longer ones, on a verdict fence composed from its parts in every
    layout, on random edits of those and on valid objects in random
    clothes."""
    from factory.l2 import _fences

    corpus = ["".join(chars) for size in range(7)
              for chars in itertools.product('`"\\\n ', repeat=size)]
    corpus += ["".join(chars) for size in range(5)
              for chars in itertools.product('`"\\\n j{}', repeat=size)]
    rng = random.Random(138_111)
    corpus += ["".join(rng.choice('`\\"\\n json{}') for _ in range(rng.randint(6, 40)))
               for _ in range(2_000)]
    # shapes too long for the alphabets: a quoted backtick a line after the
    # opener, a closer a line after that, fences that quote fences
    corpus += [
        "```\n\n\"```\n```", "```\n\n\"```\n\n\"```\n```", "``` \"a\n```b\n```c\nd\" ```",
        STRAY_PREFIX.strip(), '````\n{"a": "b ``` c"}\n````', '"```{"a": "b ``` c"}\n```',
        "```json\n" + json.dumps(_verdict_object(BT_TEXTS[0]), indent=2) + "\n```",
        "``` " + json.dumps(_verdict_object(BT_TEXTS[2])) + " ```",
        '``` "a\\``` b" ```', '``` "a\\\\``` b" ```',
        "x ``````` {\"a\": \"b ``` c\"} ```", "```" + "x" * 300,
        "```\n\"```\n\"```\n", "```\r\n\"```\r\n```",
        '``` {"a": "x\\"' + BT + ' y"} ```',
        QUOTED_OPENER + '{"a":"b\\"' + BT + '"}\n' + BT + "\n",
    ]
    corpus += _composed() + _edited(10_000, 138_112) + _clothed(10_000, 138_113)
    for text in corpus:
        planned = _fences(text)
        assert planned == _character_reader(text), (text, planned, _character_reader(text))


def test_ac_1_a_quoted_opener_line_is_read_on_from_the_opener():
    """AC-1: a fence whose opener is quoted text on its own line — a stray
    double quote before it — and whose line holds a quoted backtick inside a
    string, the object ending on that line and its closer on the next: the
    verdict is read whole, as the character reader reads it, whether the
    line holds an escaped double quote too or not. The object check judged
    such a line by its quotes balancing as a whole against the part before
    the opener, which is not the line ending outside a string when read on
    from the opener: with the escaped quote it cut the body at the backtick
    and the reply was refused; judged by the balancing alone, the plainer
    line would be."""
    from factory.l2 import _fences

    for text in ('say \\"hi ``` there', "say ``` there"):
        reply = json.dumps({"verdict": "fail", "findings": [
            {"id": "R-1", "axis": "spec", "severity": "major", "file": "impl.py", "line": 3,
             "text": text}]})
        assert json.loads(reply)["findings"][0]["text"] == text
        for head in (QUOTED_OPENER, '"```json ', 'He wrote "```json '):
            whole = head + reply + "\n" + BT + "\n"
            body = reply + "\n"
            assert _fences(whole) == [(len(head), len(head) + len(body), body)], (head, text)
            assert _fences(whole) == _character_reader(whole), (head, text)
            report = parse_verdict(whole)
            assert report.parse_error is None and report.verdict == "fail", (head, text, report)
            assert [f.text for f in report.findings] == [text], (head, text)


def test_ac_1_the_reply_is_read_once(monkeypatch):
    """AC-1: the fence reader reads a reply once — its plan is built a single
    time, however many openers the reply holds. A reader that planned the
    reply again at every opener would be quadratic on the same replies as
    the first fix of the reader was."""
    from factory import l2

    built: list = []
    plan = l2._Plan
    monkeypatch.setattr("factory.l2._Plan", lambda text: (built.append(text), plan(text))[1])
    text = "```\n" + '" ``` \n' * 8_000
    assert len(l2._fences(text)) > 1_000
    assert built == [text]


def _seconds(run) -> float:
    started = time.perf_counter()
    run()
    return time.perf_counter() - started


def _cost_shapes(size: int = 400_000) -> list:
    """Four replies of the given size — 400,000 characters is the review's
    own cap on a diff — each of which made the first fix of the reader
    rescan the rest of the reply or decode a long body at every fallback."""
    unit = "``` " + '{"a": "b ``` ' + "x" * 400 + '"}, }'
    return [
        ("a backtick read as quoted text on every line", "```\n" + '" ``` \n' * (size // 7)),
        ("a long object-shaped body decoded at every fence", unit * (size // len(unit))),
        ("one long line of quoted backticks", "``` " + '"aaa ``` ' * (size // 10)),
        ("one long valid verdict",
         '```json\n{"verdict": "fail", "findings": [{"id": "R-1", "axis": "spec", '
         '"severity": "major", "file": "impl.py", "line": 3, "text": "' + "x " * (size // 2 - 40)
         + '```python and never closes ```"}]}\n```'),
    ]


def test_ac_1_a_reply_full_of_quoted_backticks_is_read_in_linear_time():
    """AC-1: a reply that makes the reader read past a quoted backtick on
    every line, decode a long object-shaped body at every fence, or do
    along one long line, costs what any other reply of its length costs.
    Fifty-six thousand characters of the first shape parse in under a
    second. On four replies of 400,000 characters — the review's cap on a
    diff — the whole parse takes at most twenty times what main's lazy
    regex and balanced scan take on the same reply, in one of five rounds;
    and the reader's own time grows as a linear reader's does: from 50,000
    characters to 400,000, at most three times the eight such a reader
    shows. The first fix rescanned the rest of the reply at every fallback:
    13 seconds on 56,000 characters of the first shape. The bounds are
    loose on purpose — under a gate's ten workers a reply's parse has
    measured nearly twice its lone time while the reference did not — and
    the readers they must refuse take 72 seconds and more."""
    from factory.l2 import _balanced_objects

    def mains_reading(text: str) -> None:
        list(_LAZY.finditer(text))
        _balanced_objects(text)

    tripwire = "```\n" + '" ``` \n' * 8_000
    assert _seconds(lambda: parse_verdict(tripwire)) < 1.0
    for (name, text), (_, small) in zip(_cost_shapes(), _cost_shapes(50_000)):
        rounds = []
        for _ in range(5):
            eighth = _seconds(lambda: parse_verdict(small))
            whole = _seconds(lambda: parse_verdict(text))
            reference = _seconds(lambda: mains_reading(text))
            rounds.append((eighth, whole, reference))
        assert any(whole <= 0.5 + 20 * reference for _e, whole, reference in rounds), (name, rounds)
        assert any(whole <= 24 * eighth for eighth, whole, _r in rounds), (name, rounds)
    verdict = parse_verdict(_cost_shapes()[3][1])
    assert verdict.parse_error is None and verdict.verdict == "fail"
    assert verdict.findings[0].text.endswith(BT)


def test_ac_1_the_decoder_runs_only_on_what_can_be_an_object(monkeypatch):
    """AC-1: the object check hands the decoder only a body that can be one
    — it begins with "{", ends with "}", its opener's line ends outside a
    string read on from the opener, and the whole lines between balance —
    each fact read from the reply's plan, not from the decoder. A body that
    fails one is cut where the lazy regex cut it, undecoded. An opener its
    own line quotes is judged like any other: the line is read on from the
    opener, and a verdict under such an opener reaches the decoder."""
    from factory import l2

    whole = '{"a": "b ``` c"}'
    rejected = [
        '```\n" ``` \n" ``` \n',                        # begins with a quote
        '``` "a ``` b"} ',                              # begins with a quote, ends with a brace
        "``` " + whole + ", ",                          # ends with a comma
        '``` {"a": "b ``` c,\n"d ``` e ``` f", "g": "h"} ',   # its first line…
        '``` {"a": "b ``` c", "d": "e",\n"f ``` g, "h": "i",\n"z": 1} ```',  # … its second
        # the opener's own line, read on from the opener, ends inside a
        # string: after a quoted backtick, under an opener its own line
        # quotes; and with no run after the opener at all
        QUOTED_OPENER + '{"a":"b\\"' + BT + ' x\n"c": "d"} ' + BT,
        '``` {"a": "b\n"c": "d"} ' + BT,
        # … and where the quoted run is on the line after it
        '``` {"a": "b\n"c": "d ' + BT + ' e"} ' + BT,
    ]
    balanced = ('``` {"a": "b ``` c", "d": "e",\n"f ``` g", "h": "i",\n"z": 1},\n'
                '"y": "w ``` x"} ```')
    malformed = "``` " + '{"a": "b ``` c"}, }' + " ```"  # only the decoder can refuse it
    quoted = QUOTED_OPENER + '{"a":"b\\"' + BT + '"}\n' + BT + "\n"   # its opener's line quotes it
    # what each reply reads as, read by the character reader with the real
    # decoder — before the spy counts the decoder's calls
    readings = [(text, _character_reader(text))
                for text in [*rejected, malformed, balanced, quoted]]
    # the three bodies that do reach the decoder, with the space before the closer
    decoded_bodies = ['{"a": "b ``` c"}, } ',
                      ('{"a": "b ``` c", "d": "e",\n"f ``` g", "h": "i",\n"z": 1},\n'
                       '"y": "w ``` x"} '),
                      '{"a":"b\\"```"}\n']

    decoded: list = []
    decode = l2._is_json_object
    monkeypatch.setattr("factory.l2._is_json_object",
                        lambda body: (decoded.append(body), decode(body))[1])
    for text, reading in readings[:len(rejected)]:
        decoded.clear()
        assert l2._fences(text) == reading, text
        assert decoded == [], (text, decoded)
    for (text, reading), body in zip(readings[len(rejected):], decoded_bodies):
        decoded.clear()
        assert l2._fences(text) == reading, text
        assert decoded == [body]


def test_ac_1_the_object_check_decodes_up_to_a_cap_then_falls_back(monkeypatch):
    """AC-1: the object check decodes at most `_DECODE_CAP` characters in a
    reply — three review caps' worth, far past any real verdict. A reply
    that fills the cap has every object read whole; one body more, and
    that body is cut where the lazy regex cut it: fail-closed, exactly as
    a body that is not an object. The cap is what cuts it: raised, the
    same reply reads whole."""
    from factory import l2

    head = '{"k": "v ``` '
    whole = head + "x" * (1_200 - len(head) - 2) + '"}'
    unit = "``` " + whole + "```\n"
    assert l2._DECODE_CAP == 1_200_000 == 1_000 * len(whole)

    def bodies(units: int) -> list:
        return [body for _start, _end, body in l2._fences(unit * units)]

    assert bodies(1_000) == [whole] * 1_000
    assert bodies(1_001) == [whole] * 1_000 + ['{"k": "v']
    monkeypatch.setattr("factory.l2._DECODE_CAP", 2_000_000)
    assert bodies(1_001) == [whole] * 1_001


# ------------------------------------------------- the harness for the round tests --

SEAT1, SEAT2 = reviewer_seat_role(1, 2), reviewer_seat_role(2, 2)


class Seats:
    """Scripted seats for F-138's scenarios, over the F-23 harness.

    The implementer is the base harness's (one impl.py per round). Each
    reviewer seat answers by round: ``seat1`` / ``seat2`` hold that seat's
    reply for each round (the last repeats). A seat whose reply does not
    parse is resumable, so the parent offers it F-85's repair turn — answered
    by ``repair`` (per round, the last repeats) — and then re-runs it —
    answered by ``rerun`` (per round; empty repeats the seat's own reply).
    Any other reviewer call in a round is the F-41 final review, answered by
    ``final``: one reply for each seat. A seat is known by the registry role
    the parent hands it, never by call order: the fan-out is concurrent.
    """

    def __init__(self, seat1=(_verdict(),), seat2=(_verdict(),), repair=(), rerun=(),
                 final=None, impls=Scripted.MOVING):
        self.base = Scripted(impls=impls)
        self.seat1, self.seat2 = list(seat1), list(seat2)
        self.repair, self.rerun = list(repair), list(rerun)
        self.final = final
        self.lock = threading.Lock()
        self.calls: list[tuple[str, str, dict]] = []
        self.first: dict[tuple[int, str], str] = {}  # (round, role) -> the seat's first prompt

    def prompts(self, seat: str) -> list[str]:
        return [prompt for s, prompt, _ in self.calls if s == seat]

    def count(self, seat: str) -> int:
        return sum(1 for s, _, _ in self.calls if s == seat)

    def seats_between(self, first: int, second: int) -> list[str]:
        """The seats called after the N-th implementer call and before the
        M-th."""
        seen, called = 0, []
        for s, _prompt, _kw in self.calls:
            if first <= seen < second:
                called.append(s)
            seen += s == "implementer"
        return called

    @staticmethod
    def _per_round(script: list, round_no: int) -> str:
        return script[min(round_no - 1, len(script) - 1)]

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        if seat != "reviewer":
            with self.lock:
                self.calls.append((seat, prompt, kwargs))
            return self.base(seat, prompt, run_dir, profile, **kwargs)
        with self.lock:
            self.calls.append((seat, prompt, kwargs))
            # The round is however many implementer calls have been made (the
            # accept round makes none: its replies are round 1's).
            round_no = max(1, sum(1 for s, *_ in self.base.calls if s == "implementer"))
            role = kwargs.get("role")
            if kwargs.get("resume") is not None:
                kind = "repair"
            elif (round_no, role) not in self.first:
                kind = "first"
            else:
                kind = "rerun" if prompt == self.first[(round_no, role)] else "final"
            self.first.setdefault((round_no, role), prompt)
            if kind != "repair":  # the base harness's fan-out bookkeeping
                self.base.note_fanout_prompt(round_no, prompt, "final" if kind == "final"
                                             else "round")
            own = self.seat1 if role == SEAT1 else self.seat2
        if kind == "repair":
            text = self._per_round(self.repair, round_no)
        elif kind == "first":
            text = self._per_round(own, round_no)
        elif kind == "rerun":
            text = self._per_round(self.rerun, round_no) if self.rerun else self._per_round(
                own, round_no)
        elif self.final is not None:
            text = self.final[0 if role == SEAT1 else 1]
        else:
            text = _verdict()
        return SessionRecord(
            seat=seat, status="completed", num_turns=1, model="stub-model",
            session_id=f"sid-{round_no}", tokens={"input_tokens": 60, "output_tokens": 10},
            result=text)


STALE_FINDING = {"id": "R-1", "axis": "spec", "severity": "minor",
                 "file": "impl.py", "line": 2, "text": "the docstring is stale"}
STALE_VERDICT = _verdict(_finding(**STALE_FINDING), declared="pass")  # a pass with one minor
ONE_ATTEMPT = {"size": "S", "max_attempts": 1, "max_turns": 20, "wall_clock_min": 30}

# What the unreadable round keeps in the scenarios below: seat 1's verdict
# parsed (a pass with one minor finding); seat 2's ORIGINAL reply is kept.
THE_KEEP = {
    "findings": [dict(STALE_FINDING, seat=1)],
    "replies": [{"seat": 2, "text": REGRESSION_REPLY}],
}


def _unreadable_run(tmp_path: Path, reply: str = REGRESSION_REPLY):
    """Round 1: seat 1's verdict parses, seat 2's reply is unreadable after
    its repair turn and its re-run. Round 2 passes and the PR opens."""
    env = Env(tmp_path)
    seats = Seats(seat1=(STALE_VERDICT, _verdict()), seat2=(reply, _verdict()),
                  repair=(REPAIR_REPLY,), rerun=(RERUN_REPLY,))
    return env, seats, env.run(seats)


PYPROJECT_WITH_DEP = "[project]\nname = 'fixture'\nversion = '0.1'\ndependencies = ['requests']\n"


def _accept_run(tmp_path: Path, seats) -> dict:
    """The owner's accept round (`factory recover --accept`) on a parked
    draft PR with the given seats: the round's stored report (attempt 0)."""
    from factory.approve import ApprovalError, recover_task
    from factory.state import TaskQueue

    env = Env72(tmp_path, tasks=[_park_task(scope={"paths": [
        "impl.py", "tests/test_feature.py", "pyproject.toml"]})])
    park = env.run(ParkSeats(impl_files=[{"pyproject.toml": PYPROJECT_WITH_DEP}]))
    assert park.outcome == "needs_human" and park.escalation == "new_dependency", park
    head = env.remote_branch_sha(env.task()["links"]["branch"])
    gh = GhSeams([head])
    with pytest.raises(ApprovalError) as caught:
        recover_task(
            TaskQueue(env.queue_path), "T-1", accept=True, evidence="read the change by hand",
            factory_root=env.root, pr_head=gh.pr_head, pr_ready=gh.pr_ready,
            session_runner=seats, confirm=lambda q: True, echo=lambda text: None)
    assert "the accepted re-run's review FAILED" in str(caught.value), str(caught.value)
    assert gh.ready_calls == []  # the PR stays draft
    stored = sorted((env.root / "reports" / "fixture" / "T-1").glob("*-a0.json"))
    assert len(stored) == 1, stored
    return json.loads(stored[0].read_text())


def _accept_seats(reply: str = REGRESSION_REPLY) -> Seats:
    return Seats(seat1=(STALE_VERDICT,), seat2=(reply,), repair=(REPAIR_REPLY,),
                 rerun=(RERUN_REPLY,))


def _report(env, attempt_no: int) -> dict:
    """A stored validator report, on either fixture (the F-72 one has no
    ``report`` of its own)."""
    return json.loads(Path(env.task()["attempts"][attempt_no - 1]["validator_report"]).read_text())


def _round_prompt(seats, round_no: int) -> str:
    """The one prompt every seat of a round's own review received (the
    harness holds the fan-out to one prompt per fan-out)."""
    prompts = list(seats.base.fanout_prompts[(round_no, "round")])
    assert len(prompts) == 1, f"round {round_no}'s fan-out got different prompts: {sorted(prompts)}"
    return next(iter(prompts))


def _every_prompt_of(seats, round_no: int) -> list[str]:
    """Every distinct reviewer prompt of one round: its own review's and, if
    it ran, the final review's."""
    later = [*seats.base.fanout_prompts.get((round_no, "round"), set()),
             *seats.base.fanout_prompts.get((round_no, "final"), set())]
    assert later, f"round {round_no} ran no review"
    return later


def _round_two_prompts(seats) -> tuple[str, str, int]:
    """Round 2's implementer prompt, the one prompt both seats of round 2's
    review received, and how many seats received it."""
    review = _round_prompt(seats, 2)
    return seats.prompts("implementer")[1], review, seats.prompts("reviewer").count(review)


# What differs between two runs of one scenario on one machine: the run id,
# and every command line and command output inside the L0/L1 reports (the
# venv's path, timings). Nothing else is tokenised.
_RUN_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{6}", re.IGNORECASE)
_JSON_STRING = r'"(?:[^"\\]|\\.)*"'
_OUTPUT = re.compile(r'("output": )' + _JSON_STRING)
_COMMAND = re.compile(r'("command": )' + _JSON_STRING)


def _normalise(prompt: str) -> str:
    text = _OUTPUT.sub(r'\1"<output>"', prompt)
    text = _COMMAND.sub(r'\1"<command>"', text)
    return _RUN_ID.sub("<run-id>", text)


def _capture_all_parsed(tmp_path: Path) -> dict:
    """An all-parsed run: round 1 fails on a major finding, round 2 passes,
    the final review passes, the PR opens — every prompt and every stored
    L2 report of it."""
    env = Env(tmp_path)
    seats = Scripted(
        impls=Scripted.MOVING,
        reviews=(_verdict(_finding("wrong value", file="impl.py", severity="major")),
                 _verdict()))
    assert env.run(seats).outcome == "pr_opened"
    first, second = env.report(1), env.report(2)
    return {
        "implementer": [_normalise(p) for p in seats.prompts("implementer")],
        "reviewer": [_normalise(next(iter(seats.fanout_prompts[key])))
                     for key in seats.fanout_order],
        "L2": [_dumps(first["L2"]), _dumps(second["L2"]), _dumps(second["L2-delta"])],
    }


def _capture_unreadable(env, seats) -> dict:
    """After the unreadable round 1: what round 2 was told, and round 1's
    stored L2 (the union)."""
    fix, review, _seats = _round_two_prompts(seats)
    return {"fix": _normalise(fix), "reviewer": _normalise(review),
            "L2": _dumps(env.report(1)["L2"])}


def _carried_run(tmp_path: Path):
    """Round 1 fails on a finding both seats reported (a reviewed round);
    round 2's seat 2 is unreadable after its repair turn and re-run; round
    3 passes and the PR opens. Round 3 is a fix round with carried findings."""
    failed = _verdict(STALE_FINDING, declared="fail")
    env = Env(tmp_path)
    seats = Seats(seat1=(failed, STALE_VERDICT, _verdict()),
                  seat2=(failed, REGRESSION_REPLY, _verdict()),
                  repair=(REPAIR_REPLY,), rerun=(RERUN_REPLY,))
    return env, seats, env.run(seats)


def _capture_carried(seats) -> dict:
    """After the unreadable round 2: what round 3 was told."""
    return {"fix": _normalise(seats.prompts("implementer")[2]),
            "reviewer": _normalise(_round_prompt(seats, 3))}


def _split_fix(prompt: str) -> tuple[str, str, str]:
    """An implementer prompt around its ``## Findings to fix`` section."""
    head, rest = prompt.split("## Findings to fix\n", 1)
    section, tail = rest.split("\n\nEach finding above", 1)
    return head, section, tail


# The recording: zlib over the JSON of the three captures, in base85. Made
# on the untouched worktree at the base commit 20f3261 (2026-12-31 17:23 CET,
# node v22.23.2) with F138_RECORD set, then written here by hand; a capture
# holds no path, no run id and no timing (see _normalise).
_MAIN_RECORDING_JSON = (
    "{\n \"accept\": {\n  \"L2\": \"{\\n \\\"commands\\\": [],\\n \\\"declared\\\": null,\\n \\\"dr"
    "opped\\\": [],\\n \\\"findings\\\": [\\n  {\\n   \\\"file\\\": null,\\n   \\\"id\\\": \\\"inva"
    "lid_verdict_json\\\",\\n   \\\"line\\\": null,\\n   \\\"text\\\": \\\"reviewer 2: no valid ver"
    "dict JSON in the reviewer output (Expecting value: line 1 column 1 (char 0))\\\"\\n  }\\n ],\\"
    "n \\\"layer\\\": \\\"L2\\\",\\n \\\"no_progress\\\": false,\\n \\\"no_progress_reason\\\": nul"
    "l,\\n \\\"parse_error\\\": \\\"reviewer 2: no valid verdict JSON in the reviewer output (Expec"
    "ting value: line 1 column 1 (char 0))\\\",\\n \\\"rerated\\\": [],\\n \\\"verdict\\\": \\\"fai"
    "l\\\",\\n \\\"verifier_dropped\\\": [],\\n \\\"verifier_error\\\": null\\n}\"\n },\n \"all_par"
    "sed\": {\n  \"L2\": [\n   \"{\\n \\\"commands\\\": [],\\n \\\"declared\\\": \\\"fail\\\",\\n "
    "\\\"dropped\\\": [],\\n \\\"findings\\\": [\\n  {\\n   \\\"axis\\\": \\\"spec\\\",\\n   \\\"ch"
    "ecklist\\\": [],\\n   \\\"file\\\": \\\"impl.py\\\",\\n   \\\"id\\\": \\\"U-1\\\",\\n   \\\"ke"
    "y\\\": \\\"421ecf9e4ab08a3d47d4d4bfdc46a4db2258783f062a6111661bae0738ee71eb\\\",\\n   \\\"line"
    "\\\": null,\\n   \\\"missed_earlier\\\": null,\\n   \\\"reported_by\\\": [\\n    1,\\n    2\\n"
    "   ],\\n   \\\"rerate\\\": null,\\n   \\\"rerate_reasons\\\": [],\\n   \\\"severity\\\": \\\"m"
    "ajor\\\",\\n   \\\"sibling\\\": false,\\n   \\\"sibling_claim\\\": false,\\n   \\\"state\\\": "
    "\\\"new\\\",\\n   \\\"tag\\\": \\\"important\\\",\\n   \\\"text\\\": \\\"wrong value\\\",\\n  "
    " \\\"verifier_reason\\\": \\\"kept: the verifier session failed (vote JSON must be an object w"
    "ith a 'votes' list)\\\"\\n  }\\n ],\\n \\\"layer\\\": \\\"L2\\\",\\n \\\"no_progress\\\": fals"
    "e,\\n \\\"no_progress_reason\\\": null,\\n \\\"parse_error\\\": null,\\n \\\"rerated\\\": [],"
    "\\n \\\"verdict\\\": \\\"fail\\\",\\n \\\"verifier_dropped\\\": [],\\n \\\"verifier_error\\\":"
    " \\\"verifier session failure(s) \\\\u2014 U-1: vote JSON must be an object with a 'votes' lis"
    "t\\\"\\n}\",\n   \"{\\n \\\"commands\\\": [],\\n \\\"declared\\\": \\\"pass\\\",\\n \\\"droppe"
    "d\\\": [],\\n \\\"findings\\\": [],\\n \\\"layer\\\": \\\"L2\\\",\\n \\\"no_progress\\\": fals"
    "e,\\n \\\"no_progress_reason\\\": null,\\n \\\"parse_error\\\": null,\\n \\\"rerated\\\": [],"
    "\\n \\\"verdict\\\": \\\"pass\\\",\\n \\\"verifier_dropped\\\": [],\\n \\\"verifier_error\\\":"
    " null\\n}\",\n   \"{\\n \\\"commands\\\": [],\\n \\\"declared\\\": \\\"pass\\\",\\n \\\"droppe"
    "d\\\": [],\\n \\\"findings\\\": [],\\n \\\"layer\\\": \\\"L2\\\",\\n \\\"no_progress\\\": fals"
    "e,\\n \\\"no_progress_reason\\\": null,\\n \\\"parse_error\\\": null,\\n \\\"rerated\\\": [],"
    "\\n \\\"verdict\\\": \\\"pass\\\",\\n \\\"verifier_dropped\\\": [],\\n \\\"verifier_error\\\":"
    " null\\n}\"\n  ],\n  \"implementer\": [\n   \"# Task T-1: Make answer() return 42 (T-1)\\n\\nT"
    "he spec lives in the repo at `docs/T-1.md` \\u2014 read it.\\n\\n## The validation contract (a"
    "pproved, frozen)\\n\\n```json\\n{\\n  \\\"acceptance\\\": [\\n    {\\n      \\\"id\\\": \\\"AC"
    "-1\\\",\\n      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\"check\\\": {\\n        "
    "\\\"type\\\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_feature.py::test_ac_1\\\"\\n"
    "      }\\n    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"scope\\\": {\\n    \\\"paths\\\":"
    " [\\n      \\\"impl.py\\\",\\n      \\\"tests/test_feature.py\\\"\\n    ]\\n  }\\n}\\n```\\n\\"
    "n## How this is judged\\n\\n- Every `test` check names a test by its exact node id. Write it t"
    "here, red first: L1 runs it on the base commit with only your test files (it must fail) and on"
    " your branch (it must pass).\\n- L0 runs the project's commands on a clean clone; an L2 review"
    "er reads the contract and the diff, never your account of it.\\n- You are on branch `factory/t"
    "-1-<run-id>` in this directory. Commit as you go if you like; the orchestrator commits whateve"
    "r the working tree holds when you stop.\\n- Never push, never run `gh`, never touch protected "
    "paths.\\n- Setup has already run in this clone (`true`) \\u2014 the project's environment and "
    "dependencies are ready; do not rebuild or reinstall them.\\n- Installs come from the lock: pac"
    "kage installs and downloads are refused in this session, and web search is refused outright. I"
    "f a tool or package you need is missing, report that as a finding in your final report \\u2014"
    " do not install, download or work around it.\\n- Commits in this clone are made as the configu"
    "red factory identity (`Software Factory <factory@localhost>`, the repo-local git config). Comm"
    "it as that identity only \\u2014 never set or fake another author, committer, name or email.\\"
    "n- You may change ONLY the files `scope.paths` above names (plus this task's own contract test"
    " files, and files the project declares generated). L0 FAILs any other changed file \\u2014 add"
    "ed, modified, deleted, renamed or replaced \\u2014 and the same out-of-scope file in two round"
    "s parks the task on a human. A file you need that is outside the scope is a REQUEST, not an ed"
    "it: call `request_scope(path, reason)` and stop; the owner widens the contract or declines.\\n"
    "\\nThis is attempt 1 of 3.\\n\",\n   \"# Task T-1: Make answer() return 42 (T-1)\\n\\nThe spec"
    " lives in the repo at `docs/T-1.md` \\u2014 read it.\\n\\n## The validation contract (approved"
    ", frozen)\\n\\n```json\\n{\\n  \\\"acceptance\\\": [\\n    {\\n      \\\"id\\\": \\\"AC-1\\\","
    "\\n      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\"check\\\": {\\n        \\\"typ"
    "e\\\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_feature.py::test_ac_1\\\"\\n      }"
    "\\n    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"scope\\\": {\\n    \\\"paths\\\": [\\n  "
    "    \\\"impl.py\\\",\\n      \\\"tests/test_feature.py\\\"\\n    ]\\n  }\\n}\\n```\\n\\n## How"
    " this is judged\\n\\n- Every `test` check names a test by its exact node id. Write it there, r"
    "ed first: L1 runs it on the base commit with only your test files (it must fail) and on your b"
    "ranch (it must pass).\\n- L0 runs the project's commands on a clean clone; an L2 reviewer read"
    "s the contract and the diff, never your account of it.\\n- You are on branch `factory/t-1-<run"
    "-id>` in this directory. Commit as you go if you like; the orchestrator commits whatever the w"
    "orking tree holds when you stop.\\n- Never push, never run `gh`, never touch protected paths."
    "\\n- Setup has already run in this clone (`true`) \\u2014 the project's environment and depend"
    "encies are ready; do not rebuild or reinstall them.\\n- Installs come from the lock: package i"
    "nstalls and downloads are refused in this session, and web search is refused outright. If a to"
    "ol or package you need is missing, report that as a finding in your final report \\u2014 do no"
    "t install, download or work around it.\\n- Commits in this clone are made as the configured fa"
    "ctory identity (`Software Factory <factory@localhost>`, the repo-local git config). Commit as "
    "that identity only \\u2014 never set or fake another author, committer, name or email.\\n- You"
    " may change ONLY the files `scope.paths` above names (plus this task's own contract test files"
    ", and files the project declares generated). L0 FAILs any other changed file \\u2014 added, mo"
    "dified, deleted, renamed or replaced \\u2014 and the same out-of-scope file in two rounds park"
    "s the task on a human. A file you need that is outside the scope is a REQUEST, not an edit: ca"
    "ll `request_scope(path, reason)` and stop; the owner widens the contract or declines.\\n\\nThi"
    "s is attempt 2 of 3.\\n\\n## Findings to fix\\n\\n1. [L2 U-1] wrong value (impl.py:)\\n\\nEach"
    " finding above names one instance of a defect class. Fix the class, not the instance: search t"
    "he codebase for sibling sites with the same defect class and fix them in this round too. The n"
    "ext review explicitly checks the siblings.\\n\\n## Progress log (read-only; what earlier attem"
    "pts did and why they failed)\\n\\n### entry 1\\n\\n```json\\n{\\n  \\\"attempt\\\": 1,\\n  \\"
    "\"escalation\\\": null,\\n  \\\"outcome\\\": \\\"fail\\\",\\n  \\\"run_id\\\": \\\"<run-id>\\"
    "\"\\n}\\n```\\n\"\n  ],\n  \"reviewer\": [\n   \"Review this change. Return only the verdict J"
    "SON your instructions define.\\n\\n## Contract\\n\\n```json\\n{\\n  \\\"id\\\": \\\"T-1\\\",\\"
    "n  \\\"title\\\": \\\"Make answer() return 42 (T-1)\\\",\\n  \\\"acceptance\\\": [\\n    {\\n "
    "     \\\"id\\\": \\\"AC-1\\\",\\n      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\""
    "check\\\": {\\n        \\\"type\\\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_featu"
    "re.py::test_ac_1\\\"\\n      }\\n    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"risk\\\": "
    "[]\\n}\\n```\\n\\n## L0 report\\n\\n```json\\n{\\n  \\\"layer\\\": \\\"L0\\\",\\n  \\\"verdict"
    "\\\": \\\"pass\\\",\\n  \\\"findings\\\": [],\\n  \\\"escalations\\\": [],\\n  \\\"risk_flags_"
    "added\\\": [],\\n  \\\"dependency_checks\\\": [],\\n  \\\"commands\\\": [\\n    {\\n      \\\""
    "name\\\": \\\"setup\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\""
    ": 0,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n   "
    " {\\n      \\\"name\\\": \\\"test\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\"
    "\"exit_code\\\": 0,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false"
    "\\n    }\\n  ],\\n  \\\"preexisting_notes\\\": [],\\n  \\\"sentinel_results\\\": [\\n    {\\n "
    "     \\\"name\\\": \\\"assertion_removed\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      "
    "\\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"credential_added\\\","
    "\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {"
    "\\n      \\\"name\\\": \\\"lint_suppression_added\\\",\\n      \\\"kind\\\": \\\"builtin\\\","
    "\\n      \\\"verdict\\\": \\\"pass\\\",\\n      \\\"detail\\\": \\\"no risk path touched\\\"\\"
    "n    },\\n    {\\n      \\\"name\\\": \\\"runner_exit_forgery\\\",\\n      \\\"kind\\\": \\\"b"
    "uiltin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"s"
    "kip_marker_added\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass"
    "\\\"\\n    }\\n  ]\\n}\\n```\\n\\n## L1 report (red_reasons: how each contract test went red o"
    "n base)\\n\\n```json\\n{\\n  \\\"layer\\\": \\\"L1\\\",\\n  \\\"verdict\\\": \\\"pass\\\",\\n "
    " \\\"findings\\\": [],\\n  \\\"commands\\\": [\\n    {\\n      \\\"name\\\": \\\"red:tests/tes"
    "t_feature.py::test_ac_1\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code"
    "\\\": 1,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\"
    "n    {\\n      \\\"name\\\": \\\"green:tests/test_feature.py::test_ac_1\\\",\\n      \\\"comma"
    "nd\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,\\n      \\\"output\\\": \\\"<output>"
    "\\\",\\n      \\\"timed_out\\\": false\\n    }\\n  ],\\n  \\\"red_reasons\\\": {\\n    \\\"tes"
    "ts/test_feature.py::test_ac_1\\\": \\\"assertion\\\"\\n  }\\n}\\n```\\n\\n## Changed files\\n"
    "\\nEvery file this change touches, whether or not the diff below shows all of it:\\n\\n```json"
    "\\n[\\n  {\\n    \\\"path\\\": \\\"impl.py\\\",\\n    \\\"status\\\": \\\"modified\\\",\\n    "
    "\\\"added\\\": 1,\\n    \\\"removed\\\": 1\\n  },\\n  {\\n    \\\"path\\\": \\\"tests/test_fea"
    "ture.py\\\",\\n    \\\"status\\\": \\\"added\\\",\\n    \\\"added\\\": 6,\\n    \\\"removed\\"
    "\": 0\\n  }\\n]\\n```\\n\\n\\n## Diff (base...head)\\n\\n```diff\\ndiff --git a/impl.py b/impl"
    ".py\\nindex 8b2a1a2..eca386f 100644\\n--- a/impl.py\\n+++ b/impl.py\\n@@ -1,2 +1,2 @@\\n def a"
    "nswer():\\n-    return 0\\n+    return 42\\ndiff --git a/tests/test_feature.py b/tests/test_fe"
    "ature.py\\nnew file mode 100644\\nindex 0000000..09b6228\\n--- /dev/null\\n+++ b/tests/test_fe"
    "ature.py\\n@@ -0,0 +1,6 @@\\n+\\n+from impl import answer\\n+\\n+\\n+def test_ac_1():\\n+    a"
    "ssert answer() == 42\\n\\n```\\n\",\n   \"Review this change. Return only the verdict JSON you"
    "r instructions define.\\n\\n## Contract\\n\\n```json\\n{\\n  \\\"id\\\": \\\"T-1\\\",\\n  \\\""
    "title\\\": \\\"Make answer() return 42 (T-1)\\\",\\n  \\\"acceptance\\\": [\\n    {\\n      \\"
    "\"id\\\": \\\"AC-1\\\",\\n      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\"check\\"
    "\": {\\n        \\\"type\\\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_feature.py::"
    "test_ac_1\\\"\\n      }\\n    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"risk\\\": []\\n}"
    "\\n```\\n\\n## L0 report\\n\\n```json\\n{\\n  \\\"layer\\\": \\\"L0\\\",\\n  \\\"verdict\\\": "
    "\\\"pass\\\",\\n  \\\"findings\\\": [],\\n  \\\"escalations\\\": [],\\n  \\\"risk_flags_added"
    "\\\": [],\\n  \\\"dependency_checks\\\": [],\\n  \\\"commands\\\": [\\n    {\\n      \\\"name"
    "\\\": \\\"setup\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,"
    "\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n    {\\"
    "n      \\\"name\\\": \\\"test\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exi"
    "t_code\\\": 0,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n  "
    "  }\\n  ],\\n  \\\"preexisting_notes\\\": [],\\n  \\\"sentinel_results\\\": [\\n    {\\n      "
    "\\\"name\\\": \\\"assertion_removed\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"ve"
    "rdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"credential_added\\\",\\n   "
    "   \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n   "
    "   \\\"name\\\": \\\"lint_suppression_added\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n    "
    "  \\\"verdict\\\": \\\"pass\\\",\\n      \\\"detail\\\": \\\"no risk path touched\\\"\\n    },"
    "\\n    {\\n      \\\"name\\\": \\\"runner_exit_forgery\\\",\\n      \\\"kind\\\": \\\"builtin"
    "\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"skip_ma"
    "rker_added\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\"
    "n    }\\n  ]\\n}\\n```\\n\\n## L1 report (red_reasons: how each contract test went red on base"
    ")\\n\\n```json\\n{\\n  \\\"layer\\\": \\\"L1\\\",\\n  \\\"verdict\\\": \\\"pass\\\",\\n  \\\"f"
    "indings\\\": [],\\n  \\\"commands\\\": [\\n    {\\n      \\\"name\\\": \\\"red:tests/test_feat"
    "ure.py::test_ac_1\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": "
    "1,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n    {"
    "\\n      \\\"name\\\": \\\"green:tests/test_feature.py::test_ac_1\\\",\\n      \\\"command\\\""
    ": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,\\n      \\\"output\\\": \\\"<output>\\\",\\"
    "n      \\\"timed_out\\\": false\\n    }\\n  ],\\n  \\\"red_reasons\\\": {\\n    \\\"tests/test"
    "_feature.py::test_ac_1\\\": \\\"assertion\\\"\\n  }\\n}\\n```\\n\\n## Changed files\\n\\nEvery"
    " file this change touches, whether or not the diff below shows all of it:\\n\\nIn the delta si"
    "nce the last review (primary scope):\\n\\n```json\\n[\\n  {\\n    \\\"path\\\": \\\"impl.py\\"
    "\",\\n    \\\"status\\\": \\\"modified\\\",\\n    \\\"added\\\": 1,\\n    \\\"removed\\\": 1\\"
    "n  }\\n]\\n```\\n\\nIn the full diff (base...head):\\n\\n```json\\n[\\n  {\\n    \\\"path\\\":"
    " \\\"impl.py\\\",\\n    \\\"status\\\": \\\"modified\\\",\\n    \\\"added\\\": 1,\\n    \\\"re"
    "moved\\\": 1\\n  },\\n  {\\n    \\\"path\\\": \\\"tests/test_feature.py\\\",\\n    \\\"status"
    "\\\": \\\"added\\\",\\n    \\\"added\\\": 6,\\n    \\\"removed\\\": 0\\n  }\\n]\\n```\\n\\n\\n"
    "## Findings from earlier rounds (already recorded \\u2014 do not re-raise)\\n\\nThese were rai"
    "sed in an earlier round and are already recorded. Do not re-raise them as new findings; if the"
    " changes below changed the code they concern and they still stand, raise them again and say wh"
    "at changed. The implementer was told to fix each finding's defect class, not just the named in"
    "stance \\u2014 explicitly check the sibling sites of every finding below.\\n\\n- [major] impl."
    "py: wrong value\\n\\n## Delta since the last review (primary scope)\\n\\nA new finding on a fi"
    "le outside this delta must carry `missed_earlier`: why the earlier round missed it. Without th"
    "at, the orchestrator drops the finding as out of scope.\\n\\n```diff\\ndiff --git a/impl.py b/"
    "impl.py\\nindex eca386f..6ee6ad9 100644\\n--- a/impl.py\\n+++ b/impl.py\\n@@ -1,2 +1,2 @@\\n d"
    "ef answer():\\n-    return 42\\n+    return 42  # fix round\\n\\n```\\n\\n## Full diff (base.."
    ".head, reference only)\\n\\n```diff\\ndiff --git a/impl.py b/impl.py\\nindex 8b2a1a2..6ee6ad9 "
    "100644\\n--- a/impl.py\\n+++ b/impl.py\\n@@ -1,2 +1,2 @@\\n def answer():\\n-    return 0\\n+ "
    "   return 42  # fix round\\ndiff --git a/tests/test_feature.py b/tests/test_feature.py\\nnew f"
    "ile mode 100644\\nindex 0000000..09b6228\\n--- /dev/null\\n+++ b/tests/test_feature.py\\n@@ -0"
    ",0 +1,6 @@\\n+\\n+from impl import answer\\n+\\n+\\n+def test_ac_1():\\n+    assert answer() ="
    "= 42\\n\\n```\\n\",\n   \"Review this change. Return only the verdict JSON your instructions d"
    "efine.\\n\\n## Contract\\n\\n```json\\n{\\n  \\\"id\\\": \\\"T-1\\\",\\n  \\\"title\\\": \\\"M"
    "ake answer() return 42 (T-1)\\\",\\n  \\\"acceptance\\\": [\\n    {\\n      \\\"id\\\": \\\"AC"
    "-1\\\",\\n      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\"check\\\": {\\n        "
    "\\\"type\\\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_feature.py::test_ac_1\\\"\\n"
    "      }\\n    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"risk\\\": []\\n}\\n```\\n\\n## L0"
    " report\\n\\n```json\\n{\\n  \\\"layer\\\": \\\"L0\\\",\\n  \\\"verdict\\\": \\\"pass\\\",\\n "
    " \\\"findings\\\": [],\\n  \\\"escalations\\\": [],\\n  \\\"risk_flags_added\\\": [],\\n  \\\""
    "dependency_checks\\\": [],\\n  \\\"commands\\\": [\\n    {\\n      \\\"name\\\": \\\"setup\\\""
    ",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,\\n      \\\"output"
    "\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n    {\\n      \\\"name\\\""
    ": \\\"test\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,\\n  "
    "    \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    }\\n  ],\\n  \\\""
    "preexisting_notes\\\": [],\\n  \\\"sentinel_results\\\": [\\n    {\\n      \\\"name\\\": \\\"a"
    "ssertion_removed\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass"
    "\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"credential_added\\\",\\n      \\\"kind\\\": \\"
    "\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\"
    "\"lint_suppression_added\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": "
    "\\\"pass\\\",\\n      \\\"detail\\\": \\\"no risk path touched\\\"\\n    },\\n    {\\n      \\"
    "\"name\\\": \\\"runner_exit_forgery\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"ve"
    "rdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"skip_marker_added\\\",\\n  "
    "    \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    }\\n  ]\\n}\\n`"
    "``\\n\\n## L1 report (red_reasons: how each contract test went red on base)\\n\\n```json\\n{\\"
    "n  \\\"layer\\\": \\\"L1\\\",\\n  \\\"verdict\\\": \\\"pass\\\",\\n  \\\"findings\\\": [],\\n "
    " \\\"commands\\\": [\\n    {\\n      \\\"name\\\": \\\"red:tests/test_feature.py::test_ac_1\\"
    "\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 1,\\n      \\\"outp"
    "ut\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n    {\\n      \\\"name\\"
    "\": \\\"green:tests/test_feature.py::test_ac_1\\\",\\n      \\\"command\\\": \\\"<command>\\\""
    ",\\n      \\\"exit_code\\\": 0,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_ou"
    "t\\\": false\\n    }\\n  ],\\n  \\\"red_reasons\\\": {\\n    \\\"tests/test_feature.py::test_a"
    "c_1\\\": \\\"assertion\\\"\\n  }\\n}\\n```\\n\\n## Changed files\\n\\nEvery file this change t"
    "ouches, whether or not the diff below shows all of it:\\n\\n```json\\n[\\n  {\\n    \\\"path\\"
    "\": \\\"impl.py\\\",\\n    \\\"status\\\": \\\"modified\\\",\\n    \\\"added\\\": 1,\\n    \\"
    "\"removed\\\": 1\\n  },\\n  {\\n    \\\"path\\\": \\\"tests/test_feature.py\\\",\\n    \\\"sta"
    "tus\\\": \\\"added\\\",\\n    \\\"added\\\": 6,\\n    \\\"removed\\\": 0\\n  }\\n]\\n```\\n\\n"
    "\\n## Diff (base...head)\\n\\n```diff\\ndiff --git a/impl.py b/impl.py\\nindex 8b2a1a2..6ee6ad"
    "9 100644\\n--- a/impl.py\\n+++ b/impl.py\\n@@ -1,2 +1,2 @@\\n def answer():\\n-    return 0\\n"
    "+    return 42  # fix round\\ndiff --git a/tests/test_feature.py b/tests/test_feature.py\\nnew"
    " file mode 100644\\nindex 0000000..09b6228\\n--- /dev/null\\n+++ b/tests/test_feature.py\\n@@ "
    "-0,0 +1,6 @@\\n+\\n+from impl import answer\\n+\\n+\\n+def test_ac_1():\\n+    assert answer()"
    " == 42\\n\\n```\\n\"\n  ]\n },\n \"carried\": {\n  \"fix\": \"# Task T-1: Make answer() return"
    " 42 (T-1)\\n\\nThe spec lives in the repo at `docs/T-1.md` \\u2014 read it.\\n\\n## The valida"
    "tion contract (approved, frozen)\\n\\n```json\\n{\\n  \\\"acceptance\\\": [\\n    {\\n      \\"
    "\"id\\\": \\\"AC-1\\\",\\n      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\"check\\"
    "\": {\\n        \\\"type\\\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_feature.py::"
    "test_ac_1\\\"\\n      }\\n    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"scope\\\": {\\n  "
    "  \\\"paths\\\": [\\n      \\\"impl.py\\\",\\n      \\\"tests/test_feature.py\\\"\\n    ]\\n  "
    "}\\n}\\n```\\n\\n## How this is judged\\n\\n- Every `test` check names a test by its exact nod"
    "e id. Write it there, red first: L1 runs it on the base commit with only your test files (it m"
    "ust fail) and on your branch (it must pass).\\n- L0 runs the project's commands on a clean clo"
    "ne; an L2 reviewer reads the contract and the diff, never your account of it.\\n- You are on b"
    "ranch `factory/t-1-<run-id>` in this directory. Commit as you go if you like; the orchestrator"
    " commits whatever the working tree holds when you stop.\\n- Never push, never run `gh`, never "
    "touch protected paths.\\n- Setup has already run in this clone (`true`) \\u2014 the project's "
    "environment and dependencies are ready; do not rebuild or reinstall them.\\n- Installs come fr"
    "om the lock: package installs and downloads are refused in this session, and web search is ref"
    "used outright. If a tool or package you need is missing, report that as a finding in your fina"
    "l report \\u2014 do not install, download or work around it.\\n- Commits in this clone are mad"
    "e as the configured factory identity (`Software Factory <factory@localhost>`, the repo-local g"
    "it config). Commit as that identity only \\u2014 never set or fake another author, committer, "
    "name or email.\\n- You may change ONLY the files `scope.paths` above names (plus this task's o"
    "wn contract test files, and files the project declares generated). L0 FAILs any other changed "
    "file \\u2014 added, modified, deleted, renamed or replaced \\u2014 and the same out-of-scope f"
    "ile in two rounds parks the task on a human. A file you need that is outside the scope is a RE"
    "QUEST, not an edit: call `request_scope(path, reason)` and stop; the owner widens the contract"
    " or declines.\\n\\nThis is attempt 3 of 3.\\n\\n## Findings to fix\\n\\n1. [L2 unreviewed] thi"
    "s round's review produced no verdict \\u2014 the change was not reviewed; do not assume it was"
    " accepted\\n2. [L2 reviewer seat 2] unparseable verdict output; re-run ended: session complete"
    "d (None)\\n3. [L2 U-1] the docstring is stale (impl.py:2)\\n\\nEach finding above names one in"
    "stance of a defect class. Fix the class, not the instance: search the codebase for sibling sit"
    "es with the same defect class and fix them in this round too. The next review explicitly check"
    "s the siblings.\\n\\n## Progress log (read-only; what earlier attempts did and why they failed"
    ")\\n\\n### entry 1\\n\\n```json\\n{\\n  \\\"attempt\\\": 1,\\n  \\\"escalation\\\": null,\\n  "
    "\\\"findings\\\": [\\n    \\\"1. [L2 U-1] the docstring is stale (impl.py:2)\\\"\\n  ],\\n  \\"
    "\"outcome\\\": \\\"fail\\\",\\n  \\\"run_id\\\": \\\"<run-id>\\\"\\n}\\n```\\n\\n### entry 2\\"
    "n\\n```json\\n{\\n  \\\"attempt\\\": 2,\\n  \\\"escalation\\\": null,\\n  \\\"outcome\\\": \\"
    "\"fail\\\",\\n  \\\"run_id\\\": \\\"<run-id>\\\"\\n}\\n```\\n\",\n  \"reviewer\": \"Review thi"
    "s change. Return only the verdict JSON your instructions define.\\n\\n## Contract\\n\\n```json"
    "\\n{\\n  \\\"id\\\": \\\"T-1\\\",\\n  \\\"title\\\": \\\"Make answer() return 42 (T-1)\\\",\\n"
    "  \\\"acceptance\\\": [\\n    {\\n      \\\"id\\\": \\\"AC-1\\\",\\n      \\\"text\\\": \\\"an"
    "swer() returns 42\\\",\\n      \\\"check\\\": {\\n        \\\"type\\\": \\\"test\\\",\\n      "
    "  \\\"ref\\\": \\\"tests/test_feature.py::test_ac_1\\\"\\n      }\\n    }\\n  ],\\n  \\\"out_o"
    "f_scope\\\": [],\\n  \\\"risk\\\": []\\n}\\n```\\n\\n## L0 report\\n\\n```json\\n{\\n  \\\"lay"
    "er\\\": \\\"L0\\\",\\n  \\\"verdict\\\": \\\"pass\\\",\\n  \\\"findings\\\": [],\\n  \\\"escal"
    "ations\\\": [],\\n  \\\"risk_flags_added\\\": [],\\n  \\\"dependency_checks\\\": [],\\n  \\\"c"
    "ommands\\\": [\\n    {\\n      \\\"name\\\": \\\"setup\\\",\\n      \\\"command\\\": \\\"<comm"
    "and>\\\",\\n      \\\"exit_code\\\": 0,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\""
    "timed_out\\\": false\\n    },\\n    {\\n      \\\"name\\\": \\\"test\\\",\\n      \\\"command"
    "\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,\\n      \\\"output\\\": \\\"<output>\\"
    "\",\\n      \\\"timed_out\\\": false\\n    }\\n  ],\\n  \\\"preexisting_notes\\\": [],\\n  \\"
    "\"sentinel_results\\\": [\\n    {\\n      \\\"name\\\": \\\"assertion_removed\\\",\\n      \\"
    "\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\"
    "\"name\\\": \\\"credential_added\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdi"
    "ct\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"lint_suppression_added\\\",\\n"
    "      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\",\\n      \\\"detail"
    "\\\": \\\"no risk path touched\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"runner_exit_forg"
    "ery\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },"
    "\\n    {\\n      \\\"name\\\": \\\"skip_marker_added\\\",\\n      \\\"kind\\\": \\\"builtin\\"
    "\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    }\\n  ]\\n}\\n```\\n\\n## L1 report (red_reaso"
    "ns: how each contract test went red on base)\\n\\n```json\\n{\\n  \\\"layer\\\": \\\"L1\\\",\\"
    "n  \\\"verdict\\\": \\\"pass\\\",\\n  \\\"findings\\\": [],\\n  \\\"commands\\\": [\\n    {\\n"
    "      \\\"name\\\": \\\"red:tests/test_feature.py::test_ac_1\\\",\\n      \\\"command\\\": \\"
    "\"<command>\\\",\\n      \\\"exit_code\\\": 1,\\n      \\\"output\\\": \\\"<output>\\\",\\n   "
    "   \\\"timed_out\\\": false\\n    },\\n    {\\n      \\\"name\\\": \\\"green:tests/test_featur"
    "e.py::test_ac_1\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,"
    "\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    }\\n  ],\\n "
    " \\\"red_reasons\\\": {\\n    \\\"tests/test_feature.py::test_ac_1\\\": \\\"assertion\\\"\\n  "
    "}\\n}\\n```\\n\\n## Changed files\\n\\nEvery file this change touches, whether or not the diff"
    " below shows all of it:\\n\\nIn the delta since the last review (primary scope):\\n\\n```json"
    "\\n[\\n  {\\n    \\\"path\\\": \\\"impl.py\\\",\\n    \\\"status\\\": \\\"modified\\\",\\n    "
    "\\\"added\\\": 1,\\n    \\\"removed\\\": 1\\n  }\\n]\\n```\\n\\nIn the full diff (base...head)"
    ":\\n\\n```json\\n[\\n  {\\n    \\\"path\\\": \\\"impl.py\\\",\\n    \\\"status\\\": \\\"modifi"
    "ed\\\",\\n    \\\"added\\\": 1,\\n    \\\"removed\\\": 1\\n  },\\n  {\\n    \\\"path\\\": \\\""
    "tests/test_feature.py\\\",\\n    \\\"status\\\": \\\"added\\\",\\n    \\\"added\\\": 6,\\n    "
    "\\\"removed\\\": 0\\n  }\\n]\\n```\\n\\n\\n## Findings from earlier rounds (already recorded "
    "\\u2014 do not re-raise)\\n\\nThese were raised in an earlier round and are already recorded. "
    "Do not re-raise them as new findings; if the changes below changed the code they concern and t"
    "hey still stand, raise them again and say what changed. The implementer was told to fix each f"
    "inding's defect class, not just the named instance \\u2014 explicitly check the sibling sites "
    "of every finding below.\\n\\n- [minor] impl.py: the docstring is stale\\n\\n## Delta since the"
    " last review (primary scope)\\n\\nA new finding on a file outside this delta must carry `misse"
    "d_earlier`: why the earlier round missed it. Without that, the orchestrator drops the finding "
    "as out of scope.\\n\\n```diff\\ndiff --git a/impl.py b/impl.py\\nindex eca386f..284ae86 100644"
    "\\n--- a/impl.py\\n+++ b/impl.py\\n@@ -1,2 +1,2 @@\\n def answer():\\n-    return 42\\n+    re"
    "turn 42  # fix round 2\\n\\n```\\n\\n## Full diff (base...head, reference only)\\n\\n```diff\\"
    "ndiff --git a/impl.py b/impl.py\\nindex 8b2a1a2..284ae86 100644\\n--- a/impl.py\\n+++ b/impl.p"
    "y\\n@@ -1,2 +1,2 @@\\n def answer():\\n-    return 0\\n+    return 42  # fix round 2\\ndiff --"
    "git a/tests/test_feature.py b/tests/test_feature.py\\nnew file mode 100644\\nindex 0000000..09"
    "b6228\\n--- /dev/null\\n+++ b/tests/test_feature.py\\n@@ -0,0 +1,6 @@\\n+\\n+from impl import "
    "answer\\n+\\n+\\n+def test_ac_1():\\n+    assert answer() == 42\\n\\n```\\n\"\n },\n \"stale\""
    ": {\n  \"reviewer\": \"Review this change. Return only the verdict JSON your instructions defi"
    "ne.\\n\\n## Contract\\n\\n```json\\n{\\n  \\\"id\\\": \\\"T-1\\\",\\n  \\\"title\\\": \\\"Make"
    " answer() return 42 (T-1)\\\",\\n  \\\"acceptance\\\": [\\n    {\\n      \\\"id\\\": \\\"AC-1"
    "\\\",\\n      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\"check\\\": {\\n        \\"
    "\"type\\\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_feature.py::test_ac_1\\\"\\n  "
    "    }\\n    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"risk\\\": []\\n}\\n```\\n\\n## L0 r"
    "eport\\n\\n```json\\n{\\n  \\\"layer\\\": \\\"L0\\\",\\n  \\\"verdict\\\": \\\"pass\\\",\\n  "
    "\\\"findings\\\": [],\\n  \\\"escalations\\\": [],\\n  \\\"risk_flags_added\\\": [],\\n  \\\"d"
    "ependency_checks\\\": [],\\n  \\\"commands\\\": [\\n    {\\n      \\\"name\\\": \\\"setup\\\","
    "\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,\\n      \\\"output"
    "\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n    {\\n      \\\"name\\\""
    ": \\\"test\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,\\n  "
    "    \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    }\\n  ],\\n  \\\""
    "preexisting_notes\\\": [],\\n  \\\"sentinel_results\\\": [\\n    {\\n      \\\"name\\\": \\\"a"
    "ssertion_removed\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass"
    "\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"credential_added\\\",\\n      \\\"kind\\\": \\"
    "\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\"
    "\"lint_suppression_added\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": "
    "\\\"pass\\\",\\n      \\\"detail\\\": \\\"no risk path touched\\\"\\n    },\\n    {\\n      \\"
    "\"name\\\": \\\"runner_exit_forgery\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"ve"
    "rdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"skip_marker_added\\\",\\n  "
    "    \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    }\\n  ]\\n}\\n`"
    "``\\n\\n## L1 report (red_reasons: how each contract test went red on base)\\n\\n```json\\n{\\"
    "n  \\\"layer\\\": \\\"L1\\\",\\n  \\\"verdict\\\": \\\"pass\\\",\\n  \\\"findings\\\": [],\\n "
    " \\\"commands\\\": [\\n    {\\n      \\\"name\\\": \\\"red:tests/test_feature.py::test_ac_1\\"
    "\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 1,\\n      \\\"outp"
    "ut\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n    {\\n      \\\"name\\"
    "\": \\\"green:tests/test_feature.py::test_ac_1\\\",\\n      \\\"command\\\": \\\"<command>\\\""
    ",\\n      \\\"exit_code\\\": 0,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_ou"
    "t\\\": false\\n    }\\n  ],\\n  \\\"red_reasons\\\": {\\n    \\\"tests/test_feature.py::test_a"
    "c_1\\\": \\\"assertion\\\"\\n  }\\n}\\n```\\n\\n## Changed files\\n\\nEvery file this change t"
    "ouches, whether or not the diff below shows all of it:\\n\\nIn the delta since the last review"
    " (primary scope):\\n\\n```json\\n[\\n  {\\n    \\\"path\\\": \\\"impl.py\\\",\\n    \\\"status"
    "\\\": \\\"modified\\\",\\n    \\\"added\\\": 1,\\n    \\\"removed\\\": 1\\n  }\\n]\\n```\\n\\n"
    "In the full diff (base...head):\\n\\n```json\\n[\\n  {\\n    \\\"path\\\": \\\"impl.py\\\",\\n"
    "    \\\"status\\\": \\\"modified\\\",\\n    \\\"added\\\": 1,\\n    \\\"removed\\\": 1\\n  },"
    "\\n  {\\n    \\\"path\\\": \\\"tests/test_feature.py\\\",\\n    \\\"status\\\": \\\"added\\\","
    "\\n    \\\"added\\\": 6,\\n    \\\"removed\\\": 0\\n  }\\n]\\n```\\n\\n\\n## Findings from ear"
    "lier rounds (already recorded \\u2014 do not re-raise)\\n\\nThese were raised in an earlier ro"
    "und and are already recorded. Do not re-raise them as new findings; if the changes below chang"
    "ed the code they concern and they still stand, raise them again and say what changed. The impl"
    "ementer was told to fix each finding's defect class, not just the named instance \\u2014 expli"
    "citly check the sibling sites of every finding below.\\n\\n- (none stood in this run's earlier"
    " rounds)\\n\\n## Delta since the last review (primary scope)\\n\\nA new finding on a file outs"
    "ide this delta must carry `missed_earlier`: why the earlier round missed it. Without that, the"
    " orchestrator drops the finding as out of scope.\\n\\n```diff\\ndiff --git a/impl.py b/impl.py"
    "\\nindex 6ee6ad9..284ae86 100644\\n--- a/impl.py\\n+++ b/impl.py\\n@@ -1,2 +1,2 @@\\n def answ"
    "er():\\n-    return 42  # fix round\\n+    return 42  # fix round 2\\n\\n```\\n\\n## Full diff"
    " (base...head, reference only)\\n\\n```diff\\ndiff --git a/impl.py b/impl.py\\nindex 8b2a1a2.."
    "284ae86 100644\\n--- a/impl.py\\n+++ b/impl.py\\n@@ -1,2 +1,2 @@\\n def answer():\\n-    retur"
    "n 0\\n+    return 42  # fix round 2\\ndiff --git a/tests/test_feature.py b/tests/test_feature."
    "py\\nnew file mode 100644\\nindex 0000000..09b6228\\n--- /dev/null\\n+++ b/tests/test_feature."
    "py\\n@@ -0,0 +1,6 @@\\n+\\n+from impl import answer\\n+\\n+\\n+def test_ac_1():\\n+    assert "
    "answer() == 42\\n\\n```\\n\"\n },\n \"unreadable\": {\n  \"L2\": \"{\\n \\\"commands\\\": [],"
    "\\n \\\"declared\\\": null,\\n \\\"dropped\\\": [],\\n \\\"findings\\\": [\\n  {\\n   \\\"file"
    "\\\": null,\\n   \\\"id\\\": \\\"invalid_verdict_json\\\",\\n   \\\"line\\\": null,\\n   \\\"t"
    "ext\\\": \\\"reviewer 2: no valid verdict JSON in the reviewer output (Expecting value: line 1"
    " column 1 (char 0))\\\"\\n  }\\n ],\\n \\\"layer\\\": \\\"L2\\\",\\n \\\"no_progress\\\": fals"
    "e,\\n \\\"no_progress_reason\\\": null,\\n \\\"parse_error\\\": \\\"reviewer 2: no valid verdi"
    "ct JSON in the reviewer output (Expecting value: line 1 column 1 (char 0))\\\",\\n \\\"rerated"
    "\\\": [],\\n \\\"verdict\\\": \\\"fail\\\",\\n \\\"verifier_dropped\\\": [],\\n \\\"verifier_e"
    "rror\\\": null\\n}\",\n  \"fix\": \"# Task T-1: Make answer() return 42 (T-1)\\n\\nThe spec li"
    "ves in the repo at `docs/T-1.md` \\u2014 read it.\\n\\n## The validation contract (approved, f"
    "rozen)\\n\\n```json\\n{\\n  \\\"acceptance\\\": [\\n    {\\n      \\\"id\\\": \\\"AC-1\\\",\\n"
    "      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\"check\\\": {\\n        \\\"type\\"
    "\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_feature.py::test_ac_1\\\"\\n      }\\n"
    "    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"scope\\\": {\\n    \\\"paths\\\": [\\n     "
    " \\\"impl.py\\\",\\n      \\\"tests/test_feature.py\\\"\\n    ]\\n  }\\n}\\n```\\n\\n## How th"
    "is is judged\\n\\n- Every `test` check names a test by its exact node id. Write it there, red "
    "first: L1 runs it on the base commit with only your test files (it must fail) and on your bran"
    "ch (it must pass).\\n- L0 runs the project's commands on a clean clone; an L2 reviewer reads t"
    "he contract and the diff, never your account of it.\\n- You are on branch `factory/t-1-<run-id"
    ">` in this directory. Commit as you go if you like; the orchestrator commits whatever the work"
    "ing tree holds when you stop.\\n- Never push, never run `gh`, never touch protected paths.\\n-"
    " Setup has already run in this clone (`true`) \\u2014 the project's environment and dependenci"
    "es are ready; do not rebuild or reinstall them.\\n- Installs come from the lock: package insta"
    "lls and downloads are refused in this session, and web search is refused outright. If a tool o"
    "r package you need is missing, report that as a finding in your final report \\u2014 do not in"
    "stall, download or work around it.\\n- Commits in this clone are made as the configured factor"
    "y identity (`Software Factory <factory@localhost>`, the repo-local git config). Commit as that"
    " identity only \\u2014 never set or fake another author, committer, name or email.\\n- You may"
    " change ONLY the files `scope.paths` above names (plus this task's own contract test files, an"
    "d files the project declares generated). L0 FAILs any other changed file \\u2014 added, modifi"
    "ed, deleted, renamed or replaced \\u2014 and the same out-of-scope file in two rounds parks th"
    "e task on a human. A file you need that is outside the scope is a REQUEST, not an edit: call `"
    "request_scope(path, reason)` and stop; the owner widens the contract or declines.\\n\\nThis is"
    " attempt 2 of 3.\\n\\n## Findings to fix\\n\\n1. [L2 unreviewed] this round's review produced "
    "no verdict \\u2014 the change was not reviewed; do not assume it was accepted\\n2. [L2 reviewe"
    "r seat 2] unparseable verdict output; re-run ended: session completed (None)\\n\\nEach finding"
    " above names one instance of a defect class. Fix the class, not the instance: search the codeb"
    "ase for sibling sites with the same defect class and fix them in this round too. The next revi"
    "ew explicitly checks the siblings.\\n\\n## Progress log (read-only; what earlier attempts did "
    "and why they failed)\\n\\n### entry 1\\n\\n```json\\n{\\n  \\\"attempt\\\": 1,\\n  \\\"escalat"
    "ion\\\": null,\\n  \\\"outcome\\\": \\\"fail\\\",\\n  \\\"run_id\\\": \\\"<run-id>\\\"\\n}\\n`"
    "``\\n\",\n  \"reviewer\": \"Review this change. Return only the verdict JSON your instructions"
    " define.\\n\\n## Contract\\n\\n```json\\n{\\n  \\\"id\\\": \\\"T-1\\\",\\n  \\\"title\\\": \\"
    "\"Make answer() return 42 (T-1)\\\",\\n  \\\"acceptance\\\": [\\n    {\\n      \\\"id\\\": \\"
    "\"AC-1\\\",\\n      \\\"text\\\": \\\"answer() returns 42\\\",\\n      \\\"check\\\": {\\n    "
    "    \\\"type\\\": \\\"test\\\",\\n        \\\"ref\\\": \\\"tests/test_feature.py::test_ac_1\\"
    "\"\\n      }\\n    }\\n  ],\\n  \\\"out_of_scope\\\": [],\\n  \\\"risk\\\": []\\n}\\n```\\n\\n"
    "## L0 report\\n\\n```json\\n{\\n  \\\"layer\\\": \\\"L0\\\",\\n  \\\"verdict\\\": \\\"pass\\\""
    ",\\n  \\\"findings\\\": [],\\n  \\\"escalations\\\": [],\\n  \\\"risk_flags_added\\\": [],\\n "
    " \\\"dependency_checks\\\": [],\\n  \\\"commands\\\": [\\n    {\\n      \\\"name\\\": \\\"setu"
    "p\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,\\n      \\\"o"
    "utput\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n    {\\n      \\\"nam"
    "e\\\": \\\"test\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 0,"
    "\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    }\\n  ],\\n "
    " \\\"preexisting_notes\\\": [],\\n  \\\"sentinel_results\\\": [\\n    {\\n      \\\"name\\\": "
    "\\\"assertion_removed\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\"
    "\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"credential_added\\\",\\n      \\\"kind\\"
    "\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\"
    "\": \\\"lint_suppression_added\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict"
    "\\\": \\\"pass\\\",\\n      \\\"detail\\\": \\\"no risk path touched\\\"\\n    },\\n    {\\n  "
    "    \\\"name\\\": \\\"runner_exit_forgery\\\",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      "
    "\\\"verdict\\\": \\\"pass\\\"\\n    },\\n    {\\n      \\\"name\\\": \\\"skip_marker_added\\\""
    ",\\n      \\\"kind\\\": \\\"builtin\\\",\\n      \\\"verdict\\\": \\\"pass\\\"\\n    }\\n  ]\\"
    "n}\\n```\\n\\n## L1 report (red_reasons: how each contract test went red on base)\\n\\n```json"
    "\\n{\\n  \\\"layer\\\": \\\"L1\\\",\\n  \\\"verdict\\\": \\\"pass\\\",\\n  \\\"findings\\\": ["
    "],\\n  \\\"commands\\\": [\\n    {\\n      \\\"name\\\": \\\"red:tests/test_feature.py::test_a"
    "c_1\\\",\\n      \\\"command\\\": \\\"<command>\\\",\\n      \\\"exit_code\\\": 1,\\n      \\"
    "\"output\\\": \\\"<output>\\\",\\n      \\\"timed_out\\\": false\\n    },\\n    {\\n      \\\""
    "name\\\": \\\"green:tests/test_feature.py::test_ac_1\\\",\\n      \\\"command\\\": \\\"<comman"
    "d>\\\",\\n      \\\"exit_code\\\": 0,\\n      \\\"output\\\": \\\"<output>\\\",\\n      \\\"ti"
    "med_out\\\": false\\n    }\\n  ],\\n  \\\"red_reasons\\\": {\\n    \\\"tests/test_feature.py::"
    "test_ac_1\\\": \\\"assertion\\\"\\n  }\\n}\\n```\\n\\n## Changed files\\n\\nEvery file this ch"
    "ange touches, whether or not the diff below shows all of it:\\n\\n```json\\n[\\n  {\\n    \\\""
    "path\\\": \\\"impl.py\\\",\\n    \\\"status\\\": \\\"modified\\\",\\n    \\\"added\\\": 1,\\n "
    "   \\\"removed\\\": 1\\n  },\\n  {\\n    \\\"path\\\": \\\"tests/test_feature.py\\\",\\n    \\"
    "\"status\\\": \\\"added\\\",\\n    \\\"added\\\": 6,\\n    \\\"removed\\\": 0\\n  }\\n]\\n```"
    "\\n\\n\\n## Diff (base...head)\\n\\n```diff\\ndiff --git a/impl.py b/impl.py\\nindex 8b2a1a2.."
    "6ee6ad9 100644\\n--- a/impl.py\\n+++ b/impl.py\\n@@ -1,2 +1,2 @@\\n def answer():\\n-    retur"
    "n 0\\n+    return 42  # fix round\\ndiff --git a/tests/test_feature.py b/tests/test_feature.py"
    "\\nnew file mode 100644\\nindex 0000000..09b6228\\n--- /dev/null\\n+++ b/tests/test_feature.py"
    "\\n@@ -0,0 +1,6 @@\\n+\\n+from impl import answer\\n+\\n+\\n+def test_ac_1():\\n+    assert an"
    "swer() == 42\\n\\n```\\n\"\n }\n}\n"
)


def _recording_block(capture: str) -> str:
    """The recording as this file holds it: the capture's JSON (``indent=1``,
    sorted keys) as ``_MAIN_RECORDING_JSON = (...)`` — one text split into
    short string literals, each source line within the line-length limit,
    and never compressed: a compressed blob is a high-entropy literal, which
    ``tests/test_f58.py::test_ac_g`` and GitGuardian both refuse. Run
    ``python -c 'import json, sys, test_f138 as t; print(t._recording_block(
    json.load(open(sys.argv[1]))))' <capture>`` from ``tests/`` to rewrite
    the block after a re-recording."""
    text = json.dumps(capture, indent=1, sort_keys=True) + "\n"
    lines: list[str] = []
    chunk = ""
    for char in text:
        if len("    " + json.dumps(chunk + char)) > 100:
            lines.append("    " + json.dumps(chunk))
            chunk = ""
        chunk += char
    lines.append("    " + json.dumps(chunk))
    assert "".join(json.loads(line.strip()) for line in lines) == text
    return "_MAIN_RECORDING_JSON = (\n" + "\n".join(lines) + "\n)\n"


def _recording() -> dict:
    assert len(_MAIN_RECORDING_JSON) > 1000, "no recording: capture the scenarios on the base"
    return json.loads(_MAIN_RECORDING_JSON)


def _first_difference(got, want) -> str:
    """Where two captures part: the key or index, and the characters."""
    if isinstance(got, dict) and isinstance(want, dict):
        for key in sorted(set(got) | set(want)):
            if got.get(key) != want.get(key):
                return f"{key}: " + _first_difference(got.get(key), want.get(key))
    if isinstance(got, list) and isinstance(want, list):
        for index, (one, other) in enumerate(zip(got, want)):
            if one != other:
                return f"[{index}]: " + _first_difference(one, other)
        return f"lists of {len(got)} and {len(want)}"
    if isinstance(got, str) and isinstance(want, str):
        at = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b),
                   min(len(got), len(want)))
        return (f"strings part at {got[max(0, at - 80):at]!r} / "
                f"{want[max(0, at - 80):at]!r}")
    return f"{got!r:.200} is not {want!r:.200}"


# ------------------------------------------------------------------------ AC-2 --


def _session(text, status="completed", reason=None):
    return SessionRecord(
        seat="reviewer", status=status, reason=reason, num_turns=1, session_id="sid",
        model="stub-model", tokens={"input_tokens": 60, "output_tokens": 10}, result=text)


def _keep(reports, sessions, secrets=()):
    from factory.l2 import unreadable_keep

    return unreadable_keep(reports, sessions, secrets)


def _ac_2_the_shared_function():
    """(a) each unreadable seat's raw reply and (b) the parsed seats'
    findings, per seat, unmerged, each with its own severity and naming its
    seat; nothing when every seat parsed."""
    second = _finding("an unused import", id="R-2", severity="note", line=1)
    one = _verdict(_finding(**STALE_FINDING), second, declared="pass")
    parsed = parse_verdict(one)
    invalid = parse_verdict("this is not a verdict")
    assert parsed.parse_error is None and invalid.parse_error is not None
    assert _keep([parsed], [_session(one)]) is None
    assert _keep([], []) is None
    assert _keep([parsed, parsed], [_session(one), _session(one)]) is None

    other = {"seat": 1, "id": "R-2", "axis": "spec", "severity": "note",
             "file": "impl.py", "line": 1, "text": "an unused import"}
    assert _keep([parsed, invalid], [_session(one), _session("the raw reply")]) == {
        "findings": [dict(STALE_FINDING, seat=1), other],
        "replies": [{"seat": 2, "text": "the raw reply"}]}

    # Unmerged: two seats reporting one finding keep two entries, each with
    # the severity its own seat gave it.
    harsh = parse_verdict(_verdict(dict(STALE_FINDING, severity="major"), declared="pass"))
    soft = parse_verdict(STALE_VERDICT)
    both = _keep([harsh, soft, invalid], [_session(one), _session(one), _session("x")])
    assert [(f["seat"], f["severity"], f["id"]) for f in both["findings"]] == [
        (1, "major", "R-1"), (2, "minor", "R-1")]
    assert both["replies"] == [{"seat": 3, "text": "x"}]

    # A seat's number is its place in the fan-out, whatever parsed around it.
    assert _keep([invalid, parsed], [_session("a lead"), _session(one)]) == {
        "findings": [dict(STALE_FINDING, seat=2), dict(other, seat=2)],
        "replies": [{"seat": 1, "text": "a lead"}]}
    # Two unreadable seats: a reply each, in seat order.
    both_bad = _keep([invalid, invalid, parsed],
                     [_session("first"), _session("second"), _session(one)])
    assert both_bad["replies"] == [{"seat": 1, "text": "first"}, {"seat": 2, "text": "second"}]
    assert both_bad["findings"] == [dict(STALE_FINDING, seat=3), dict(other, seat=3)]


def _ac_2_the_cut():
    """Scrubbed, then bounded once: at most 32,000 characters whole; longer,
    the first 16,000 and the last 16,000 with the marker line between them."""
    from factory.l2 import UNREADABLE_HALF, UNREADABLE_WHOLE

    invalid = parse_verdict("no verdict here")

    def kept(text, secrets=()):
        return _keep([invalid], [_session(text)], secrets)["replies"][0]["text"]

    assert (UNREADABLE_WHOLE, UNREADABLE_HALF) == (32_000, 16_000)
    for length in (1, 31_999, 32_000):  # at most 32,000: kept whole
        text = "ab" * (length // 2) + "a" * (length % 2)
        assert kept(text) == text
    marks = "\n[... {} characters cut ...]\n"
    for length in (32_001, 32_035, 99_999):  # longer: first and last 16,000, N = len - 32,000
        text = "".join(chr(0x4E00 + (index * 7919) % 20000) for index in range(length))
        assert kept(text) == (text[:16_000] + marks.format(length - 32_000) + text[-16_000:])


def _ac_2_scrubbed_before_the_cut():
    """The reply is scrubbed of the run's egress secrets first, then bounded:
    a secret straddling the 16,000 boundary leaves no fragment in either half."""
    from factory.egress import scrub_session_text

    invalid = parse_verdict("no verdict here")
    token = fake_token("f138-boundary")
    key = fake_aws_key("f138-boundary")

    short = "leak " + token + " and \x1b[2J a screen clear"
    leaky = parse_verdict(_verdict(dict(STALE_FINDING, text="calls " + token), declared="pass"))
    keep = _keep([invalid, leaky], [_session(short), _session("x")], (token,))
    assert keep["replies"] == [{"seat": 1, "text": scrub_session_text(short, (token,))}]
    assert keep["findings"] == [dict(STALE_FINDING, seat=2, text="calls [redacted]")]
    assert token not in json.dumps(keep) and "\x1b" not in json.dumps(keep)

    # A literal the run knows; a credential shape only the patterns know (which
    # need it delimited: a key glued to other word characters is no key).
    for secret, secrets, pad in ((token, (token,), ""), (key, (), " ")):
        straddle = "x" * 15_980 + pad + secret + pad + "y" * 16_100
        text = _keep([invalid], [_session(straddle)], secrets)["replies"][0]["text"]
        scrubbed = scrub_session_text(straddle, secrets)
        assert len(scrubbed) > 32_000 and secret not in scrubbed
        assert text == (scrubbed[:16_000]
                        + f"\n[... {len(scrubbed) - 32_000} characters cut ...]\n"
                        + scrubbed[-16_000:])
        middle = len(secret) // 2
        for fragment in (secret, secret[:12], secret[-12:],
                        secret[middle:middle + 8]):
            assert fragment not in text, "a fragment of the secret survived the cut"
        assert text.index("[redacted]") < 16_000  # it sat in the kept head


def _ac_2_a_seat_with_no_text():
    """A seat that produced no text — crashed, empty, blank — keeps no entry
    and raises nothing."""
    parsed = parse_verdict(STALE_VERDICT)
    crashed = parse_verdict(None)
    assert crashed.parse_error is not None
    dead = SessionRecord(seat="reviewer", status="failed", reason="error_during_execution")
    for session in (dead, _session(None), _session(""), _session("  \n\t"), _session({"n": 1})):
        assert _keep([parsed, crashed], [_session(STALE_VERDICT), session]) == {
            "findings": [dict(STALE_FINDING, seat=1)], "replies": []}, session
    # Nothing to keep at all stores nothing.
    for session in (dead, _session(""), None):
        assert _keep([crashed], [session]) is None, session
    # A quota stop leaves the reports short of the sessions: nothing raises.
    assert _keep([], [_session("x")]) is None
    assert _keep([crashed, parsed], [_session("x")])["replies"] == [{"seat": 1, "text": "x"}]


def test_ac_2(tmp_path: Path):
    """AC-2: a round whose seat is still unreadable after its repair turn
    stores the invalid union it stores today, and beside it the unreadable
    seat's kept reply and the parsed seats' findings per seat, unmerged."""
    if _RECORD:
        env, seats, result = _unreadable_run(tmp_path)
        assert result.outcome == "pr_opened", result
        _record("unreadable", _capture_unreadable(env, seats))
        return
    _ac_2_the_shared_function()
    _ac_2_the_cut()
    _ac_2_scrubbed_before_the_cut()
    _ac_2_a_seat_with_no_text()
    _ac_2_the_round_review(*_unreadable_run(tmp_path / "round"))


def _ac_2_the_round_review(env, seats, result) -> None:
    assert result.outcome == "pr_opened", result
    assert [a["outcome"] for a in env.task()["attempts"]] == ["fail", "pass"]
    # The repair turn ran, fell back, and the re-run ran: four reviewer calls.
    assert len([1 for s, _, kw in seats.calls if s == "reviewer" and kw.get("resume")]) == 1
    assert seats.seats_between(1, 2)[:4] == ["reviewer"] * 4
    assert "verifier" not in seats.seats_between(1, 2)  # the kept findings were never voted on
    l2 = env.report(1)["L2"]
    # The union: exactly today's invalid fail — its verdict, its parse_error
    # naming the seat, its sole finding — and nothing else of it changed.
    assert l2["verdict"] == "fail"
    assert l2["parse_error"].startswith("reviewer 2: no valid verdict JSON"), l2["parse_error"]
    assert [f["id"] for f in l2["findings"]] == ["invalid_verdict_json"]
    assert {key: value for key, value in l2.items() if key != "unreviewed"} == json.loads(
        _recording()["unreadable"]["L2"])
    # Beside the union: the seat's ORIGINAL reply — not the repair turn's,
    # not the re-run's — and seat 1's findings, each naming its seat.
    assert l2["unreviewed"] == THE_KEEP
    stored = json.dumps(env.report(1))
    assert "REPAIR-TURN" not in stored and "RE-RUN" not in stored
    # Unverified is never a finding: not the verdict, not the attempt's own
    # findings, not the log's, not the PR body's.
    assert "REGRESSION" not in json.dumps(env.task()["attempts"][0])
    assert "REGRESSION" not in json.dumps(env.log().entries())
    assert "REGRESSION" not in env.prs[0].body and HEADING2 not in env.prs[0].body
    # Round 2's review parsed: it stores neither.
    assert "unreviewed" not in env.report(2)["L2"]


def _spy(target: str, seen: list):
    """A stand-in for the function a dotted name binds: it records the
    secrets it is handed and answers with the real function — so a test
    sees that THIS path called the name, with what."""
    parent, _, name = target.rpartition(".")
    real = getattr(import_module(parent), name)

    def wrapper(reports, sessions, secrets=()):
        seen.append(tuple(secrets))
        return real(reports, sessions, secrets)

    return wrapper


def test_ac_2_the_scrub_takes_the_run_secrets(tmp_path, monkeypatch):
    """AC-2 through the round: the reply is scrubbed of THE RUN's egress
    secrets — the seat token the run minted, planted here as F-43 plants it
    — because the round hands the shared function that run's secrets."""
    token = fake_token("f138-round")
    monkeypatch.setattr("factory.provider._keychain_token",
                        lambda service: token if service == "factory-zai" else None)
    seen: list = []
    monkeypatch.setattr("factory.pipeline.reviewrun.unreadable_keep",
                        _spy("factory.pipeline.reviewrun.unreadable_keep", seen))
    reply = "the env holds " + token + "\n" + REGRESSION_REPLY
    env, seats, result = _unreadable_run(tmp_path, reply=reply)
    assert result.outcome == "pr_opened", result
    assert token in reply  # the path was exercised, not skipped
    stored = env.report(1)
    assert token not in json.dumps(stored)
    assert stored["L2"]["unreviewed"]["replies"] == [
        {"seat": 2, "text": reply.replace(token, "[redacted]")}]
    assert token not in seats.prompts("implementer")[1]
    assert all(token not in prompt for prompt in seats.prompts("reviewer"))
    # Each review of the run called the function, each with the run's secrets.
    assert seen and all(token in secrets for secrets in seen)


def test_ac_2_the_escalation_pr_never_carries_it(tmp_path: Path):
    """Unverified is never a finding on the one path that publishes about an
    unreadable round itself: when the attempt budget is spent on that round
    the work is kept as a draft escalation PR. Its body links the stored
    report and carries none of the kept reply."""
    env = Env(tmp_path, tasks=[_task(budget=ONE_ATTEMPT)])
    seats = Seats(seat1=(STALE_VERDICT,), seat2=(REGRESSION_REPLY,),
                  repair=(REPAIR_REPLY,), rerun=(RERUN_REPLY,))
    result = env.run(seats)
    assert result.outcome == "needs_human", result
    assert result.escalation == "attempts_exhausted", result
    assert env.report(1)["L2"]["unreviewed"] == THE_KEEP
    (pr,) = env.prs
    assert pr.draft is True
    assert "REGRESSION" not in pr.body and HEADING2 not in pr.body
    assert "REGRESSION" not in json.dumps(env.task()["attempts"])


def test_ac_2_the_final_review_keeps_it_too(tmp_path, monkeypatch):
    """AC-2 on the F-41 final review: round 2's delta review parsed and the
    final review's seat 2 did not. The authoritative L2 keeps both items
    (the reply scrubbed of the run's secrets) and the delta review beside it
    is untouched; the repeat round is told."""
    token = fake_token("f138-final")
    monkeypatch.setattr("factory.provider._keychain_token",
                        lambda service: token if service == "factory-zai" else None)
    reply = "the env holds " + token + "\n" + REGRESSION_REPLY
    kept = reply.replace(token, "[redacted]")
    env = Env(tmp_path)
    failed = _verdict(STALE_FINDING, declared="fail")
    seats = Seats(seat1=(failed, _verdict()), seat2=(failed, _verdict()),
                  repair=(REPAIR_REPLY,), rerun=(RERUN_REPLY,),
                  final=(STALE_VERDICT, reply))
    result = env.run(seats)
    assert result.outcome == "pr_opened", result
    assert [a["outcome"] for a in env.task()["attempts"]] == ["fail", "fail", "pass"]
    report = env.report(2)
    assert token not in json.dumps(report)
    assert report["L2-delta"]["verdict"] == "pass" and "unreviewed" not in report["L2-delta"]
    assert report["L2"]["verdict"] == "fail"
    assert report["L2"]["parse_error"].startswith("reviewer 2: no valid verdict JSON")
    assert report["L2"]["unreviewed"] == {
        "findings": THE_KEEP["findings"], "replies": [{"seat": 2, "text": kept}]}
    # AC-3 on that round too: its fix list and the repeat's reviewer prompts.
    fix = seats.prompts("implementer")[2]
    assert UNREADABLE_NOTE in fix and HEADING2 + "\n" + kept in fix
    assert "[L2 reviewer 1 R-1] the docstring is stale (impl.py:2)" in fix
    repeats = seats.prompts("reviewer")[-2:]
    assert len(repeats) == 2
    section = REVIEW_SECTION.replace(REGRESSION_REPLY, kept)
    for prompt in repeats:
        text = _normalise(prompt)
        assert section in text, _first_difference(text, section)
        assert "## Delta since the last review" not in text
    assert "unreviewed" not in env.report(3)["L2"]  # the repeat parsed: neither
    assert token not in fix and all(token not in prompt for prompt in repeats)


def test_ac_2_the_accept_review_keeps_it_too(tmp_path: Path):
    """AC-2 on the owner's accept round (`factory recover --accept`): the
    review fails as today and its stored L2 keeps both items, through the
    one shared function the round review uses."""
    from factory import l2
    from factory.pipeline import acceptrecovery, reviewrun

    # One shared function serves both review paths: each binds the same one.
    assert reviewrun.unreadable_keep is acceptrecovery.unreadable_keep is l2.unreadable_keep
    report = _accept_run(tmp_path, _accept_seats())
    if _RECORD:
        _record("accept", {"L2": _dumps(report["L2"])})
        return
    stored = report["L2"]
    assert stored["verdict"] == "fail"
    assert stored["parse_error"].startswith("reviewer 2: no valid verdict JSON"), stored[
        "parse_error"]
    assert [f["id"] for f in stored["findings"]] == ["invalid_verdict_json"]
    assert {key: value for key, value in stored.items() if key != "unreviewed"} == json.loads(
        _recording()["accept"]["L2"])
    assert stored["unreviewed"] == THE_KEEP


def test_ac_2_the_accept_review_scrubs_the_run_secrets(tmp_path, monkeypatch):
    """The accept path calls the same function and hands it that round's
    own secrets."""
    token = fake_token("f138-accept")
    monkeypatch.setattr("factory.provider._keychain_token",
                        lambda service: token if service == "factory-zai" else None)
    seen: list = []
    monkeypatch.setattr("factory.pipeline.acceptrecovery.unreadable_keep",
                        _spy("factory.pipeline.acceptrecovery.unreadable_keep", seen))
    reply = "the env holds " + token + "\n" + REGRESSION_REPLY
    l2 = _accept_run(tmp_path, _accept_seats(reply))["L2"]
    assert token not in json.dumps(l2)
    assert l2["unreviewed"]["replies"] == [
        {"seat": 2, "text": reply.replace(token, "[redacted]")}]
    assert len(seen) == 1 and token in seen[0]


# ------------------------------------------------------------------------ AC-3 --

DIFF_MARK = "\n## Diff (base...head)"
DELTA_MARK = "\n## Delta since the last review (primary scope)"
REVIEW_SECTION = (
    "\n## The review before this one produced no verdict\n"
    "\n"
    "In the round before this one a reviewer seat's reply could not be read, so that "
    "round's review produced no verdict and nothing any seat reported in it was voted on. "
    "Each item below was handed to the implementer.\n"
    "\n"
    "Findings the seats whose verdicts did parse reported in that round. Check them like "
    "the findings from earlier rounds: do not re-raise them as new findings; if they still "
    "stand, raise them again and say what changed.\n"
    "\n"
    "- reviewer 1 [minor] impl.py:2: the docstring is stale\n"
    "\n"
    + HEADING2 + "\n" + REGRESSION_REPLY
)


def test_ac_3(tmp_path: Path):
    """AC-3: after a round whose review produced no verdict because a seat's
    reply was unreadable, the next round's fix list keeps the
    ``[L2 unreviewed]`` note and gains the readable seats' findings as
    findings and each kept reply under the unverified heading; each reviewer
    seat's prompt carries the same two items. After a round in which every
    seat parsed, the prompts and the stored reports are main's, byte for
    byte."""
    captured = _capture_all_parsed(tmp_path / "all-parsed")
    if _RECORD:
        _record("all_parsed", captured)
    else:
        main = _recording()["all_parsed"]
        assert captured == main, _first_difference(captured, main)
        _ac_3_nothing_of_the_keep(captured)
    if _RECORD:
        return  # the unreadable capture is recorded by test_ac_2
    env, seats, result = _unreadable_run(tmp_path / "unreadable")
    assert result.outcome == "pr_opened", result
    _ac_3_the_fix_list_gains_the_two_items(seats)
    _ac_3_each_reviewer_prompt_carries_them(seats)


def _ac_3_nothing_of_the_keep(captured: dict) -> None:
    """An all-parsed run stores neither item and carries no heading."""
    for l2 in captured["L2"]:
        assert "unreviewed" not in json.loads(l2)
    for prompt in captured["implementer"] + captured["reviewer"]:
        assert "unverified:" not in prompt
        assert "## The review before this one" not in prompt
        assert "[L2 unreviewed]" not in prompt  # its rounds were all reviewed


def _ac_3_the_fix_list_gains_the_two_items(seats) -> None:
    main = _recording()["unreadable"]
    fix, _review, _seats = _round_two_prompts(seats)
    head, main_section, tail = _split_fix(main["fix"])
    new_head, new_section, new_tail = _split_fix(_normalise(fix))
    # With no other change: everything outside the fix section is main's,
    # and the section is main's lines with the two items after them.
    assert (new_head, new_tail) == (head, tail), _first_difference(new_head, head)
    lines = main_section.strip("\n").split("\n")
    assert lines == ["1. " + UNREADABLE_NOTE, lines[1]] and "[L2 reviewer seat 2] " in lines[1]
    gain = (f"\n{len(lines) + 1}. [L2 reviewer 1 R-1] the docstring is stale (impl.py:2)\n"
            f"{len(lines) + 2}. {HEADING2}\n" + REGRESSION_REPLY)
    assert new_section == main_section + gain, _first_difference(new_section, main_section + gain)
    # Nothing of the repair turn's or the re-run's reply.
    assert "REPAIR-TURN" not in fix and "RE-RUN" not in fix


def _ac_3_each_reviewer_prompt_carries_them(seats) -> None:
    main = _recording()["unreadable"]["reviewer"]
    fix, review, seats_given = _round_two_prompts(seats)
    assert seats_given == 2  # both reviewer seats of round 2
    text = _normalise(review)
    at = main.index(DIFF_MARK)
    # Beside the carried findings and nothing else changed: main's prompt
    # with the one section inserted before the diff.
    # (one blank line between the section and the diff heading)
    wanted = main[:at] + REVIEW_SECTION + "\n" + main[at:]
    assert text == wanted, _first_difference(text, wanted)
    assert fix.count(HEADING2) == 1 and text.count(HEADING2) == 1


def test_ac_3_beside_carried_findings(tmp_path: Path):
    """AC-3 where the next round is itself a fix round with carried
    findings: its fix list keeps the note, the last valid review's finding
    and everything else, and gains the two items; its reviewer prompts
    carry them beside the carried list — and change nothing else."""
    env, seats, result = _carried_run(tmp_path)
    assert result.outcome == "pr_opened", result
    assert [a["outcome"] for a in env.task()["attempts"]] == ["fail", "fail", "pass"]
    if _RECORD:
        _record("carried", _capture_carried(seats))
        return
    main = _recording()["carried"]
    head, main_section, tail = _split_fix(main["fix"])
    new_head, new_section, new_tail = _split_fix(_normalise(seats.prompts("implementer")[2]))
    assert (new_head, new_tail) == (head, tail), _first_difference(new_head, head)
    lines = main_section.strip("\n").split("\n")
    assert lines[0] == "1. " + UNREADABLE_NOTE and "[L2 reviewer seat 2] " in lines[1]
    assert lines[2:] == ["3. [L2 U-1] the docstring is stale (impl.py:2)"]  # the last valid review
    gain = (f"\n{len(lines) + 1}. [L2 reviewer 1 R-1] the docstring is stale (impl.py:2)\n"
            f"{len(lines) + 2}. {HEADING2}\n" + REGRESSION_REPLY)
    assert new_section == main_section + gain, _first_difference(new_section, main_section + gain)
    # The reviewer prompt: main's, with the one section after the carried list.
    main_text = main["reviewer"]
    assert "- [minor] impl.py: the docstring is stale" in main_text  # the carried list
    at = main_text.index(DELTA_MARK)
    wanted = main_text[:at] + REVIEW_SECTION + "\n" + main_text[at:]
    text = _normalise(_round_prompt(seats, 3))
    assert text == wanted, _first_difference(text, wanted)
    assert text.count(HEADING2) == 1


def test_ac_3_a_reviewed_round_leaves_nothing_for_the_round_after(tmp_path, monkeypatch):
    """AC-3's last sentence across rounds. After the unreadable round, a
    round whose seats all parsed leaves its own next round — here the CI
    fix round — the prompts it has today: nothing of the older keep
    lingers in a reviewer prompt or a fix list."""
    from _support.f75 import CI, Actions, Env75
    from _support.f78 import FAILED_RUN, GREEN, LOG_TAIL, PENDING, RED, seams

    env = Env75(tmp_path)
    seams(monkeypatch, env, Actions(failed_default=[FAILED_RUN], logs={101: LOG_TAIL}))
    seats = Seats(seat1=(STALE_VERDICT, _verdict(), _verdict()),
                  seat2=(REGRESSION_REPLY, _verdict(), _verdict()),
                  repair=(REPAIR_REPLY,), rerun=(RERUN_REPLY,))
    # CI: red on the first head (red again after the one re-run), green on
    # the fix round's head.
    result = env.run(seats, ci_state=CI(default=[RED, PENDING, RED, GREEN]))
    assert result.outcome == "pr_opened", result
    assert [a["outcome"] for a in env.task()["attempts"]] == ["fail", "pass", "pass"]
    assert len(seats.prompts("implementer")) == 3  # exactly one fix round
    prompt = _round_prompt(seats, 3)
    if _RECORD:
        _record("stale", {"reviewer": _normalise(prompt)})
        return
    # Round 2, the round after the unreadable one, carried both items...
    assert HEADING2 + "\n" + REGRESSION_REPLY in _round_prompt(seats, 2)
    assert HEADING2 + "\n" + REGRESSION_REPLY in seats.prompts("implementer")[1]
    # ...and the round after THAT, whose seats all parsed, carries nothing.
    assert _normalise(prompt) == _recording()["stale"]["reviewer"], _first_difference(
        _normalise(prompt), _recording()["stale"]["reviewer"])
    assert "unverified:" not in prompt and "## The review before this one" not in prompt
    assert "unverified:" not in seats.prompts("implementer")[2]
    assert all("unverified:" not in text for text in _every_prompt_of(seats, 3))
    assert "unreviewed" not in _report(env, 3)["L2"]


def test_ac_3_nothing_carries_past_a_round_that_ran_no_review(tmp_path: Path):
    """AC-3's last sentence, the other way round: the two items belong to
    the round after the unreadable one. A round that ran no review (here L1
    failed) hands its own next round a fix list without them, and that
    round's reviewer prompts carry none either — the two lists stay about
    the same findings."""
    env = Env(tmp_path)
    seats = Seats(impls=(Scripted.MOVING[0], "def answer():\n    return 43\n",
                         Scripted.MOVING[2]),
                  seat1=(STALE_VERDICT, _verdict()), seat2=(REGRESSION_REPLY, _verdict()),
                  repair=(REPAIR_REPLY,), rerun=(RERUN_REPLY,))
    result = env.run(seats)
    assert result.outcome == "pr_opened", result
    assert [a["outcome"] for a in env.task()["attempts"]] == ["fail", "fail", "pass"]
    assert env.report(2)["L2"] is None  # round 2 never reached a review
    # The round after the unreadable one was told (it ran no review)...
    assert HEADING2 + "\n" + REGRESSION_REPLY in seats.prompts("implementer")[1]
    # ...and the round after THAT tells its own next round nothing of it.
    # round nothing of it.
    assert "unverified:" not in seats.prompts("implementer")[2]
    assert all("unverified:" not in text for text in _every_prompt_of(seats, 3))


def test_ac_3_a_bounded_reply_is_forwarded_as_kept(tmp_path: Path):
    """AC-2 bounds the reply once; AC-3 forwards that one text — the second
    round's prompts hold it whole, with one marker, never cut again."""
    reply = "x" * 15_000 + REGRESSION_REPLY + "y" * 20_000
    bounded = (reply[:16_000] + f"\n[... {len(reply) - 32_000} characters cut ...]\n"
               + reply[-16_000:])
    env, seats, result = _unreadable_run(tmp_path, reply=reply)
    assert result.outcome == "pr_opened", result
    assert env.report(1)["L2"]["unreviewed"]["replies"] == [{"seat": 2, "text": bounded}]
    fix, review, _count = _round_two_prompts(seats)
    assert HEADING2 + "\n" + bounded + "\n\nEach finding above" in fix
    assert HEADING2 + "\n" + bounded + "\n\n## Diff (base...head)" in review
    for prompt in (fix, review):
        assert prompt.count("characters cut ...]") == 1 and REGRESSION_REPLY in prompt
    for seat in ("implementer", "reviewer"):
        assert all(p.count("characters cut ...]") <= 1 for p in seats.prompts(seat))


def test_ac_3_a_reviewed_round_gains_nothing(tmp_path: Path):
    """AC-3's last sentence at the round level: after a round in which every
    seat parsed (it failed on a finding), the next round's fix list carries
    that finding as today and neither item nor heading appears anywhere."""
    env = Env(tmp_path)
    failed = _verdict(STALE_FINDING, declared="fail")
    seats = Seats(seat1=(failed, _verdict()), seat2=(failed, _verdict()))
    assert env.run(seats).outcome == "pr_opened"
    fix = seats.prompts("implementer")[1]
    assert "1. [L2 U-1] the docstring is stale (impl.py:2)" in fix
    assert "unverified:" not in fix and "## The review before this one" not in fix
    assert "unreviewed" not in env.report(1)["L2"]
    assert all("unverified:" not in p and "## The review before this one" not in p
               for p in seats.prompts("reviewer"))


# ------------------------------------------------------------------------ AC-4 --

BT_VERDICT = json.dumps({
    "verdict": "fail", "findings": [{
        "id": "R-1", "axis": "spec", "severity": "major", "file": "impl.py", "line": 2,
        "text": "the retry path drops the fence: the prompt opens " + BT + "python and "
                "the docs close it with " + BT + " — answer() returns 43 here"}]}, indent=2)
BT_FINDING = json.loads(BT_VERDICT)["findings"][0]["text"]


def test_ac_4(tmp_path: Path):
    """AC-4: the wo19f shape end to end, both halves."""
    _ac_4_the_unreadable_half(tmp_path / "unreadable")
    _ac_4_the_fenced_half(tmp_path / "fenced")


def _ac_4_the_unreadable_half(tmp_path: Path) -> None:
    env, seats, result = _unreadable_run(tmp_path)
    assert result.outcome == "pr_opened", result
    # The round fails.
    assert env.task()["attempts"][0]["outcome"] == "fail"
    l2 = env.report(1)["L2"]
    assert l2["verdict"] == "fail" and l2["parse_error"].startswith("reviewer 2:")
    # Its stored report holds seat 2's raw reply and seat 1's findings.
    assert l2["unreviewed"] == THE_KEEP
    # The second round's implementer prompt and both reviewer prompts
    # contain seat 2's text under the unverified heading.
    fix, review, seats_given = _round_two_prompts(seats)
    assert seats_given == 2
    for prompt in (fix, review):
        assert HEADING2 + "\n" + REGRESSION_REPLY + "\n" in prompt


def _ac_4_the_fenced_half(tmp_path: Path) -> None:
    env = Env(tmp_path)
    seats = Seats(seat2=("```json\n" + BT_VERDICT + "\n```", _verdict()))
    result = env.run(seats)
    assert result.outcome == "pr_opened", result
    assert [a["outcome"] for a in env.task()["attempts"]] == ["fail", "pass"]
    # The reply is read: the round fails on seat 2's major finding.
    l2 = env.report(1)["L2"]
    assert l2["parse_error"] is None and l2["verdict"] == "fail"
    assert [(f["id"], f["severity"], f["reported_by"]) for f in l2["findings"]] == [
        ("U-1", "major", [2])]
    assert "unreviewed" not in l2
    assert seats.count("verifier") >= 1  # the finding was voted on
    # That finding reaches the second round's fix list as a finding, not as
    # unverified text.
    fix, _review, _count = _round_two_prompts(seats)
    assert f"1. [L2 U-1] {BT_FINDING} (impl.py:2)" in fix
    assert "unverified:" not in fix and "## The review before this one" not in fix
    assert all("unverified:" not in p for p in seats.prompts("reviewer"))
