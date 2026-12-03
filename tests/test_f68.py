"""F-68 acceptance tests — BUILD-ORDER.md, work order F-68.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f68.py::test_ac_N``
means a test function with exactly that name.

What is real and what is stubbed:

* **Real:** the HTTP server (loopback, driven over ``http.client``) for
  the route-sweep, Host and method checks and the SSE stream; the F-02
  loaders behind every queue and profile; the F-63 approval ledger
  files (hash-chained exactly the way :mod:`factory.progress` chains);
  the F-30 trace writer and follower; the F-66 ledger enumeration the
  dashboard and ``factory doctor`` share.
* **Stubbed:** nothing that runs a session — the dashboard is
  read-only, so no sandbox, no model, no git, no network appears
  anywhere in this file.

Fixtures are factory roots under ``tmp_path`` with several projects,
their repos and their records (``_support/f68.py``). Nothing here reads
or writes the real ``~/factory`` or any real repo.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
from pathlib import Path

from _support import f68 as S

from factory.dashboard import GET_ROUTES

# ------------------------------------------------------------- helpers --


def _section(page: str, marker: str) -> str:
    """The HTML from a marker to the next section close — one card,
    column or attempt. The marker must appear once per element."""
    start = page.index(marker)
    return page[start:page.index("</section>", start)]


def _card(page: str, project: str) -> str:
    # the card's data-project is followed by its data-stage, unlike the
    # strip's act rows
    return _section(page, f'data-project="{project}" data-stage="')


def _column(page: str, column: str) -> str:
    return _section(page, f'id="column-{column}"')


def _attempt(page: str, number: int) -> str:
    return _section(page, f'data-attempt="{number}"')


def _strip(page: str) -> str:
    return _section(page, 'id="needs-you"')


def _snapshot(roots: list[Path]) -> dict[str, tuple[int, str]]:
    """Every file under every root: mtime and content hash."""
    out: dict[str, tuple[int, str]] = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                stat = path.stat()
                out[str(path)] = (
                    stat.st_mtime_ns,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
    return out


def _fill(route: str, *, project: str, own_task: str,
          project_task: str, run_id: str) -> str:
    """One concrete URL out of a GET_ROUTES pattern: the --queue's own
    project for /tasks, the named project elsewhere."""
    route = (route.replace("<project-id>", project)
             .replace("<run-id>", run_id)
             .replace("<name>", "app.js"))
    if route.startswith("/tasks/"):
        return route.replace("<task-id>", own_task)
    return route.replace("<task-id>", project_task)


def _all_routes(*, project: str, own_task: str, project_task: str,
                run_id: str) -> list[str]:
    return [
        _fill(route, project=project, own_task=own_task,
              project_task=project_task, run_id=run_id)
        for route in GET_ROUTES
    ]


# ------------------------------------------------------------------ ACs --


def test_ac_1(tmp_path: Path):
    """AC-1: the home page lists every project the factory knows — each
    repo recorded in the approval ledger, plus the --queue's own
    project — one card each with stage, task counts, open PRs,
    escalations and the week's tokens and cost; a load failure shows on
    the card; the needs-you strip lists each pending owner act once."""
    fx = S.multi_project_fixture(tmp_path)
    srv = S.Server(fx.root, fx.own_queue)
    try:
        status, headers, body = srv.get("/projects")
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        page = body.decode()

        # One card per project: the four the ledger records plus the
        # project of the --queue the dashboard serves.
        for name in (S.HEALTHY, S.STALE, S.ONBOARDING, S.BUSY, S.OWN):
            assert f'data-project="{name}"' in page, name

        # healthy: a readable queue mid-lifecycle — stage queue, its
        # counts, and only this week's attempt in the week numbers (the
        # 40-day-old attempt on the same task does not count).
        healthy = _card(page, S.HEALTHY)
        assert 'data-stage="queue"' in healthy
        for count in ("draft: 1", "ready: 1", "done: 1"):
            assert count in healthy, count
        assert "1,500,000 tokens this week" in healthy
        assert "$2.00" in healthy
        assert "700,000" not in healthy

        # busy: a refused import record is the newest import fact → the
        # import-review stage; every in-window session rides the week
        # numbers — the escalation attempt (1.5M), the published PR's
        # attempt (0.3M) and the F-67 import session (0.15M); the open
        # PR and the escalation are on the card.
        busy = _card(page, S.BUSY)
        assert 'data-stage="import review"' in busy
        assert "1,950,000 tokens this week" in busy
        assert "$2.60" in busy
        assert "https://github.com/fixture/busy/pull/9" in busy
        assert "new_dependency" in busy

        # stale: the queue fails schema — the failure is ON the card and
        # the page never crashed; the broken queue's content never shows.
        stale = _card(page, S.STALE)
        assert 'data-stage="unreadable"' in stale
        assert 'class="card-error"' in stale
        assert "schema" in stale
        assert "S-1" not in page

        # onboarding: recorded, repo exists, no queue yet.
        assert 'data-stage="onboarding"' in _card(page, S.ONBOARDING)

        # The needs-you strip: every pending owner act across projects,
        # each exactly once — approvals, the refused import, the
        # escalation, the PR to merge — each linking to where it is
        # decided.
        strip = _strip(page)
        assert 'data-act="approval"' in strip
        assert 'data-act="import"' in strip
        assert 'data-act="escalation"' in strip
        assert 'data-act="merge"' in strip
        for marker in ('data-task="wo-1"', 'data-task="b-draft"',
                       'data-task="h-1"', 'data-task="b-esc"',
                       'data-task="b-pr"'):
            assert strip.count(marker) == 1, marker
        assert "/projects/healthy/tasks/wo-1" in strip
        assert "/projects/busy/tasks/b-esc" in strip
    finally:
        srv.close()


def test_ac_2(tmp_path: Path):
    """AC-2: the project page is a kanban — Onboard, Draft, Approved,
    Running, PR, Merged — one task per column in place (an escalation
    flagged), each card with id, size, risk flags, the current round's
    L0–L4 chips, PR link and CI state when it has one, and the latest
    attempt's tokens and minutes; the header holds the lifecycle
    checklist, the week's cost and the first-pass numbers; a running
    task updates live over the existing SSE transport."""
    root = tmp_path / "board-factory"
    S.fixture_prices(root)
    (root / "approvals").mkdir(parents=True)
    board = S.queue_doc("board", [
        S.task("k-wait", "awaiting_owner", owner_steps=[
            {"text": "deploy the site", "done": False}]),
        S.task("k-draft", "draft"),
        S.task("k-ready", "ready"),
        S.task("k-blocked", "blocked", depends_on=["k-wait"]),
        S.task("k-esc", "needs_human", attempts=[
            S.attempt(S.RUN_B, "escalated", rounds=2,
                      escalation="budget_exhausted", note="ran out of turns",
                      in_tok=1_000_000, out_tok=500_000, cost=2.0)]),
        S.task("k-run", "in_progress", attempts=[
            S.attempt(S.RUN_A, "pass",
                      validator_report=S.validator_report(
                          root, "board", S.RUN_A, 1),
                      in_tok=2_000_000, out_tok=1_000_000, cost=3.0)]),
        S.task("k-pr", "in_review", attempts=[
            S.attempt("20261119T140000Z-cccccc", "pass",
                      in_tok=300_000, out_tok=100_000, cost=0.5,
                      validator_report=S.validator_report(
                          root, "board", "20261119T140000Z", 1))],
            links={"pr": "https://github.com/fixture/board/pull/9",
                   "ci_rerun_heads": ["f" * 40]}),
        S.task("k-merged", "in_review", attempts=[
            S.attempt("20261118T130000Z-dddddd", "pass",
                      started="2026-01-08T09:00:00Z",
                      in_tok=100_000, out_tok=50_000)],
            links={"pr": "https://github.com/fixture/board/pull/7",
                   "merged": "https://github.com/fixture/board/pull/7"}),
        S.task("k-done", "done", attempts=[
            S.attempt("20261117T120000Z-eeeeee", "pass",
                      started="2026-01-09T09:00:00Z")]),
    ])
    board_repo = S.make_repo(root, "board", queue=board)
    S.record_repo(root, "board", str(board_repo))
    own_repo = S.make_repo(root, "homebase", queue=S.queue_doc("homebase", [
        S.task("hb-1", "ready"),
    ]))
    own_queue = own_repo / ".factory" / "tasks.json"
    S.write_trace(root, "board", S.RUN_A, task_id="k-run", end=False)

    srv = S.Server(root, own_queue)
    try:
        status, _, body = srv.get("/projects/board")
        assert status == 200
        page = body.decode()

        # One task per column, nothing in two columns.
        for column, ids in (
            ("onboard", ["k-wait"]),
            ("draft", ["k-draft"]),
            ("approved", ["k-ready", "k-blocked"]),
            ("running", ["k-run", "k-esc"]),
            ("pr", ["k-pr"]),
            ("merged", ["k-merged", "k-done"]),
        ):
            section = _column(page, column)
            for tid in ids:
                assert f'data-task="{tid}"' in section, (column, tid)
        for tid in ("k-wait", "k-draft", "k-ready", "k-blocked", "k-esc",
                    "k-run", "k-pr", "k-merged", "k-done"):
            assert page.count(f'data-task="{tid}"') == 1, tid

        # An escalated task shows in place, flagged.
        assert 'data-escalated="true"' in _column(page, "running")

        # Card content: id, size, risk, chips, PR link and CI state,
        # tokens and minutes of the latest attempt.
        running = _column(page, "running")
        assert 'data-task="k-esc"' in running and 'data-task="k-run"' in running
        run_card = page[page.index('data-task="k-run"'):
                        page.index("</li>", page.index('data-task="k-run"'))]
        # Clicking a task opens its drawer — the card links to it.
        assert 'href="/projects/board/tasks/k-run"' in run_card
        for text in ('data-size="S"', "k-run"):
            assert text in run_card, text
        # L0–L4 chips from the latest attempt's stored validator report;
        # the layers the records do not hold say "not recorded".
        assert "L0 pass" in run_card and "L1 pass" in run_card
        assert "L2 pass" in run_card
        assert "not recorded" in run_card
        # Tokens and minutes for the latest attempt (2M in + 1M out; the
        # fixture attempt spans 60 minutes).
        assert "3,000,000" in run_card
        assert "60 min" in run_card

        pr = _column(page, "pr")
        card = pr[pr.index('data-task="k-pr"'):]
        assert 'href="https://github.com/fixture/board/pull/9"' in card
        assert "CI re-run once" in card  # from links.ci_rerun_heads

        # The header: the lifecycle checklist, the week's tokens and
        # cost, and the first-pass numbers (compute_metrics).
        assert 'id="lifecycle-checklist"' in page
        checklist = _section(page, 'id="lifecycle-checklist"')
        assert "recorded in the approval ledger" in checklist
        assert "no import recorded" in checklist
        assert "loads (9 tasks)" in checklist
        assert "open PR(s): 1" in checklist
        header = page[:page.index('id="column-onboard"')]
        assert "4,900,000 tokens this week" in header
        assert "$6.50" in header
        assert "interventions per task: 0.20" in header
        assert "review rounds per attempt: 1.20" in header
        assert "tokens per merged PR: 150,000" in header

        # Live: the running task's stream is the existing SSE transport
        # (the project-scoped URL over the same follower), and appended
        # events arrive in order, ending on run_end.
        conn, resp = srv.open_stream(
            f"/projects/board/runs/{S.RUN_A}/events")
        try:
            first = S.read_data(resp)
            assert first is not None
            assert json.loads(first)["type"] == "phase_start"
            S.append_run_end(root, "board", S.RUN_A, outcome="published")
            delivered = [json.loads(first)]
            while True:
                payload = S.read_data(resp)
                if payload is None:
                    break
                delivered.append(json.loads(payload))
            assert [event["type"] for event in delivered] == [
                "phase_start", "session_end", "phase_end", "run_end"]
            assert delivered[-1]["outcome"] == "published"
        finally:
            conn.close()

        # And the page's script moves a card from Running to PR on that
        # run_end, without a reload (the pinned wiring — a browser render
        # is named as not verified in the report).
        script = (Path(__file__).resolve().parent.parent
                  / "factory" / "dashboard_static" / "app.js").read_text()
        assert "data-board-project" in script
        assert "data-run-id" in script
        assert "/events?after=" in script
        assert 'event.type === "run_end"' in script
        assert "column-pr" in script
    finally:
        srv.close()


def test_ac_3(tmp_path: Path):
    """AC-3: the task drawer shows the whole history — the contract as
    render_contract shows it, every attempt with a one-line summary
    first and its verdicts and findings below, the trace for its run,
    the PR, the cost. Session text (titles, notes, findings, PR text)
    renders inert: controls visible as escapes, no live tag, attribute
    or link ever."""
    root = tmp_path / "drawer-factory"
    S.fixture_prices(root)
    (root / "approvals").mkdir(parents=True)
    hostile_finding = (
        "<script>alert(1)</script> \x1b[2J ‮⁦javascript:alert(1)")
    drawer = S.queue_doc("drawer", [
        S.task("k-two", "needs_human", title="Task k-two", attempts=[
            S.attempt("20261118T130000Z-111111", "fail", rounds=2,
                      started="2026-01-10T09:00:00Z",
                      validator_report=S.validator_report(
                          root, "drawer", "20261118T130000Z-111111", 1,
                          l2="fail",
                          l2_findings=[{
                              "id": "F1", "severity": "blocking",
                              "text": hostile_finding}])),
            S.attempt(S.RUN_B, "escalated", rounds=2,
                      escalation="new_dependency",
                      note="<img src=x onerror=alert(1)>",
                      final_review={"verdict": "fail", "findings": [
                          {"text": "the widget call drops the await"}]},
                      in_tok=1_000_000, out_tok=500_000, cost=2.0),
        ]),
        S.task("k-pr-hostile", "in_review",
               title="<script>title</script>",
               attempts=[S.attempt("20261118T140000Z-222222", "pass")],
               links={"pr": "javascript:alert(1)//"}),
    ])
    drawer_repo = S.make_repo(root, "drawer", queue=drawer)
    S.record_repo(root, "drawer", str(drawer_repo))
    own_repo = S.make_repo(root, "homebase", queue=S.queue_doc("homebase", [
        S.task("hb-1", "ready"),
    ]))
    own_queue = own_repo / ".factory" / "tasks.json"
    S.write_trace(root, "drawer", S.RUN_B, task_id="k-two")

    srv = S.Server(root, own_queue)
    try:
        status, _, body = srv.get("/projects/drawer/tasks/k-two")
        assert status == 200
        page = body.decode()

        # The contract as render_contract renders it, then both
        # attempts — each opened by its one-line summary.
        assert "k-two — Task k-two" in page
        assert "acceptance (frozen on approval):" in page
        first = _attempt(page, 1)
        second = _attempt(page, 2)
        assert 'class="attempt-summary"' in first and 'class="attempt-summary"' in second
        assert first.index('class="attempt-summary"') \
            < first.index("\\x1b[2J")
        assert "new_dependency" in second
        assert "2 rounds" in second
        assert "$2.00" in second

        # Verdicts and findings per attempt, from the stored validator
        # report and the attempt record.
        assert "L2 fail" in first
        assert "the widget call drops the await" in second

        # The trace for the run: the lane render, and the link to the
        # run's own page.
        assert 'class="lane"' in page
        assert f"/projects/drawer/runs/{S.RUN_B}" in page

        # Hostile session text renders inert: no raw control byte, no
        # live tag, and the escapes are visible.
        assert "\x1b" not in page
        assert "‮" not in page
        assert "⁦" not in page
        assert "<script>alert(1)</script>" not in page
        assert "<img src=x onerror=alert(1)>" not in page
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
        assert "\\x1b[2J" in page
        assert "\\u202e" in page
        assert "&lt;img src=x onerror=alert(1)&gt;" in page

        # A PR URL that is not an https://github.com/ link shows as
        # text; the title renders inert the same way.
        status, _, body = srv.get("/projects/drawer/tasks/k-pr-hostile")
        assert status == 200
        hostile = body.decode()
        assert 'href="javascript:' not in hostile
        assert "javascript:alert(1)//" in hostile
        assert "<script>title</script>" not in hostile
        assert "&lt;script&gt;title&lt;/script&gt;" in hostile
    finally:
        srv.close()


def test_ac_4(tmp_path: Path):
    """AC-4: still read-only and still local — every new route is GET
    and Host-checked, builds no path from URL input, and serves only
    from the factory root and the recorded repos: a full route sweep
    changes no file under the root or any recorded repo (mtime and
    hash), a read-only queue directory still renders, hostile route ids
    and hostile recorded repo paths (.. , absolute containers, a
    symlink, another project's repo) are refused."""
    fx = S.multi_project_fixture(tmp_path)
    srv = S.Server(fx.root, fx.own_queue)
    try:
        routes = _all_routes(project=S.HEALTHY, own_task="h-1",
                             project_task="wo-1", run_id=S.RUN_A)
        before = _snapshot([fx.root] + list(fx.repos.values()))
        for route in routes:
            status, _, _ = srv.get(route)
            assert status == 200, (route, status)
        # The sweep is reads-only: nothing under the factory root or
        # any recorded repo changed, refused requests included (the
        # hostile probes below run inside the same snapshot window).
        for probe in (
            "/projects/..", "/projects/%2e%2e", "/projects/%2f",
            "/projects/a%2fb", "/projects/..%2f..%2f",
            "/projects/healthy/tasks/..",
            "/projects/healthy/runs/../../tasks.json",
            "/projects/zzz-not-listed",
        ):
            status, _, _ = srv.get(probe)
            assert status == 404, probe
        assert _snapshot([fx.root] + list(fx.repos.values())) == before

        # A page render with the queue's directory read-only still
        # renders — nothing was created or written anywhere.
        locked = fx.repos[S.HEALTHY] / ".factory"
        locked.chmod(0o555)
        try:
            status, _, body = srv.get("/projects")
            assert status == 200
            assert "draft: 1" in _card(body.decode(), S.HEALTHY)
            assert srv.get(f"/projects/{S.HEALTHY}")[0] == 200
        finally:
            locked.chmod(0o755)
        assert _snapshot([fx.root] + list(fx.repos.values())) == before

        # Every route: GET only, and the Host check (the F-31 posture
        # holds for the new surface too).
        for route in routes:
            for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD"):
                status, headers, _ = srv.request(route, method=method)
                assert status == 405, (route, method)
                assert headers.get("Allow") == "GET"
            for hostile in ("evil.example", "127.0.0.1",
                            f"localhost:{srv.port + 1}"):
                assert srv.get(route, host=hostile)[0] == 403, \
                    (route, hostile)
            assert srv.get(route, host=f"127.0.0.1:{srv.port}")[0] == 200

        # NUL cannot route: %00 on the wire (the router unquotes, then
        # refuses), the raw byte through the socketless harness.
        assert srv.get("/projects/healthy%00")[0] == 404
        from factory.dashboard import Dashboard as _Dash
        raw = _Dash(fx.root, fx.own_queue)
        raw.port = 0
        assert raw.get("/projects/healthy\x00").status == 404
    finally:
        srv.close()

    # Recorded repo paths the writer could never produce: each is
    # refused on its card, the project page renders the refusal, and
    # the honest project still renders its counts.
    root, honest_repo, hostile, own_queue = S.hostile_repo_fixture(tmp_path)
    srv = S.Server(root, own_queue)
    try:
        status, _, body = srv.get("/projects")
        assert status == 200
        page = body.decode()
        for project in ("hostile-root", "hostile-home", "hostile-tilde",
                        "hostile-dotdot", "hostile-symlink",
                        "hostile-duplicate", "hostile-parentlink",
                        "zz-duplicate"):
            card = _card(page, project)
            assert 'class="card-error"' in card, project
            assert "refused" in card, project
        assert "symlink" in _card(page, "hostile-symlink")
        # A2 (round 1): a repo path whose PARENT is a symlink is a
        # hand-edited ledger — refused like any other link, and its
        # content never reaches the page.
        assert "PARENTLINKMARK" not in page
        status, _, body = srv.get("/projects/hostile-parentlink")
        assert status == 200
        assert "refused" in body.decode()
        assert "PARENTLINKMARK" not in body.decode()
        assert "honest" in _card(page, "zz-duplicate")
        honest = _card(page, "honest")
        assert 'data-stage="queue"' in honest
        assert "ready: 1" in honest
        for project in ("hostile-symlink", "zz-duplicate"):
            status, _, body = srv.get(f"/projects/{project}")
            assert status == 200, project
            assert "refused" in body.decode()
        # The symlink target's content is nowhere on the page.
        assert "fixture secret material" not in page
    finally:
        srv.close()


# ------------------------------------------- the shared seam and the pin --


def test_doctor_output_byte_identical(tmp_path: Path):
    """The brief's pinned mechanism: the ledger-to-repo reading moved
    out of ``doctor.factory_report`` into ONE shared read changes no
    byte of doctor's output. The golden text is the pristine output
    captured at 0e4b3ae on this exact fixture (see
    ``_support/f68.DOCTOR_GOLDEN``)."""
    from factory.doctor import factory_report, render

    root = S.doctor_fixture(tmp_path)
    text = render(factory_report(root, extra_repos=[root / "repos" / "healthy"]))
    assert S.normalize_doctor_text(text, root) == S.DOCTOR_GOLDEN


def test_the_ledger_read_is_one_shared_seam(tmp_path: Path, monkeypatch):
    """Doctor and the lifecycle dashboard read the ledger through the
    SAME function (:func:`factory.approvals.recorded_repos`): patch it
    and both follow — neither can carry a private copy of the read.
    This is the mutation M6 net."""
    import factory.lifecycle as lifecycle
    from factory import approvals, doctor

    root = tmp_path / "seam-factory"
    S.fixture_prices(root)
    one_repo = S.make_repo(root, "one", queue=S.queue_doc("one", []))
    crafted = [
        approvals.LedgerRepo(project="one", ledger_file=root / "one.jsonl",
                             repo_path=str(one_repo), error=None),
        approvals.LedgerRepo(project="two", ledger_file=root / "two.jsonl",
                             repo_path=None, error=None),
        approvals.LedgerRepo(project="three", ledger_file=root / "three.jsonl",
                             repo_path=None, error="boom"),
    ]
    monkeypatch.setattr(
        approvals, "recorded_repos",
        lambda factory_root=None: list(crafted))

    rendered = doctor.render(doctor.factory_report(root))
    assert "one:" in rendered
    assert "two.jsonl: no profile approval with a recorded repo path" in rendered
    assert "three.jsonl: the approval ledger refused to load — boom" in rendered
    assert rendered.index("one:") < rendered.index("two.jsonl")

    own_repo = S.make_repo(root, "homebase",
                           queue=S.queue_doc("homebase", []))
    index = lifecycle.project_index(root, own_repo / ".factory" / "tasks.json")
    assert set(index) == {"one", "two", "three", "homebase"}
    assert index["one"].repo == one_repo.resolve()
    assert index["two"].repo_error  # no recorded repo → refused
    assert index["three"].repo_error == \
        "the approval ledger refused to load — boom"


# ------------------------------------------------------------- attacks --


def test_recorded_repos_cannot_leak_their_outside_files(tmp_path: Path):
    """Review round 1, A1: a recorded repo controls its whole tree, so
    the queue and the profile it ships are refused — never opened —
    unless they are regular files resolving inside the repo, and a load
    error shows its class, file name and line/column — never the file's
    own bytes (the YAML snippet). The own --queue project's load errors
    render the same way."""
    fx = S.leaky_fixture(tmp_path)
    srv = S.Server(fx.root, fx.own_queue)
    try:
        # The home page and each refused project's page render; the
        # own project's broken profile is a 503 on /queue, never a 500.
        for path, expected in (
            ("/projects", 200),
            ("/projects/leak-profile", 200),
            ("/projects/leak-queue", 200),
            ("/projects/leak-dir", 200),
            ("/projects/leak-yaml", 200),
            ("/projects/leak-profile/tasks/ok-1", 200),
            ("/queue", 503),
        ):
            status, _, body = srv.get(path)
            assert status == expected, (path, status)
            page = body.decode()
            # Nothing from OUTSIDE the recorded repos reaches any page:
            # the symlinked profile's YAML source, the symlinked
            # queue's task id, the linked .factory's content, the
            # broken regular profile's offending line, the own broken
            # profile's offending line.
            for marker in fx.markers:
                assert marker not in page, (path, marker)

        page = srv.get("/projects")[2].decode()
        # Each refused repo says so on its card, naming the file.
        for project in ("leak-profile", "leak-queue", "leak-dir"):
            card = _card(page, project)
            assert 'class="card-error"' in card, project
            assert "refused" in card, project
            assert ".factory" in card, project
        # A regular file with invalid YAML: the error keeps its class,
        # the file and the position — and drops the source line.
        yaml_card = _card(page, "leak-yaml")
        assert "invalid YAML" in yaml_card
        assert "line " in yaml_card and "column" in yaml_card
        # The own project's card carries the same safe error.
        own_card = _card(page, "")
        assert "invalid YAML" in own_card
        assert "line " in own_card and "column" in own_card
        own_queue_page = srv.get("/queue")[2].decode()
        assert "invalid YAML" in own_queue_page
    finally:
        srv.close()


def test_fifo_state_files_and_inside_links_are_refused(tmp_path: Path):
    """Review round 2, A3: the ``is_file`` half of the
    readable_inside guard is what keeps a FIFO named tasks.json,
    project.yaml or the run lock from blocking a page forever on open()
    — and the symlink half refuses a profile that is a link even to
    another file in the SAME repo (the decision: keep refusing; the
    adapters and the queue are regular files by construction, so one
    rule covers every file a recorded repo serves). Every render runs
    under a hard timeout, so a regression fails instead of hanging
    xdist."""
    import threading

    fx = S.fifo_fixture(tmp_path)
    srv = S.Server(fx.root, fx.own_queue)

    def render(path: str) -> tuple[int, dict, bytes]:
        out: dict = {}

        def run() -> None:
            out["answer"] = srv.get(path)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive(), (
            f"{path}: the render hung — a state file was opened "
            "instead of refused")
        return out["answer"]

    try:
        status, _, body = render("/projects")
        assert status == 200
        page = body.decode()
        for project in fx.refused:
            card = _card(page, project)
            assert 'class="card-error"' in card, project
            assert "refused" in card, project
        # fifo-lock's queue and profile are real, so its card renders
        # normally — what the guard protects there is the lease probe,
        # which must skip the FIFO lock and still answer "not held".
        for project in fx.normal:
            card = _card(page, project)
            assert "refused" not in card, project
            assert "run lease not held" in card, project
        for project in fx.refused:
            status, _, body = render(f"/projects/{project}")
            assert status == 200, project
            assert "refused" in body.decode(), project
        for project in fx.normal:
            status, _, body = render(f"/projects/{project}")
            assert status == 200, project
    finally:
        srv.close()


def test_no_read_outside_the_recorded_surface(tmp_path: Path, monkeypatch):
    """The reach proof, by observation (not by reading the code): while
    the projects pages render, every file the dashboard opens sits
    under the factory root, the accepted recorded repos or the --queue's
    own repo — and every open is a read. Nothing under a refused path
    (a symlink's target, ``/``, the owner's home) is ever opened."""
    root, honest_repo, hostile, own_queue = S.hostile_repo_fixture(tmp_path)
    own_repo = own_queue.parent.parent

    from factory.dashboard import Dashboard

    dashboard = Dashboard(root, own_queue)
    dashboard.port = 0
    # Warm every lazy import before the recorder goes on, so a module
    # load can never masquerade as a state read.
    for path in ("/projects", "/projects/honest",
                 "/projects/hostile-symlink", "/projects/zz-duplicate",
                 "/projects/honest/tasks/o-1"):
        assert dashboard.get(path) is not None

    opened: list[tuple[str, str]] = []
    written: list[str] = []
    real_open = builtins.open
    real_os_open = os.open
    real_read_text = Path.read_text

    def recording_open(file, *args, **kwargs):
        mode = kwargs.get("mode") or (args[1] if len(args) > 1 else "r")
        opened.append((os.path.realpath(str(file)), str(mode)))
        return real_open(file, *args, **kwargs)

    def recording_os_open(path, flags, *args, **kwargs):
        opened.append((os.path.realpath(str(path)), "os"))
        return real_os_open(path, flags, *args, **kwargs)

    def recording_read_text(self, *args, **kwargs):
        opened.append((os.path.realpath(str(self)), "r"))
        return real_read_text(self, *args, **kwargs)

    def recording_write_text(self, *args, **kwargs):
        written.append(str(self))
        raise AssertionError(f"the dashboard wrote {self}")

    monkeypatch.setattr(builtins, "open", recording_open)
    monkeypatch.setattr(os, "open", recording_os_open)
    monkeypatch.setattr(Path, "read_text", recording_read_text)
    monkeypatch.setattr(Path, "write_text", recording_write_text)
    try:
        for path in ("/projects", "/projects/honest",
                     "/projects/hostile-symlink",
                     "/projects/zz-duplicate",
                     "/projects/hostile-root",
                     "/projects/honest/tasks/o-1"):
            dashboard.get(path)
    finally:
        monkeypatch.undo()

    assert written == []
    allowed = [Path(root).resolve(), Path(honest_repo).resolve(),
               Path(own_repo).resolve()]
    for name, mode in opened:
        assert not any(c in mode for c in "wax+"), (name, mode)
        inside = any(
            Path(name) == base or base in Path(name).parents
            for base in allowed)
        assert inside, f"opened outside the recorded surface: {name}"
    assert opened, "the recorder saw no reads — the probe went blind"

    # Round 1: the same probe over the leaky fixture, where every
    # symlinked file points OUTSIDE every allowed root — the recorded
    # realpaths catch an open that lands wherever a link leads, not
    # just where it is spelled.
    leaky = S.leaky_fixture(tmp_path)
    dashboard = Dashboard(leaky.root, leaky.own_queue)
    dashboard.port = 0
    opened.clear()
    written.clear()
    monkeypatch.setattr(builtins, "open", recording_open)
    monkeypatch.setattr(os, "open", recording_os_open)
    monkeypatch.setattr(Path, "read_text", recording_read_text)
    monkeypatch.setattr(Path, "write_text", recording_write_text)
    try:
        for path in ("/projects", "/projects/leak-profile",
                     "/projects/leak-queue", "/projects/leak-dir",
                     "/projects/leak-yaml", "/projects/leak-lock",
                     "/projects/leak-profile/tasks/ok-1"):
            dashboard.get(path)
    finally:
        monkeypatch.undo()
    assert written == []
    allowed = [Path(leaky.root).resolve()]
    for name, mode in opened:
        assert not any(c in mode for c in "wax+"), (name, mode)
        inside = any(
            Path(name) == base or base in Path(name).parents
            for base in allowed)
        assert inside, f"opened outside the recorded surface: {name}"
    # the lock case specifically: leak-lock's queue is a real file, so
    # the lease probe reached the lock check — the symlinked lock was
    # NOT opened (nothing under the leaky fixture's outside/ directory
    # is in the recorded set).
    outside_dir = str((leaky.root.parent / "outside").resolve())
    leaked = [name for name, _ in opened
              if name == outside_dir or name.startswith(outside_dir + "/")]
    assert leaked == []


def test_broken_state_renders_each_card_error(tmp_path: Path):
    """A malformed ledger line, a missing repo, a schema-failing queue
    and a truncated trace: each shows its own error, and no page is a
    500."""
    fx = S.multi_project_fixture(tmp_path)
    (fx.root / "approvals" / "malformed.jsonl").write_text(
        '{"n": 1, "prev": "' + S.GENESIS + '", "kind": "profi\n',
        encoding="utf-8")
    S.record_repo(fx.root, "moved", str(fx.root / "repos" / "gone"))
    S.write_trace(fx.root, S.HEALTHY, S.RUN_A, task_id="wo-3",
                  end=False, corrupt_last_line=True)

    srv = S.Server(fx.root, fx.own_queue)
    try:
        status, _, body = srv.get("/projects")
        assert status == 200
        page = body.decode()
        for project, marker in (
            ("malformed", "refused to load"),
            ("moved", "does not exist"),
            (S.STALE, "schema"),
        ):
            card = _card(page, project)
            assert 'class="card-error"' in card, project
            assert marker in card, (project, marker)
        # A trace with a truncated last line still renders its run page.
        status, _, body = srv.get(f"/projects/{S.HEALTHY}/runs/{S.RUN_A}")
        assert status == 200
        assert "trace_corrupt" in body.decode()
    finally:
        srv.close()
