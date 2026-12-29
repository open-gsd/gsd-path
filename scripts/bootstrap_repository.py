#!/usr/bin/env python3
"""Create or resume an approved GitHub repository and GSD Path worktree.

`preview` and `create` start a project in new folders. `adopt-preview` and
`adopt` create the repository for a folder that already has its STATE.md.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Sequence

if __package__:
    from . import _common
else:
    try:
        import _common
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import _common


class BootstrapError(RuntimeError):
    pass


@dataclass(frozen=True)
class BootstrapRequest:
    workspace: str
    owner: str
    repo: str
    visibility: str
    default_checkout: str
    worktree: str
    branch: str
    description: Optional[str]
    reuse_empty_worktree: bool = False

    @property
    def repository(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def slug(self) -> str:
        return normalized_slug(self.repo)

    @property
    def workspace_path(self) -> Path:
        return Path(self.workspace)

    @property
    def checkout_path(self) -> Path:
        return Path(self.default_checkout)

    @property
    def worktree_path(self) -> Path:
        return Path(self.worktree)

    @property
    def journal_path(self) -> Path:
        name = f"{self.owner}--{self.repo}.json"
        return self.workspace_path / ".gsd-path-transactions" / name


def normalized_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if not slug:
        raise BootstrapError("repository name does not produce a project slug")
    return slug


run = _common.run_command


def require_success(result: subprocess.CompletedProcess[str], action: str) -> str:
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise BootstrapError(f"{action} failed: {detail}")
    return result.stdout.strip()


def require_real_directory(path: Path, label: str) -> None:
    if path.is_symlink() or not path.is_dir():
        raise BootstrapError(f"{label} must be a real directory: {path}")


def require_outside_worktree(path: Path, label: str) -> None:
    result = run("git", "-C", str(path), "rev-parse", "--is-inside-work-tree")
    if result.returncode == 0:
        raise BootstrapError(f"{label} must not be inside a Git worktree: {path}")


def request_from_arguments(arguments: argparse.Namespace) -> BootstrapRequest:
    validate_repository_name(arguments.owner, arguments.repo)
    if arguments.visibility not in {"public", "private", "internal"}:
        raise BootstrapError("visibility must be public, private, or internal")

    if arguments.reuse_empty_worktree and arguments.worktree.is_symlink():
        raise BootstrapError("linked worktree must not be a symlink")
    workspace = arguments.workspace.resolve()
    checkout = arguments.default_checkout.resolve()
    worktree = arguments.worktree.resolve()
    require_real_directory(workspace, "workspace")
    require_real_directory(checkout.parent, "default-checkout parent")
    require_real_directory(worktree.parent, "worktree parent")
    require_outside_worktree(checkout.parent, "default-checkout parent")
    require_outside_worktree(worktree.parent, "worktree parent")
    if checkout == worktree:
        raise BootstrapError("default checkout and linked worktree must be distinct")

    _ = normalized_slug(arguments.repo)
    return BootstrapRequest(
        workspace=str(workspace),
        owner=arguments.owner,
        repo=arguments.repo,
        visibility=arguments.visibility,
        default_checkout=str(checkout),
        worktree=str(worktree),
        branch="gsd-path/M001",
        description=arguments.description,
        reuse_empty_worktree=arguments.reuse_empty_worktree,
    )


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.gsd-path-tmp"
    try:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()
        temporary.write_bytes(content.encode("utf-8"))
        os.replace(temporary, path)
    finally:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()


def transaction_directory(request: BootstrapRequest, create: bool = False) -> Path:
    directory = request.journal_path.parent
    if directory.is_symlink():
        raise BootstrapError(f"transaction directory must be real: {directory}")
    if directory.exists() and not directory.is_dir():
        raise BootstrapError(f"transaction directory must be real: {directory}")
    if directory.exists():
        expected_parent = request.workspace_path.resolve()
        if directory.resolve().parent != expected_parent:
            raise BootstrapError(f"transaction directory escapes workspace: {directory}")
    elif create:
        directory.mkdir()
    return directory


def request_payload(request: BootstrapRequest) -> dict:
    payload = {"schema": "gsd-path/new-github/v1", **asdict(request)}
    if not request.reuse_empty_worktree:
        del payload["reuse_empty_worktree"]
    return payload


def read_journal(request: BootstrapRequest) -> Optional[dict]:
    transaction_directory(request)
    journal = request.journal_path
    if not journal.exists():
        return None
    if journal.is_symlink() or not journal.is_file():
        raise BootstrapError(f"transaction journal must be a real file: {journal}")
    try:
        payload = json.loads(journal.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BootstrapError(
            f"transaction journal is unreadable: {journal}: {error}"
        ) from error
    if payload != request_payload(request):
        raise BootstrapError(
            "transaction journal does not match the approved repository targets"
        )
    return payload


def write_journal(request: BootstrapRequest) -> None:
    transaction_directory(request, create=True)
    atomic_write(
        request.journal_path,
        json.dumps(request_payload(request), indent=2, sort_keys=True) + "\n",
    )


def gh_authentication() -> None:
    require_success(run("gh", "auth", "status"), "verify GitHub authentication")


def remote_exists(request: BootstrapRequest) -> bool:
    result = run("gh", "api", "--silent", f"repos/{request.repository}")
    if result.returncode == 0:
        return True
    detail = f"{result.stdout}\n{result.stderr}"
    if re.search(r"\b404\b", detail):
        return False
    raise BootstrapError(f"GitHub repository lookup was ambiguous: {detail.strip()}")


def verify_remote_visibility(request: BootstrapRequest) -> None:
    visibility = require_success(
        run(
            "gh",
            "api",
            f"repos/{request.repository}",
            "--jq",
            ".visibility",
        ),
        "verify GitHub repository visibility",
    ).casefold()
    if visibility != request.visibility:
        raise BootstrapError(
            f"GitHub repository visibility is {visibility}, not {request.visibility}"
        )


def binding_field(content: str, name: str) -> str:
    values = [
        line.removeprefix(f"{name}:").strip()
        for line in content.splitlines()
        if line.startswith(f"{name}:")
    ]
    if len(values) != 1 or not values[0]:
        raise BootstrapError(f"REPOSITORY.md requires one {name} field")
    return values[0]


def completed_binding(request: BootstrapRequest) -> Optional[tuple[str, str]]:
    state = request.worktree_path / ".project" / "STATE.md"
    binding = request.worktree_path / ".project" / "REPOSITORY.md"
    if not state.exists() and not binding.exists():
        return None
    if (
        not state.is_file()
        or not binding.is_file()
        or state.is_symlink()
        or binding.is_symlink()
    ):
        return None
    state_text = state.read_text(encoding="utf-8")
    binding_text = binding.read_text(encoding="utf-8")
    if not re.search(r"^pipeline:\s*gsd-path/v2\s*$", state_text, re.MULTILINE):
        raise BootstrapError("completed bootstrap STATE.md has the wrong pipeline marker")
    if not re.search(
        rf"^branch:\s*{re.escape(request.branch)}\s*(?:#.*)?$",
        state_text,
        re.MULTILINE,
    ):
        raise BootstrapError("completed bootstrap STATE.md has the wrong branch binding")

    expected = {
        "Kind": "new-github",
        "Remote": f"https://github.com/{request.repository}",
        "Visibility": request.visibility,
        "Default checkout": request.default_checkout,
        "GSD Path branch": request.branch,
        "Primary worktree": request.worktree,
    }
    for name, value in expected.items():
        if binding_field(binding_text, name) != value:
            raise BootstrapError(f"completed repository binding has the wrong {name}")
    remote_default = binding_field(binding_text, "Remote default")
    base = binding_field(binding_text, "Remote default SHA")
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise BootstrapError("completed repository binding has an invalid base SHA")
    return remote_default, base


def transaction_stages(request: BootstrapRequest) -> dict:
    binding = completed_binding(request)
    return {
        "remote": remote_exists(request),
        "default_checkout": request.checkout_path.exists(),
        "worktree": request.worktree_path.exists(),
        "pipeline": binding is not None,
    }


def reusable_empty_worktree(request: BootstrapRequest) -> bool:
    path = request.worktree_path
    return (
        request.reuse_empty_worktree
        and not path.is_symlink()
        and path.is_dir()
        and not any(path.iterdir())
    )


def preview(request: BootstrapRequest) -> dict:
    gh_authentication()
    stages = transaction_stages(request)
    if stages["pipeline"]:
        verify_completed_binding(request)
        return {**request_payload(request), "mode": "complete", "stages": stages}
    if read_journal(request) is not None:
        return {**request_payload(request), "mode": "resume", "stages": stages}
    if stages["remote"]:
        raise BootstrapError(
            "GitHub repository already exists without this approved transaction"
        )
    for label, path in (
        ("default checkout", request.checkout_path),
        ("linked worktree", request.worktree_path),
    ):
        if path == request.worktree_path and reusable_empty_worktree(request):
            continue
        if path.exists() or path.is_symlink():
            raise BootstrapError(
                f"{label} path already exists: {path}; preserve it and choose another path"
            )
    return {**request_payload(request), "mode": "create", "stages": stages}


def create_remote(request: BootstrapRequest) -> None:
    command = [
        "gh",
        "repo",
        "create",
        request.repository,
        f"--{request.visibility}",
        "--add-readme",
    ]
    if request.description:
        command.extend(("--description", request.description))
    require_success(
        run(*command, cwd=request.workspace_path), "create GitHub repository"
    )


def git_output(repository: Path, *arguments: str) -> str:
    return require_success(run("git", "-C", str(repository), *arguments), "run Git")


def verify_origin(request: BootstrapRequest) -> None:
    origin = git_output(request.checkout_path, "remote", "get-url", "origin")
    resolved = require_success(
        run(
            "gh",
            "repo",
            "view",
            origin,
            "--json",
            "nameWithOwner",
            "--jq",
            ".nameWithOwner",
        ),
        "verify cloned repository origin",
    )
    if resolved.casefold() != request.repository.casefold():
        raise BootstrapError(
            f"default checkout origin belongs to {resolved!r}, not {request.repository!r}"
        )


def verify_checkout_location(request: BootstrapRequest) -> Path:
    checkout = request.checkout_path
    require_real_directory(checkout, "default checkout")
    top_level = Path(git_output(checkout, "rev-parse", "--show-toplevel")).resolve()
    if top_level != checkout:
        raise BootstrapError(f"default checkout is not its Git root: {checkout}")
    verify_origin(request)
    if git_output(checkout, "status", "--porcelain"):
        raise BootstrapError("default checkout is not clean")
    return checkout


def verify_checkout_branch(checkout: Path, remote_default: str) -> None:
    if git_output(checkout, "branch", "--show-current") != remote_default:
        raise BootstrapError("default checkout is not on the remote default branch")


def verify_checkout_revision(checkout: Path, remote_default: str, base: str) -> None:
    verify_checkout_branch(checkout, remote_default)
    if git_output(checkout, "rev-parse", "HEAD") != base:
        raise BootstrapError("default checkout does not match the remote-default SHA")


def verify_completed_checkout_revision(
    checkout: Path, remote_default: str, creation_sha: str
) -> None:
    verify_checkout_branch(checkout, remote_default)
    verify_creation_ancestry(checkout, creation_sha, "completed default checkout")


def verify_checkout(request: BootstrapRequest) -> tuple[str, str]:
    checkout = verify_checkout_location(request)

    require_success(
        run("git", "-C", str(checkout), "fetch", "--prune", "origin"),
        "refresh remote default branch",
    )
    require_success(
        run("git", "-C", str(checkout), "remote", "set-head", "origin", "--auto"),
        "resolve remote default branch",
    )
    remote_head = run(
        "git",
        "-C",
        str(checkout),
        "symbolic-ref",
        "--quiet",
        "--short",
        "refs/remotes/origin/HEAD",
    )
    remote_ref = require_success(remote_head, "resolve remote default branch")
    if not remote_ref.startswith("origin/"):
        raise BootstrapError(f"remote default ref is invalid: {remote_ref}")
    remote_default = remote_ref.removeprefix("origin/")
    if remote_default == request.branch:
        raise BootstrapError(
            f"remote default {remote_default!r} must stay a trunk; "
            "the GSD Path branch cannot be the GitHub default"
        )
    if remote_default != "main":
        raise BootstrapError(f"remote default must be main, got {remote_default!r}")
    base = git_output(checkout, "rev-parse", remote_ref)
    verify_checkout_revision(checkout, remote_default, base)
    return remote_default, base


def clone_or_verify_checkout(request: BootstrapRequest) -> tuple[str, str]:
    checkout = request.checkout_path
    if not checkout.exists():
        require_success(
            run("gh", "repo", "clone", request.repository, str(checkout)),
            "clone GitHub repository",
        )
    return verify_checkout(request)


def git_common_directory(repository: Path) -> Path:
    value = git_output(repository, "rev-parse", "--git-common-dir")
    path = Path(value)
    if not path.is_absolute():
        path = repository / path
    return path.resolve()


def verify_creation_ancestry(
    repository: Path, creation_sha: str, label: str
) -> None:
    ancestry = run(
        "git",
        "-C",
        str(repository),
        "merge-base",
        "--is-ancestor",
        creation_sha,
        "HEAD",
    )
    if ancestry.returncode != 0:
        raise BootstrapError(
            f"{label} does not descend from the recorded creation SHA"
        )


def allowed_partial_project_status(worktree: Path) -> bool:
    status = git_output(worktree, "status", "--porcelain", "--untracked-files=all")
    if not status:
        return True
    allowed = {".project/STATE.md", ".project/REPOSITORY.md"}
    paths = {line[3:] for line in status.splitlines() if len(line) > 3}
    return bool(paths) and paths <= allowed


def worktree_refusal(checkout: Path, stage: str, error: Exception,
                     destination: Optional[str] = None, scratch: bool = False) -> BootstrapError:
    if __package__:
        from . import isolation
    else:
        import isolation
    leftovers = []
    registry = checkout / ".git" / "worktrees"
    if scratch and os.path.lexists(checkout):
        leftovers.append(f"scratch checkout {checkout}")
    if destination:
        present = os.path.lexists(destination)
        if present:
            leftovers.append(f"folder {destination}")
        try:
            if (checkout / ".git").exists() and Path(destination) in isolation._registered_worktrees(checkout):
                if not present:
                    isolation.git_output(checkout, "worktree", "remove", destination)
                elif (Path(destination) / ".git").is_file():
                    gitdir = Path(isolation.git_output(Path(destination), "rev-parse", "--absolute-git-dir"))
                    leftovers.append(f"Git registration {gitdir} for {destination}")
                else:
                    leftovers.append(f"Git registration for {destination}")
        except (isolation.IsolationError, OSError) as cleanup:
            leftovers.append(f"check the Git registration for {destination}: {cleanup}")
    return BootstrapError(isolation._worktree_refusal(
        checkout, stage, str(error), leftovers, registry=registry))


def require_worktree_access(request: BootstrapRequest) -> None:
    """Try both writable locations before recording or starting a new transaction."""
    checkout = request.checkout_path
    resume = checkout.exists()
    if resume:
        require_real_directory(checkout, "default checkout")
        if not (checkout / ".git").exists():
            raise BootstrapError(f"default checkout is not its Git root: {checkout}")
        verify_origin(request)
    prefix = f".gsd-path-probe-{os.getpid()}-"
    stage = "creation"
    destination = None

    def cleanup(path):
        with contextlib.suppress(OSError):
            _common.rmtree_force(Path(path))

    try:
        with contextlib.ExitStack() as stack:
            if not resume:
                checkout = Path(tempfile.mkdtemp(prefix=prefix, dir=checkout.parent))
                stack.callback(cleanup, checkout)
                require_success(_common.run_git(checkout, "init", "-q", "--template="), "init probe")
                require_success(_common.run_git(
                    checkout, "-c", "user.name=Path", "-c", "user.email=probe@example.invalid",
                    "-c", f"core.hooksPath={os.devnull}", "commit", "--allow-empty", "--no-gpg-sign",
                    "-qm", "worktree probe"), "commit probe")
            destination = tempfile.mkdtemp(prefix=prefix, dir=request.worktree_path.parent)
            stack.callback(cleanup, destination)
            require_success(_common.run_git(
                checkout, "worktree", "add", "--detach", "--no-checkout", destination, "HEAD"), "add probe")
            stage = "removal"
            require_success(_common.run_git(
                checkout, "worktree", "remove", "--force", destination), "remove probe")
            if os.path.lexists(destination):
                raise BootstrapError(f"git worktree remove left the probe behind: {destination}")
        if not resume and os.path.lexists(checkout):
            raise BootstrapError(f"could not remove scratch checkout {checkout}")
    except (OSError, BootstrapError) as error:
        raise worktree_refusal(checkout, stage, error, destination, scratch=not resume) from error


def create_or_verify_worktree(request: BootstrapRequest, base: str) -> None:
    checkout = request.checkout_path
    worktree = request.worktree_path
    if not worktree.exists() or reusable_empty_worktree(request):
        branch_ref = f"refs/heads/{request.branch}"
        branch = run("git", "-C", str(checkout), "rev-parse", "--verify", branch_ref)
        if branch.returncode == 0:
            if branch.stdout.strip() != base:
                raise BootstrapError(
                    "existing GSD Path branch is not at the approved base SHA"
                )
            command = (
                "git",
                "-C",
                str(checkout),
                "worktree",
                "add",
                str(worktree),
                request.branch,
            )
        else:
            command = (
                "git",
                "-C",
                str(checkout),
                "worktree",
                "add",
                "-b",
                request.branch,
                str(worktree),
                base,
            )
        try:
            require_success(run(*command), "create linked GSD Path worktree")
        except BootstrapError as error:
            raise worktree_refusal(checkout, "creation", error) from error

    verify_worktree(request, base)


def verify_worktree(request: BootstrapRequest, base: str) -> None:
    worktree = verify_worktree_location(request)
    if git_output(worktree, "rev-parse", "HEAD") != base:
        raise BootstrapError("linked worktree is not at the approved base SHA")
    if not allowed_partial_project_status(worktree):
        raise BootstrapError("linked worktree contains unexpected changes")


def verify_worktree_location(request: BootstrapRequest) -> Path:
    worktree = request.worktree_path

    require_real_directory(worktree, "linked GSD Path worktree")
    top_level = Path(git_output(worktree, "rev-parse", "--show-toplevel")).resolve()
    if top_level != worktree:
        raise BootstrapError(f"linked worktree is not its Git root: {worktree}")
    if git_common_directory(request.checkout_path) != git_common_directory(worktree):
        raise BootstrapError("linked worktree belongs to another repository")
    if git_output(worktree, "branch", "--show-current") != request.branch:
        raise BootstrapError("linked worktree is on the wrong branch")
    return worktree


def verify_completed_worktree(request: BootstrapRequest, creation_sha: str) -> None:
    worktree = verify_worktree_location(request)
    verify_creation_ancestry(worktree, creation_sha, "completed linked worktree")


def verify_completed_binding(request: BootstrapRequest) -> tuple[str, str]:
    binding = completed_binding(request)
    if binding is None:
        raise BootstrapError("completed repository binding is missing")
    expected_default, expected_base = binding
    verify_remote_visibility(request)
    checkout = verify_checkout_location(request)
    try:
        verify_completed_checkout_revision(
            checkout, expected_default, expected_base
        )
    except BootstrapError as error:
        raise BootstrapError(
            f"completed repository binding does not match the checkout: {error}"
        ) from error
    verify_completed_worktree(request, expected_base)
    return expected_default, expected_base


def render_state(template: Path, request: BootstrapRequest) -> str:
    if template.is_symlink() or not template.is_file():
        raise BootstrapError(f"state template must be a real file: {template}")
    content = template.read_text(encoding="utf-8")
    content = content.replace("project: <slug>", f"project: {request.slug}")
    content = content.replace("branch: null", f"branch: {request.branch}")
    content = content.replace(
        "- YYYY-MM-DD — <phase> — project initialized",
        "- repository initialized — binding: .project/REPOSITORY.md",
    )
    if "<slug>" in content or "branch: null" in content:
        raise BootstrapError("state template placeholders were not fully replaced")
    try:
        from .path_config import initial_state
    except ImportError:
        from path_config import initial_state
    try:
        return initial_state(content)
    except (OSError, ValueError, RuntimeError) as error:
        raise BootstrapError(str(error)) from error


def render_binding(
    template: Path,
    request: BootstrapRequest,
    remote_default: str,
    base: str,
) -> str:
    return fill_binding(template, {
        "Kind": "new-github",
        "Remote": f"https://github.com/{request.repository}",
        "Visibility": request.visibility,
        "Remote default": remote_default,
        "Remote default SHA": base,
        "Default checkout": request.default_checkout,
        "GSD Path branch": request.branch,
        "Primary worktree": request.worktree,
    })


def fill_binding(template: Path, values: dict) -> str:
    if template.is_symlink() or not template.is_file():
        raise BootstrapError(f"repository template must be a real file: {template}")
    names = {"GSD Path branch": "branch"}
    replacements = {
        f"<{names.get(field, field.lower().replace(' ', '-'))}>": value for field, value in values.items()
    }
    content = template.read_text(encoding="utf-8")
    for placeholder, value in replacements.items():
        content = content.replace(placeholder, value)
    if any(placeholder in content for placeholder in replacements):
        raise BootstrapError("repository template placeholders were not fully replaced")
    return content


def write_exact(path: Path, content: str) -> None:
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file():
            raise BootstrapError(f"bootstrap artifact must be a real file: {path}")
        if path.read_text(encoding="utf-8") != content:
            raise BootstrapError(f"bootstrap artifact differs from approved transaction: {path}")
        return
    atomic_write(path, content)


def initialize_pipeline(
    request: BootstrapRequest,
    remote_default: str,
    base: str,
    state_template: Path,
    repository_template: Path,
) -> None:
    project = request.worktree_path / ".project"
    staging = request.worktree_path / ".project.gsd-path-tmp"
    if project.exists() or project.is_symlink():
        if project.is_symlink() or not project.is_dir():
            raise BootstrapError(f"pipeline directory must be a real directory: {project}")
        write_exact(project / "STATE.md", render_state(state_template, request))
        write_exact(
            project / "REPOSITORY.md",
            render_binding(repository_template, request, remote_default, base),
        )
        return
    if staging.exists() or staging.is_symlink():
        if staging.is_symlink() or not staging.is_dir():
            raise BootstrapError(f"pipeline staging path is invalid: {staging}")
        shutil.rmtree(staging)
    staging.mkdir()
    try:
        atomic_write(staging / "STATE.md", render_state(state_template, request))
        atomic_write(
            staging / "REPOSITORY.md",
            render_binding(repository_template, request, remote_default, base),
        )
        os.replace(staging, project)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def remove_journal(request: BootstrapRequest) -> None:
    transaction_directory(request)
    request.journal_path.unlink()
    directory = request.journal_path.parent
    if not any(directory.iterdir()):
        directory.rmdir()


def create(
    request: BootstrapRequest,
    state_template: Path,
    repository_template: Path,
) -> dict:
    gh_authentication()
    if completed_binding(request) is not None:
        remote_default, base = verify_completed_binding(request)
        if request.journal_path.exists():
            read_journal(request)
            remove_journal(request)
        return {
            **request_payload(request),
            "status": "complete",
            "remote_default": remote_default,
            "remote_default_sha": base,
        }

    journal = read_journal(request)
    if journal is None:
        preview_result = preview(request)
        if preview_result["mode"] != "create":
            raise BootstrapError("repository transaction is not ready to create")
    if not request.worktree_path.exists() or reusable_empty_worktree(request):
        require_worktree_access(request)
    if journal is None:
        write_journal(request)

    if not remote_exists(request):
        create_remote(request)
    verify_remote_visibility(request)
    remote_default, base = clone_or_verify_checkout(request)
    create_or_verify_worktree(request, base)
    initialize_pipeline(
        request,
        remote_default,
        base,
        state_template.resolve(),
        repository_template.resolve(),
    )
    remove_journal(request)
    return {
        **request_payload(request),
        "status": "complete",
        "remote_default": remote_default,
        "remote_default_sha": base,
    }


GITHUB = "github.com"


@dataclass(frozen=True)
class AdoptRequest:
    folder: str
    owner: str
    repo: str
    visibility: str
    branch: str
    default_branch: str
    description: Optional[str]

    @property
    def repository(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def path(self) -> Path:
        return Path(self.folder)

    @property
    def journal_path(self) -> Path:
        return self.path / ".git" / _pipeline_state().TAKEOVER_JOURNAL_NAME


def _pipeline_state():
    if __package__:
        from . import pipeline_state
    else:
        import pipeline_state
    return pipeline_state


def validate_repository_name(owner: str, repo: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", owner):
        raise BootstrapError("GitHub owner is invalid")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", repo):
        raise BootstrapError("GitHub repository name is invalid")


def adopt_request(arguments: argparse.Namespace) -> AdoptRequest:
    validate_repository_name(arguments.owner, arguments.repo)
    if arguments.repo in {".", ".."} or arguments.repo.startswith("-"):
        raise BootstrapError("GitHub repository name is invalid")
    folder = arguments.folder.resolve()
    require_real_directory(folder, "project folder")
    module = _pipeline_state()
    state = module.load_state(folder)[0]
    branch = state.branch or module._selected_initial_branch(folder / ".project", state)
    return AdoptRequest(str(folder), arguments.owner, arguments.repo, arguments.visibility, branch,
                        state.default_branch, arguments.description)


def adopt_payload(request: AdoptRequest) -> dict:
    return {"schema": "gsd-path/adopt-github/v1", **asdict(request)}


def adopt_binding(request: AdoptRequest, base: str) -> dict:
    return {
        "Kind": "adopted-github",
        "Remote": f"https://github.com/{request.repository}",
        "Visibility": request.visibility,
        "Remote default": request.default_branch,
        "Remote default SHA": base,
        "Default checkout": "none",
        "GSD Path branch": request.branch,
        "Primary worktree": request.folder,
    }


def adopted_base(request: AdoptRequest) -> Optional[str]:
    """The base of a finished adoption; None while STATE.md has no branch."""
    if _pipeline_state().load_state(request.path)[0].branch is None:
        return None
    path = request.path / ".project" / "REPOSITORY.md"
    if path.is_symlink() or not path.is_file():
        raise BootstrapError("STATE.md is already bound to a repository")
    content = path.read_text(encoding="utf-8")
    base = binding_field(content, "Remote default SHA")
    for name, value in adopt_binding(request, base).items():
        if binding_field(content, name) != value:
            raise BootstrapError(f"STATE.md is already bound; REPOSITORY.md has another {name}")
    return base


def adopt_journal(request: AdoptRequest) -> Optional[dict]:
    """The approval that a stopped run left behind. It only spares a second approval, so an unreadable one is none."""
    path = request.journal_path
    try:
        if path.is_symlink():
            return None
        journal = json.loads(path.read_text(encoding="utf-8"))
        _ = journal["approval"], journal["address"], journal["preview"]["commit"], journal["preview"]["epoch"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return journal


def adopt_success(result: subprocess.CompletedProcess[str], action: str) -> str:
    """What Git or GitHub answered. In a refusal that text is quoted: it is data, not a word of Path."""
    if result.returncode != 0:
        raise BootstrapError(f"{action} failed: {json.dumps(result.stderr.strip() or result.stdout.strip())}")
    return result.stdout.strip()


def adopt_git(folder: Path, *arguments: str) -> str:
    return adopt_success(_common.run_git(folder, *arguments), "run Git")


@contextlib.contextmanager
def adopt_environment():
    """Git works in the named folder and gh on github.com, whatever GIT_DIR or GH_HOST the caller has."""
    changed = {key: os.environ.get(key) for key in (*_common.GIT_DISCOVERY_VARS, "GH_HOST")}
    try:
        for key in changed:
            os.environ.pop(key, None)
        os.environ["GH_HOST"] = GITHUB
        yield
    finally:
        os.environ.pop("GH_HOST", None)
        os.environ.update({key: value for key, value in changed.items() if value is not None})


def repository_place(address: str) -> Optional[str]:
    """`owner/name` for the https or ssh address of a repository on github.com; None for every other address."""
    match = re.fullmatch(
        r"(?:https://github\.com(?::443)?/|ssh://(?:[^/@:]+@)?(?:ssh\.)?github\.com(?::\d+)?/|[^/@:]+@github\.com:/?)"
        r"([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?", address, re.IGNORECASE)
    return match[1].casefold() if match else None


def git_addresses(folder: Path, address: Optional[str] = None) -> list[str]:
    """Every address that Git uses for origin, and for `address`: as it is written, and as Git's own rules change it."""
    written = "".join(_common.run_git(folder, "config", "-z", "--get-all", f"remote.origin.{key}").stdout
                      for key in ("url", "pushurl"))
    extra = () if address is None else ("-c", f"remote.gsd-path-adopt.url={address}")
    listed = re.findall(r"(?m)^(?:origin|gsd-path-adopt)\t(.*) \((?:fetch|push)\)",
                        adopt_git(folder, *extra, "remote", "-v"))
    return [entry for entry in (*written.split("\0"), *listed) if entry]


def require_github_addresses(request: AdoptRequest, addresses: Sequence[str]) -> None:
    """Refuse an address with a login in it, or on another host. The refusal never repeats the address."""
    correct = f"`git remote set-url origin https://github.com/{request.repository}.git`"
    where = ("The address can be in remote.origin.url, in remote.origin.pushurl or in a url.<address>.insteadOf "
             "or pushInsteadOf rule")
    if any(re.match(r"https?://[^/]*@|(?:[a-z][a-z0-9+.-]*://)?[^/@]*:[^/]*@", address, re.IGNORECASE)
           for address in addresses):
        raise BootstrapError(
            "the Git address of origin has a user name, a password or a token in it, so nothing was published. "
            f"Sign in with `gh auth login --hostname {GITHUB}` and set the address without it: {correct}. {where}")
    if any(repository_place(address) is None for address in addresses):
        raise BootstrapError(
            "Path can create or use a repository on github.com only, and origin leads to another place, so nothing was "
            f"published. For github.com, write that host in the address: {correct}. {where}. For another host, "
            "push the default branch there yourself and run the router again")


def require_direct_address(request: AdoptRequest, folder: Path, address: str) -> None:
    """Git can change an address or push to a second one; each of them must be the approved repository."""
    require_github_addresses(request, [address])
    used = git_addresses(folder, address)
    require_github_addresses(request, used)
    place = repository_place(address)
    other = next((found for found in map(repository_place, used) if found != place), None)
    if other is not None:
        raise BootstrapError(
            f"the Git settings lead from {place} to {other}. Nothing was pushed. Correct remote.origin.url, "
            "remote.origin.pushurl or the url.*.insteadOf or url.*.pushInsteadOf rule, then show a new preview")


def remote_refs(folder: Path, address: str) -> dict:
    rows = adopt_git(folder, "ls-remote", address).splitlines()
    return {name: sha for sha, name in (row.split("\t") for row in rows)}


def github_repository(name: str) -> Optional[dict]:
    """What github.com says about a repository; None when it does not exist."""
    result = run("gh", "api", "--hostname", GITHUB, f"repos/{name}",
                 "--jq", "{full_name, visibility, clone_url, ssh_url}")
    if result.returncode != 0 and re.search(r"\b404\b", f"{result.stdout}\n{result.stderr}"):
        return None
    return json.loads(adopt_success(result, "read the GitHub repository"))


def repository_address(found: dict) -> str:
    protocol = run("gh", "config", "get", "git_protocol", "--host", GITHUB).stdout.strip()
    return found["ssh_url" if protocol == "ssh" else "clone_url"]


def verify_adopted_address(request: AdoptRequest, settings: Path, address: str) -> None:
    require_direct_address(request, settings, address)
    found = github_repository(repository_place(address))
    if found is None:
        raise BootstrapError(f"origin is {repository_place(address)}, which {GITHUB} does not show to your account")
    if found["full_name"].casefold() != request.repository.casefold():
        raise BootstrapError(f"origin belongs to {json.dumps(found['full_name'])}, not {request.repository}")
    if found["visibility"].casefold() != request.visibility:
        raise BootstrapError(
            f"GitHub repository visibility is {json.dumps(found['visibility'])}, not {request.visibility}")


def adopt_target(request: AdoptRequest, origin: Optional[str], store: Path) -> dict:
    """Where the commit goes: an address that exists and is empty, or a repository that is to be created."""
    # Without a Git directory, Git's general settings still count; the folder of the first commit shows them.
    settings = request.path if (request.path / ".git").exists() else store / "repository"
    found = None if origin else github_repository(request.repository)
    if origin is None and found is None:
        for address in (f"https://github.com/{request.repository}.git", f"git@github.com:{request.repository}.git"):
            require_direct_address(request, settings, address)
        return {"create": True, "address": None}
    address = origin or repository_address(found)
    verify_adopted_address(request, settings, address)
    if remote_refs(request.path, address):
        raise BootstrapError(f"GitHub repository {request.repository} already exists and has content; choose another name")
    return {"create": False, "address": address}


def first_commit(request: AdoptRequest, files: Sequence[str], epoch: int, store: Path) -> str:
    """Build the commit that the default branch starts with: Path's installed files, or no file at all.

    Its index and its objects stay in `store`, so neither the folder nor its Git directory changes.
    The time comes from the approval, so the same files give the same commit.
    """
    store.mkdir()
    git_dir = request.path / ".git"
    if not git_dir.exists():
        git_dir = store / "repository" / ".git"
        require_success(_common.run_git(store, "init", "-q", "repository"), "create the first commit")
    (store / "objects").mkdir()
    environment = {
        **_common.git_environment(), "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(request.path),
        "GIT_INDEX_FILE": str(store / "index"), "GIT_OBJECT_DIRECTORY": str(store / "objects"),
        "GIT_AUTHOR_DATE": f"{epoch} +0000", "GIT_COMMITTER_DATE": f"{epoch} +0000",
    }

    def git(*arguments: str, stdin: Optional[str] = None) -> str:
        return require_success(
            _common.run_git(request.path, *arguments, input=stdin, env=environment), "create the first commit")

    git("read-tree", "--empty")
    if files:
        # A tracked file can match an ignore rule; every file here is named in the preview.
        git("--literal-pathspecs", "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul", stdin="\0".join(files))
    return git("commit-tree", git("write-tree"), "-m", "router: start the repository")


HISTORY = ("Earlier versions of these files and files that were deleted later go online too; each size is that of the "
           "largest version.")


def commit_content(request: AdoptRequest, commit: str, store: Path, first: bool) -> dict:
    """Everything that goes online with a commit: each commit, and each path in any of them with its largest size."""
    environment = {**_common.git_environment(), "GIT_NO_REPLACE_OBJECTS": "1"}
    if first:
        git_dir = request.path / ".git"
        environment.update(GIT_OBJECT_DIRECTORY=str(store / "objects"),
                           GIT_DIR=str(git_dir if git_dir.exists() else store / "repository" / ".git"))

    def git(*arguments: str) -> list[str]:
        result = _common.run_git(request.path, *arguments, env=environment)
        require_success(result, "read the commit")
        return [entry for entry in result.stdout.split("\0") if entry]

    commits, files = [], {}
    for entry in git("log", "-z", "--no-show-signature", "--format=%H%x09%an <%ae>%x09%B", commit):
        sha, author, message = entry.split("\t", 2)
        commits.append({"commit": sha, "author": author, "message": message.strip()})
        for line in git("ls-tree", "-r", "-l", "-z", sha):
            fields, path = line.split("\t", 1)
            files[path] = max(files.get(path, 0), int(fields.split()[3]))
    return {"commits": commits, "files": files, "history": HISTORY}


def adopt_origin(folder: Path) -> str:
    """The address of the origin that Git finds from this folder, also when a folder above holds it."""
    return _common.run_git(folder, "config", "--get", "remote.origin.url").stdout.strip()


def local_evidence(request: AdoptRequest, epoch: int, store: Path) -> dict:
    """What would go online, and the files, state, branch and index that it was built from. It changes nothing."""
    folder, module = request.path, _pipeline_state()
    found = module.repository_takeover(folder)
    if found is None:
        if not (folder / ".git").is_dir() and not adopt_origin(folder):
            raise BootstrapError(
                "nothing is created here: this folder is part of another Git repository, and that one has no origin. "
                "Move the project to a folder of its own, or publish that repository first; then run the router again")
        raise BootstrapError(
            "nothing has to be created here: this folder is part of another repository, or its origin already has "
            "content or cannot be read. Run `git fetch origin`, then the router again; it connects the project to origin")
    if found["mode"] != "adopt-repository":
        raise BootstrapError(str(found["offer"]))
    git_dir = folder / ".git"
    ref, commit = f"refs/heads/{request.default_branch}", None
    index = ""
    if git_dir.exists():
        module._build_recovery().checkpoint_runtime().require_plain_index(folder)
        ref = _common.run_git(folder, "symbolic-ref", "-q", "HEAD").stdout.strip()
        commit = module._optional_rev(folder, "HEAD")
        index = _common.run_git(folder, "ls-files", "-s", "-z").stdout
    if found["commits"] and commit is None:
        raise BootstrapError("the current branch has no commit, but another branch has; switch to that branch first")
    first = commit is None
    published = first_commit(request, found["files"], epoch, store) if first else commit
    if not first and module._optional_rev(folder, f"refs/heads/{request.branch}") not in {None, commit}:
        raise BootstrapError(f"the branch {request.branch} already exists at another commit")
    digests = {path: hashlib.sha256((folder / path).read_bytes()).hexdigest() for path in found["paths"]
               if (folder / path).is_file()}
    snapshot = json.dumps([digests, index], sort_keys=True)
    return {"commit": published, **commit_content(request, published, store, first),
            "head": {"ref": ref, "commit": commit}, "snapshot": hashlib.sha256(snapshot.encode("utf-8")).hexdigest()}


def adopt_preview(request: AdoptRequest, epoch: int, store: Path) -> dict:
    """Build the commit and prove that the adoption is possible. It changes nothing."""
    if (request.path / ".git").exists():
        require_github_addresses(request, git_addresses(request.path))
    adopt_success(run("gh", "auth", "status", "--hostname", GITHUB), f"sign in to {GITHUB}")
    payload = adopt_payload(request)
    base = adopted_base(request)
    if base is not None:
        return {**payload, "mode": "complete", "base": base}
    module = _pipeline_state()
    journal = adopt_journal(request)
    if journal is not None:
        same = {key: journal["preview"].get(key) for key in payload} == payload
        if module.adoption_published(request.path):
            if not same:
                raise BootstrapError(
                    f"this project is already on GitHub as {journal['preview'].get('owner')}/"
                    f"{journal['preview'].get('repo')}; repeat the arguments of that approval")
            return {**journal["preview"], "approval": journal["approval"], "mode": "resume"}
        if same:
            # A stopped run goes on only while everything is as it was approved.
            again = local_evidence(request, journal["preview"]["epoch"], store / "resume")
            if all(journal["preview"].get(key) == value for key, value in again.items()):
                verify_adopted_address(request, request.path, journal["address"])
                return {**journal["preview"], "approval": journal["approval"], "mode": "resume"}
    if (request.path / ".project" / "REPOSITORY.md").exists():
        raise BootstrapError("REPOSITORY.md already names a repository for this unbound state")
    state = module.load_state(request.path)[0]
    pending = module._pending_discussion_block(request.path, state.phase if state.status == "active" else None)
    if pending and state.status != "blocked":
        raise BootstrapError(pending)
    local = local_evidence(request, epoch, store / "preview")
    evidence = {**payload, **adopt_target(request, module.origin_address(request.path), store / "preview"),
                **local, "epoch": epoch}
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode("utf-8")).hexdigest()
    return {**evidence, "approval": f"{epoch}.{digest}", "mode": "create"}


def create_adopted_remote(request: AdoptRequest) -> str:
    """Create the approved repository. One that somebody else made in the same moment is not ours, even when empty."""
    command = ["gh", "repo", "create", f"{GITHUB}/{request.repository}", f"--{request.visibility}"]
    if request.description:
        command.extend(("--description", request.description))
    created = run(*command, cwd=request.path)
    if created.returncode != 0:
        detail = json.dumps(created.stderr.strip() or created.stdout.strip())
        raise BootstrapError(
            f"create GitHub repository failed: {detail}. Nothing was changed or pushed. Show a new preview; "
            "when the repository exists by now and is empty, that preview names it and asks for a new approval")
    found = github_repository(request.repository)
    if found is None:
        raise BootstrapError(f"{GITHUB} does not show the new repository yet. Nothing was pushed; show a new preview")
    return repository_address(found)


def store_commit(folder: Path, objects: Path) -> None:
    """Put the objects of the approved commit into the repository, each one whole or not at all."""
    for source in sorted(path for path in objects.rglob("*") if path.is_file()):
        target = folder / ".git/objects" / source.relative_to(objects)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f"tmp_obj_{target.name}")
            shutil.copyfile(source, temporary)
            os.replace(temporary, target)


def publish_commit(request: AdoptRequest, journal: dict, store: Path) -> None:
    """Push the approved commit by its id to the approved address. Content of anyone else is never touched."""
    folder, default = request.path, request.default_branch
    address, preview = journal["address"], journal["preview"]
    commit = preview["commit"]
    wanted = {"HEAD": commit, f"refs/heads/{default}": commit}
    verify_adopted_address(request, folder, address)
    present = remote_refs(folder, address)
    if not present:
        # The last look before anything goes online.
        again = local_evidence(request, preview["epoch"], store / "push")
        if any(preview[key] != value for key, value in again.items()):
            raise BootstrapError("the folder changed after the approval, so nothing was pushed; show a new preview")
        adopt_success(_common.run_git(folder, "push", "--no-follow-tags", "--recurse-submodules=no",
                                      address, f"{commit}:refs/heads/{default}"), "push the default branch")
        present = remote_refs(folder, address)
    if present != wanted:
        raise BootstrapError(
            f"origin must hold only {default} at {commit}, with {default} as its default branch; nothing was overwritten")
    adopt_git(folder, "fetch", "origin")
    adopt_git(folder, "remote", "set-head", "origin", "--auto")


def bind_adopted(request: AdoptRequest, preview: dict) -> None:
    """Move to the milestone branch at the published commit. No file changes, and nothing staged is replaced."""
    folder, module = request.path, _pipeline_state()
    commit, start = preview["commit"], preview["head"]
    head = f"refs/heads/{request.branch}"
    ref = _common.run_git(folder, "symbolic-ref", "-q", "HEAD").stdout.strip()
    if ref not in {start["ref"], head} or module._optional_rev(folder, "HEAD") not in {None, commit}:
        raise BootstrapError(
            f"the first commit is on GitHub, but the current branch changed since the approval. Return to "
            f"{start['ref'] or 'the approved commit'} at {commit} and run adopt again, or push your new commits on top "
            f"of origin/{request.default_branch} and run the router again")
    for name in (f"refs/heads/{request.default_branch}", head):
        if module._optional_rev(folder, name) is None:
            adopt_git(folder, "update-ref", name, commit, "")
    if adopt_git(folder, "rev-parse", head) != commit:
        raise BootstrapError(f"existing branch {request.branch} is not at the approved commit")
    adopt_git(folder, "symbolic-ref", "HEAD", head)
    if start["commit"] is None:
        staged = set(_common.run_git(folder, "ls-files", "-z").stdout.split("\0"))
        listed = [entry for entry in _common.run_git(folder, "ls-tree", "-r", "-z", commit).stdout.split("\0")
                  if entry and entry.split("\t", 1)[1] not in staged]
        if listed:
            require_success(_common.run_git(folder, "update-index", "-z", "--index-info", input="\0".join(listed) + "\0"),
                            "record the first commit in the index")


def adopt(request: AdoptRequest, approval: str, repository_template: Path, store: Path) -> dict:
    """Publish the approved commit and bind the existing state to it. Every step can run again."""
    folder = request.path
    epoch = re.fullmatch(r"(\d{1,12})\.[0-9a-f]{64}", approval)
    found = adopt_preview(request, int(epoch[1]) if epoch else 0, store)
    if found["mode"] == "complete":
        request.journal_path.unlink(missing_ok=True)
        return {**found, "status": "complete"}
    if approval != found["approval"]:
        raise BootstrapError("the folder or the request differs from the approved preview; show a new preview")
    if found["mode"] == "create":
        address = create_adopted_remote(request) if found["create"] else found["address"]
        if not (folder / ".git").exists():
            adopt_git(folder, "init", "-q", "-b", request.default_branch)
        preview = {key: value for key, value in found.items() if key not in {"approval", "mode"}}
        atomic_write(request.journal_path, json.dumps(
            {"approval": approval, "address": address, "preview": preview}, indent=2, sort_keys=True) + "\n")
    store_commit(folder, store / ("resume" if found["mode"] == "resume" else "preview") / "objects")
    journal = adopt_journal(request)
    if journal is None:
        raise BootstrapError(f"transaction journal is unreadable: {request.journal_path}; show a new preview")
    if _pipeline_state().origin_address(folder) is None:
        adopt_git(folder, "remote", "add", "origin", journal["address"])
    publish_commit(request, journal, store)
    bind_adopted(request, journal["preview"])
    base = journal["preview"]["commit"]
    write_exact(folder / ".project" / "REPOSITORY.md",
                fill_binding(repository_template, adopt_binding(request, base)))
    module = _pipeline_state()
    state = module.load_state(folder)[0]
    module.transition_state(folder, state.json(), {"branch": request.branch}, "router bound initial milestone")
    request.journal_path.unlink()
    return {**adopt_payload(request), "status": "complete", "base": base}


def adopt_parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Create the GitHub repository of a project that has its state")
    result.add_argument("command", choices=("adopt-preview", "adopt"))
    result.add_argument("--folder", type=Path, required=True)
    result.add_argument("--owner", required=True)
    result.add_argument("--repo", required=True)
    result.add_argument("--visibility", choices=("public", "private", "internal"), required=True)
    result.add_argument("--description")
    result.add_argument("--approval", help="adopt: the `approval` value of the preview that the owner approved")
    result.add_argument("--repository-template", type=Path)
    return result


def adopt_main(argv: Sequence[str]) -> dict:
    arguments = adopt_parser().parse_args(argv)
    try:
        with adopt_environment(), tempfile.TemporaryDirectory(prefix="gsd-path-adopt-") as temporary:
            request = adopt_request(arguments)
            store = Path(temporary)
            if arguments.command == "adopt-preview":
                return adopt_preview(request, int(time.time()), store)
            if arguments.approval is None or arguments.repository_template is None:
                raise BootstrapError("adopt requires --approval and the bundled --repository-template")
            return adopt(request, arguments.approval, arguments.repository_template.resolve(), store)
    except _pipeline_state().PipelineStateError as error:
        raise BootstrapError(str(error)) from error


def parser() -> argparse.ArgumentParser:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument("command", choices=("preview", "create"))
    argument_parser.add_argument("--workspace", type=Path, required=True)
    argument_parser.add_argument("--owner", required=True)
    argument_parser.add_argument("--repo", required=True)
    argument_parser.add_argument(
        "--visibility", choices=("public", "private", "internal"), required=True
    )
    argument_parser.add_argument("--default-checkout", type=Path, required=True)
    argument_parser.add_argument("--worktree", type=Path, required=True)
    argument_parser.add_argument("--description")
    argument_parser.add_argument("--reuse-empty-worktree", action="store_true")
    argument_parser.add_argument("--state-template", type=Path)
    argument_parser.add_argument("--repository-template", type=Path)
    return argument_parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    try:
        if argv and argv[0].startswith("adopt"):
            print(json.dumps(adopt_main(argv), sort_keys=True))
            return 0
        arguments = parser().parse_args(argv)
        request = request_from_arguments(arguments)
        if arguments.command == "preview":
            result = preview(request)
        else:
            if arguments.state_template is None or arguments.repository_template is None:
                raise BootstrapError("create requires both bundled template paths")
            result = create(
                request,
                arguments.state_template,
                arguments.repository_template,
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except BootstrapError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
