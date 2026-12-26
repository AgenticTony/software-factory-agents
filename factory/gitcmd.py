"""The ONE place the package starts git (F-55, AC-3; the reviewer's ruling of 2026-12-23 05:46).

A leaf: it imports no module of the package. ``GIT_HARDENING`` is defined here and nowhere else
(it stood in ``factory/runs.py`` until F-55's S3-2; the modules that harden a call by hand import
it from here). Every other module that starts git goes
through :func:`run`, :func:`run_argv`, :func:`popen_argv` or :func:`argv` here, passing
EXACTLY what it passed to ``subprocess`` before -- the words after ``git``, and each option
it used, by name. A site that ran plain git passes ``hardened=False`` (the default); one
that hardened its call passes ``hardened=True``. Nothing else changes: the argv and the
keyword arguments that reach ``subprocess`` are the site's own. The guard of AC-3 holds
that no git starts anywhere else, and each converted site is proven by recording what
reached ``subprocess`` before and after.

Three parameters are three-state on purpose -- a site that named no ``check``, no ``text``
and no capture must pass none: ``check`` -- ``None`` passes nothing, ``True`` and ``False``
pass exactly that; ``text`` -- ``None`` passes nothing (bytes), ``True`` passes
``text=True``; ``capture`` -- ``False`` passes nothing, ``True`` passes
``capture_output=True``. Every other parameter is passed only when it is not ``None``.

Hardening the sites that run plain git is NOT this module's to decide (F-55 is a
refactor): a site passes ``hardened`` as it ran.
"""
from __future__ import annotations

import subprocess
from typing import Sequence

# Every git command the orchestrator runs outside the sandbox disables hooks
# and fsmonitor: a hook planted inside a run (or a stale one from a bypassed
# deny) must never execute with the orchestrator's credentials. Sessions
# inside the sandbox can't rewrite .git/hooks or .git/config either (the
# sandbox settings deny both), so this is the outer layer of the same rule.
GIT_HARDENING = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


def argv(args: Sequence[str], *, hardened: bool = False) -> list[str]:
    """The whole command: ``git``, its hardening when asked, then the site's own words."""
    return ["git", *(GIT_HARDENING if hardened else ()), *args]


def _options(check, capture, text, cwd, env, input, timeout, errors) -> dict:
    """The keyword arguments the site used, and no other."""
    kwargs: dict = {}
    if check is not None:
        kwargs["check"] = check
    if capture:
        kwargs["capture_output"] = True
    if text is not None:
        kwargs["text"] = text
    if cwd is not None:
        kwargs["cwd"] = cwd
    if env is not None:
        kwargs["env"] = env
    if input is not None:
        kwargs["input"] = input
    if timeout is not None:
        kwargs["timeout"] = timeout
    if errors is not None:
        kwargs["errors"] = errors
    return kwargs


def run(
    args: Sequence[str], *, hardened: bool = False, check: bool | None = None,
    capture: bool = False, text: bool | None = None, cwd=None, env=None, input=None,
    timeout=None, errors=None,
) -> subprocess.CompletedProcess:
    """Git run to its end: the site's words, hardened or plain, and exactly the options
    the site used."""
    return subprocess.run(
        argv(args, hardened=hardened),
        **_options(check, capture, text, cwd, env, input, timeout, errors))


def run_argv(
    argv_: Sequence[str], *, check: bool | None = None, capture: bool = False,
    text: bool | None = None, cwd=None, env=None, input=None, timeout=None, errors=None,
) -> subprocess.CompletedProcess:
    """A whole command run to its end: for the thin layers whose contract is an argv
    (``remote_call`` takes git and gh alike)."""
    return subprocess.run(
        list(argv_), **_options(check, capture, text, cwd, env, input, timeout, errors))


def popen_argv(
    argv_: Sequence[str], *, stdin=None, stdout=None, stderr=None, cwd=None, env=None,
    start_new_session: bool | None = None,
) -> subprocess.Popen:
    """A whole command started and left running: for the thin layers whose contract is
    an argv and a stream (the credential scan)."""
    kwargs: dict = {}
    for name, value in (("stdin", stdin), ("stdout", stdout), ("stderr", stderr),
                        ("cwd", cwd), ("env", env)):
        if value is not None:
            kwargs[name] = value
    if start_new_session is not None:
        kwargs["start_new_session"] = start_new_session
    return subprocess.Popen(list(argv_), **kwargs)
