"""The project profile's loader and its checks (F-02, and the work orders that extended it).

``load_profile`` reads a ``project.yaml`` and refuses it at load unless it is schema-valid and
semantically sound: readable globs and regexes, a toolkit of admitted index entries that seats
only narrow, a runner-config policy that only widens, a model stack inside what the project
approved.

F-55 (AC-2) moved this chain here from ``factory/contract.py``: that module no longer imports
``factory.toolkit``, and the contract/toolkit cycle is broken. The validators both documents
share stay in ``factory/contract.py``; the rule surfaces here are fingerprinted with
contract.py's (:func:`factory.epochs.fingerprint_surfaces`). Any failure raises ContractError
with a message a human can act on.
"""

from pathlib import Path
from typing import Any

import yaml

from factory.contract import (
    SCHEMA_DIR,
    ContractError,
    allowlist_host_violations,
    apply_profile_defaults,
    budget_caps,
    control_string_violations,
    provider_semantic_violations,
    read_file,
    scope_pattern_error,
    validate_against_schema,
)
from factory.runs import ProjectSlugError, project_component


def profile_semantic_violations(data: dict, origin: str, *,
                                 toolkit_root: Path | str | None = None,
                                 ) -> "list[tuple[str, str]]":
    """Every profile semantic violation as ``(check tag, message)``.

    The all-errors mode behind :func:`_check_profile_semantics` (F-66
    AC-2: ``factory doctor`` collects ALL violations). Same checks,
    same messages, same order. Tags: ``provider``/``allowlist`` (→
    F-59's epoch), ``floor`` (F-71 — unregistered, attributes to the
    baseline), ``scope`` (F-65's generated-glob rule); everything else
    is baseline.
    """
    out: "list[tuple[str, str]]" = []
    # F-100 AC-3 (epoch 5): a client project with no recorded
    # restriction answer refuses to load, naming the missing answer —
    # the onboarding question is always asked, never assumed. Total over
    # malformed shapes: a non-dict model_restrictions IS the missing
    # answer, and a dict with a bad value still fails the schema check
    # above, so this arm cannot crash on any shape.
    if data.get("data_owner", "self") == "client" and not isinstance(
            data.get("model_restrictions"), dict):
        out.append(("model_restrictions", (
            f"{origin}: a client project (data_owner: client) carries no "
            "model_restrictions answer — the onboarding question (does "
            "the client restrict which AI models may process the code, "
            "or where it runs?) is always asked, never assumed; record "
            "the answer (none | no_china | contained, with who answered "
            "and when) and re-approve the profile (F-100 AC-3, replacing "
            "F-59's blanket client/zai refusal)"
        )))
    out.extend(("provider", message)
               for message in provider_semantic_violations(data, origin))
    # F-71 AC-3: a budget floor above the task schema's F-64 caps would
    # refuse every contract (nothing could satisfy it), so it refuses at
    # load, the field named.
    floor = data.get("budget_floor")
    if isinstance(floor, dict):
        for field, cap in budget_caps().items():
            value = floor.get(field)
            if isinstance(value, int) and not isinstance(value, bool) \
                    and value > cap:
                out.append(("floor", (
                    f"{origin}: budget_floor.{field} is {value}, above the "
                    f"task budget cap of {cap} (F-64) — a floor no contract "
                    "can satisfy; lower the floor or raise the cap by owner "
                    "decision"
                )))
    # Total over malformed shapes (F-66 R2): non-dict sentinels/paths
    # and non-sized sentinel values read as empty — the schema describes
    # the shape; these checks never crash on it.
    sentinels_value = data.get("sentinels")
    sentinels = sentinels_value if isinstance(sentinels_value, dict) else {}
    paths_value = data.get("paths")
    paths = paths_value if isinstance(paths_value, dict) else {}
    risk_globs_value = paths.get("risk")
    risk_globs = risk_globs_value if isinstance(risk_globs_value, dict) \
        else {}
    for flag, entries in sentinels.items():
        if not risk_globs.get(flag):
            count = len(entries) if hasattr(entries, "__len__") else 0
            out.append(("baseline", (
                f"{origin}: sentinels.{flag} has no paths.risk globs, so its "
                f"{count} sentinel(s) could never run — add "
                f"paths.risk.{flag} globs or drop the sentinels key "
                "(a skipped-forever sentinel reads as checked when it can't be)"
            )))
    # F-65 AC-4: generated-path globs obey the declared-scope rules —
    # a catch-all or climbing pattern would widen every task's scope
    # implicitly, so it refuses at load, the pattern named.
    generated = paths.get("generated")
    if isinstance(generated, list):
        for pattern in generated:
            reason = scope_pattern_error(pattern)
            if reason is not None:
                out.append(("scope", (
                    f"{origin}: paths.generated pattern {pattern!r} {reason} "
                    "(F-65)"
                )))
    # F-62 AC-3: the profile's name feeds the same factory-root path
    # builders the queue's project does; the schema's ``^…$`` pattern
    # admits a trailing newline (Python re ``$``), so the fullmatch
    # here is the load-bearing spelling (queue-side: validate_queue).
    # Runs BEFORE the control-string walk (F-63 R2-1) so a bad name gets
    # the slug refusal that NAMES the value, not the control-character
    # one that names the key path — the slug rule subsumes controls.
    if "name" in data:
        try:
            project_component(data["name"])
        except ProjectSlugError as exc:
            out.append(("baseline", f"{origin}: {exc}"))
    # F-63 AC-3: exact-host egress entries, refused at load (see
    # _check_allowlist_hosts).
    out.extend(("allowlist", message)
               for message in allowlist_host_violations(data, origin))
    # F-128 AC-1: verify declaration semantic checks (non-blank command and
    # health_check, relative in-checkout evidence/files paths, no duplicates).
    verify_cfg = data.get("verify")
    if isinstance(verify_cfg, dict):
        for field_name in ("command", "health_check"):
            val = verify_cfg.get(field_name)
            if isinstance(val, str) and not val.strip():
                out.append(("verify", f"{origin}: verify.{field_name} must not be blank (F-128)"))
        ev_list = verify_cfg.get("evidence")
        if isinstance(ev_list, list):
            seen_ev: set[str] = set()
            for item in ev_list:
                if not isinstance(item, str) or not item.strip():
                    out.append((
                        "verify",
                        f"{origin}: verify.evidence entry must be a non-empty "
                        "relative path (F-128)",
                    ))
                    continue
                p = Path(item)
                if p.is_absolute() or ".." in p.parts:
                    out.append((
                        "verify",
                        f"{origin}: verify.evidence path {item!r} must stay "
                        "inside the checkout (F-128)",
                    ))
                if item in seen_ev:
                    out.append((
                        "verify",
                        f"{origin}: verify.evidence lists {item!r} twice (F-128)",
                    ))
                seen_ev.add(item)
        files_list = verify_cfg.get("files")
        if isinstance(files_list, list):
            for item in files_list:
                if not isinstance(item, str) or not item.strip():
                    out.append((
                        "verify",
                        f"{origin}: verify.files entry must be a non-empty "
                        "relative path (F-128)",
                    ))
                    continue
                p = Path(item)
                if p.is_absolute() or ".." in p.parts:
                    out.append((
                        "verify",
                        f"{origin}: verify.files path {item!r} must stay "
                        "inside the checkout (F-128)",
                    ))
    # F-63 R2-1(b): no control character in ANY profile string — the
    # profile feeds the approval prompt and the run's own paths.
    out.extend(("baseline", message)
               for message in control_string_violations(
                   data, origin, "profile", free_text_newline=False))
    # F-40 AC-2: a sandbox.toolchain entry that would open the home or a
    # credential location refuses the profile at load — the list is
    # owner-approved security content (the `sandbox` group), so nothing
    # unsafe may wait for the run to find. The fence itself lives in
    # factory.sandbox beside the carve-outs it fences (no cycle: that
    # module imports nothing from this one).
    from factory.sandbox import toolchain_entry_violations

    sandbox_section = data.get("sandbox")
    toolchain = ((sandbox_section or {}).get("toolchain")
                 if isinstance(sandbox_section, dict) else None)
    if isinstance(toolchain, list):
        out.extend(("baseline", f"{origin}: {message}")
                   for message in toolchain_entry_violations(toolchain))
    try:
        toolkit_section = data.get("toolkit")
        if toolkit_section is None or isinstance(toolkit_section, dict):
            _check_profile_toolkit(toolkit_section, origin,
                                   toolkit_root=toolkit_root)
        # a non-dict toolkit section is the schema's to describe (F-66
        # R2: total, never a crash)
    except ContractError as exc:
        out.append(("baseline", str(exc)))
    # F-126: the gate rule modes — judged in the registry, refused here.
    from factory.gatemodes import gates_violations

    out.extend(("baseline", message) for message in gates_violations(data, origin))
    # F-127: diff-triggered reliability checklist — shape, globs, regexes
    # and source shapes only (no git call at load).
    from factory.checklist import checklist_semantic_violations

    out.extend(
        ("baseline", message)
        for message in checklist_semantic_violations(data, origin)
    )
    return out


def _check_profile_semantics(data: dict, origin: str, *,
                             toolkit_root: Path | str | None = None) -> None:
    """Readable front-end checks on a parsed profile (schema backs them).

    Args:
        data: The parsed profile mapping.
        origin: Profile path, for the error message.
        toolkit_root: Toolkit index root for the ``toolkit`` names check
            (F-22 AC-6); default the factory checkout's ``toolkit/``.

    Raises:
        ContractError: On the first semantic violation found.
    """
    violations = profile_semantic_violations(
        data, origin, toolkit_root=toolkit_root)
    if violations:
        raise ContractError(violations[0][1])


def _check_profile_toolkit(section: Any, origin: str, *,
                           toolkit_root: Path | str | None) -> None:
    """F-22 AC-6: every toolkit name in a profile must be an index entry
    of the right kind, and a seat section may only narrow (a subset of
    the project's own lists) — never widen. Unknown or unvetted names
    refuse the profile at load, exactly as F-02 refuses invalid state.

    The import stays inside the function, as it stood in
    factory/contract.py: only a profile with a ``toolkit`` section
    pays for it. (F-55 moved this check to factory/profile.py, which
    nothing of factory.toolkit imports: there is no cycle to defer.)
    """
    if section is None:
        return
    from factory.toolkit import ToolkitError, default_toolkit_dir, load_index

    root = Path(toolkit_root) if toolkit_root is not None else default_toolkit_dir()
    try:
        index = load_index(root)
    except ToolkitError as exc:
        raise ContractError(f"{origin}: {exc}") from exc
    kinds: dict[str, str] = {
        entry["name"]: entry["kind"] for entry in index["items"]
    }
    lists = (("skills", "skill"), ("plugins", "plugin"),
             ("mcp_servers", "mcp_server"))
    for key, kind in lists:
        for name in section.get(key) or []:
            if name not in kinds:
                raise ContractError(
                    f"{origin}: toolkit.{key} names {name!r}, which is not "
                    f"in the toolkit index ({root / 'index.yaml'}) — every "
                    "toolkit name must be an admitted index entry (F-22 AC-6)"
                )
            if kinds[name] != kind:
                raise ContractError(
                    f"{origin}: toolkit.{key} names {name!r}, which is a "
                    f"{kinds[name]} in the index, not a {kind}"
                )
    for seat, seat_section in (section.get("seats") or {}).items():
        for key, _kind in lists:
            widened = sorted(
                set(seat_section.get(key) or [])
                - set(section.get(key) or [])
            )
            if widened:
                raise ContractError(
                    f"{origin}: toolkit.seats.{seat}.{key} widens beyond the "
                    f"project's toolkit.{key}: {', '.join(map(repr, widened))} "
                    "— a seat narrows the toolkit, never extends it (AC-6)"
                )


def load_profile(path: Path | str, schema_path: Path | None = None, *,
                 toolkit_root: Path | str | None = None,
                 config: object = None) -> dict:
    """Load and fully validate a project.yaml profile.

    Args:
        path: Path to the profile file (e.g. ``.factory/project.yaml``).
        schema_path: Optional override for the profile schema path.
        toolkit_root: Optional override for the toolkit index root
            (F-22's ``toolkit:`` names check; default this checkout's
            ``toolkit/`` dir).
        config: The factory config (F-100). When given, the profile's
            model stack is checked against the registry it carries —
            every role resolves inside what the project approved, so a
            stack edit that would move it outside refuses AT LOAD
            (project, role and kind named). None (read-only callers:
            approve, the dashboard) skips that check; the run, import
            and eval loaders pass the config, and every seat resolution
            enforces the same guard anyway (fail-closed, no fallback).

    Returns:
        The parsed profile mapping, with the schema-level runner-config
        defaults unioned into ``paths.protected`` (F-46 AC-4 — a profile
        can only widen the default set, never remove from it).

    Raises:
        ContractError: If the file is unreadable or not YAML, not a mapping,
            schema-invalid, or semantically inconsistent (F-25: a
            ``sentinels.<flag>`` whose flag has no ``paths.risk`` globs;
            F-22: a toolkit name that is not an admitted index entry, or
            a seat section that widens the project's toolkit; F-100: a
            client project with no recorded model_restrictions answer,
            or a stack the project's approval does not cover).
    """
    path = Path(path)
    origin = str(path)
    try:
        data = yaml.safe_load(read_file(path, origin))
    except yaml.YAMLError as exc:
        raise ContractError(f"{origin}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ContractError(
            f"{origin}: profile must be a YAML mapping, got {type(data).__name__}"
        )
    validate_against_schema(data, schema_path or SCHEMA_DIR / "project.schema.json", origin)
    _check_profile_semantics(data, origin, toolkit_root=toolkit_root)
    if config is not None:
        from factory.models import check_profile_stack
        from factory.provider import ProviderError

        try:
            check_profile_stack(data, config)
        except ProviderError as exc:
            raise ContractError(f"{origin}: {exc}") from exc
    return apply_profile_defaults(data, schema_path)
