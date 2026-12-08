"""Shared helpers and fixtures for F-127 (diff-triggered reliability checklist)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import yaml


def init_git_repo(repo: Path) -> None:
    """Create a minimal git repo with deterministic identity."""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test Owner"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "owner@example.test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "core.autocrlf", "false"],
        check=True,
    )


def commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    """Write files, stage them, commit, and return the commit SHA."""
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", message],
        check=True,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def minimal_profile(
    repo: Path,
    *,
    name: str = "demo-proj",
    checklist: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a minimal schema-valid project.yaml dict."""
    profile: dict[str, Any] = {
        "name": name,
        "repo": {
            "path": str(repo),
            "remote": "origin",
            "default_branch": "main",
        },
        "commands": {
            "setup": "true",
            "lint": "true",
            "typecheck": "true",
            "test": "true",
        },
        "paths": {
            "protected": [".factory/project.yaml"],
            "risk": {},
        },
        "deploy": {
            "mechanism": "none",
            "auto_on_merge": False,
        },
        "live_checks": {},
        "docs_allowlist": [],
    }
    if checklist is not None:
        profile["checklist"] = checklist
    return profile


def write_profile(repo: Path, profile: dict[str, Any]) -> Path:
    """Write profile to ``<repo>/.factory/project.yaml`` and return its path."""
    path = repo / ".factory" / "project.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
    return path


def write_report(
    factory_root: Path,
    project: str,
    task_id: str,
    run_id: str,
    payload: dict[str, Any],
) -> Path:
    """Write a stored report JSON under ``factory_root/reports/<project>/<task>/<run>.json``."""
    target = factory_root / "reports" / project / task_id / f"{run_id}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target
