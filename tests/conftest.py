"""Suite-wide guards for the environment the tests run in."""

import functools
import os
from pathlib import Path

import pytest

import factory

_REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _no_ambient_spend(monkeypatch):
    """F-51 round 1, finding m7: without the explicit live opt-in, NO test
    can spend on a model — goal-level, not just test_f06's own gating.

    The keychain lookup is stubbed to "not found" and any ambient
    ANTHROPIC_AUTH_TOKEN / ANTHROPIC_BASE_URL is stripped from the test
    environment, so a future ungated real-session test fails to
    AUTHENTICATE instead of spending. F-59: the lookup lives in the ONE
    resolver (factory.provider) — the guard stubs the resolver's seam and
    strips the per-provider ambient credential names (the Bedrock bearer
    token) with them. (It used to stub ``factory.session._keychain_token``
    too: a delegate nothing reads since F-59 — every reader goes through
    the resolver — so that patch reached nothing. F-55's seam guard
    flagged it.) With ``FACTORY_LIVE_TESTS=1`` the guard stands down (the
    owner opted in; the f06 live halves then run on the real credential).
    Tests that need their own shapes still monkeypatch on top, as before.
    """
    if os.environ.get("FACTORY_LIVE_TESTS") == "1":
        return
    import factory.provider as provider_module

    monkeypatch.setattr(provider_module, "_keychain_token",
                        lambda service: None)
    for name in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                 "AWS_BEARER_TOKEN_BEDROCK"):
        monkeypatch.delenv(name, raising=False)



@pytest.fixture(autouse=True)
def _fresh_credential_registry():
    """F-133: the sandbox's env boundary refuses a credential this
    process's resolver returned — remembered by digest, for as long as
    the process lives. Right for one factory run; wrong for a test
    worker, where every test shares one process: a token one test
    resolved would refuse the same characters in a later test, by order
    alone. The registry is emptied before every test, so none inherits
    another's.

    ``tests/test_f133.py::test_the_credential_registry_is_emptied_before_every_test``
    runs a child pytest on this file to prove the harness applies it.
    Nothing to empty (a tree without the registry): nothing is done.
    """
    import factory.provider as provider_module

    registry = getattr(provider_module, "_REAL_CREDENTIAL_DIGESTS", None)
    if registry is not None:
        registry.clear()


@pytest.fixture(autouse=True)
def _no_registry_network(monkeypatch):
    """F-71: no test may reach a package registry. The registry client's
    ONE network seam fails closed (an unreachable registry) unless the
    test injects its own stub at the client's construction — the same
    posture as _no_ambient_spend: an unstubbed reach is a deterministic
    in-test failure, never live network traffic."""
    try:
        import factory.registry as registry_module
    except ImportError:
        return  # pre-F-71 tree (red-first runs)

    def _unreachable(ecosystem, name):
        raise registry_module.RegistryError(
            f"{ecosystem} registry unreachable: the test suite never "
            "touches the network (stub get_json to answer for a package)"
        )

    monkeypatch.setattr(registry_module, "_http_get_json", _unreachable)


@pytest.fixture(autouse=True)
def _pin_factory_root_default(monkeypatch, tmp_path):
    """F-63: no test may write into the real ~/factory — including the
    approval ledger.

    ``factory approve``/reconcile (approve.py), the importer session's
    profile check (importer.py) and the ledger's own default resolution
    (approvals.py) each hold their own binding of
    ``FACTORY_ROOT_DEFAULT``; a test that exercises them without an
    explicit ``--factory-root`` (or its own pin, as
    test_importer_project_name's ``_pin_default_root`` does) would
    otherwise append approval entries to the OWNER'S real ledger. The
    per-test pin below is the floor; a test's own later monkeypatch
    still wins.
    """
    from _support.f63 import pin_factory_root_default

    pin_factory_root_default(
        monkeypatch, tmp_path / "factory-default-root"
    )


def pytest_configure(config: pytest.Config) -> None:
    """Refuse to run the suite against another checkout's code.

    This repo is usually installed editable into a shared environment. A
    worktree's bare ``pytest`` then imports ``factory`` from whatever
    checkout the editable install points at, not the one under test, so
    every result is about another branch — and one test fails as an
    apparent sandbox regression. Fail loudly before the first test
    collects, with the remedy in the message.
    """
    factory_path = Path(factory.__file__).resolve()
    if _REPO_ROOT not in factory_path.parents:
        raise pytest.UsageError(
            f"factory imported from {factory_path}, not the repo under test "
            f"({_REPO_ROOT}): a shared editable install is shadowing this "
            "checkout. Run the suite from this repo as `python -m pytest` "
            "or with PYTHONPATH=., or give this checkout its own "
            "environment."
        )
    _guard_nested_sandbox()


def _guard_nested_sandbox() -> None:
    """INC-007: skip sandbox-spawning tests only when the suite runs nested.

    macOS cannot apply a seatbelt profile from inside one, so a sandboxed
    run of this suite (the L0 gate runs it inside the F-05 sandbox, F-10
    AC-11) can never spawn a second srt. Tests that reach for
    run_sandboxed would fail on the kernel's refusal, not on the code
    under test; they skip instead. The probe is the environment's truth:
    an agent inside its sandbox cannot forge it — nothing it does makes
    applying a second profile succeed — and "nested" needs both the
    kernel's refusal and the kernel reporting this process sandboxed.

    A probe that fails any other way on a host raises SandboxError, and
    the run stops here with a usage error: a broken seatbelt stack must
    fail the suite, never quietly skip the sandbox tests (README /
    CLAUDE.md: F-05 tests fail, never skip; review of #56/#57).

    functools.wraps carries the real function's identity onto the
    wrapper, so introspection tests (docstring contracts) still see the
    truth.
    """
    from factory import sandbox as sandbox_module

    try:
        can_apply = sandbox_module.can_apply_seatbelt()
    except sandbox_module.SandboxError as exc:
        raise pytest.UsageError(
            f"INC-007 seatbelt probe failed on this host: {exc}. The F-05 "
            "sandbox tests fail, never skip — fix the host's sandbox stack "
            "(README, Setup)."
        ) from exc
    if can_apply:
        return

    global _NESTED_SANDBOX
    _NESTED_SANDBOX = True

    def _nested_unavailable(*args, **kwargs):
        pytest.skip("nested seatbelt cannot apply a profile (INC-007)")

    sandbox_module.run_sandboxed = functools.wraps(
        sandbox_module.run_sandboxed
    )(_nested_unavailable)


# F-55 AC-6: no test the base collected may be skipped or xfailed that a run
# at the base ran. The static census (_support.f55.static_skips) sees marks
# and direct calls; a skip raised from a helper, a fixture or a hook shows
# only as an OUTCOME. So every skipped or xfailed node id of the run is
# recorded, and when the run ends the xdist controller holds the base's own
# tests among them against what the base left not run
# (tests/_support/f55_skips_base.txt) and against the ids it collected
# (tests/_support/f55_ids_base.txt). A test added since the base is not
# judged: it may skip by its own declared condition.
_OUTCOMES: set = set()
_NESTED_SANDBOX = False


def pytest_runtest_logreport(report) -> None:
    from _support import f55

    f55.note_outcome(_OUTCOMES, report)


def pytest_collectreport(report) -> None:
    from _support import f55

    if report.outcome == "skipped":  # a module skipped at import
        _OUTCOMES.add(f55.opaque_id(f"collect:{report.nodeid}"))


def pytest_sessionfinish(session, exitstatus) -> None:
    if getattr(session.config, "workerinput", None) is not None:
        return  # an xdist worker sees only its own tests: the controller judges
    if _NESTED_SANDBOX:
        return  # inside the factory's sandbox the seatbelt tests skip by design (INC-007)
    try:
        from _support import f55

        problems = f55.outcome_violations(_OUTCOMES)
    except Exception as exc:  # noqa: BLE001 — a broken check fails the run, readably
        problems = [f"the skip-outcome check itself failed: {type(exc).__name__}: {exc}"]
    if not problems:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_sep("=", "F-55: skipped or xfailed now; a run at the base ran them")
        for line in problems:
            reporter.write_line(line)
    session.exitstatus = 1
