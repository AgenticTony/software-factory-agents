"""The read-only dashboard (``factory dashboard``, F-31).

One local page that shows the queue, the metrics and any run, live,
instead of reading ``tasks.json``, progress logs and traces by hand.
Read-only by construction: every request path ends in a read through the
existing loaders (F-02 contract loading, F-11 status rendering, F-30
trace reading) — nothing here writes, so the dashboard can never become
a second writer of the queue.

The HTTP layer is the standard library's ``http.server``
(:class:`~http.server.ThreadingHTTPServer`, AC-1); the pages are
server-rendered HTML plus the static assets shipped in the package
(``factory/dashboard_static/``). No web framework, no new dependency.

Safety posture (AC-2, AC-6):

* Loopback only — the socket binds ``127.0.0.1``, never a public
  interface.
* ``GET`` only — every other method gets ``405`` with ``Allow: GET``.
* Every route checks the ``Host`` header before anything else and
  refuses anything but ``127.0.0.1:<port>`` / ``localhost:<port>`` with
  ``403`` (DNS rebinding: a page on an attacker's domain pointing a
  form or fetch at ``127.0.0.1`` arrives with *their* host in the
  ``Host`` header; the browser cannot forge this one).
* URL path segments are ids, not paths: run ids must match
  :data:`factory.runs.RUN_ID_RE` (the schema-side pattern ``trace`` uses
  to stay inside ``<factory_root>/trace/<project>/``), task ids are
  conservative id segments (the queue schema's ``id`` is a plain
  string, so the match is a strict charset plus membership in the
  *validated* queue) and static names come from a fixed whitelist. No
  route ever builds a filesystem path from URL input, so ``..``,
  ``%2e%2e`` and absolute-form targets cannot read outside the factory
  root — they 404.
* ``/healthz`` answers ``ok`` before any queue, profile or trace is
  read, so a smoke test (and F-35's confirm flow) can tell a dead
  server from a broken queue.

One event transport for everything live: ``GET /runs/<run-id>/events``
is a server-sent event stream fed by the same follower as ``factory
trace --follow`` (:func:`factory.trace.read_trace` with the same stop
conditions — ``run_end``, a run that is no longer live, a pruned
trace). The page's JavaScript falls back to polling if the stream
drops.

F-68 extends the same posture to every project at once. ``/projects``
enumerates each repo the approval ledger records (through the ONE
shared ledger read, :func:`factory.approvals.recorded_repos`, which
``factory doctor`` also uses) plus the project of the ``--queue`` the
dashboard serves, and serves each project's page, kanban and task
drawer from that project's own ``.factory/`` pair. Project ids in URLs
are matched against the enumerated set, never joined into a path. A
recorded repo is read only after :func:`factory.lifecycle.accept_repo`
accepts the recorded path itself — no symlink, no ``..``, no absolute
container, no second project's repo — a stricter rule than doctor's on
purpose: this server may sit open next to a prompt for hours, and a
read outside the factory root and the recorded repos is a security
regression, not a display bug. No subprocess and no network during a
request: PR and CI state come from what the queue records, and a state
the records do not hold renders ``not recorded``, never a guess. The
live parts reuse the same SSE transport (``/projects/<project-id>/
runs/<run-id>/events``); there is no second one. Every string that came
from a session, queue, ledger, trace or PR body goes through
:func:`factory.egress.escape_approval_text` and then HTML escaping, in
that order — task titles and project names included, which a client
repo controls.
"""

from __future__ import annotations

import dataclasses
import html
import http.server
import importlib.resources
import json
import re
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory import lifecycle
from factory.contract import ContractError, load_tasks
from factory.egress import escape_approval_text
from factory.runs import (
    FACTORY_ROOT_DEFAULT,
    RUN_ID_RE,
    ProjectSlugError,
    project_component,
)
from factory.state import run_lease_held
from factory.status import (
    _tokens,
    compute_metrics,
    is_merged,
    needs_human_tasks,
    render_status,
)

# F-118: the newest attempt's reason, one shared renderer with the CLI
# line and the status pages (aliased — the call sites read better).
from factory.status import newest_attempt_reason as status_newest_reason
from factory.trace import TraceError, read_trace, trace_path

__all__ = ["DEFAULT_PORT", "GET_ROUTES", "Dashboard", "make_server"]

DEFAULT_PORT = 7788

# The route table (AC-2's sweep surface; F-34 extends the *POST* set in
# its own code, this GET set stays the dashboard's). Placeholders are
# what a test fills in to sweep every route. F-68 adds the project
# routes: <project-id> segments are enumerated project names, matched
# against the ledger and the --queue's own project — never joined into
# a filesystem path.
GET_ROUTES = (
    "/",
    "/healthz",
    "/queue",
    "/metrics",
    "/tasks/<task-id>",
    "/runs/<run-id>",
    "/runs/<run-id>/events",
    "/projects",
    "/projects/<project-id>",
    "/projects/<project-id>/tasks/<task-id>",
    "/projects/<project-id>/runs/<run-id>",
    "/projects/<project-id>/runs/<run-id>/events",
    "/static/<name>",
)

# A task id (or static name) as a URL segment: the queue schema's ``id``
# is a plain string, so the URL match is a strict charset — alphanumeric
# first character, no separators a path could abuse — and, for tasks,
# membership in the validated queue. ``..``, ``%2e%2e`` and anything
# containing a slash fail the match and 404.
_ID_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

# Static assets shipped in the package, name -> content type. A fixed
# whitelist: nothing under ``/static/`` is ever resolved on disk from
# the URL, so traversal there is impossible by construction.
_STATIC_FILES = {
    "app.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}

# Page group order for the queue view: what needs the operator first
# sorts first. (The members mirror factory/data/schema/tasks.schema.json's status
# enum; the order is the dashboard's presentation choice.)
_STATUS_ORDER = (
    "needs_human", "awaiting_owner", "in_progress", "in_review",
    "deploying", "ready", "blocked", "draft", "done", "not_buildable",
)


@dataclasses.dataclass(frozen=True)
class Response:
    """One non-streaming HTTP answer, transport-free."""

    status: int
    body: bytes = b""
    content_type: str = "text/html; charset=utf-8"
    headers: tuple[tuple[str, str], ...] = ()


@dataclasses.dataclass(frozen=True)
class EventsRoute:
    """The SSE route, matched but not yet rendered: the handler streams
    it (it has no single body to send)."""

    run_id: str
    project: str
    trace: Path
    after: int = 0


def _esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


_PR_PREFIX = "https://github.com/"


def _x(text: Any) -> str:
    """Session/queue/ledger/trace/PR text on an HTML page (F-68's pinned
    rule): :func:`factory.egress.escape_approval_text` FIRST — every
    control character becomes a visible ``\\xNN``/``\\uNNNN`` escape, so
    a bidi override or a terminal escape sequence reads as the bytes it
    is and can never re-lay the page — and HTML escaping second, so no
    tag, attribute or link from a client repo's text ever lives. Both,
    in that order, for task titles, project names, findings, notes and
    PR text alike."""
    return html.escape(escape_approval_text(str(text)), quote=True)


def _pr_link(url: str) -> str:
    """A PR URL as HTML: a link ONLY for an ``https://github.com/`` URL —
    anything else (a javascript: scheme, a session-forged URL) renders
    as inert text."""
    if url.startswith(_PR_PREFIX):
        return f'<a href="{_x(url)}" rel="noreferrer">{_x(url)}</a>'
    return _x(url)


def _page(title: str, body: str) -> Response:
    """One full HTML page, head to foot."""
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)} — factory dashboard</title>
<link rel="stylesheet" href="/static/style.css">
</head>
<body>
<header><h1>factory dashboard</h1>
<nav><a href="/">overview</a> <a href="/projects">projects</a>
<a href="/queue">queue</a> <a href="/metrics">metrics</a></nav></header>
<main>
{body}
</main>
</body>
</html>"""
    return Response(200, doc.encode())


def _error(status: int, title: str, detail: str = "") -> Response:
    """An error page — the whole page, never a partial render."""
    detail_html = f"\n<p>{_esc(detail)}</p>" if detail else ""
    return Response(status, (
        f"<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{_esc(title)} — factory dashboard</title>"
        f"<link rel=\"stylesheet\" href=\"/static/style.css\"></head>"
        f"<body><h1>{_esc(title)}</h1>{detail_html}</body></html>\n"
    ).encode())


class Dashboard:
    """Routes and rendering, transport-free: :meth:`authorize` and
    :meth:`get` are pure enough to drive without a socket, and
    :class:`DashboardServer` is the thin HTTP shell around them."""

    def __init__(self, factory_root: Path | str, queue: Path | str) -> None:
        self.factory_root = Path(factory_root)
        self.queue_path = Path(queue)
        # The bound port; DashboardServer sets it right after the bind,
        # before any request is served.
        self.port = 0

    # ------------------------------------------------------- request gate

    def authorize(self, method: str, host: str | None) -> Response | None:
        """The check every route runs before anything else: the ``Host``
        header must name this loopback server (DNS rebinding gets 403),
        and the method must be GET (everything else gets 405). None
        means: proceed."""
        allowed = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        if (host or "").strip().lower() not in allowed:
            return _error(403, "Forbidden — wrong Host for this server")
        if method != "GET":
            return Response(405, b"GET only\n", "text/plain; charset=utf-8",
                            (("Allow", "GET"),))
        return None

    # ------------------------------------------------------------ routing

    def get(self, path: str) -> Response | EventsRoute:
        """Route one GET path. Returns the response, or an
        :class:`EventsRoute` for the SSE route (the handler streams
        it)."""
        path, _, query = path.partition("?")
        path = urllib.parse.unquote(path)
        if "\x00" in path or "\\" in path:
            return _error(404, "Not found")
        if path == "/":
            return self.overview()
        if path == "/healthz":
            # AC-7: no queue read, no profile read, no trace read — a
            # dead server must be tellable from a broken queue.
            return Response(200, b"ok", "text/plain; charset=utf-8")
        if path == "/queue":
            return self.queue_page()
        if path == "/metrics":
            return self.metrics_page()
        if path == "/projects":
            return self.projects_page()

        match = re.fullmatch(
            rf"/projects/({_ID_SEGMENT.pattern})"
            rf"/tasks/({_ID_SEGMENT.pattern})", path)
        if match:
            return self.project_task_page(match.group(1), match.group(2))
        match = re.fullmatch(
            rf"/projects/({_ID_SEGMENT.pattern})"
            rf"/runs/({RUN_ID_RE.pattern})/events", path)
        if match:
            return self.project_events_route(
                match.group(1), match.group(2), _after_seq(query))
        match = re.fullmatch(
            rf"/projects/({_ID_SEGMENT.pattern})"
            rf"/runs/({RUN_ID_RE.pattern})", path)
        if match:
            return self.project_run_page(match.group(1), match.group(2))
        match = re.fullmatch(rf"/projects/({_ID_SEGMENT.pattern})", path)
        if match:
            return self.project_page(match.group(1))

        match = re.fullmatch(rf"/static/({_ID_SEGMENT.pattern})", path)
        if match:
            return self.static_file(match.group(1))
        match = re.fullmatch(rf"/tasks/({_ID_SEGMENT.pattern})", path)
        if match:
            return self.task_page(match.group(1))
        match = re.fullmatch(rf"/runs/({RUN_ID_RE.pattern})/events", path)
        if match:
            return self.events_route(match.group(1), _after_seq(query))
        match = re.fullmatch(rf"/runs/({RUN_ID_RE.pattern})", path)
        if match:
            return self.run_page(match.group(1))
        return _error(404, "Not found")

    # ------------------------------------------------------------ loaders

    def project(self) -> str:
        """The project name, from the validated profile (the same file
        ``factory trace`` reads it from)."""
        # F-68 round 1 (A1b): the own profile's YAML errors render
        # without their source snippet, like every recorded project's.
        return lifecycle.load_profile_safely(
            self.queue_path.parent / "project.yaml")["name"]

    def _queue(self) -> dict:
        """The queue, after schema validation (F-02) and the profile
        pair check (F-62 AC-3): a queue whose ``project`` disagrees with
        the profile this dashboard serves refuses — invalid or
        mismatched state raises :class:`ContractError`, which every
        page renders as an error page, never partial data. F-68: the
        pair check itself is :func:`factory.lifecycle.require_queue_pair`,
        the ONE implementation every project's load goes through."""
        queue = load_tasks(self.queue_path)
        profile_name = self.project()
        lifecycle.require_queue_pair(queue, profile_name, self.queue_path)
        return queue

    def _contract_error(self, exc: ContractError) -> Response:
        return _error(503, "The factory state is not readable", str(exc))

    # ------------------------------------------------------------- pages

    def overview(self) -> Response:
        try:
            project = self.project()
            queue = self._queue()
        except ContractError as exc:
            return self._contract_error(exc)
        counts: dict[str, int] = {}
        for task in queue.get("tasks") or []:
            status = task.get("status", "?")
            counts[status] = counts.get(status, 0) + 1
        rows = "".join(
            f"<li><a href=\"/queue#status-{_esc(status)}\">{_esc(status)}</a>"
            f" — {counts[status]}</li>"
            for status in _STATUS_ORDER if status in counts
        )
        try:
            # F-62 AC-3: a validated slug — the same glob the status
            # reader uses, never an arbitrary directory list.
            trace_dir = (
                self.factory_root / "trace" / project_component(project)
            )
            runs = sorted(
                (entry for entry in trace_dir.glob("*.jsonl")
                 if RUN_ID_RE.fullmatch(entry.stem)),
                key=lambda entry: entry.stem,
            )
            run_list = "".join(
                f"<li><a href=\"/runs/{_esc(entry.stem)}\">{_esc(entry.stem)}"
                f"</a></li>"
                for entry in runs
            ) or "<li>no runs yet</li>"
        except OSError:
            run_list = "<li>no runs yet</li>"
        body = f"""
<section id="queue-counts">
<h2>queue</h2>
<ul>{rows or '<li>no tasks</li>'}</ul>
<p><a href="/queue">open the queue view</a></p>
</section>
<section id="runs">
<h2>runs</h2>
<ul>{run_list}</ul>
</section>"""
        return _page("overview", body)

    def queue_page(self) -> Response:
        try:
            queue = self._queue()
        except ContractError as exc:
            return self._contract_error(exc)
        tasks = queue.get("tasks") or []
        groups: dict[str, list[dict]] = {}
        for task in tasks:
            groups.setdefault(task.get("status", "?"), []).append(task)
        escalations = {
            entry["id"]: entry for entry in needs_human_tasks(queue)}

        sections: list[str] = []
        for status in _STATUS_ORDER:
            group = groups.get(status)
            if not group:
                continue
            cards = []
            for task in group:
                tid = task.get("id", "?")
                extra = ""
                if status == "needs_human":
                    reason = escalations.get(tid) or {}
                    why = reason.get("escalation") or "no escalation recorded"
                    note = reason.get("note")
                    # F-118 AC-2: the newest attempt's reason rides the
                    # parked card — the one-line why the run/loop line
                    # and the status page already carry.
                    attempt_why = status_newest_reason(task)
                    extra = (f"<p class=\"escalation\">{_esc(why)}"
                             + (f": {_esc(note)}" if note else "")
                             + (f" — {_esc(attempt_why)}"
                                if attempt_why else "")
                             + "</p>")
                elif status == "awaiting_owner":
                    steps = task.get("owner_steps") or []
                    if steps:
                        items = "".join(
                            f"<li class=\"step\" "
                            f"data-step-{'done' if step.get('done') else 'open'}>"
                            f"{_esc(step.get('text', '?'))}"
                            f"{' — done' if step.get('done') else ' — open'}"
                            f"</li>"
                            for step in steps)
                        extra = (f"<p>owner steps:</p><ul class=\"owner-steps\">"
                                 f"{items}</ul>")
                    else:
                        extra = "<p>no owner steps recorded</p>"
                cards.append(
                    f"<li class=\"task\" data-task=\"{_esc(tid)}\">"
                    f"<span class=\"task-id\">{_esc(tid)}</span> "
                    f"{_esc(task.get('title', ''))}"
                    f"<a class=\"task-link\" href=\"/tasks/{_esc(tid)}\">"
                    f"detail</a>{extra}</li>")
            sections.append(
                f"<section id=\"status-{_esc(status)}\"><h2>{_esc(status)} "
                f"({len(group)})</h2><ul>{''.join(cards)}</ul></section>")
        # A status the dashboard does not order (a schema change the
        # dashboard has not caught up with) still renders — grouped, at
        # the end, never dropped.
        for status in sorted(set(groups) - set(_STATUS_ORDER)):
            ids = ", ".join(t.get("id", "?") for t in groups[status])
            sections.append(
                f"<section id=\"status-{_esc(status)}\"><h2>{_esc(status)} "
                f"({len(groups[status])})</h2><p>{_esc(ids)}</p></section>")
        return _page("queue", "\n".join(sections)
                     or "<p>the queue is empty</p>")

    def task_page(self, task_id: str) -> Response:
        try:
            queue = self._queue()
        except ContractError as exc:
            return self._contract_error(exc)
        task = next((t for t in (queue.get("tasks") or [])
                     if t.get("id") == task_id), None)
        if task is None:
            return _error(404, "Not found")
        rows = "".join(
            f"<tr><th>{_esc(key)}</th><td>{_esc(value)}</td></tr>"
            for key, value in (
                ("status", task.get("status")),
                ("priority", task.get("priority")),
                ("title", task.get("title")),
                ("source", task.get("source")),
                ("risk", ", ".join(task.get("risk") or []) or "none"),
                ("attempts", len(task.get("attempts") or [])),
                ("budget", task.get("budget", {}).get("size", "?")),
            ))
        escalation, note = None, None
        for attempt in reversed(task.get("attempts") or []):
            if attempt.get("escalation"):
                escalation, note = attempt.get("escalation"), attempt.get("note")
                break
        if escalation:
            rows += (f"<tr><th>escalation</th><td>{_esc(escalation)}"
                     + (f": {_esc(note)}" if note else "")
                     + "</td></tr>")
        # F-118 AC-2: the newest non-pass attempt's reason, its own row
        # — the dashboard lists attempts, so the reason lands here too.
        attempt_why = status_newest_reason(task)
        if attempt_why:
            rows += f"<tr><th>reason</th><td>{_esc(attempt_why)}</td></tr>"
        return _page(f"task {task_id}",
                     f"<section id=\"task\"><h2>{_esc(task_id)}</h2>"
                     f"<table>{rows}</table></section>")

    def metrics_page(self) -> Response:
        try:
            queue = self._queue()
            project = self.project()
            profile = lifecycle.load_profile_safely(
                self.queue_path.parent / "project.yaml")
        except ContractError as exc:
            return self._contract_error(exc)
        # The F-11 render, verbatim — the numbers ARE `factory status`
        # output, one implementation, no second one here (AC-5). F-100:
        # the profile rides along exactly as the CLI's status passes it
        # (the model-stack section is part of the page).
        text = render_status(queue, project=project,
                             factory_root=self.factory_root,
                             repo=Path(profile["repo"]["path"]),
                             profile=profile)
        return Response(200, text.encode(), "text/plain; charset=utf-8")

    def static_file(self, name: str) -> Response:
        content_type = _STATIC_FILES.get(name)
        if content_type is None:
            return _error(404, "Not found")
        # this module's package is literally "factory" (typed Package;
        # __package__ is str | None to the checker)
        resource = importlib.resources.files("factory") / "dashboard_static" / name
        return Response(200, resource.read_bytes(), content_type)

    # -------------------------------------------------- projects (F-68)

    def _project_source(
        self, project_id: str,
    ) -> "lifecycle.ProjectSource | Response":
        """The enumerated project behind a URL id — matched against the
        set the ledger and the --queue name, never a path. A Response
        means: render that instead (404 for an unlisted id, a slug that
        cannot name a trace dir, or a missing project)."""
        try:
            project_component(project_id)
        except ProjectSlugError:
            return _error(404, "Not found")
        index = lifecycle.project_index(self.factory_root, self.queue_path)
        source = index.get(project_id)
        if source is None:
            return _error(404, "Not found")
        return source

    def projects_page(self) -> Response:
        """The home page of project cards (AC-1): every project the
        factory knows, one card each, with the needs-you strip above."""
        config = lifecycle.load_config_for(self.factory_root)
        index = lifecycle.project_index(self.factory_root, self.queue_path)
        cards: list[str] = []
        acts: list["lifecycle.Act"] = []
        for project, source in index.items():
            summary = lifecycle.project_summary(
                self.factory_root, source, config=config)
            cards.append(_render_card(summary))
            acts.extend(summary.pending)
        return _page("projects", _render_strip(acts) + "\n" + "\n".join(cards))

    def project_page(self, project_id: str) -> Response:
        """One project's kanban (AC-2)."""
        found = self._project_source(project_id)
        if isinstance(found, Response):
            return found
        source = found
        # the index's invariant: a project with no refusal always has a
        # queue path (the repo's own, or the --queue)
        if source.repo_error is not None or source.queue is None:
            return _page(project_id,
                         _refused_section(project_id, source.repo_error))
        try:
            queue, _profile = lifecycle.load_project(
                source.queue, repo_root=source.repo)
        except (ContractError, OSError) as exc:
            return _page(project_id,
                         f'<section id="project-error">'
                         f'<h2>{_x(project_id)}</h2>'
                         f'<p class="card-error">the factory state is not '
                         f'readable: {_x(str(exc))}</p></section>')
        config = lifecycle.load_config_for(self.factory_root)
        summary = lifecycle.project_summary(
            self.factory_root, source, config=config, queue=queue)
        header = _project_header(summary, queue)
        return _page(project_id,
                     header + "\n" + _render_board(
                         project_id, self.factory_root, queue))

    def project_task_page(self, project_id: str, task_id: str) -> Response:
        """One task's drawer (AC-3): the contract, every attempt with
        its verdicts and findings, the trace, the PR, the cost."""
        found = self._project_source(project_id)
        if isinstance(found, Response):
            return found
        source = found
        # the index's invariant again: no refusal means a queue path
        if source.repo_error is not None or source.queue is None:
            return _page(project_id,
                         _refused_section(project_id, source.repo_error))
        try:
            queue, _profile = lifecycle.load_project(
                source.queue, repo_root=source.repo)
        except (ContractError, OSError) as exc:
            return _page(project_id,
                         f'<section id="project-error">'
                         f'<h2>{_x(project_id)}</h2>'
                         f'<p class="card-error">the factory state is not '
                         f'readable: {_x(str(exc))}</p></section>')
        task = next(
            (t for t in queue.get("tasks") or [] if t.get("id") == task_id),
            None)
        if task is None:
            return _error(404, "Not found")
        return _page(f"task {task_id}", _render_drawer(
            self.factory_root, project_id, task_id, task))

    def project_run_page(
        self, project_id: str, run_id: str,
    ) -> "Response | EventsRoute":
        """One run of one project — the F-31 run view over that
        project's own trace."""
        found = self._project_source(project_id)
        if isinstance(found, Response):
            return found
        source = found
        if source.repo_error is not None:
            return _page(project_id,
                         _refused_section(project_id, source.repo_error))
        path = trace_path(self.factory_root, project_id, run_id)
        if not path.is_file():
            return _error(404, "Not found")
        return self._render_run(path, run_id)

    def project_events_route(
        self, project_id: str, run_id: str, after: int = 0,
    ) -> "Response | EventsRoute":
        """The live events of one project's run — the SAME SSE transport
        and follower as ``/runs/<id>/events``, scoped to the project the
        URL names (AC-2: no second live transport)."""
        found = self._project_source(project_id)
        if isinstance(found, Response):
            return found
        source = found
        if source.repo_error is not None:
            # A refused repo has no trace to stream: 404, never an open.
            return _error(404, "Not found")
        path = trace_path(self.factory_root, project_id, run_id)
        if not path.is_file():
            return _error(404, "Not found")
        return EventsRoute(run_id, project_id, path, after)

    # -------------------------------------------------------------- runs

    def _trace_of(self, run_id: str) -> tuple[str, Path] | Response:
        try:
            project = self.project()
        except ContractError as exc:
            return self._contract_error(exc)
        path = trace_path(self.factory_root, project, run_id)
        if not path.is_file():
            return _error(404, "Not found")
        return project, path

    def events_route(self, run_id: str, after: int = 0) -> Response | EventsRoute:
        found = self._trace_of(run_id)
        if isinstance(found, Response):
            return found
        project, path = found
        return EventsRoute(run_id, project, path, after)

    def run_page(self, run_id: str) -> Response:
        found = self._trace_of(run_id)
        if isinstance(found, Response):
            return found
        _, path = found
        return self._render_run(path, run_id)

    def _render_run(self, path: Path, run_id: str) -> Response:
        """One run's page, from its trace path — the body both the
        F-31 run route (the --queue's own project) and F-68's
        project-scoped route render."""
        lines: list[str] = []
        read_trace(path, follow=False, out=lines.append)
        events = []
        for line in lines:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                events.append({"type": "trace_corrupt", "raw": line})
        # The live renderer consumes exactly these events; the page's
        # JavaScript builds the swim lanes from them.
        payload = json.dumps(events, ensure_ascii=False).replace("</", "<\\/")
        return _page(f"run {run_id}", f"""
<section id="run" data-run-id="{_esc(run_id)}">
<h2>run {_esc(run_id)}</h2>
<p id="stream-state">connecting…</p>
<div id="lanes"></div>
<noscript>
{_noscript_lanes(events)}
</noscript>
<script type="application/json" id="trace-events">{payload}</script>
<script src="/static/app.js"></script>
</section>""")

    def stream_events(
        self, route: EventsRoute, write: Callable[[bytes], None],
    ) -> None:
        """The SSE body (AC-4): the same follower as ``factory trace
        --follow`` — :func:`factory.trace.read_trace` with the same stop
        conditions (``run_end``, a run that is no longer live, a pruned
        trace) — with every trace line framed as one server-sent event.
        A vanished client ends the write and the stream; nothing is
        written to the factory root."""
        def send(line: str) -> None:
            if not _already_embedded(line, route.after):
                write(f"data: {line}\n\n".encode())

        run_dir = (
            self.factory_root / "runs"
            / project_component(route.project) / route.run_id
        )

        def live() -> bool:
            return run_dir.exists() and run_lease_held(self.queue_path)

        try:
            read_trace(route.trace, follow=True, out=send, live=live)
        except (OSError, TraceError):
            pass  # the client is gone (or the trace is corrupt): stop


def _after_seq(query: str) -> int:
    """The ``after`` cursor of an events URL: the last ``seq`` the page
    embedded. Anything but a non-negative integer means no cursor, so a
    bad value can only replay events, never hide them."""
    values = urllib.parse.parse_qs(query).get("after") or [""]
    return int(values[0]) if values[0].isdecimal() else 0


def _already_embedded(line: str, after: int) -> bool:
    """Whether the page already holds this trace line. ``run_end`` is
    never skipped: it is what closes the page's EventSource, which would
    otherwise reconnect to a finished run forever. A line with no usable
    ``seq`` is sent, since it can't be shown to be a duplicate."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return False
    seq = event.get("seq") if isinstance(event, dict) else None
    return (isinstance(seq, int) and seq <= after
            and event.get("type") != "run_end")


def _noscript_lanes(events: list[dict]) -> str:
    """The run view without JavaScript: the same lanes, as a plain list
    — phases in order, tool calls, gate evidence, tokens and cost."""
    phases: list[dict] = []
    current: dict | None = None
    for event in events:
        kind = event.get("type")
        if kind == "phase_start":
            current = {"name": event.get("phase", "?"), "tools": [],
                       "gates": [], "tokens": None, "cost": None}
            phases.append(current)
            continue
        if current is None:
            continue
        if kind == "phase_end":
            current["tokens"] = event.get("tokens")
        elif kind == "session_end":
            cost = event.get("cost_usd")
            if cost is not None:
                current["cost"] = cost
        elif kind == "tool_call":
            current["tools"].append(event)
        elif kind == "gate_check":
            current["gates"].append(event)

    sections = []
    for phase in phases:
        rows = []
        for tool in phase["tools"]:
            rows.append(
                f"<li class=\"tool {'ok' if tool.get('ok') else 'failed'}\">"
                f"<code>{_esc(tool.get('tool'))}</code> "
                f"{_esc(tool.get('args'))} → {_esc(tool.get('result'))}</li>")
        for gate in phase["gates"]:
            rows.append(
                f"<li class=\"gate {'ok' if gate.get('ok') else 'failed'}\">"
                f"gate check [{_esc(gate.get('layer'))}] "
                f"{_esc(gate.get('item'))}: {_esc(gate.get('note'))}</li>")
        spend = []
        tokens = phase["tokens"]
        if tokens:
            spend.append(
                f"tokens {tokens.get('input_tokens', 0)} in / "
                f"{tokens.get('output_tokens', 0)} out")
        if phase["cost"] is not None:
            spend.append(f"cost ${phase['cost']:.4f}")
        sections.append(
            f"<div class=\"lane\"><h3>{_esc(phase['name'])}</h3>"
            + (f"<p class=\"spend\">{' · '.join(spend)}</p>" if spend else "")
            + (f"<ul>{''.join(rows)}</ul>" if rows else "<p>no activity</p>")
            + "</div>")
    return "\n".join(sections) or "<p>no phases recorded</p>"


# ------------------------------------------------- project renders (F-68)

# The kanban columns (AC-2), in lifecycle order.
_COLUMNS = ("onboard", "draft", "approved", "running", "pr", "merged")


def _chips_html(pairs: "list[tuple[str, str]]") -> str:
    return "".join(
        f'<span class="chip" data-layer="{_esc(layer)}">'
        f"{_esc(layer)} {_esc(verdict)}</span>"
        for layer, verdict in pairs)


def _refused_section(project_id: str, error: "str | None") -> str:
    """A project whose recorded repo is refused: the refusal on the
    page, never a partial render, never an open."""
    return (
        f'<section id="project-refused"><h2>{_x(project_id)}</h2>'
        f'<p class="card-error">the recorded repo is refused: '
        f"{_x(error or 'no readable state recorded')}</p></section>")


def _render_card(summary: "lifecycle.ProjectSummary") -> str:
    """One project card (AC-1): name, stage, counts, week tokens and
    cost, open PRs, escalations, the run state — or its refusal."""
    name = summary.project if summary.project \
        else "(the --queue's project)"
    ordered = [value for value in _STATUS_ORDER if value in summary.counts]
    ordered += sorted(set(summary.counts) - set(_STATUS_ORDER))
    broken = bool(summary.repo_error or summary.load_error)
    if broken:
        counts_html = "<li>counts not readable (the state did not load)</li>"
        week_html = "<p class=\"week\">week tokens and cost: not readable</p>"
    elif not summary.counts:
        counts_html = "<li>no tasks recorded</li>"
        week_html = f'<p class="week">{summary.week_tokens:,} tokens this ' \
                    f"week · est. cost {_esc(summary.week_cost)}</p>"
    else:
        counts_html = "".join(
            f"<li>{_esc(value)}: {summary.counts[value]}</li>"
            for value in ordered)
        week_html = f'<p class="week">{summary.week_tokens:,} tokens this ' \
                    f"week · est. cost {_esc(summary.week_cost)}</p>"
    prs = "".join(
        f"<li>{_pr_link(entry['url'])}"
        + (" (escalation draft)" if entry["escalation_pr"] else "")
        + f" — {_x(entry['task'])}</li>"
        for entry in summary.open_prs)
    escalations = "".join(
        f"<li>{_x(row.get('id', '?'))}: "
        f"{_x(row.get('escalation') or 'no escalation recorded')}"
        + (f" — {_x(row['note'])}" if row.get("note") else "")
        + "</li>"
        for row in summary.escalations)
    if summary.newest_run_id:
        runs = (f'<a href="/projects/{_esc(summary.project)}/runs/'
                f'{_esc(summary.newest_run_id)}">'
                f"{_esc(summary.newest_run_id)}</a>")
    else:
        runs = "none recorded"
    if summary.project:
        heading = (f'<h2><a href="/projects/{_esc(summary.project)}">'
                   f"{_x(name)}</a></h2>")
    else:
        heading = f"<h2>{_x(name)}</h2>"
    error = ""
    if summary.repo_error or summary.load_error:
        error = (f'<p class="card-error">'
                 f"{_x(summary.repo_error or summary.load_error)}</p>")
    return (
        f'<section class="project-card" '
        f'data-project="{_esc(summary.project)}" '
        f'data-stage="{_esc(summary.stage)}" '
        f'data-own="{str(summary.own).lower()}">\n'
        f"{heading}\n"
        f'<p class="stage">stage: {_esc(summary.stage)}</p>\n'
        f'<ul class="counts">{counts_html}</ul>\n'
        f"{week_html}\n"
        + (f'<ul class="open-prs">{prs}</ul>\n' if prs else "")
        + (f'<ul class="escalations">{escalations}</ul>\n'
           if escalations else "")
        + '<p class="runs">run lease '
        + ("held" if summary.running else "not held")
        + f" · newest run: {runs}</p>\n"
        + error
        + "</section>")


def _render_strip(acts: "list[lifecycle.Act]") -> str:
    """The needs-you strip (AC-1): every pending owner act across
    projects, one line each, linking to where it is decided."""
    if not acts:
        return ('<section id="needs-you"><h2>needs you</h2>'
                "<p>nothing waits on you</p></section>")
    rows = []
    for act in acts:
        if act.kind == "merge":
            detail = _pr_link(act.detail)
        else:
            detail = _x(act.detail)
        target = (f"/projects/{_esc(act.project)}/tasks/{_esc(act.task)}"
                  if act.task else f"/projects/{_esc(act.project)}")
        task_attr = f' data-task="{_esc(act.task)}"' if act.task else ""
        rows.append(
            f'<li data-act="{_esc(act.kind)}" '
            f'data-project="{_esc(act.project)}"{task_attr}>'
            f"{_esc(act.kind)} · {_x(act.project)}"
            + (f" · {_x(act.task)}" if act.task else "")
            + f": {detail} "
            + f'<a href="{target}">open</a></li>')
    return ('<section id="needs-you"><h2>needs you</h2>'
            f'<ul class="acts">{"".join(rows)}</ul></section>')


def _project_header(
    summary: "lifecycle.ProjectSummary", queue: dict,
) -> str:
    """The project page's header (AC-2): the lifecycle checklist — what
    is on record for each stage of the project — plus the week's
    numbers and the first-pass outcome measures, the same
    :func:`factory.status.compute_metrics` numbers ``factory status``
    renders (no git history read: no subprocess during a request)."""
    tasks = queue.get("tasks") or []
    metrics = compute_metrics(queue)
    merged = sum(1 for task in tasks if is_merged(task))
    repo_line = ("the --queue's own project (serving its queue directly)"
                 if summary.own
                 else "recorded in the approval ledger")
    if summary.imports_refused is not None:
        kept = _x(summary.imports_refused.get("proposal_file")
                  or "not recorded")
        import_line = ("import review: read the refused import "
                       f"(kept output: {kept})")
    else:
        import_line = "no import recorded"
    checks = [
        ("repo", f"repo: {repo_line}"),
        ("import", f"import: {import_line}"),
        ("queue", f"queue: loads ({len(tasks)} tasks)"),
        ("running", "run lease: "
         + ("held — a run is live" if summary.running else "not held")),
        ("pr", f"open PR(s): {len(summary.open_prs)}"),
        ("merged", f"merged PR(s): {merged}"),
    ]
    checklist = "".join(
        f'<li data-check="{_esc(key)}">{_esc(line)}</li>'
        for key, line in checks)
    interventions = metrics["interventions_per_task"]
    rounds = metrics["review_rounds_per_attempt"]
    per_pr = metrics["tokens_per_merged_pr"]
    numbers = " · ".join((
        "interventions per task: "
        + (f"{interventions:.2f}" if interventions is not None
           else "no attempts yet"),
        "review rounds per attempt: "
        + (f"{rounds:.2f}" if rounds is not None else "no attempts yet"),
        "tokens per merged PR: "
        + (f"{per_pr:,}" if per_pr is not None else "no merged PRs yet"),
    ))
    return (
        f'<section id="project-header">\n'
        f"<h2>project {_x(summary.project)}</h2>\n"
        f'<ul id="lifecycle-checklist">{checklist}</ul>\n'
        f'<p class="week">{summary.week_tokens:,} tokens this week · '
        f"est. cost {_esc(summary.week_cost)}</p>\n"
        f'<p class="metrics">{numbers}</p>\n'
        f"</section>")


def _render_task_card(
    project_id: str, root: Path, task: dict, *, offer_live: bool,
) -> str:
    """One kanban card (AC-2): id, size, risk flags, the L0–L4 chips,
    PR link and CI state when it has one, the latest attempt's tokens
    and minutes — and, for the one live task, the attributes the page's
    script wires its event stream to."""
    tid = str(task.get("id", "?"))
    budget = task.get("budget") or {}
    size = str(budget.get("size") or "?")
    risk = task.get("risk") or []
    attempts = task.get("attempts") or []
    latest = attempts[-1] if attempts and isinstance(
        attempts[-1], dict) else None
    links = task.get("links") or {}
    pr_html = ""
    if links.get("pr"):
        pr_html = f'<span class="pr">{_pr_link(str(links["pr"]))}'
        ci = lifecycle.ci_state(task)
        if ci:
            pr_html += f' · <span class="ci">{_esc(ci)}</span>'
        pr_html += "</span>"
    spend = ""
    if latest is not None:
        spend = (f'<span class="spend">{_tokens([latest]):,} tokens'
                 f" · {lifecycle.attempt_minutes(latest)}</span>")
    live = ""
    if offer_live and task.get("status") == "in_progress" \
            and latest is not None and isinstance(latest.get("run_id"), str):
        live = (f' data-board-project="{_esc(project_id)}"'
                f' data-run-id="{_esc(latest["run_id"])}"')
    risk_html = (f'<span class="risk">{_x(", ".join(risk))}</span>'
                 if risk else "")
    return (
        f'<li class="task-card" data-task="{_esc(tid)}"'
        + (' data-escalated="true"'
           if task.get("status") == "needs_human" else "")
        + live
        + f' data-size="{_esc(size)}">\n'
        f'<span class="task-id">{_esc(tid)}</span> {_x(task.get("title", ""))}'
        f'<a class="drawer-link" '
        f'href="/projects/{_esc(project_id)}/tasks/{_esc(tid)}">detail</a>'
        f"\n{risk_html}\n"
        f'<span class="chips">'
        f"{_chips_html(lifecycle.task_chips(root, project_id, task))}</span>\n"
        + pr_html + "\n"
        + spend + "\n"
        + "</li>")


def _render_board(project_id: str, root: Path, queue: dict) -> str:
    """The kanban (AC-2): one column per lifecycle position, every task
    in place (an escalation flagged), a trailing group for statuses the
    dashboard has not caught up with — grouped, never dropped."""
    tasks = queue.get("tasks") or []
    buckets: dict[str, list[dict]] = {column: []
                                      for column in _COLUMNS}
    other: list[dict] = []
    for task in tasks:
        column = lifecycle.column_of(task)
        if column is None:
            other.append(task)
        else:
            buckets[column].append(task)
    sections: list[str] = []
    live_given = False
    for column in _COLUMNS:
        cards = []
        for task in buckets[column]:
            cards.append(_render_task_card(
                project_id, root, task,
                offer_live=column == "running" and not live_given))
            if column == "running" and task.get("status") == "in_progress":
                live_given = True
        sections.append(
            f'<section class="column" id="column-{_esc(column)}" '
            f'data-column="{_esc(column)}"><h2>{_esc(column)} '
            f'({len(buckets[column])})</h2>'
            + (f'<ul class="tasks">{"".join(cards)}</ul>' if cards
               else "<p>empty</p>")
            + "</section>")
    if other:
        items = "".join(
            f"<li>{_x(task.get('id', '?'))} "
            f"({_esc(task.get('status', '?'))})</li>"
            for task in other)
        sections.append(
            f'<section class="column" id="column-other"><h2>other '
            f'({len(other)})</h2><ul>{items}</ul></section>')
    return "\n".join(sections)


def _render_attempt(
    root: Path, project_id: str, number: int, attempt: dict,
) -> str:
    """One attempt in the drawer (AC-3): the one-line summary first,
    the verdict chips, the findings from the records, and the trace for
    its run below."""
    summary = lifecycle.attempt_summary(number, attempt)
    verdicts = lifecycle.layer_verdicts(root, project_id, attempt)
    # F-54: the chips follow the record's layers — the built-ins, then
    # any extra layer the stored report carries.
    chips = _chips_html([
        (layer, verdicts.get(layer) or "not recorded")
        for layer in verdicts
    ])
    rows = []
    for source_name, finding in lifecycle.attempt_findings(
            root, project_id, attempt):
        parts = []
        if finding.get("id"):
            parts.append(f'<span class="id">{_x(finding["id"])}</span>')
        if finding.get("severity"):
            parts.append(
                f'<span class="severity">{_x(finding["severity"])}</span>')
        if finding.get("escalation"):
            parts.append(
                f'<span class="severity">{_x(finding["escalation"])}</span>')
        text_value = (finding.get("text")
                      if finding.get("text") is not None
                      else finding.get("note"))
        rows.append(
            f'<p class="finding" data-source="{_esc(source_name)}">'
            f'<span class="source">{_esc(source_name)}</span> '
            + " ".join(parts)
            + f" {_x(text_value or '')}</p>")
    repair = ""
    if isinstance(attempt.get("lint_repair"), dict):
        repair_data = attempt["lint_repair"]
        repair = (
            '<p class="repair">lint repair ('
            + _x(", ".join(str(command)
                           for command in repair_data.get("commands") or []))
            + f", {repair_data.get('turns', '?')} turns, "
            + f"{_x(repair_data.get('outcome', '?'))})</p>")
    return (
        f'<section class="attempt" data-attempt="{number}">\n'
        f'<p class="attempt-summary">{_x(summary)}</p>\n'
        f'<p class="chips">{chips}</p>\n'
        + repair + "\n"
        + ("\n".join(rows) + "\n" if rows else "")
        + _attempt_trace(root, project_id, attempt)
        + "\n</section>")


def _attempt_trace(root: Path, project_id: str, attempt: dict) -> str:
    """The attempt's run trace, embedded as the run page renders it,
    with the link to that run's own page; honest wording when the
    records hold none."""
    run_id = attempt.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return '<p class="trace">no run recorded for this attempt</p>'
    if not RUN_ID_RE.fullmatch(run_id):
        return (f'<p class="trace">run {_x(run_id)} (its id does not '
                f"name a trace)</p>")
    path = trace_path(root, project_id, run_id)
    if not path.is_file():
        return (f'<p class="trace">no trace recorded for run '
                f"{_x(run_id)}</p>")
    lines: list[str] = []
    try:
        read_trace(path, follow=False, out=lines.append)
    except (OSError, TraceError):
        return (f'<p class="trace">the trace for run {_x(run_id)} is '
                f"unreadable</p>")
    events = []
    for line in lines:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            events.append({"type": "trace_corrupt", "raw": line})
    link = (f'/projects/{_esc(project_id)}/runs/{_esc(run_id)}')
    return (f'<div class="trace"><p>trace: '
            f'<a href="{link}">{_esc(run_id)}</a></p>\n'
            + _noscript_lanes(events) + "</div>")


def _render_drawer(
    root: Path, project_id: str, task_id: str, task: dict,
) -> str:
    """The task drawer (AC-3): the contract exactly as
    :func:`factory.approve.render_contract` shows it, then every attempt
    with its summary, verdicts, findings and trace; the PR when the
    records hold one. All session text through :func:`_x`."""
    from factory.approve import render_contract

    links = task.get("links") or {}
    pr_html = ""
    if links.get("pr"):
        pr_html = f'<p class="pr">PR: {_pr_link(str(links["pr"]))}</p>'
    contract = (
        f'<pre class="contract">{_x(render_contract(task))}</pre>')
    attempts = task.get("attempts") or []
    rows = "\n".join(
        _render_attempt(root, project_id, number, attempt)
        for number, attempt in enumerate(attempts, start=1))
    chips = _chips_html(lifecycle.task_chips(root, project_id, task))
    return (
        f'<section id="task-drawer" data-project="{_esc(project_id)}" '
        f'data-task="{_esc(task_id)}">\n'
        f"<h2>{_x(task_id)}</h2>\n"
        f'<p class="chips">{chips}</p>\n'
        + pr_html + "\n"
        + contract + "\n"
        + (rows if rows else "<p>no attempts recorded</p>")
        + "\n</section>")


# ------------------------------------------------------------ HTTP shell


class _Handler(http.server.BaseHTTPRequestHandler):
    """The thin shell: gate (host, method), route, send — nothing else.
    Logging is silenced: the dashboard runs next to a prompt, not a
    log file."""

    server_version = "factory-dashboard/0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    @property
    def dashboard(self) -> Dashboard:
        # http.server stubs don't know the attached dashboard attribute
        # (narrow, rule-named; F-51/A-7)
        return self.server.dashboard  # pyright: ignore[reportAttributeAccessIssue]

    def _send(self, response: Response) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        for name, value in response.headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(response.body)

    def _stream(self, route: EventsRoute) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def write(payload: bytes) -> None:
            self.wfile.write(payload)
            self.wfile.flush()

        try:
            self.dashboard.stream_events(route, write)
        except OSError:
            pass  # the reader hung up mid-stream: done

    def do_GET(self) -> None:
        deny = self.dashboard.authorize("GET", self.headers.get("Host"))
        if deny is None:
            try:
                routed = self.dashboard.get(self.path)
            except Exception:  # noqa: BLE001 — a broken render is a 500,
                routed = _error(500, "Internal error")  # never a dropped
            if isinstance(routed, EventsRoute):  # connection
                self._stream(routed)
                return
            deny = routed
        self._send(deny)

    def _refuse(self) -> None:
        deny = self.dashboard.authorize(self.command, self.headers.get("Host"))
        if deny is not None:
            self._send(deny)
            return
        # A GET-shaped method that is not GET cannot happen; answer the
        # policy directly rather than route it.
        self._send(Response(405, b"GET only\n",
                            "text/plain; charset=utf-8", (("Allow", "GET"),)))

    def __getattr__(self, name: str) -> Any:
        # http.server answers 501 for a method with no do_<METHOD>, so every
        # method but GET resolves here: AC-2 says all of them get 405.
        if name.startswith("do_"):
            return self._refuse
        raise AttributeError(name)


class DashboardServer(http.server.ThreadingHTTPServer):
    """The dashboard's HTTP server: bound to 127.0.0.1 (AC-1), one
    thread per connection so a held-open event stream never starves a
    second request."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, factory_root: Path | str, queue: Path | str,
                 port: int) -> None:
        self.dashboard = Dashboard(factory_root, queue)
        super().__init__(("127.0.0.1", port), _Handler)
        self.dashboard.port = self.server_address[1]


def make_server(factory_root: Path | str | None = None,
                queue: Path | str | None = None,
                port: int = DEFAULT_PORT) -> DashboardServer:
    """Bind the dashboard server on ``127.0.0.1:<port>`` (port 0 lets the
    OS pick). Serving is the caller's job: ``serve_forever()`` for the
    CLI, a thread for a test."""
    if factory_root is None:
        # CALL-time lookup (F-63 R1): a default ARGUMENT binds at import,
        # beyond the reach of any later patch — the suite's factory-root
        # pin depends on this resolution happening here.
        factory_root = FACTORY_ROOT_DEFAULT
    queue_path = (Path(queue) if queue is not None
                  else Path(factory_root) / ".factory" / "tasks.json")
    return DashboardServer(factory_root, queue_path, port)
