#!/usr/bin/env python3
# gsd-path project runtime
"""Machine-readable factory control-plane snapshots for external orchestrators."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Mapping, Optional

sys = __import__("sys")
sys.dont_write_bytecode = True

FACTORY_SCHEMA = "gsd-path/factory-snapshot/v1"
FACTORY_MODES = ("off", "verified-pr")
PRESET_FACTORY_PULL_REQUEST = "factory-pull-request"


def _sibling(name: str):
    import importlib

    return importlib.import_module(f"{__package__}.{name}" if __package__ else name)


def _user_config_path() -> Path:
    return Path.home().resolve() / ".gsd-path" / "config.json"


def _read_object(path: Path) -> dict:
    if not path.is_file() or path.is_symlink():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain an object")
    return data


def validate_factory_mode(value: str) -> str:
    if value not in FACTORY_MODES:
        raise ValueError(f"factory must be one of: {', '.join(FACTORY_MODES)}")
    return value


def resolve_factory(repo: Path) -> dict:
    """Effective factory profile for a repository (user defaults plus project override)."""
    user = _read_object(_user_config_path())
    mode = validate_factory_mode(str(user.get("factory", "off")))
    source = str(_user_config_path()) if "factory" in user else "built-in"
    project_path = repo / ".project" / "config.json"
    if project_path.is_file() and not project_path.is_symlink():
        project = _read_object(project_path)
        if "factory" in project:
            mode = validate_factory_mode(str(project["factory"]))
            source = str(project_path)
    return {
        "enabled": mode != "off",
        "mode": mode,
        "stop": mode if mode != "off" else None,
        "source": source,
    }


def apply_preset(name: str) -> dict:
    if name != PRESET_FACTORY_PULL_REQUEST:
        raise ValueError(f"unknown preset: {name}")
    config_dir = _user_config_path().parent
    config_dir.mkdir(parents=True, exist_ok=True)
    path = _user_config_path()
    data = _read_object(path)
    data["integration"] = "pull-request"
    data["factory"] = "verified-pr"
    tmp = path.with_name(f".{path.name}.gsd-path-tmp")
    if tmp.exists():
        tmp.unlink()
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "preset": name,
        "path": str(path),
        "integration": "pull-request",
        "factory": "verified-pr",
    }


def _load_tasks(repo: Path, project_dir: str):
    build_state = _sibling("build_state")
    try:
        return build_state._load_tasks(repo, project_dir, repo / project_dir)
    except build_state.BuildStateError:
        return []


def _active_slice(repo: Path, project_dir: str) -> Optional[dict]:
    tasks = _load_tasks(repo, project_dir)
    if not tasks:
        return None
    waves = sorted({task.wave for task in tasks if task.wave is not None})
    current_wave = waves[-1] if waves else None
    for preferred in ("in-progress", "blocked", "pending", "done"):
        for task in tasks:
            if task.status == preferred:
                return {
                    "task_id": task.id,
                    "title": task.title,
                    "wave": task.wave,
                    "status": task.status,
                    "files": list(task.files),
                }
    return None


def _ship_commit(repo: Path, pipeline_state) -> Optional[str]:
    result = pipeline_state._run_git(
        repo, "rev-parse", "--verify", "HEAD", check=False
    )
    if result.returncode != 0:
        return None
    head = result.stdout.strip()
    subject = pipeline_state._run_git(
        repo, "show", "-s", "--format=%s", head, check=False
    ).stdout.strip()
    if subject.startswith("ship:"):
        return head
    return None


def _pull_request_view(
    repo: Path, state: Mapping[str, object], ship_commit: Optional[str]
) -> Optional[dict]:
    integration_mode = state.get("integration") or state.get("integration_default")
    if integration_mode != "pull-request" or not ship_commit:
        return None
    branch = state.get("branch")
    default_branch = state.get("default_branch") or "main"
    if not isinstance(branch, str):
        return None
    integration = _sibling("integration")
    if shutil.which("gh") is None:
        return {
            "state": "unknown",
            "reason": "gh is not available to inspect pull-request status",
        }
    try:
        integration.require_github_authentication()
        repository = integration.github_repository(repo)
        pull = integration.find_pull_request(
            repository, branch, ship_commit, default_branch
        )
        if pull is None:
            return {"state": "missing"}
        view = {
            "url": pull["html_url"],
            "number": pull["number"],
            "state": pull["state"],
            "merged": pull["merged_at"] is not None,
            "head_sha": pull["head"].get("sha"),
            "base_ref": pull["base"].get("ref"),
            "head_ref": pull["head"].get("ref"),
        }
        if pull["state"] == "open" and not pull["merged_at"]:
            try:
                integration.require_pull_request_merge_provenance(
                    repository, pull["number"]
                )
                view["merge_ready"] = True
            except integration.ArchiveError as error:
                view["merge_ready"] = False
                view["merge_blocker"] = str(error)
        return view
    except (integration.ArchiveError, OSError, ValueError) as error:
        return {"state": "error", "reason": str(error)}


def _blockers(status: Mapping[str, object]) -> list[dict]:
    blockers: list[dict] = []
    state = status.get("state") if isinstance(status.get("state"), dict) else {}
    route = status.get("route") if isinstance(status.get("route"), dict) else {}
    if state.get("status") == "blocked":
        blockers.append(
            {
                "kind": "state-blocked",
                "phase": state.get("phase"),
                "detail": route.get("reason"),
            }
        )
    if route.get("action") == "block":
        blockers.append({"kind": "route-block", "detail": route.get("reason")})
    for answer in status.get("pending_answers") or []:
        if isinstance(answer, dict):
            blockers.append(
                {
                    "kind": "pending-answer",
                    "answer": answer.get("answer"),
                    "owner": answer.get("owner"),
                    "target": answer.get("target"),
                }
            )
    if status.get("pending_error"):
        blockers.append(
            {"kind": "pending-error", "detail": status.get("pending_error")}
        )
    return blockers


def _milestone_terminal(factory: Mapping[str, object], status: Mapping[str, object]) -> bool:
    if factory.get("stop") != "verified-pr":
        return False
    if _blockers(status):
        return False
    state = status.get("state") if isinstance(status.get("state"), dict) else {}
    if state.get("integration") != "pull-request":
        return False
    pr = status.get("pull_request") if isinstance(status.get("pull_request"), dict) else {}
    if pr.get("merge_ready"):
        return state.get("phase") == "ship" and state.get("status") in {"active", "done"}
    return False


def _program_extension(repo: Path, state: Mapping[str, object]) -> dict:
    roadmap = _sibling("roadmap")
    pipeline_state = _sibling("pipeline_state")
    project = repo / ".project"
    path = project / "ROADMAP.md"
    if not path.is_file():
        return {"available": False, "reason": "no program roadmap"}
    text = pipeline_state._read_real_file(path, "ROADMAP.md")
    terminal = roadmap.program_terminal(text)
    shipped = (
        state.get("phase") == "shipped"
        and state.get("status") == "done"
        and state.get("archive")
    )
    return {
        "roadmap_terminal": terminal,
        "extendable": bool(terminal and shipped),
        "select_base_status": "complete" if terminal else None,
    }


def enrich_status(repo: Path, status: Mapping[str, object]) -> dict:
    """Attach factory control-plane fields to a pipeline status payload."""
    pipeline_state = _sibling("pipeline_state")
    factory = resolve_factory(repo)
    state = status.get("state") if isinstance(status.get("state"), dict) else {}
    ship_commit = _ship_commit(repo, pipeline_state)
    payload = {
        "schema": FACTORY_SCHEMA,
        "factory": factory,
        "slice": _active_slice(repo, ".project"),
        "pull_request": _pull_request_view(repo, state, ship_commit),
        "blockers": _blockers(status),
        "program_extension": _program_extension(repo, state),
        "ship_commit": ship_commit,
    }
    payload["milestone_terminal"] = _milestone_terminal(factory, {**status, **payload})
    return payload


def snapshot(repo: Path, project_dir: str = ".project") -> dict:
    pipeline_state = _sibling("pipeline_state")
    base = pipeline_state.status_state(repo, project_dir)
    return {**base, "factory_snapshot": enrich_status(repo, base)}