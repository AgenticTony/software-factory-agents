"""F-118 test support: attempt fixtures, a wall-clock-abort query fake,
a contract-review seat that drives the failure record, and CLI-line
drivers.

The F-38/F-72/F-80 split holds: git, the clone manager, the queue, the
gates, the push seams and the stores are real; only the model seats and
the SDK stream are scripted. No JobFinderOS content here — shapes only.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from claude_agent_sdk import AssistantMessage

from factory.session import SessionRecord

__all__ = [
    "FAILING_ATTEMPT_AGE",
    "FailingReviewSeat",
    "aborting_query",
    "attempt_fixture",
    "cli_loop_line",
    "cli_run_line",
    "message",
    "write_queue_pair",
]


# An ``ended`` stamp old enough that a pre-F-118 attempt is unambiguous
# in week-window renders.
FAILING_ATTEMPT_AGE = "2026-11-01T10:00:00+01:00"


def attempt_fixture(outcome: str = "fail", **extra) -> dict:
    """One schema-valid attempt dict, F-118 fields included only when
    handed (the pre-F-118 shape is the default — the renderers must say
    "not recorded", never blank)."""
    attempt = {
        "run_id": "20260101T000000Z-f11800",
        "slice_id": "",
        "started": FAILING_ATTEMPT_AGE,
        "ended": "2026-11-01T10:20:00+01:00",
        "outcome": outcome,
        "rounds": 1,
        "turns": 3,
        "prompt_versions": {},
        "skills": [],
    }
    attempt.update({k: v for k, v in extra.items() if v is not None})
    return attempt


def write_queue_pair(path: Path, tasks: list) -> Path:
    """A queue file plus the minimal approved-profile-free pair the
    renderers load (the f117 shape — display-only, no ledger needed)."""
    import yaml

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"version": 1, "project": "fixture", "tasks": tasks},
        indent=2) + "\n")
    profile = {
        "name": "fixture",
        "providers_allowed": ["anthropic"],
        "repo": {"path": str(path.parent / "proj"), "default_branch": "main",
                 "remote": str(path.parent / "remote.git"),
                 "merge_method": "squash"},
        "commands": {"setup": "true", "test": "true"},
        "paths": {"risk": {}, "protected": [".factory/**"]},
        "dependency_manifests": ["pyproject.toml"],
        "deploy": {"mechanism": "none", "auto_on_merge": False},
        "live_checks": {},
        "docs_allowlist": [],
    }
    (path.parent / "project.yaml").write_text(yaml.safe_dump(profile))
    return path


def message(model: str = "glm-5.3", usage: dict | None = None,
            message_id: str = "msg_1") -> AssistantMessage:
    """One AssistantMessage carrying the per-response usage the SDK
    exposes on the stream (the AC-4 source)."""
    return AssistantMessage(
        content=[], model=model, usage=usage, message_id=message_id)


def aborting_query(messages: list, hang_sec: float = 0.5):
    """A ``query_fn`` fake whose stream yields ``messages`` then goes
    quiet: with a small ``timeout_min`` the wall clock fires mid-stream,
    after the messages were observed (the abort-with-usage shape). An
    async generator function, like the SDK's ``query`` (a bare ``async
    def`` returning would hand the loop a coroutine)."""
    async def query(*, prompt, options):
        for item in messages:
            yield item
        await asyncio.sleep(hang_sec)
        yield message()  # never reached: the wall clock fires first
    return query


class FailingReviewSeat:
    """The scripted ``contract_reviewer`` for AC-5: it drives the
    ``trace_sink`` the parent hands it (simulating the F-30 tap's
    tool_call events) and returns a session record the review cannot
    store — aborted, failed, or completed-but-unparseable.

    ``repair_result``: what a RESUMED repair turn returns (default: the
    same unparseable text — the parse-failure-after-repair arm).
    """

    def __init__(self, *, status: str = "aborted", reason: str = "wall_clock",
                 result: str | None = None, turns: int = 6,
                 duration_ms: int = 198_000, model: str | None = None,
                 usage: dict | None = None, provider: dict | None = None,
                 total_cost_usd: float | None = None,
                 session_id: str | None = None,
                 tool_events: list | None = None):
        self.status = status
        self.reason = reason
        self.result = result if result is not None else "not json at all"
        self.turns = turns
        self.duration_ms = duration_ms
        self.model = model
        self.usage = usage
        self.provider = provider
        self.total_cost_usd = total_cost_usd
        self.session_id = session_id
        self.tool_events = list(tool_events or [])
        self.calls: list[dict] = []

    def _record(self, seat: str, result: str | None) -> SessionRecord:
        return SessionRecord(
            seat=seat, status=self.status, reason=self.reason,
            num_turns=self.turns, duration_ms=self.duration_ms,
            model=self.model, usage=self.usage, provider=self.provider,
            total_cost_usd=self.total_cost_usd, session_id=self.session_id,
            result=result if self.status == "completed" else None,
        )

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        self.calls.append(dict(prompt=prompt, kwargs=kwargs))
        sink = kwargs.get("trace_sink")
        if sink is not None:
            for event in self.tool_events:
                sink(event)
        return self._record(seat, self.result)


def _cli_args(command: str, queue: Path) -> SimpleNamespace:
    return SimpleNamespace(
        command=command, queue=str(queue), profile=None,
        factory_root=None, config=None)


def cli_run_line(monkeypatch, capsys, queue: Path, result) -> str:
    """Drive ``factory run``'s print path with a scripted result; the
    queue is real (the reason is read from its newest attempt)."""
    import factory.cli as cli

    monkeypatch.setattr(cli, "run_once", lambda *a, **k: result)
    cli._run_orchestrator(_cli_args("run", queue))
    return capsys.readouterr().out


def cli_loop_line(monkeypatch, capsys, queue: Path, loop) -> str:
    """Drive ``factory loop``'s print path with a scripted loop result."""
    import factory.cli as cli

    monkeypatch.setattr(cli, "run_loop", lambda *a, **k: loop)
    cli._run_orchestrator(_cli_args("loop", queue))
    return capsys.readouterr().out
