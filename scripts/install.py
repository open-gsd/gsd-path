#!/usr/bin/env python3
"""Install GSD Path skills for supported coding agents."""

import argparse
import difflib
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

sys.dont_write_bytecode = True

try:
    from . import sync_skill_resources, runtime_store, status_runtime
except ImportError:  # Direct execution from scripts/.
    import sync_skill_resources  # type: ignore
    import runtime_store
    import status_runtime


def skill_names_for_manifest(manifest: Mapping) -> Tuple[str, ...]:
    return tuple(manifest["skills"])


def targets_for_manifest(manifest: Mapping) -> Tuple[str, ...]:
    return tuple(manifest["hosts"])


def local_roots_for_manifest(manifest: Mapping) -> Mapping[str, str]:
    return {
        target: config["local_root"]
        for target, config in manifest["hosts"].items()
    }


TARGETS = targets_for_manifest(sync_skill_resources.RESOURCE_MANIFEST)
LOCAL_ROOTS = local_roots_for_manifest(sync_skill_resources.RESOURCE_MANIFEST)
SKILL_NAMES = skill_names_for_manifest(sync_skill_resources.RESOURCE_MANIFEST)
SKILL_ALIASES = dict(sync_skill_resources.RESOURCE_MANIFEST["skill_aliases"])
ROUTER_ALIASES = dict(sync_skill_resources.RESOURCE_MANIFEST["router_aliases"])
LOCAL_EDITS_NOTE = (
    "; local edits inside these skills are not carried forward "
    "(see UPDATE.md#local-additions)"
)
CLAUDE_BRIDGE = "@../AGENTS.md\n@../WORKFLOW.md\n"
HOOKS_DIRECTORY = ".gsd-path"
GUARD_SCRIPTS = ("guard_hook.py", "git_guard.py")
GUARD_MARKER = "gsd-path guard"
PROJECT_RUNTIME_SCRIPTS = runtime_store.RUNTIME_FILES
PROJECT_RUNTIME_MARKER = "gsd-path project runtime"
PROJECT_STATUS_LAUNCHER = "status_runtime.py"
PROJECT_STATUS_MARKER = "gsd-path project status launcher"
INSTALL_LOCK_NAME = ".gsd-path-install-lock"
INSTALL_LOCK_OWNER = "owner.json"
INSTALL_LOCK_SCHEMA = "gsd-path/install-lock/v2"
AGENTS_BEGIN = "<!-- gsd-path:begin -->"
AGENTS_END = "<!-- gsd-path:end -->"
# Codex default project_doc_max_bytes; it silently cuts the rest of AGENTS.md.
CODEX_DOC_LIMIT = 32768
# sha256 of each released whole-file AGENTS.md (v1.0.0, v1.1.0, v1.2.0-v1.3.1).
RELEASED_AGENTS = frozenset(
    {
        "dfc969299e10c4430742c66c273436136a813d75e332cecf9403f94c904b330b",
        "3a5c4ed62f397725acce962a7fdfafd5a3296f0a784acafc55454b5304a4eb7c",
        "831de61d4b4b624319930162d45ac88c49cc13ca22894f37733ba68e6503f972",
    }
)
LEGACY_AGENTS_TITLE = "# AGENTS.md — Operating Rules for the GSD Path Pipeline"
# Every released whole-file AGENTS.md carries this marker.
LEGACY_AGENTS_MARKER = "<!-- gsd-path/plain-prompt-reentry/v1 -->"
PROJECT_CONTRACTS = (
    ("AGENTS.md", "## Plain-prompt re-entry"),
    ("WORKFLOW.md", "### Plain-prompt re-entry"),
)
STATUS_ACTIONS = frozenset(
    {
        "bind-initial",
        "block",
        "resume-checkpoint",
        "resume-next-handoff",
        "resume-promotion",
        "resume-shipment",
        "resume-undo",
        "run-phase",
        "validate-integrated",
        "wait",
    }
)
STATUS_PHASES = frozenset(
    {
        "inspect",
        "define",
        "research",
        "decide",
        "roadmap",
        "plan",
        "build",
        "ship",
        "shipped",
    }
)
STATUS_VALUES = frozenset({"active", "done", "blocked"})
STATUS_STATE_FIELDS = frozenset(
    {
        "pipeline",
        "project",
        "milestone",
        "phase",
        "status",
        "branch",
        "archive",
        "integration_default",
        "integration",
        "integration_source",
    }
)
STATUS_INTEGRATION_MODES = frozenset({"direct", "pull-request", "external-landing"})
STATUS_INTEGRATION_SOURCES = frozenset({"default", "milestone"})
STATUS_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
STATUS_BRANCH = re.compile(r"^gsd-path/M(\d{3,})$")
STATUS_ARCHIVE = re.compile(r"^\.project/archive/(\d{3,})-([a-z0-9][a-z0-9-]*)/?$")
STATUS_TRANSITIONS = {
    "inspect": frozenset({"inspect", "define"}),
    "define": frozenset({"define", "research", "plan"}),
    "research": frozenset({"research", "decide"}),
    "decide": frozenset({"decide", "roadmap", "plan"}),
    "roadmap": frozenset({"roadmap", "define"}),
    "plan": frozenset({"plan", "build"}),
    "build": frozenset({"build"}),
    "ship": frozenset({"ship", "plan"}),
    "shipped": frozenset({"ship"}),
}
CLAUDE_MATCHER = ".*"
def _claude_guard_entry(interpreter: str) -> dict:
    """The managed PreToolUse guard entry, as an object."""
    return {
        "matcher": CLAUDE_MATCHER,
        "hooks": [
            {
                "type": "command",
                "command": (
                    f"{interpreter} \"$CLAUDE_PROJECT_DIR/"
                    f"{HOOKS_DIRECTORY}/guard_hook.py\""
                ),
            }
        ],
    }


def claude_hooks_settings(interpreter: str) -> str:
    return (
        json.dumps(
            {"hooks": {"PreToolUse": [_claude_guard_entry(interpreter)]}},
            indent=2,
        )
        + "\n"
    )


def _codex_guard_command(interpreter: str) -> str:
    return (
        f'{interpreter} "$(git rev-parse --show-toplevel)/'
        f'{HOOKS_DIRECTORY}/guard_hook.py"'
    )


def _codex_guard_command_windows(interpreter: str) -> str:
    return (
        'powershell.exe -NoProfile -NonInteractive -Command '
        '"$root = git rev-parse --show-toplevel; '
        f"& {interpreter} (Join-Path $root '{HOOKS_DIRECTORY}\\guard_hook.py')\""
    )


def codex_hooks_settings(interpreter: str) -> str:
    return json.dumps(
        {"hooks": {"PreToolUse": [_codex_guard_entry(interpreter)]}},
        indent=2,
    ) + "\n"


def _codex_guard_entry(interpreter: str) -> dict:
    return {
        "matcher": ".*",
        "hooks": [
            {
                "type": "command",
                "command": _codex_guard_command(interpreter),
                "commandWindows": _codex_guard_command_windows(interpreter),
            }
        ],
    }


def cursor_hooks_settings(interpreter: str) -> str:
    return json.dumps(
        {
            "version": 1,
            "hooks": {"preToolUse": [_cursor_guard_entry(interpreter)]},
        },
        indent=2,
    ) + "\n"


def _cursor_guard_entry(interpreter: str) -> dict:
    return {
        "command": f'{interpreter} "{HOOKS_DIRECTORY}/guard_hook.py"',
        "matcher": ".*",
        "failClosed": True,
    }


CHAINED_HOOK_SUFFIX = ".gsd-path-chained"


def _chained_hook_lines(name: str, guard: str) -> List[str]:
    """Shell lines that run the guard, then the hook that was there before it."""
    lines = [f'chained="$(dirname "$0")/{name}{CHAINED_HOOK_SUFFIX}"']
    if name == "pre-push":
        # Git gives pre-push its ref updates on stdin; both hooks need them.
        return lines + [
            "input=$(cat)",
            '[ -n "$input" ] && input="$input\n"',
            f'printf %s "$input" | {guard} || exit 1',
            'if [ -x "$chained" ]; then printf %s "$input" | exec "$chained" "$@"; fi',
        ]
    return lines + [f"{guard} || exit 1", 'if [ -x "$chained" ]; then exec "$chained" "$@"; fi']


def _git_hook(name: str, purpose: str, arguments: str, interpreter: str, chained: bool) -> str:
    """chained=True also runs `<hook>.gsd-path-chained`, the user's own hook."""
    guard = (
        f"{interpreter} \"$(git rev-parse --show-toplevel)/"
        f"{HOOKS_DIRECTORY}/git_guard.py\" {name}{arguments}"
    )
    head = f"#!/bin/sh\n# gsd-path guard: {purpose}\n"
    if not chained:
        return f"{head}exec {guard}\n"
    return head + "\n".join(_chained_hook_lines(name, guard)) + "\n"


def pre_commit_hook(interpreter: str, chained: bool = False) -> str:
    return _git_hook(
        "pre-commit", "archive immutability before commit.", "", interpreter, chained
    )


def commit_msg_hook(interpreter: str, chained: bool = False) -> str:
    return _git_hook(
        "commit-msg", "archive immutability and ship-commit purity.", ' "$1"',
        interpreter, chained,
    )


def pre_push_hook(interpreter: str, chained: bool = False) -> str:
    return _git_hook(
        "pre-push", "bound branches publish only as ship commits.", ' "$@"',
        interpreter, chained,
    )


GIT_HOOKS = (
    ("pre-commit", pre_commit_hook),
    ("commit-msg", commit_msg_hook),
    ("pre-push", pre_push_hook),
)
GIT_HOOK_NAMES = tuple(name for name, _ in GIT_HOOKS)
MEMBER_HOOK_MARKER = "gsd-path member guard"


def member_hook(interpreter: str, name: str) -> str:
    """A member hook finds its coordinator through the member marker, so a
    moved coordinator needs only `members.py repair`, then runs any chained hook."""
    guard = f'{interpreter} "$coordinator/{HOOKS_DIRECTORY}/git_guard.py" {name} "$@"'
    lines = [
        "#!/bin/sh",
        f"# {MEMBER_HOOK_MARKER}: runs the coordinator's git_guard.py named by this",
        "# repository's member marker, then any chained hook.",
        "common=$(git rev-parse --path-format=absolute --git-common-dir) || exit 1",
        f"coordinator=$({interpreter} -c 'import json, sys; print(json.load(open(sys.argv[1]))[\"coordinator\"])' "
        '"$common/gsd-path/member.json") || {',
        '  echo "gsd-path guard: member marker is unreadable; run members.py repair --repo <coordinator>" >&2',
        "  exit 1",
        "}",
    ]
    return "\n".join(lines + _chained_hook_lines(name, guard)) + "\n"


def install_member_hooks(coordinator: Path, member: Path, dry_run: bool = False) -> List[str]:
    """Install git hooks that hold a member repo to its coordinator's guard.

    Unmanaged hooks are kept as `<hook>.gsd-path-chained` and run after the
    guard passes; the member's own single-repo Path hooks are replaced.
    """
    _validate_project_git_root(member)
    # Imported here so other installer commands keep their small import closure.
    try:
        from . import members
    except ImportError:
        import members
    try:
        role = members.member_role(member)
    except members.MembersError as error:
        raise InstallerError(str(error)) from error
    if role is None or not _same_path(Path(role["coordinator"]), coordinator):
        raise InstallerError(f"{member} is not a member of {coordinator}; run members.py add first")
    guard = coordinator / HOOKS_DIRECTORY / "git_guard.py"
    if guard.is_symlink() or not _is_managed_guard_script(guard):
        raise InstallerError(f"coordinator guard is not installed: {guard}")
    hooks_dir = _resolve_git_hooks_path(member)
    if hooks_dir is None:
        raise InstallerError(f"cannot resolve the git hooks directory of {member}")
    common = Path(subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=os.fspath(member), capture_output=True, encoding="utf-8", errors="replace", check=True,
    ).stdout.strip()).resolve()
    resolved = hooks_dir.resolve()
    worktree_output = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"],
        cwd=os.fspath(member), capture_output=True, check=True,
    ).stdout
    worktrees = [
        Path(os.fsdecode(field[len(b"worktree "):])).resolve()
        for field in worktree_output.split(b"\0") if field.startswith(b"worktree ")
    ]
    if not worktrees or (
        any(resolved.is_relative_to(root) for root in worktrees)
        and not resolved.is_relative_to(common)
    ):
        raise InstallerError(
            f"git hooks path is inside the member worktree: {hooks_dir}; "
            "point core.hooksPath outside the worktree or unset it"
        )
    interpreter = _required_python_runtime("--member-of")
    plan = []
    for name in GIT_HOOK_NAMES:
        hook, chained = hooks_dir / name, hooks_dir / f"{name}{CHAINED_HOOK_SUFFIX}"
        if _hook_is_disabled(hooks_dir, name):
            plan.append((name, hook, chained, False, True))
            continue
        if hook.is_symlink() or chained.is_symlink():
            raise InstallerError(f"refusing a symlinked git hook: {hook}")
        if _lexists(hook) and not hook.is_file():
            raise InstallerError(f"git hook is not a regular file: {hook}")
        text = hook.read_text(encoding="utf-8", errors="replace") if hook.is_file() else None
        chain = (
            text is not None
            and MEMBER_HOOK_MARKER not in text
            and not _is_managed_git_hook_content(text)
        )
        if chain and _lexists(chained):
            raise InstallerError(f"cannot chain {hook}: {chained} already exists")
        plan.append((name, hook, chained, chain, False))
    lines = []
    for name, hook, chained, chain, disabled in plan:
        note = " (keeps the existing hook as a chained hook)" if chain else ""
        if disabled:
            note = " (left disabled)"
        lines.append(f"member hook: {hook}{note}" + (" (dry run)" if dry_run else ""))
    if dry_run:
        return lines
    hooks_dir.mkdir(parents=True, exist_ok=True)
    staged = []
    try:
        for name, _, _, _, disabled in plan:
            if disabled:
                continue
            temporary = hooks_dir / f".{name}.gsd-path-tmp"
            # O_EXCL already refuses any existing name; O_NOFOLLOW (absent on
            # Windows) adds defense in depth where it exists.
            flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
            fd = os.open(temporary, flags, 0o755)
            staged.append(temporary)
            with os.fdopen(fd, "wb") as output:
                if hasattr(os, "fchmod"):  # Windows before 3.13; Git for Windows needs no exec bit.
                    os.fchmod(output.fileno(), 0o755)
                output.write(member_hook(interpreter, name).encode("utf-8"))
        for name, hook, chained, chain, disabled in plan:
            if disabled:
                continue
            if chain:
                os.replace(hook, chained)
            os.replace(hooks_dir / f".{name}.gsd-path-tmp", hook)
    finally:
        for temporary in staged:
            temporary.unlink(missing_ok=True)
    return lines


# Every interpreter a managed hook may be pinned to; each is a command prefix.
INTERPRETER_CANDIDATES = ("python3", "python", "py -3")


def _detect_python_interpreter() -> Optional[str]:
    """Probe for a runnable interpreter (python3, then python, then py -3).

    Emitted hooks must never hard-code an interpreter that does not exist on
    this machine (python3 is typically absent on Windows, and python.org
    installs may put only the py launcher on PATH). The result is a command
    prefix; split it before spawning.
    """
    for candidate in INTERPRETER_CANDIDATES:
        try:
            result = subprocess.run(
                [
                    *candidate.split(),
                    "-B",
                    "-c",
                    "import sys; raise SystemExit(sys.version_info < (3, 9))",
                ],
                capture_output=True,
                check=False,
            )
        except OSError:
            continue
        if result.returncode == 0:
            return candidate
    return None


def _effective_interpreter() -> Optional[str]:
    """Single owner of the interpreter probe and its policy.

    Hook installation fails before writing when no interpreter works.
    """
    return _detect_python_interpreter()


def _resolve_git_hooks_path(project: "Path") -> Optional["Path"]:
    """Effective hooks dir via `git rev-parse --git-path hooks`.

    Honors core.hooksPath and linked worktrees. Returns None when git cannot
    resolve it for this project.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "--git-path", "hooks"],
            cwd=os.fspath(project),
            capture_output=True,
            encoding="utf-8", errors="replace",
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    lines = [line for line in result.stdout.splitlines() if line]
    if len(lines) != 2:
        return None
    toplevel, hooks_path = lines
    if not _same_path(Path(toplevel), project):
        return None
    return Path(os.path.abspath(os.path.join(os.fspath(project), hooks_path)))


def _git_hooks_directory(project: "Path") -> Optional["Path"]:
    return _git_hooks_location(project)[0]


def _git_hooks_location(project: "Path") -> Tuple[Optional["Path"], bool]:
    dot_git = project / ".git"
    if not _lexists(dot_git):
        return None, False
    resolved = _resolve_git_hooks_path(project)
    if resolved is not None:
        return resolved, True
    # Fallback when git is not runnable: only a plain .git directory is safe.
    return (dot_git / "hooks" if dot_git.is_dir() else None), False


def _required_python_runtime(
    command: str, selected: Sequence[str] = ()
) -> str:
    suffix = f" for selected hosts: {', '.join(selected)}" if selected else ""
    interpreter = _effective_interpreter()
    if interpreter is None:
        raise InstallerError(
            f"{command} requires a working Python interpreter{suffix}"
        )
    return interpreter


def _required_hook_runtime(
    project: Path, command: str, selected: Sequence[str] = ()
) -> Tuple[str, Path]:
    suffix = f" for selected hosts: {', '.join(selected)}" if selected else ""
    interpreter = _required_python_runtime(command, selected)
    hooks_dir, resolved = _git_hooks_location(project)
    if not resolved or hooks_dir is None:
        raise InstallerError(
            f"{command} requires an initialized Git repository with a "
            f"resolvable hooks directory{suffix}"
        )
    return interpreter, hooks_dir


OPENCODE_NOTE = (
    "note: OpenCode stable discovers the skills but has no documented hard "
    'explicit-only switch; OpenCode v2 honors opencode/autoinvoke="false". '
    "Invoke @gsd-path or @path; slash commands are not registered."
)
ANTIGRAVITY_NOTE = (
    "note: Antigravity discovers /gsd-path but has no documented hard "
    "explicit-only skill switch; invoke the skill explicitly."
)
KIRO_NOTE = (
    "note: Kiro discovers /gsd-path but has no documented hard explicit-only "
    "skill switch; invoke the skill explicitly."
)
HOST_NOTES = {
    "opencode": OPENCODE_NOTE,
    "antigravity": ANTIGRAVITY_NOTE,
    "kiro": KIRO_NOTE,
}
EXPLICIT_ONLY_TARGETS = frozenset(
    {"claude", "grok", "copilot", "qwen", "cursor", "zed", "kimi", "muse", "shared-agents"}
)
SHARED_AGENT_TARGETS = frozenset({"codex", "antigravity", "zed", "muse"})
SHARED_AGENT_PROFILE = "shared-agents"
CURSOR_AGENT_FILENAME = "gsd-path.md"
CURSOR_AGENT_BACKUP_NAME = "cursor-agent-gsd-path.md"


def _shared_invocations(text: str) -> str:
    hosts = sync_skill_resources.RESOURCE_MANIFEST["hosts"]

    def replace(match: re.Match) -> str:
        quote = match.group("quote") or ""
        skill = match.group("skill")[1:]
        arguments = match.group("arguments") or ""
        paired_quote = match.group("paired_quote") or ""
        paired_skill = match.group("paired_skill")
        paired_arguments = match.group("paired_arguments") or ""
        if paired_skill is not None and (
            paired_skill != skill
            or paired_arguments != arguments
            or paired_quote != quote
        ):
            raise InstallerError("shared invocation pair is inconsistent")
        codex = f"{hosts['codex']['invocation_prefix']}{skill}"
        others = f"{hosts['antigravity']['invocation_prefix']}{skill}"
        return (
            f"{quote}{codex}{arguments}{quote} (Codex) or "
            f"{quote}{others}{arguments}{quote} (Antigravity/Zed/Muse)"
        )

    return re.sub(
        r"(?P<quote>`?)(?P<skill>\$(?:gsd-path(?:-[a-z0-9]+)*|path))"
        r"(?P<arguments> status)?(?P=quote)"
        r"(?: \(Codex\) (?:and|or) (?P<paired_quote>`?)/"
        r"(?P<paired_skill>gsd-path(?:-[a-z0-9]+)*|path)"
        r"(?P<paired_arguments> status)?(?P=paired_quote)"
        r" \((?:other hosts|Antigravity/Zed/Muse)\))?",
        replace,
        text,
    )


def _opencode_invocations(text: str) -> str:
    def collapse(match: re.Match) -> str:
        quote = match.group("quote") or ""
        skill = match.group("skill")[1:]
        arguments = match.group("arguments") or ""
        paired_quote = match.group("paired_quote") or ""
        paired_skill = match.group("paired_skill")
        paired_arguments = match.group("paired_arguments") or ""
        if (
            paired_skill != skill
            or paired_arguments != arguments
            or paired_quote != quote
        ):
            raise InstallerError("OpenCode invocation pair is inconsistent")
        return f"{quote}@{skill}{arguments}{quote}"

    collapsed = re.sub(
        r"(?P<quote>`?)(?P<skill>\$(?:gsd-path(?:-[a-z0-9]+)*|path))"
        r"(?P<arguments> (?:status|config))?(?P=quote)"
        r" \(Codex\) (?:and|or) (?P<paired_quote>`?)/"
        r"(?P<paired_skill>gsd-path(?:-[a-z0-9]+)*|path)"
        r"(?P<paired_arguments> (?:status|config))?(?P=paired_quote)"
        r" \((?:other hosts|Antigravity/Zed/Muse)\)",
        collapse,
        text,
    )
    rewritten = collapsed.replace("$gsd-path", "@gsd-path").replace("$path", "@path")
    return re.sub(
        r" \(or `?/(?:gsd-path(?:-[a-z0-9]+)*|path)(?: status| config)?`?\)",
        "",
        rewritten,
    )


class InstallerError(RuntimeError):
    """A safe, user-facing installation failure."""


@dataclass(frozen=True)
class TargetPlan:
    name: str
    root: Path


@dataclass(frozen=True)
class DeploymentPlan:
    profile: str
    root: Path
    targets: Tuple[str, ...]


@dataclass
class TargetTransaction:
    root: Path
    created_directories: List[Path] = field(default_factory=list)
    backup: Optional[Path] = None
    moved: List[Tuple[Path, Path]] = field(default_factory=list)
    installed: List[Path] = field(default_factory=list)


@dataclass
class ProjectTransaction:
    created_directories: List[Path] = field(default_factory=list)
    copied: List[Path] = field(default_factory=list)
    replaced: List[Tuple[Path, bytes, int]] = field(default_factory=list)


def absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def local_root(target: str, project_dir: Path) -> Path:
    try:
        relative = LOCAL_ROOTS[target]
    except KeyError as error:
        raise ValueError(f"unsupported target: {target}") from error
    return absolute_path(project_dir) / relative


def default_root(target: str, environ: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if environ is None else environ
    if target == "codex":
        return absolute_path(Path("~/.agents/skills"))
    if target == "claude":
        return absolute_path(Path(env.get("CLAUDE_CONFIG_DIR") or "~/.claude") / "skills")
    if target == "grok":
        return absolute_path(Path(env.get("GROK_HOME") or "~/.grok") / "skills")
    if target == "opencode":
        config_dir = env.get("OPENCODE_CONFIG_DIR")
        if config_dir:
            base = Path(config_dir)
        else:
            config_file = env.get("OPENCODE_CONFIG")
            if config_file:
                base = absolute_path(Path(config_file)).parent
            else:
                base = Path(env.get("XDG_CONFIG_HOME") or "~/.config") / "opencode"
        return absolute_path(base / "skills")
    if target == "copilot":
        return absolute_path(Path(env.get("COPILOT_HOME") or "~/.copilot") / "skills")
    if target == "qwen":
        return absolute_path(Path(env.get("QWEN_HOME") or "~/.qwen") / "skills")
    if target == "antigravity":
        return absolute_path(Path("~/.gemini/antigravity-cli/skills"))
    if target == "cursor":
        return absolute_path(Path("~/.cursor/skills"))
    if target in ("zed", "muse"):
        return absolute_path(Path("~/.agents/skills"))
    if target == "kiro":
        return absolute_path(Path(env.get("KIRO_HOME") or "~/.kiro") / "skills")
    if target == "kimi":
        return absolute_path(
            Path(env.get("KIMI_CODE_HOME") or "~/.kimi-code") / "skills"
        )
    raise ValueError(f"unsupported target: {target}")


def legacy_codex_root(environ: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if environ is None else environ
    return absolute_path(Path(env.get("CODEX_HOME") or "~/.codex") / "skills")


def _is_managed_name(name: str) -> bool:
    normalized = name.casefold()
    return (
        normalized in ("ogsd", "gsd-path")
        or normalized in ROUTER_ALIASES
        or normalized.startswith(("ogsd-", "gsd-path-"))
    )


def _is_owned_router_alias(skill_dir: Path) -> bool:
    runtime = skill_dir / "scripts" / "pipeline_state.py"
    if not runtime.is_file():
        return False
    version_file = skill_dir / "VERSION"
    if not version_file.is_file():  # installs before alias version stamping
        return _is_managed_project_runtime(runtime)
    try:
        version = version_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return False
    return (
        re.fullmatch(
            r"[0-9]+(?:\.[0-9]+)+"
            r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
            r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
            version,
        )
        is not None
    )


def _is_managed_install_entry(root: Path, name: str) -> bool:
    if not _is_managed_name(name):
        return False
    if name.casefold() not in ROUTER_ALIASES:
        return True
    return _is_owned_router_alias(root / name)


def _reject_router_alias_collisions(root: Path) -> None:
    if not root.is_dir():
        return
    for alias in ROUTER_ALIASES:
        candidate = root / alias
        if not _lexists(candidate):
            continue
        if _is_owned_router_alias(candidate):
            continue
        raise InstallerError(
            f"refusing to replace unrelated skill {candidate}; "
            "rename it or move it aside before installing GSD Path"
        )


def _stamp_installed_versions(staged_root: Path, version: Optional[str]) -> None:
    if not version:
        return
    for name in {"gsd-path", *ROUTER_ALIASES}:
        (staged_root / name / "VERSION").write_bytes(f"{version}\n".encode("utf-8"))


def _lexists(path: Path) -> bool:
    return os.path.lexists(os.fspath(path))


def _validate_directory_destination(path: Path, label: str) -> None:
    if _lexists(path):
        if path.is_symlink():
            raise InstallerError(f"{label} is a symlink: {path}")
        if not path.is_dir():
            raise InstallerError(f"{label} is not a directory: {path}")
        return
    parent = path.parent
    while not _lexists(parent):
        parent = parent.parent
    if parent.is_symlink() or not parent.is_dir():
        raise InstallerError(f"{label} has an unsafe parent: {parent}")


def _reject_source_symlinks(path: Path) -> None:
    for directory, names, files in os.walk(path, followlinks=False):
        base = Path(directory)
        for name in names + files:
            candidate = base / name
            if candidate.is_symlink():
                raise InstallerError(f"source contains a symlink: {candidate}")


def validate_source(source_root: Path, profiles: Sequence[str]) -> Tuple[str, ...]:
    problems = sync_skill_resources.mismatches(source_root)
    if problems:
        raise InstallerError("source resources are stale: " + "; ".join(problems))

    skills_root = source_root / "skills"
    if not skills_root.is_dir() or skills_root.is_symlink():
        raise InstallerError(f"missing safe skills directory: {skills_root}")
    found = {
        entry.name
        for entry in skills_root.iterdir()
        if _is_managed_name(entry.name)
        and (entry.name.startswith("gsd-path") or entry.name in ROUTER_ALIASES)
    }
    if found != set(SKILL_NAMES):
        raise InstallerError(
            f"expected exactly {len(SKILL_NAMES)} GSD Path skills; found "
            + ", ".join(sorted(found))
        )
    for name in SKILL_NAMES:
        skill = skills_root / name
        if skill.is_symlink() or not skill.is_dir() or not (skill / "SKILL.md").is_file():
            raise InstallerError(f"invalid skill directory: {skill}")
        _reject_source_symlinks(skill)

    for profile in profiles:
        adapter = source_root / "platforms" / profile / "dispatch.md"
        if adapter.is_symlink() or not adapter.is_file():
            raise InstallerError(f"missing dispatch adapter: {adapter}")
        if profile == "cursor":
            agent = source_root / "platforms" / "cursor" / "agent.md"
            if agent.is_symlink() or not agent.is_file():
                raise InstallerError(f"missing Cursor subagent: {agent}")
    return SKILL_NAMES


def _augment_frontmatter(text: str, target: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise InstallerError("SKILL.md is missing YAML frontmatter")
    try:
        end = lines.index("---", 1)
    except ValueError as error:
        raise InstallerError("SKILL.md has unterminated YAML frontmatter") from error
    header = lines[1:end]

    if target in EXPLICIT_ONLY_TARGETS:
        key = "disable-model-invocation:"
        replacement = "disable-model-invocation: true"
        for index, line in enumerate(header):
            if line.startswith(key):
                header[index] = replacement
                break
        else:
            header.append(replacement)
    if target in {"opencode", SHARED_AGENT_PROFILE}:
        try:
            metadata = header.index("metadata:")
        except ValueError:
            header.extend(
                [
                    "metadata:",
                    '  opencode/autoinvoke: "false"',
                ]
            )
        else:
            section_end = metadata + 1
            while section_end < len(header) and (
                not header[section_end] or header[section_end][0].isspace()
            ):
                section_end += 1
            values = {
                "opencode/autoinvoke:": '  opencode/autoinvoke: "false"',
            }
            for key, replacement in values.items():
                for index in range(metadata + 1, section_end):
                    if header[index].strip().startswith(key):
                        header[index] = replacement
                        break
                else:
                    header.insert(section_end, replacement)
                    section_end += 1

    transformed = ["---", *header, "---", *lines[end + 1 :]]
    return "\n".join(transformed) + ("\n" if text.endswith(("\n", "\r")) else "")


def stage_target(source_root: Path, target: str, staged_root: Path) -> None:
    skills_root = source_root / "skills"
    for name in SKILL_NAMES:
        shutil.copytree(skills_root / name, staged_root / name)

    manifest = source_root / "package.json"
    if manifest.is_file():
        try:
            version = json.loads(manifest.read_text(encoding="utf-8")).get("version")
        except (json.JSONDecodeError, AttributeError):
            version = None
        _stamp_installed_versions(staged_root, version)

    adapter = (source_root / "platforms" / target / "dispatch.md").read_text(
        encoding="utf-8"
    )
    for dispatch in sorted(staged_root.glob("*/references/dispatch.md")):
        dispatch.write_bytes(adapter.encode("utf-8"))
    if target == "cursor":
        shutil.copy2(
            source_root / "platforms" / "cursor" / "agent.md",
            staged_root / CURSOR_AGENT_FILENAME,
        )

    if target != "codex":
        if target != SHARED_AGENT_PROFILE:
            for name in SKILL_NAMES:
                metadata = staged_root / name / "agents"
                if metadata.is_dir():
                    shutil.rmtree(metadata)
        invocation = "/gsd-path"
        path_invocation = "/path"
        for name in SKILL_NAMES:
            entrypoint = staged_root / name / "SKILL.md"
            entrypoint.write_bytes(
                _augment_frontmatter(entrypoint.read_text(encoding="utf-8"), target).encode("utf-8"),
            )
        for markdown in sorted(staged_root.rglob("*.md")):
            content = markdown.read_text(encoding="utf-8")
            if target == SHARED_AGENT_PROFILE:
                transformed = _shared_invocations(content)
            elif target == "opencode":
                transformed = _opencode_invocations(content)
            else:
                transformed = content.replace("$gsd-path", invocation).replace(
                    "$path", path_invocation
                )
            markdown.write_bytes(transformed.encode("utf-8"))


def _missing_directories(path: Path) -> List[Path]:
    missing = []
    cursor = path
    while not _lexists(cursor):
        missing.append(cursor)
        cursor = cursor.parent
    return list(reversed(missing))


def _create_directory(path: Path, created: List[Path]) -> None:
    missing = _missing_directories(path)
    created.extend(missing)
    path.mkdir(parents=True, exist_ok=True)


def _release_install_locks(locks: Sequence[Path], created: Sequence[Path]) -> None:
    for lock in reversed(locks):
        (lock / INSTALL_LOCK_OWNER).unlink(missing_ok=True)
        lock.rmdir()
    _remove_empty_directories(created)


def _process_identity(pid: int) -> Optional[str]:
    if os.name == "nt":
        command = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"(Get-Process -Id {pid} -ErrorAction Stop).StartTime.ToUniversalTime().Ticks",
        ]
    else:
        command = ["ps", "-o", "lstart=", "-p", str(pid)]
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", check=False)
    except OSError:
        return None
    value = result.stdout.strip()
    return f"{os.name}:{value}" if result.returncode == 0 and value else None


def _process_alive(pid: int) -> bool:
    """Whether pid names a running process, without signalling it.

    Windows os.kill(pid, 0) sends CTRL_C_EVENT, so Windows asks the kernel.
    status_runtime and install carry verbatim copies (they cannot import this
    module); tests/test_common_platform.py keeps them identical.
    """
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError as error:
            return error.errno == errno.EPERM
        return True
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_ACCESS_DENIED: a protected process exists but refuses the query.
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _stale_install_lock_snapshot(lock: Path) -> Tuple[os.stat_result, bytes]:
    if lock.is_symlink() or not lock.is_dir():
        raise InstallerError(f"unsafe installation lock: {lock}")
    try:
        observed = lock.stat()
        entries = list(lock.iterdir())
        owner_bytes = (lock / INSTALL_LOCK_OWNER).read_bytes()
        owner = json.loads(owner_bytes)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise InstallerError(
            f"installation already in progress for {lock.parent}"
        ) from error
    pid = owner.get("pid")
    identity = owner.get("identity")
    valid = (
        owner.get("schema") == INSTALL_LOCK_SCHEMA
        and isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
        and isinstance(identity, str)
        and identity
        and len(entries) == 1
        and entries[0].name == INSTALL_LOCK_OWNER
    )
    current_identity = _process_identity(pid) if valid else None
    if (
        not valid
        or current_identity == identity
        or (current_identity is None and _process_alive(pid))
    ):
        raise InstallerError(f"installation already in progress for {lock.parent}")
    return observed, owner_bytes


# Access denied and sharing violation: on Windows a scanner or indexer that
# briefly opens a freshly written file blocks moving it or its directory.
_WINDOWS_BUSY_ERRORS = (5, 32)
_MOVE_ATTEMPTS = 20


def _move_retrying(move: Callable[[Path, Path], object], source: Path, destination: Path) -> None:
    """Run ``move``, retried on Windows while another process briefly holds ``source``."""
    if os.name != "nt":
        move(source, destination)
        return
    for attempt in range(_MOVE_ATTEMPTS):
        try:
            move(source, destination)
            return
        except PermissionError as error:
            # A directory moved onto an existing directory also reports access
            # denied; that is not transient, so never retry it.
            if (getattr(error, "winerror", None) not in _WINDOWS_BUSY_ERRORS
                    or os.path.isdir(destination)
                    or attempt == _MOVE_ATTEMPTS - 1):
                raise
            time.sleep(min(0.01 * 2 ** attempt, 0.25))


def _recover_stale_install_lock(lock: Path, quarantine: Path) -> Optional[Path]:
    legacy_quarantine = lock.with_name(f"{lock.name}.stale")
    if not _lexists(lock):
        prefix = f"{lock.name}.stale-"
        for orphan in lock.parent.glob(f"{prefix}*"):
            staging = lock.parent / orphan.name.removeprefix(prefix)
            try:
                _stale_install_lock_snapshot(orphan)
                if _lexists(staging):
                    _stale_install_lock_snapshot(staging)
            except InstallerError:
                continue
            if _lexists(staging):
                shutil.rmtree(staging)
            shutil.rmtree(orphan)
        if _lexists(legacy_quarantine):
            _stale_install_lock_snapshot(legacy_quarantine)
            shutil.rmtree(legacy_quarantine)
        return None
    observed, owner_bytes = _stale_install_lock_snapshot(lock)
    if _lexists(legacy_quarantine):
        _stale_install_lock_snapshot(legacy_quarantine)
        shutil.rmtree(legacy_quarantine)
    try:
        lock.rename(quarantine)
    except (FileNotFoundError, FileExistsError) as error:
        raise InstallerError(
            f"installation already in progress for {lock.parent}"
        ) from error
    try:
        moved = quarantine.stat()
        moved_owner = (quarantine / INSTALL_LOCK_OWNER).read_bytes()
    except OSError as error:
        raise InstallerError(
            f"installation already in progress for {lock.parent}"
        ) from error
    if (
        (moved.st_dev, moved.st_ino) != (observed.st_dev, observed.st_ino)
        or moved_owner != owner_bytes
    ):
        if not _lexists(lock):
            quarantine.rename(lock)
        raise InstallerError(f"installation already in progress for {lock.parent}")
    return quarantine


def _create_install_lock(lock: Path) -> None:
    identity = _process_identity(os.getpid())
    if identity is None:
        raise InstallerError("cannot determine installer process identity")
    staging = Path(tempfile.mkdtemp(prefix=".install-lock-stage-", dir=lock.parent))
    recovery = lock.with_name(f"{lock.name}.stale-{staging.name}")
    quarantine = None
    published = False
    try:
        (staging / INSTALL_LOCK_OWNER).write_bytes(
            (json.dumps(
                {
                    "schema": INSTALL_LOCK_SCHEMA,
                    "pid": os.getpid(),
                    "identity": identity,
                }
            )
            + "\n").encode("utf-8"),
        )
        quarantine = _recover_stale_install_lock(lock, recovery)
        _move_retrying(Path.rename, staging, lock)
        published = True
        if quarantine is not None:
            shutil.rmtree(quarantine)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        if quarantine is not None and _lexists(quarantine):
            if published and _lexists(lock):
                shutil.rmtree(lock)
            if not _lexists(lock):
                quarantine.rename(lock)
            else:
                shutil.rmtree(quarantine)
        if _lexists(lock):
            raise InstallerError(
                f"installation already in progress for {lock.parent}"
            )
        raise


def _install_lock_path(root: Path) -> Path:
    identity = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()
    return Path.home() / ".gsd-path" / "install-locks" / identity / INSTALL_LOCK_NAME


def _acquire_install_locks(roots: Iterable[Path]) -> Tuple[List[Path], List[Path]]:
    locks: List[Path] = []
    for root in roots:
        candidate = _install_lock_path(root)
        if not any(_same_path(candidate, existing) for existing in locks):
            locks.append(candidate)
    locks.sort(key=lambda candidate: os.path.normcase(os.fspath(candidate)))
    acquired: List[Path] = []
    created: List[Path] = []
    try:
        for lock in locks:
            _create_directory(lock.parent, created)
            _create_install_lock(lock)
            acquired.append(lock)
    except BaseException:
        _release_install_locks(acquired, created)
        raise
    return acquired, created


def _backup_path(root: Path, reserved: Sequence[Path] = ()) -> Path:
    candidate = root.parent / "disabled-gsd-skills"
    number = 1
    while _lexists(candidate) or any(
        _same_path(candidate, path) for path in reserved
    ):
        candidate = root.parent / f"disabled-gsd-skills-{number}"
        number += 1
    return candidate


def _backup_existing(
    transaction: TargetTransaction,
    extras: Sequence[Tuple[Path, str]] = (),
) -> None:
    existing = sorted(
        (
            (entry, entry.name)
            for entry in transaction.root.iterdir()
            if _is_managed_install_entry(transaction.root, entry.name)
        ),
        key=lambda item: item[0].name,
    )
    existing.extend((path, backup_name) for path, backup_name in extras if _lexists(path))
    if existing:
        transaction.backup = _backup_path(transaction.root)
        transaction.backup.mkdir()
        for entry, backup_name in existing:
            stored = transaction.backup / backup_name
            transaction.moved.append((entry, stored))
            _move_retrying(os.replace, entry, stored)


def _reserve_directory(path: Path) -> None:
    path.mkdir()


def _reserve_file(path: Path) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        os.close(descriptor)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _apply_target(
    plan: DeploymentPlan, staged_root: Path, transaction: TargetTransaction
) -> None:
    _create_directory(plan.root, transaction.created_directories)
    extras = []
    cursor_agent = None
    if plan.profile == "cursor":
        cursor_agent = plan.root.parent / "agents" / CURSOR_AGENT_FILENAME
        _create_directory(cursor_agent.parent, transaction.created_directories)
        extras.append((cursor_agent, CURSOR_AGENT_BACKUP_NAME))
    _reject_router_alias_collisions(plan.root)
    _backup_existing(transaction, extras)
    for name in SKILL_NAMES:
        destination = plan.root / name
        _reserve_directory(destination)
        transaction.installed.append(destination)
        shutil.copytree(staged_root / name, destination, dirs_exist_ok=True)
    if cursor_agent is not None:
        _reserve_file(cursor_agent)
        transaction.installed.append(cursor_agent)
        shutil.copy2(staged_root / CURSOR_AGENT_FILENAME, cursor_agent)


def _remove_path(path: Path) -> None:
    if not _lexists(path):
        return
    if path.is_symlink() or not path.is_dir():
        path.unlink()
    else:
        shutil.rmtree(path)


def _remove_empty_directories(paths: Iterable[Path]) -> None:
    for path in reversed(list(paths)):
        try:
            path.rmdir()
        except OSError:
            pass


def _rollback_target(transaction: TargetTransaction) -> None:
    for destination in reversed(transaction.installed):
        _remove_path(destination)
    for original, stored in reversed(transaction.moved):
        if _lexists(stored):
            _move_retrying(os.replace, stored, original)
    if transaction.backup is not None:
        try:
            transaction.backup.rmdir()
        except OSError:
            pass
    _remove_empty_directories(transaction.created_directories)


def _chained_hook_path(hook: Path) -> Path:
    return hook.with_name(f"{hook.name}{CHAINED_HOOK_SUFFIX}")


def _foreign_git_hook(hook: Path) -> bool:
    """A regular hook file that no GSD Path installer wrote."""
    if hook.is_symlink() or not hook.is_file():
        return False
    text = hook.read_text(encoding="utf-8", errors="replace")
    return MEMBER_HOOK_MARKER not in text and not _is_managed_git_hook_content(text)


def _require_chainable_git_hook(project: Path, hook: Path) -> None:
    """A foreign hook is kept as `<hook>.gsd-path-chained` and runs after the guard."""
    chained = _chained_hook_path(hook)
    if _lexists(chained):
        raise InstallerError(f"cannot chain {hook}: {chained} already exists")
    # ponytail: only the repository's own .git/hooks. A core.hooksPath directory
    # can be tracked (Husky) or shared by other repositories, so a rename there
    # reaches other people; chain it when a design for tracked hooks exists.
    if not _same_path(hook.parent, project / ".git" / "hooks"):
        raise InstallerError(
            f"cannot chain {hook}: its hooks directory is not this repository's "
            ".git/hooks (core.hooksPath or a linked worktree). Rename it to "
            f"{chained.name} yourself, then rerun: the guard runs it after its own "
            "check. See HOOKS.md."
        )


def _project_destinations(
    project: Path,
    selected: Sequence[str],
    hooks: bool,
    interpreter: str,
    hooks_dir: Optional[Path],
) -> List[Tuple[Path, Optional[str], Optional[str], bool]]:
    """(destination, source name, literal content, executable) per file.

    hooks_dir is the pre-resolved git hooks directory (or None); resolving
    it once per run avoids repeated `git rev-parse` spawns.
    """
    destinations: List[Tuple[Path, Optional[str], Optional[str], bool]] = [
        (project / "AGENTS.md", "AGENTS.md", None, False),
        (project / "WORKFLOW.md", "WORKFLOW.md", None, False),
        (
            project / HOOKS_DIRECTORY / PROJECT_STATUS_LAUNCHER,
            f"scripts/{PROJECT_STATUS_LAUNCHER}",
            None,
            False,
        ),
    ]
    destinations.append((project / HOOKS_DIRECTORY / "runtime.json", None, "", False))
    if "claude" in selected:
        destinations.append(
            (project / ".claude" / "CLAUDE.md", None, CLAUDE_BRIDGE, False)
        )
    if hooks:
        for name in GUARD_SCRIPTS:
            destinations.append(
                (project / HOOKS_DIRECTORY / name, None, runtime_store.guard_launcher(name), False)
            )
        if "claude" in selected:
            destinations.append(
                (
                    project / ".claude" / "settings.json",
                    None,
                    claude_hooks_settings(interpreter),
                    False,
                )
            )
        if "codex" in selected:
            destinations.append(
                (
                    project / ".codex" / "hooks.json",
                    None,
                    codex_hooks_settings(interpreter),
                    False,
                )
            )
        if "cursor" in selected:
            destinations.append(
                (
                    project / ".cursor" / "hooks.json",
                    None,
                    cursor_hooks_settings(interpreter),
                    False,
                )
            )
        if hooks_dir is not None:
            for hook_name, generator in GIT_HOOKS:
                hook = hooks_dir / hook_name
                if _hook_is_disabled(hooks_dir, hook_name):
                    continue
                chained = _lexists(_chained_hook_path(hook)) or _foreign_git_hook(hook)
                destinations.append((hook, None, generator(interpreter, chained), True))
    return destinations


def _hook_is_disabled(hooks_dir: Path, hook_name: str) -> bool:
    """Whether the user deliberately disabled this hook (#469).

    A hook renamed to `<name>.disabled*` stays disabled: reinstalling beside
    the rename would silently re-enable it. The rename only disables while
    the active hook is absent — a leftover active hook next to a rename is
    inspected and refreshed normally, never hidden. The convention matches
    the installer's own `disabled-gsd-skills-<n>` rename style.
    """
    return not _lexists(hooks_dir / hook_name) and any(hooks_dir.glob(f"{hook_name}.disabled*"))


def _native_settings_mergers(
    project: Path, selected: Sequence[str], hooks: bool
) -> Mapping[Path, Callable[[Path, str], str]]:
    mergers = {}
    if not hooks:
        return mergers
    if "claude" in selected:
        mergers[project / ".claude" / "settings.json"] = _merged_claude_settings
    if "codex" in selected:
        mergers[project / ".codex" / "hooks.json"] = _merged_codex_settings
    if "cursor" in selected:
        mergers[project / ".cursor" / "hooks.json"] = _merged_cursor_settings
    return mergers


def _update_replacement(
    project: Path, destination: Path, hooks_dir: Optional[Path]
) -> Optional[Callable[[Path], bool]]:
    """--update replaces managed runtime, guard, and git hook files in place
    and keeps everything else (WORKFLOW.md, CLAUDE.md); AGENTS.md has its own
    block merge. Returns
    the managed-file check for a replaceable destination, or None for a
    kept one."""
    parent = project / HOOKS_DIRECTORY
    if (parent / "runtime.json").is_file() and destination.parent == parent:
        return None  # Stable wiring and selection change only through explicit operations.
    directory = destination.parent
    if _same_path(directory, parent / "runtime"):
        return _is_managed_project_runtime
    if _same_path(destination, parent / PROJECT_STATUS_LAUNCHER):
        return _is_managed_project_status_launcher
    if any(_same_path(destination, parent / name) for name in GUARD_SCRIPTS):
        return _is_managed_guard_script
    if hooks_dir is not None and _same_path(directory, hooks_dir):
        return _is_managed_git_hook
    return None


def _describe_project_path(project: Path, destination: Path) -> str:
    try:
        return destination.relative_to(project).as_posix()
    except ValueError:
        return destination.as_posix()


def _project_files(
    project: Path,
    selected: Sequence[str],
    hooks: bool,
    interpreter: str,
    hooks_dir: Optional[Path],
) -> str:
    return ", ".join(
        _describe_project_path(project, destination)
        for destination, _, _, _ in _project_destinations(
            project, selected, hooks, interpreter, hooks_dir
        )
    )


def _project_result(
    project: Path,
    selected: Sequence[str],
    hooks: bool,
    interpreter: str,
    hooks_dir: Optional[Path],
    update: bool,
    dry_run: bool,
) -> str:
    if not update:
        files = _project_files(project, selected, hooks, interpreter, hooks_dir)
        verb = "would copy" if dry_run else "copied"
        return f"project: {verb} {files} to {project}"
    mergers = _native_settings_mergers(project, selected, hooks)
    refreshed = []
    kept = []
    for destination, _, _, _ in _project_destinations(
        project, selected, hooks, interpreter, hooks_dir
    ):
        replaceable = (
            destination in mergers
            or destination == project / "AGENTS.md"
            or _update_replacement(project, destination, hooks_dir) is not None
        )
        bucket = kept if _lexists(destination) and not replaceable else refreshed
        bucket.append(_describe_project_path(project, destination))
    verb = "would refresh" if dry_run else "refreshed"
    line = f"project: {verb} {', '.join(refreshed)} in {project}"
    if kept:
        line += f"; kept {', '.join(kept)}"
    return line


def _existing_contract_error(destination: Path) -> "InstallerError":
    message = (
        f"project contract already exists: {destination} — the installer never "
        "overwrites project files."
    )
    document = destination.name in ("AGENTS.md", "WORKFLOW.md") or (
        destination.name == "CLAUDE.md" and destination.parent.name == ".claude"
    )
    if document:
        aside = destination.with_name(f"{destination.stem}.pre-path{destination.suffix}")
        if _lexists(aside):
            message += (
                f" First install: {aside} already exists; move the contract to an "
                f"unused name, rerun, then merge its rules into the new {destination.name}."
            )
        else:
            message += (
                f" First install: move it aside with `mv {shlex.quote(str(destination))} "
                f"{shlex.quote(str(aside))}`, rerun, then merge its rules into the new "
                f"{destination.name}."
            )
        message += " Already a GSD Path project:"
    return InstallerError(
        f"{message} Run --update --project PATH to refresh managed "
        "runtime files; merge template changes manually (see UPDATE.md)."
    )


def _agents_block(template: str) -> str:
    return f"{AGENTS_BEGIN}\n{template.rstrip(chr(10))}\n{AGENTS_END}\n"


def _split_agents(text: str, destination: Path) -> Optional[Tuple[str, str]]:
    """Owner text (before, after) around Path's block, or None without markers.
    Markers count only as whole lines; inline mentions are owner text."""
    begins = [m.start() for m in re.finditer(rf"(?m)^{re.escape(AGENTS_BEGIN)}\r?$", text)]
    ends = list(re.finditer(rf"(?m)^{re.escape(AGENTS_END)}\r?(?:\n|$)", text))
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or ends[0].start() < begins[0]:
        begins, ends = len(begins), len(ends)
        raise InstallerError(
            f"{destination} needs exactly one {AGENTS_BEGIN} line followed by one "
            f"{AGENTS_END} line; found {begins} begin and {ends} end markers. "
            "Fix the markers by hand, then rerun."
        )
    return text[:begins[0]], text[ends[0].end():]


def _read_agents(destination: Path) -> Optional[bytes]:
    if not _lexists(destination):
        return None
    try:
        return destination.read_bytes()
    except OSError as error:
        raise InstallerError(f"cannot read {destination}: {error}") from error


def _merged_agents(
    source_root: Path, destination: Path, raw: Optional[bytes] = None
) -> bytes:
    """AGENTS.md with Path's block inserted or replaced; owner text kept as is.
    raw is the current file (None when absent); read from disk when omitted."""
    template = (source_root / "AGENTS.md").read_text(encoding="utf-8")
    block = _agents_block(template)
    if raw is None:
        raw = _read_agents(destination)
    if raw is not None:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise InstallerError(f"cannot read {destination}: {error}") from error
        parts = _split_agents(text, destination)
        if parts is not None:
            merged = parts[0] + block + parts[1]
        elif hashlib.sha256(raw).hexdigest() in RELEASED_AGENTS:
            merged = block  # One-time migration of an unedited whole-file install.
        elif LEGACY_AGENTS_TITLE in text or re.search(
            rf"(?m)^{re.escape(LEGACY_AGENTS_MARKER)}\r?$", text
        ):
            diff = "".join(
                difflib.unified_diff(
                    template.splitlines(keepends=True),
                    text.splitlines(keepends=True),
                    "AGENTS.md (current GSD Path contract)",
                    str(destination),
                )
            )
            raise InstallerError(
                f"{destination} is an edited whole-file GSD Path contract; Path cannot "
                "tell its text from your edits. Migrate by hand: 1) keep your own "
                f"rules from the diff below; 2) move the file aside with `mv "
                f"{shlex.quote(str(destination))} "
                f"{shlex.quote(str(destination.with_name('AGENTS.pre-path.md')))}`; "
                "3) rerun; 4) add your rules after the "
                f"{AGENTS_END} line.\n{diff}"
            )
        else:
            merged = block + "\n" + text  # Block first: Codex cuts the tail.
    else:
        merged = block
    data = merged.encode("utf-8")
    if len(data) > CODEX_DOC_LIMIT:
        aside = destination.with_name("AGENTS.pre-path.md")
        raise InstallerError(
            f"{destination} would be {len(data)} bytes (existing file {len(raw or b'')} "
            f"bytes, GSD Path block {len(block.encode('utf-8'))} bytes). Codex reads "
            f"only the first {CODEX_DOC_LIMIT} bytes and silently cuts the rest. "
            f"Move it aside with `mv {shlex.quote(str(destination))} "
            f"{shlex.quote(str(aside))}`, rerun, then add back only the rules that fit."
        )
    return data


def _apply_agents(
    source_root: Path, destination: Path, transaction: "ProjectTransaction"
) -> None:
    original = _read_agents(destination)
    merged = _merged_agents(source_root, destination, original)
    if original is None:
        try:
            with destination.open("xb") as output:
                transaction.copied.append(destination)
                output.write(merged)
        except FileExistsError as error:
            raise _existing_contract_error(destination) from error
        return
    if original != merged:
        if _read_agents(destination) != original:
            raise InstallerError(f"{destination} changed during install; rerun")
        mode = destination.stat().st_mode & 0o777
        _atomic_write(destination, merged, mode)
        transaction.replaced.append((destination, original, mode))


def _validate_project_git_root(project: Path) -> None:
    probe = project
    while not _lexists(probe):
        probe = probe.parent
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=probe,
            capture_output=True,
            encoding="utf-8", errors="replace",
            check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except OSError:
        return
    top_level = result.stdout.strip()
    if (
        result.returncode == 0
        and top_level
        and not _same_path(Path(top_level), project)
    ):
        raise InstallerError(f"project path is not the Git worktree root: {project}")


GIT_ATTRIBUTES_BEGIN = "# gsd-path:begin"
GIT_ATTRIBUTES_END = "# gsd-path:end"
# Pipeline state is compared and hashed byte for byte. Git for Windows installs
# with core.autocrlf=true, which would check .project files out as CRLF in
# every worktree; this local rule keeps them LF without touching product files.
GIT_ATTRIBUTES_BLOCK = (
    f"{GIT_ATTRIBUTES_BEGIN}\n/.project/** text eol=lf\n{GIT_ATTRIBUTES_END}\n"
)


def _git_attributes_path(project: Path) -> Optional[Path]:
    """The repository's local attributes file, shared by every worktree.

    `--git-path info/attributes` resolves to the common git directory, so
    managed worktrees see the same rule. None when git cannot resolve it.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "--git-path", "info/attributes"],
            cwd=os.fspath(project), capture_output=True,
            encoding="utf-8", errors="replace", check=False,
        )
    except OSError:
        return None
    lines = [line for line in result.stdout.splitlines() if line]
    if result.returncode != 0 or len(lines) != 2 or not _same_path(Path(lines[0]), project):
        return None
    return Path(os.path.abspath(os.path.join(os.fspath(project), lines[1])))


def _merged_git_attributes(raw: Optional[bytes], destination: Path) -> bytes:
    """The attributes file with Path's block inserted or replaced; other lines kept."""
    if raw is None:
        return GIT_ATTRIBUTES_BLOCK.encode("utf-8")
    text = raw.decode("utf-8", "surrogateescape")
    lines = text.splitlines(keepends=True)
    begins = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == GIT_ATTRIBUTES_BEGIN]
    ends = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == GIT_ATTRIBUTES_END]
    if not begins and not ends:
        separator = "" if not text or text.endswith("\n") else "\n"
        merged = text + separator + GIT_ATTRIBUTES_BLOCK
    elif len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        raise InstallerError(
            f"{destination} needs exactly one {GIT_ATTRIBUTES_BEGIN} line followed by "
            f"one {GIT_ATTRIBUTES_END} line; fix the markers by hand, then rerun"
        )
    else:
        merged = "".join(lines[:begins[0]]) + GIT_ATTRIBUTES_BLOCK + "".join(lines[ends[0] + 1:])
    return merged.encode("utf-8", "surrogateescape")


def _read_git_attributes(destination: Path) -> Optional[bytes]:
    if not _lexists(destination):
        return None
    if destination.is_symlink() or not destination.is_file():
        raise InstallerError(f"unsafe git attributes file: {destination}")
    try:
        return destination.read_bytes()
    except OSError as error:
        raise InstallerError(f"cannot read {destination}: {error}") from error


def _apply_git_attributes(project: Path, transaction: "ProjectTransaction") -> None:
    destination = _git_attributes_path(project)
    if destination is None:
        return
    original = _read_git_attributes(destination)
    merged = _merged_git_attributes(original, destination)
    if original == merged:
        return
    _create_directory(destination.parent, transaction.created_directories)
    if original is None:
        try:
            with destination.open("xb") as output:
                transaction.copied.append(destination)
                output.write(merged)
        except FileExistsError as error:
            raise InstallerError(f"{destination} changed during install; rerun") from error
        return
    mode = destination.stat().st_mode & 0o777
    _atomic_write(destination, merged, mode)
    transaction.replaced.append((destination, original, mode))


def _validate_project(
    source_root: Path,
    project: Path,
    selected: Sequence[str],
    hooks: bool,
    reserved_roots: Sequence[Tuple[str, Path]],
    interpreter: str,
    hooks_dir: Optional[Path],
    update: bool = False,
) -> None:
    _validate_directory_destination(project, "project path")
    _validate_project_git_root(project)
    _validate_directory_destination(
        project / HOOKS_DIRECTORY, "project runtime parent directory"
    )
    _validate_directory_destination(
        project / HOOKS_DIRECTORY / "runtime", "project runtime directory"
    )
    project_directories = []
    if "claude" in selected:
        project_directories.append(("Claude", project / ".claude"))
    if hooks and "codex" in selected:
        project_directories.append(("Codex", project / ".codex"))
    if hooks and "cursor" in selected:
        project_directories.append(("Cursor", project / ".cursor"))
    for label, directory in project_directories:
        if _lexists(directory) and (
            directory.is_symlink() or not directory.is_dir()
        ):
            raise InstallerError(f"unsafe {label} project directory: {directory}")
    sources = [
        "AGENTS.md",
        "WORKFLOW.md",
        f"scripts/{PROJECT_STATUS_LAUNCHER}",
        *(f"scripts/{name}" for name in PROJECT_RUNTIME_SCRIPTS),
    ]
    if hooks:
        sources.extend(f"scripts/{name}" for name in GUARD_SCRIPTS)
    for source_name in sources:
        source = source_root / source_name
        if source.is_symlink() or not source.is_file():
            raise InstallerError(f"missing project contract: {source}")
    try:
        runtime_store.prepare(source_root, project, dry_run=True)
    except (OSError, ValueError) as error:
        raise InstallerError(str(error)) from error
    attributes = _git_attributes_path(project)
    if attributes is not None:
        _merged_git_attributes(_read_git_attributes(attributes), attributes)
    mergers = _native_settings_mergers(project, selected, hooks)
    for destination, _, _, _ in _project_destinations(
        project, selected, hooks, interpreter, hooks_dir
    ):
        if destination == project / "AGENTS.md":
            if destination.is_symlink():
                raise _existing_contract_error(destination)
            _merged_agents(source_root, destination)
        elif _lexists(destination):
            merge = mergers.get(destination)
            managed = (
                _update_replacement(project, destination, hooks_dir) if update else None
            )
            if (
                hooks_dir is not None
                and _same_path(destination.parent, hooks_dir)
                and _foreign_git_hook(destination)
            ):
                _require_chainable_git_hook(project, destination)
                continue
            if destination.is_symlink() or (merge is None and not update):
                raise _existing_contract_error(destination)
            if merge is not None:
                merge(destination, interpreter)
            elif managed is not None and not managed(destination):
                raise InstallerError(
                    f"not a managed GSD Path project file: {destination}"
                )
        for label, root in reserved_roots:
            if _paths_overlap(destination, root):
                raise InstallerError(
                    f"project contract overlaps {label}: {destination}, {root}"
                )


def _apply_project(
    source_root: Path,
    project: Path,
    selected: Sequence[str],
    hooks: bool,
    transaction: ProjectTransaction,
    interpreter: str,
    hooks_dir: Optional[Path],
    update: bool = False,
    contracts: bool = True,
) -> None:
    """contracts=False (hook refresh) creates a missing AGENTS.md but never
    rewrites an existing one."""
    try:
        pin = runtime_store.prepare(source_root, project)
    except (OSError, ValueError) as error:
        raise InstallerError(str(error)) from error
    _create_directory(project, transaction.created_directories)
    mergers = _native_settings_mergers(project, selected, hooks)
    for destination, source_name, content, executable in _project_destinations(
        project, selected, hooks, interpreter, hooks_dir
    ):
        if destination.name == "runtime.json" and destination.parent == project / HOOKS_DIRECTORY:
            content = runtime_store.pin_text(pin)
        _create_directory(destination.parent, transaction.created_directories)
        if destination == project / "AGENTS.md" and (
            contracts or not _lexists(destination)
        ):
            _apply_agents(source_root, destination, transaction)
            continue
        merge = mergers.get(destination)
        if (
            hooks_dir is not None
            and _same_path(destination.parent, hooks_dir)
            and _foreign_git_hook(destination)
        ):
            original = destination.read_bytes()
            mode = destination.stat().st_mode & 0o777
            chained = _chained_hook_path(destination)
            with chained.open("xb") as output:
                transaction.copied.append(chained)
                output.write(original)
            chained.chmod(mode)
            _atomic_write(destination, (content or "").encode("utf-8"), 0o755)
            transaction.replaced.append((destination, original, mode))
            continue
        if _lexists(destination) and not destination.is_symlink():
            replaceable = (
                update
                and _update_replacement(project, destination, hooks_dir) is not None
            )
            if merge is not None or replaceable:
                original = destination.read_bytes()
                mode = destination.stat().st_mode & 0o777
                if merge is not None:
                    replacement: Union[str, bytes] = merge(destination, interpreter)
                elif source_name:
                    replacement = (source_root / source_name).read_bytes()
                else:
                    replacement = (content or "").encode("utf-8")
                _atomic_write(
                    destination, replacement, 0o755 if executable else mode
                )
                transaction.replaced.append((destination, original, mode))
                continue
            if update:
                continue
        created = False
        try:
            if source_name:
                with (source_root / source_name).open("rb") as source:
                    with destination.open("xb") as output:
                        created = True
                        shutil.copyfileobj(source, output)
            else:
                with destination.open("xb") as output:
                    created = True
                    output.write(content.encode("utf-8"))
            if executable:
                destination.chmod(0o755)
            transaction.copied.append(destination)
        except FileExistsError as error:
            raise _existing_contract_error(destination) from error
        except (Exception, KeyboardInterrupt):
            if created:
                _remove_path(destination)
            raise
    _apply_git_attributes(project, transaction)


def _rollback_project(transaction: ProjectTransaction) -> None:
    for destination, original, mode in reversed(transaction.replaced):
        _atomic_write(destination, original, mode)
    for destination in reversed(transaction.copied):
        _remove_path(destination)
    _remove_empty_directories(transaction.created_directories)


def _managed_file_contains(destination: Path, marker: str, label: str) -> bool:
    if not destination.is_file():
        return False
    try:
        content = destination.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise InstallerError(f"cannot read {label}: {destination}") from error
    return marker in content


def _is_managed_guard_script(destination: Path) -> bool:
    return _managed_file_contains(destination, GUARD_MARKER, "guard script")


def _is_managed_project_status_launcher(destination: Path) -> bool:
    return _managed_file_contains(
        destination, PROJECT_STATUS_MARKER, "project status launcher"
    )


def _is_managed_project_runtime(destination: Path) -> bool:
    return _managed_file_contains(
        destination, PROJECT_RUNTIME_MARKER, "project runtime"
    )


def _is_managed_git_hook_content(text: str) -> bool:
    return GUARD_MARKER in text and "git_guard.py" in text


def _is_managed_git_hook(destination: Path) -> bool:
    if not destination.is_file():
        return False
    try:
        text = destination.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _is_managed_git_hook_content(text)


def _is_managed_hook_settings(destination: Path) -> bool:
    if not destination.is_file():
        return False
    try:
        parsed = _parsed_managed_settings(destination)
    except InstallerError:
        return False
    return _has_managed_hook_settings(parsed)


def _has_managed_guard_wiring(project: Path) -> bool:
    settings = (
        project / ".claude" / "settings.json",
        project / ".codex" / "hooks.json",
        project / ".cursor" / "hooks.json",
    )
    if any(_is_managed_hook_settings(path) for path in settings):
        return True
    hooks_dir = _git_hooks_directory(project)
    return hooks_dir is not None and any(
        _is_managed_git_hook(hooks_dir / name)
        for name in GIT_HOOK_NAMES
    )


def _atomic_temporary(destination: Path) -> Tuple[int, Path]:
    descriptor, name = tempfile.mkstemp(
        prefix=f".{destination.name}.gsd-path-tmp-", dir=destination.parent
    )
    return descriptor, Path(name)


def _atomic_write(
    destination: Path, content: Union[str, bytes], mode: Optional[int] = None
) -> None:
    descriptor, temporary = _atomic_temporary(destination)
    try:
        if isinstance(content, bytes):
            with os.fdopen(descriptor, "wb") as output:
                output.write(content)
        else:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
                output.write(content)
        if mode is not None:
            temporary.chmod(mode)
        elif destination.is_file() and not destination.is_symlink():
            temporary.chmod(destination.stat().st_mode & 0o777)
        os.replace(temporary, destination)
    except BaseException:
        _remove_path(temporary)
        raise


def _atomic_copy(source: Path, destination: Path) -> None:
    descriptor, temporary = _atomic_temporary(destination)
    try:
        with source.open("rb") as input_file:
            with os.fdopen(descriptor, "wb") as output:
                shutil.copyfileobj(input_file, output)
        os.replace(temporary, destination)
    except BaseException:
        _remove_path(temporary)
        raise


def _is_managed_hook_entry(entry) -> bool:
    """A PreToolUse entry is ours when one of its commands runs the guard."""
    if not isinstance(entry, dict):
        return False
    hooks_list = entry.get("hooks")
    if not isinstance(hooks_list, list):
        return False
    return any(_is_managed_command_hook(hook) for hook in hooks_list)


def _is_guard_command(command: str) -> bool:
    normalized = command.replace("\\", "/")
    match = re.fullmatch(
        r"(?:python3|python|py\s+-3)\s+(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|(\S+))",
        normalized,
    )
    if match is None:
        return False
    script = next(value for value in match.groups() if value is not None)
    managed_script = f"{HOOKS_DIRECTORY}/guard_hook.py"
    return script == managed_script or script.endswith(f"/{managed_script}")


def _is_managed_command_hook(hook) -> bool:
    return (
        isinstance(hook, dict)
        and isinstance(hook.get("command"), str)
        and _is_guard_command(hook["command"])
    )


def _is_managed_direct_hook_entry(entry) -> bool:
    return _is_managed_command_hook(entry)


def _has_managed_hook_settings(parsed: dict) -> bool:
    hooks = parsed.get("hooks")
    if not isinstance(hooks, dict):
        return False
    nested = hooks.get("PreToolUse")
    direct = hooks.get("preToolUse")
    return (
        isinstance(nested, list)
        and any(_is_managed_hook_entry(entry) for entry in nested)
    ) or (
        isinstance(direct, list)
        and any(_is_managed_direct_hook_entry(entry) for entry in direct)
    )


def _parsed_managed_settings(settings: Path) -> dict:
    try:
        content = settings.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise InstallerError(
            f"cannot read managed hook settings file: {settings}: {error}"
        ) from error
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as error:
        raise InstallerError(
            f"managed hook settings file is not valid JSON: {settings}"
        ) from error
    if not isinstance(parsed, dict):
        raise InstallerError(
            f"managed hook settings file is not a JSON object: {settings}"
        )
    return parsed


def _merged_hook_settings(
    settings: Path, event_name: str, managed_entry: dict, is_managed_entry
) -> str:
    parsed = _parsed_managed_settings(settings)
    hooks_object = parsed.get("hooks")
    if not isinstance(hooks_object, dict):
        hooks_object = {}
    existing = hooks_object.get(event_name)
    if not isinstance(existing, list):
        existing = []
    merged = []
    replaced = False
    for entry in existing:
        if is_managed_entry(entry):
            if not replaced:
                merged.append(managed_entry)
                replaced = True
        else:
            merged.append(entry)
    if not replaced:
        merged.append(managed_entry)
    hooks_object[event_name] = merged
    parsed["hooks"] = hooks_object
    return json.dumps(parsed, indent=2) + "\n"


def _merged_nested_hook_settings(settings: Path, managed_entry: dict) -> str:
    parsed = _parsed_managed_settings(settings)
    hooks_object = parsed.get("hooks")
    if not isinstance(hooks_object, dict):
        hooks_object = {}
    existing = hooks_object.get("PreToolUse")
    if not isinstance(existing, list):
        existing = []
    merged = []
    replaced = False
    for entry in existing:
        if not _is_managed_hook_entry(entry):
            merged.append(entry)
            continue
        unrelated_hooks = [
            hook for hook in entry["hooks"] if not _is_managed_command_hook(hook)
        ]
        if not replaced:
            merged.append(managed_entry)
            replaced = True
        if unrelated_hooks:
            merged.append({**entry, "hooks": unrelated_hooks})
    if not replaced:
        merged.append(managed_entry)
    hooks_object["PreToolUse"] = merged
    parsed["hooks"] = hooks_object
    return json.dumps(parsed, indent=2) + "\n"


def _merged_claude_settings(settings: Path, interpreter: str) -> str:
    return _merged_nested_hook_settings(settings, _claude_guard_entry(interpreter))


def _merged_codex_settings(settings: Path, interpreter: str) -> str:
    managed = codex_hooks_settings(interpreter)
    managed_entry = json.loads(managed)["hooks"]["PreToolUse"][0]
    return _merged_nested_hook_settings(settings, managed_entry)


def _merged_cursor_settings(settings: Path, interpreter: str) -> str:
    managed = cursor_hooks_settings(interpreter)
    managed_entry = json.loads(managed)["hooks"]["preToolUse"][0]
    return _merged_hook_settings(
        settings, "preToolUse", managed_entry, _is_managed_direct_hook_entry
    )


def _refreshes_guards(project: Path, full: bool, initialize: bool) -> bool:
    return full or initialize or _has_managed_guard_wiring(project) or any(
        _lexists(project / HOOKS_DIRECTORY / name) for name in GUARD_SCRIPTS
    )


def _contract_section(content: str, heading: str) -> Optional[str]:
    normalized = content.replace("\r\n", "\n")
    match = re.search(rf"(?m)^{re.escape(heading)}$", normalized)
    if match is None:
        return None
    depth = heading.index(" ")
    after_heading = normalized.find("\n", match.start())
    body_start = len(normalized) if after_heading == -1 else after_heading + 1
    next_heading = re.search(rf"(?m)^#{{1,{depth}}}\s", normalized[body_start:])
    end = len(normalized) if next_heading is None else body_start + next_heading.start()
    return normalized[match.start():end].rstrip()


def _has_legacy_project_contracts(source_root: Path, project: Path) -> bool:
    for name, heading in PROJECT_CONTRACTS:
        contract = project / name
        source = source_root / name
        if (
            contract.is_symlink()
            or not contract.is_file()
            or source.is_symlink()
            or not source.is_file()
        ):
            return False
        installed = contract.read_text(encoding="utf-8", errors="replace")
        canonical = source.read_text(encoding="utf-8", errors="replace")
        installed_section = _contract_section(installed, heading)
        if (
            installed_section is None
            or installed_section != _contract_section(canonical, heading)
        ):
            return False
    return True


def _validate_hooks_refresh(
    source_root: Path,
    project: Path,
    full: bool,
    hooks_dir: Optional[Path],
    selected: Sequence[str],
    initialize: bool = False,
) -> None:
    _validate_directory_destination(project, "project path")
    _validate_project_git_root(project)
    _validate_directory_destination(project / HOOKS_DIRECTORY, "guard hooks directory")
    _validate_directory_destination(
        project / HOOKS_DIRECTORY / "runtime", "project runtime directory"
    )
    refresh_guards = _refreshes_guards(project, full, initialize)
    runtime_exists = (project / HOOKS_DIRECTORY / "runtime.json").is_file() or any(
        _lexists(project / HOOKS_DIRECTORY / "runtime" / name)
        for name in PROJECT_RUNTIME_SCRIPTS
    )
    if (
        not initialize
        and not refresh_guards
        and not runtime_exists
        and not _has_legacy_project_contracts(source_root, project)
    ):
        raise InstallerError(
            f"no managed GSD Path hooks or runtime found in project: {project}"
        )
    runtime = project / HOOKS_DIRECTORY / "runtime"
    launcher = project / HOOKS_DIRECTORY / PROJECT_STATUS_LAUNCHER
    launcher_source = source_root / "scripts" / PROJECT_STATUS_LAUNCHER
    if launcher.is_symlink() or (
        _lexists(launcher) and not _is_managed_project_status_launcher(launcher)
    ):
        raise InstallerError(f"not a managed GSD Path status launcher: {launcher}")
    if launcher_source.is_symlink() or not launcher_source.is_file():
        raise InstallerError(
            f"missing project status launcher source: {launcher_source}"
        )
    if runtime.is_dir():
        unexpected = [
            entry.name for entry in runtime.iterdir() if entry.name not in PROJECT_RUNTIME_SCRIPTS
        ]
        if unexpected:
            raise InstallerError(
                "unexpected project runtime entries: " + ", ".join(unexpected)
            )
    if refresh_guards:
        for name in GUARD_SCRIPTS:
            destination = project / HOOKS_DIRECTORY / name
            exists = _lexists(destination)
            if destination.is_symlink():
                raise InstallerError(f"refusing to refresh a symlink: {destination}")
            if exists and not _is_managed_guard_script(destination):
                raise InstallerError(
                    f"not a managed GSD Path guard script: {destination}"
                )
            source = source_root / "scripts" / name
            if source.is_symlink() or not source.is_file():
                raise InstallerError(f"missing guard script source: {source}")
    for name in PROJECT_RUNTIME_SCRIPTS:
        destination = project / HOOKS_DIRECTORY / "runtime" / name
        if destination.is_symlink():
            raise InstallerError(f"refusing to refresh a symlink: {destination}")
        if _lexists(destination) and not _is_managed_project_runtime(destination):
            raise InstallerError(
                f"not a managed GSD Path project runtime: {destination}"
            )
        source = source_root / "scripts" / name
        if source.is_symlink() or not source.is_file():
            raise InstallerError(f"missing project runtime source: {source}")
    if full:
        for target, label, settings in (
            ("claude", "Claude", project / ".claude" / "settings.json"),
            ("codex", "Codex", project / ".codex" / "hooks.json"),
            ("cursor", "Cursor", project / ".cursor" / "hooks.json"),
        ):
            exists = _lexists(settings)
            if initialize and target not in selected:
                continue
            if not exists and target not in selected:
                continue
            _validate_directory_destination(
                settings.parent, f"unsafe {label} project directory"
            )
            if settings.is_symlink():
                raise InstallerError(f"refusing to refresh a symlink: {settings}")
            if exists:
                parsed = _parsed_managed_settings(settings)
                if target not in selected and not _has_managed_hook_settings(parsed):
                    raise InstallerError(
                        f"not a managed GSD Path hook settings file: {settings}"
                    )
        if hooks_dir is not None:
            for hook_name in GIT_HOOK_NAMES:
                hook_path = hooks_dir / hook_name
                if hook_path.is_symlink():
                    raise InstallerError(
                        f"refusing to refresh a symlink: {hook_path}"
                    )
                if _foreign_git_hook(hook_path):
                    _require_chainable_git_hook(project, hook_path)
                elif _lexists(hook_path) and not _is_managed_git_hook(hook_path):
                    raise InstallerError(
                        f"not a managed GSD Path git hook: {hook_path}"
                    )


def refresh_hooks(
    source_root: Path, project: Path, full: bool, dry_run: bool = False,
    selected: Sequence[str] = (), initialize: bool = False,
) -> List[str]:
    _validate_directory_destination(project, "project path")
    if full and not dry_run:
        _required_hook_runtime(project, "--hooks-init" if initialize else "--hooks-refresh-full", selected)
    pinned = os.path.lexists(project / HOOKS_DIRECTORY / "runtime.json")
    if os.path.lexists(project / HOOKS_DIRECTORY / "runtime"):
        raise InstallerError("legacy runtime requires --runtime-migrate before refresh")
    if pinned:
        try:
            status_runtime.resolve_runtime(project)
        except (OSError, ValueError) as error:
            raise InstallerError(str(error)) from error
        _validate_hooks_refresh(source_root, project, full, _git_hooks_directory(project) if full else None, selected, initialize)
        if not dry_run:
            _required_python_runtime("--hooks-refresh", selected)
    elif not initialize and not _has_legacy_project_contracts(source_root, project):
        _validate_hooks_refresh(source_root, project, full, _git_hooks_directory(project) if full else None, selected, initialize)
        raise InstallerError(f"no managed GSD Path hooks or runtime found in project: {project}")
    if dry_run:
        if pinned:
            return ["note: selected runtime retained; use --runtime-upgrade for an explicit upgrade"]
        _validate_hooks_refresh(source_root, project, full,
                                _git_hooks_directory(project) if full else None, selected, True)
        runtime_store.prepare(source_root, project, dry_run=True)
        return [".gsd-path/runtime.json", ".gsd-path/status_runtime.py"]
    locks, created = _acquire_install_locks([project / HOOKS_DIRECTORY])
    try:
        if not pinned:
            interpreter = _required_python_runtime("--hooks-init", selected)
            hooks_dir = _git_hooks_directory(project) if full else None
            _validate_hooks_refresh(source_root, project, full, hooks_dir, selected, True)
            transaction = ProjectTransaction()
            try:
                _apply_project(source_root, project, selected, full, transaction, interpreter, hooks_dir, update=True, contracts=False)
            except BaseException:
                _rollback_project(transaction)
                raise
            return [".gsd-path/runtime.json", ".gsd-path/status_runtime.py"]
        if not full and not _has_managed_guard_wiring(project):
            return ["note: selected runtime retained; use --runtime-upgrade for an explicit upgrade"]
        interpreter = _required_python_runtime("--hooks-refresh", selected)
        hooks_dir = _git_hooks_directory(project) if full else None
        refresh_targets = list(selected)
        if full and not initialize:
            for target, relative in (("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json"), ("cursor", ".cursor/hooks.json")):
                if (project / relative).exists() and target not in refresh_targets:
                    refresh_targets.append(target)
        transaction = ProjectTransaction()
        try:
            _apply_project(source_root, project, refresh_targets, True, transaction, interpreter, hooks_dir, update=True, contracts=False)
        except BaseException:
            _rollback_project(transaction)
            raise
        return ["note: selected runtime retained; stable hooks initialized/refreshed"]
    finally:
        _release_install_locks(locks, created)


def _comparison_path(path: Path) -> Path:
    value = os.path.normcase(os.fspath(path.resolve(strict=False)))
    if sys.platform == "darwin":
        value = value.casefold()
    return Path(value)


def _paths_overlap(left: Path, right: Path) -> bool:
    left = _comparison_path(left)
    right = _comparison_path(right)
    return left == right or left in right.parents or right in left.parents


def _same_path(left: Path, right: Path) -> bool:
    return _comparison_path(left) == _comparison_path(right)


def _deployment_plans(plans: Sequence[TargetPlan]) -> List[DeploymentPlan]:
    if len({plan.name for plan in plans}) != len(plans):
        raise InstallerError("each target may be selected only once")
    unsupported = sorted({plan.name for plan in plans} - set(TARGETS))
    if unsupported:
        raise InstallerError("unsupported target: " + ", ".join(unsupported))

    groups: List[List[TargetPlan]] = []
    for plan in plans:
        for group in groups:
            if _same_path(group[0].root, plan.root):
                group.append(plan)
                break
        else:
            groups.append([plan])

    deployments = []
    for group in groups:
        targets = tuple(plan.name for plan in group)
        target_set = set(targets)
        if len(group) > 1:
            if not target_set <= SHARED_AGENT_TARGETS:
                labels = ", ".join(targets)
                raise InstallerError(
                    "only Codex, Antigravity, Zed, and Muse may share a skills root: "
                    f"{labels}"
                )
            profile = SHARED_AGENT_PROFILE
        elif group[0].name in SHARED_AGENT_TARGETS:
            profile = SHARED_AGENT_PROFILE
        elif _same_path(group[0].root, default_root("codex")):
            raise InstallerError(
                f"{group[0].name} cannot install a host-specific bundle to the "
                "shared ~/.agents/skills root"
            )
        else:
            profile = group[0].name
        deployments.append(DeploymentPlan(profile, group[0].root, targets))
    return deployments


def _validate_distinct_roots(plans: Sequence[DeploymentPlan]) -> None:
    for index, left in enumerate(plans):
        for right in plans[index + 1 :]:
            if _paths_overlap(left.root, right.root):
                raise InstallerError(
                    "target roots overlap: "
                    f"{'+'.join(left.targets)}={left.root}, "
                    f"{'+'.join(right.targets)}={right.root}"
                )

    cursor_plans = [plan for plan in plans if plan.profile == "cursor"]
    for cursor_plan in cursor_plans:
        agent_root = cursor_plan.root.parent / "agents"
        if _paths_overlap(agent_root, cursor_plan.root):
            raise InstallerError(
                "Cursor skills and agent roots overlap: "
                f"skills={cursor_plan.root}, agents={agent_root}"
            )
        for plan in plans:
            if plan is cursor_plan:
                continue
            if _paths_overlap(agent_root, plan.root):
                raise InstallerError(
                    "Cursor agent root overlaps a target root: "
                    f"cursor={agent_root}, {'+'.join(plan.targets)}={plan.root}"
                )


def _append_host_notes(results: List[str], selected: Sequence[str]) -> None:
    for target in TARGETS:
        if target in selected and target in HOST_NOTES:
            results.append(HOST_NOTES[target])


def _install_result(
    plan: DeploymentPlan, dry_run: bool = False, update: bool = False
) -> str:
    verb = "update" if update else "install"
    action = f"would {verb}" if dry_run else ("updated" if update else "installed")
    label = "+".join(plan.targets)
    skill_count = len(SKILL_NAMES)
    if plan.profile == "cursor":
        agent = plan.root.parent / "agents" / CURSOR_AGENT_FILENAME
        return (
            f"{label}: {action} {skill_count} skills to {plan.root} "
            f"and custom subagent to {agent}"
        )
    shared = " shared" if plan.profile == SHARED_AGENT_PROFILE else ""
    return f"{label}: {action} {skill_count}{shared} skills to {plan.root}"


def _managed_entry_count(plan: DeploymentPlan) -> int:
    count = 0
    if plan.root.is_dir():
        count = sum(
            1
            for entry in plan.root.iterdir()
            if _is_managed_install_entry(plan.root, entry.name)
        )
    if plan.profile == "cursor" and _lexists(
        plan.root.parent / "agents" / CURSOR_AGENT_FILENAME
    ):
        count += 1
    return count


def _has_managed_install(root: Path) -> bool:
    return root.is_dir() and any(
        _is_managed_install_entry(root, entry.name) for entry in root.iterdir()
    )


STATE_SCHEMA = "gsd-path/state/v1"


def _read_package_version(manifest: Path) -> Optional[str]:
    try:
        parsed = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    version = parsed.get("version") if isinstance(parsed, dict) else None
    return version if isinstance(version, str) and version else None


def _validated_project_state(source_root: Path, project: Path) -> dict:
    validator = source_root / "scripts" / "pipeline_state.py"
    if (project / HOOKS_DIRECTORY / "runtime.json").exists():
        try:
            validator = status_runtime.resolve_runtime(project) / "pipeline_state.py"
        except (OSError, ValueError) as error:
            raise InstallerError(str(error)) from error
    if validator.is_symlink() or not validator.is_file():
        raise InstallerError(f"canonical state validator is unavailable: {validator}")
    interpreter = _required_python_runtime("--doctor")
    try:
        result = subprocess.run(
            [*interpreter.split(), "-B", str(validator), "validate", "--repo", str(project)],
            cwd=project,
            capture_output=True,
            encoding="utf-8", errors="replace",
            check=False,
        )
    except OSError as error:
        raise InstallerError(f"canonical state validation failed: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown failure"
        raise InstallerError(f"canonical state validation failed: {detail}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise InstallerError("canonical state validator returned invalid JSON") from error
    if not isinstance(payload, dict):
        raise InstallerError("canonical state validator returned an invalid payload")
    state = payload.get("state")
    if (
        payload.get("schema") != STATE_SCHEMA
        or payload.get("status") != "valid"
        or not isinstance(state, dict)
        or not isinstance(state.get("phase"), str)
        or not isinstance(state.get("status"), str)
    ):
        raise InstallerError("canonical state validator returned an invalid payload")
    return state


def _validate_project_runtime_status(source_root: Path, project: Path) -> None:
    interpreter = _required_python_runtime("--doctor")
    runtime = source_root / "scripts" / "pipeline_state.py"
    if (project / HOOKS_DIRECTORY / "runtime.json").exists():
        try:
            runtime = status_runtime.resolve_runtime(project) / "pipeline_state.py"
        except (OSError, ValueError) as error:
            raise InstallerError(f"runtime changed during doctor validation: {error}") from error
    environment = os.environ.copy()
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        result = subprocess.run(
            [*interpreter.split(), "-B", str(runtime), "status", "--repo", str(project)],
            cwd=project,
            capture_output=True,
            encoding="utf-8", errors="replace",
            check=False,
            env=environment,
        )
    except OSError as error:
        raise InstallerError(f"project runtime status failed: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown failure"
        raise InstallerError(f"project runtime status failed: {detail}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise InstallerError("project runtime status returned invalid JSON") from error
    if not _valid_status_payload(payload, project):
        raise InstallerError("project runtime status returned an invalid payload")


def _project_runtime_matches(source_root: Path, project: Path) -> bool:
    if (project / HOOKS_DIRECTORY / "runtime.json").exists():
        try:
            root = status_runtime.resolve_runtime(project)
            launcher = project / HOOKS_DIRECTORY / PROJECT_STATUS_LAUNCHER
            return not launcher.is_symlink() and launcher.read_bytes() == (root / PROJECT_STATUS_LAUNCHER).read_bytes()
        except (OSError, ValueError):
            return False
    pairs = [
        (
            project / HOOKS_DIRECTORY / PROJECT_STATUS_LAUNCHER,
            source_root / "scripts" / PROJECT_STATUS_LAUNCHER,
        ),
        *(
            (
                project / HOOKS_DIRECTORY / "runtime" / name,
                source_root / "scripts" / name,
            )
            for name in PROJECT_RUNTIME_SCRIPTS
        ),
    ]
    try:
        return all(
            not destination.is_symlink()
            and destination.is_file()
            and destination.read_bytes() == source.read_bytes()
            for destination, source in pairs
        )
    except OSError:
        return False


def _valid_status_payload(payload: object, project: Path) -> bool:
    if not isinstance(payload, dict) or payload.get("schema") != "gsd-path/status/v1":
        return False
    state = payload.get("state")
    route = payload.get("route")
    status_path = payload.get("path")
    if (
        payload.get("advance") is not False
        or not isinstance(state, dict)
        or not _valid_status_state(state)
        or not isinstance(route, dict)
        or route.get("action") not in STATUS_ACTIONS
        or not isinstance(route.get("reason"), str)
        or not route["reason"]
        or not isinstance(status_path, str)
        or not Path(status_path).is_absolute()
        or not _same_path(Path(status_path), project / ".project" / "STATE.md")
    ):
        return False
    action = route["action"]
    if action == "run-phase":
        phase = route.get("phase")
        return (
            isinstance(phase, str)
            and phase in STATUS_TRANSITIONS[state["phase"]]
            and state["branch"] is not None
            and payload.get("next_skill") == f"gsd-path-{phase}"
        )
    if "phase" in route:
        return False
    if action == "bind-initial":
        branch = route.get("branch")
        return (
            state["branch"] is None
            and isinstance(branch, str)
            and _valid_status_branch(branch) is not None
            and payload.get("next_skill") == "gsd-path"
        )
    if state["branch"] is None:
        return False
    if action == "validate-integrated" and not (
        state["phase"] == "shipped" and state["status"] == "done"
    ):
        return False
    if action == "wait" and not (
        state["phase"] == "plan" and state["status"] == "done"
    ):
        return False
    expected = "gsd-path-undo" if action == "resume-undo" else None
    if action not in {"resume-undo", "wait"}:
        expected = "gsd-path"
    return payload.get("next_skill") == expected


def _valid_status_state(state: dict) -> bool:
    if set(state) != STATUS_STATE_FIELDS:
        return False
    milestone = state["milestone"]
    branch = state["branch"]
    archive = state["archive"]
    integration_default = state["integration_default"]
    integration = state["integration"]
    integration_source = state["integration_source"]
    archive_match = (
        STATUS_ARCHIVE.fullmatch(archive or "")
        if isinstance(archive, (str, type(None)))
        else None
    )
    if (
        state["pipeline"] != "gsd-path/v2"
        or not isinstance(state["project"], str)
        or STATUS_SLUG.fullmatch(state["project"]) is None
        or not (
            milestone is None
            or isinstance(milestone, str)
            and STATUS_SLUG.fullmatch(milestone) is not None
        )
        or not isinstance(state["phase"], str)
        or state["phase"] not in STATUS_PHASES
        or not isinstance(state["status"], str)
        or state["status"] not in STATUS_VALUES
        or integration_default not in STATUS_INTEGRATION_MODES
        or integration not in STATUS_INTEGRATION_MODES
        or integration_source not in STATUS_INTEGRATION_SOURCES
        or (
            integration_source == "default"
            and integration != integration_default
        )
        or not (branch is None or _valid_status_branch(branch) is not None)
        or not (archive is None or archive_match is not None)
    ):
        return False
    if state["phase"] == "shipped" and (state["status"] != "done" or archive is None):
        return False
    if archive is not None and state["phase"] not in {"build", "ship", "shipped"}:
        return False
    if state["phase"] in {"ship", "shipped"} and branch is None:
        return False
    if archive_match is not None:
        branch_match = _valid_status_branch(branch)
        return (
            milestone == archive_match.group(2)
            and branch_match is not None
            and int(branch_match.group(1)) == int(archive_match.group(1))
        )
    return True


def _valid_status_branch(value: object) -> Optional[re.Match[str]]:
    match = STATUS_BRANCH.fullmatch(value) if isinstance(value, str) else None
    return match if match is not None and int(match.group(1)) >= 1 else None


def _is_executable(path: Path) -> bool:
    try:
        status = path.stat()
    except OSError:
        return False
    if os.name == "nt":
        # Windows has no exec bit; Git for Windows runs any regular hook file.
        return path.is_file()
    return bool(status.st_mode & 0o111)


def _native_guard_contract(
    target: str, project: Path
) -> Optional[Tuple[Path, str, Callable[[str], dict]]]:
    if target == "claude":
        return project / ".claude" / "settings.json", "PreToolUse", _claude_guard_entry
    if target == "codex":
        return project / ".codex" / "hooks.json", "PreToolUse", _codex_guard_entry
    if target == "cursor":
        return project / ".cursor" / "hooks.json", "preToolUse", _cursor_guard_entry
    return None


def _windows_path_warnings() -> List[str]:
    """Settings that deep managed-worktree paths need past 260 characters."""
    import winreg

    warnings = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            enabled = winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1
    except OSError:
        enabled = False
    if not enabled:
        warnings.append("windows: long paths are disabled (LongPathsEnabled=0); files deep in "
                        "managed worktrees may exceed 260 characters")
    try:
        result = subprocess.run(["git", "config", "--get", "core.longpaths"], capture_output=True,
                                encoding="utf-8", errors="replace", check=False)
    except OSError:
        # Without git on PATH there is no git setting to advise on.
        return warnings
    if result.stdout.strip().lower() != "true":
        warnings.append("windows: git core.longpaths is not true; run "
                        "`git config --global core.longpaths true`")
    return warnings


def doctor(
    source_root: Path,
    targets: Sequence[str],
    root_for: Callable[[str], Path],
    project: Optional[Path] = None,
) -> List[dict]:
    findings: List[dict] = []

    def push(level: str, text: str) -> None:
        findings.append({"level": level, "text": text})

    def read_project_file(path: Path, label: str) -> Optional[bytes]:
        try:
            return path.read_bytes()
        except OSError as error:
            push("fail", f"{label} cannot be read: {error}")
            return None

    version = _read_package_version(source_root / "package.json")
    if version is None:
        push("fail", "package: version cannot be read")
    if os.name == "nt":
        for text in _windows_path_warnings():
            push("warn", text)
    seen: List[Tuple[str, Path]] = []
    installed_targets = set()
    for target in targets:
        root = root_for(target)
        prior = next(
            (name for name, other in seen if _same_path(other, root)), None
        )
        if prior is not None:
            push("note", f"{target}: shares {prior}'s skills root")
            continue
        seen.append((target, root))
        try:
            managed_install = _has_managed_install(root)
        except OSError as error:
            push("fail", f"{target}: skills root cannot be read: {error}")
            continue
        if not managed_install:
            push("note", f"{target}: not installed ({root})")
            continue
        installed_targets.add(target)
        missing = [name for name in SKILL_NAMES if not (root / name).is_dir()]
        if missing:
            push(
                "fail",
                f"{target}: incomplete install at {root} — missing {', '.join(missing)}",
            )
            continue
        try:
            stamp = (root / "gsd-path" / "VERSION").read_text(
                encoding="utf-8"
            ).strip()
        except (OSError, UnicodeError):
            stamp = ""
        if not stamp:
            push(
                "warn",
                f"{target}: {len(SKILL_NAMES)} skills at {root}, no VERSION stamp — run --update",
            )
        elif version and stamp != version:
            push(
                "warn",
                f"{target}: stale install at {root} (v{stamp}, current v{version}) — run --update",
            )
        else:
            push("ok", f"{target}: {len(SKILL_NAMES)} skills at {root} (v{stamp})")

    if project is None:
        return findings

    attributes = _git_attributes_path(project)
    if attributes is not None:
        try:
            current = _read_git_attributes(attributes)
            if current is None or _merged_git_attributes(current, attributes) != current:
                push("warn", f"git: {attributes} lacks the GSD Path LF rule for .project — "
                             f'run --update --project "{project}"')
            else:
                push("ok", "git: .project is checked out LF in every worktree")
        except InstallerError as error:
            push("fail", f"git: {error}")
        crlf = sorted(
            path.relative_to(project).as_posix()
            for path in (project / ".project").rglob("*")
            if path.is_file() and not path.is_symlink() and b"\r\n" in path.read_bytes()
        ) if (project / ".project").is_dir() else []
        if crlf:
            # git checkout skips files it considers clean, so delete them first.
            push("warn", f"git: {len(crlf)} .project file(s) were checked out as CRLF "
                         f"(first: {crlf[0]}); with the LF rule in place and changes "
                         "committed, run `git ls-files -z .project | xargs -0 rm -f && "
                         "git checkout -- .project` to restore LF")

    for name, heading in PROJECT_CONTRACTS:
        contract = project / name
        if contract.is_symlink():
            push("fail", f"project: contract {name} is a symlink")
            continue
        if not contract.is_file():
            push("fail", f'project: missing contract {name} — run --project "{project}"')
            continue
        content = read_project_file(contract, f"project: {name}")
        if content is None:
            continue
        canonical = read_project_file(source_root / name, f"package: {name}")
        if canonical is None:
            continue
        if name == "AGENTS.md":
            text = content.decode("utf-8", errors="replace")
            try:
                parts = _split_agents(text, contract)
            except InstallerError as error:
                push("fail", f"project: {error}")
                continue
            if parts is None:
                push("fail", f'project: AGENTS.md has no GSD Path block — run --update --project "{project}"')
            elif _agents_block(canonical.decode("utf-8", errors="replace")) not in text:
                push("fail", f'project: AGENTS.md block is stale — run --update --project "{project}"')
            elif len(content) > CODEX_DOC_LIMIT:
                push(
                    "fail",
                    f"project: AGENTS.md is {len(content)} bytes; Codex reads only "
                    f"the first {CODEX_DOC_LIMIT} — reduce the file to keep all rules visible",
                )
            else:
                push("ok", "project: AGENTS.md block present")
            continue
        installed_section = _contract_section(
            content.decode("utf-8", errors="replace"), heading
        )
        canonical_section = _contract_section(
            canonical.decode("utf-8", errors="replace"), heading
        )
        if installed_section is not None and installed_section == canonical_section:
            push("ok", f"project: {name} present")
        else:
            push(
                "fail",
                f"project: {name} lacks plain-prompt re-entry — merge the current contract",
            )

    bridge = project / ".claude" / "CLAUDE.md"
    if not bridge.is_file():
        push(
            "note",
            "project: no .claude/CLAUDE.md bridge (only written for --claude installs)",
        )
    else:
        content = read_project_file(bridge, "project: .claude/CLAUDE.md")
        if content is not None:
            if content == CLAUDE_BRIDGE.encode():
                push("ok", "project: .claude/CLAUDE.md bridge present")
            else:
                push(
                    "note",
                    "project: .claude/CLAUDE.md exists but is not the managed bridge",
                )

    pinned = os.path.lexists(project / HOOKS_DIRECTORY / "runtime.json")
    runtime = project / HOOKS_DIRECTORY / "runtime"
    if pinned:
        try:
            runtime = status_runtime.resolve_runtime(project)
            push("ok", f"project: selected runtime {status_runtime.declaration(project)['version']}")
        except (OSError, ValueError) as error:
            push("fail", str(error))
            return findings
    launcher = project / HOOKS_DIRECTORY / PROJECT_STATUS_LAUNCHER
    runtime_current = True
    if launcher.is_symlink():
        push("fail", "project: status launcher is a symlink")
        runtime_current = False
    elif not launcher.is_file():
        push("fail", "project: missing status launcher")
        runtime_current = False
    else:
        launcher_content = read_project_file(launcher, "project: status launcher")
        launcher_source = read_project_file(
            (runtime if pinned else source_root / "scripts") / PROJECT_STATUS_LAUNCHER,
            "package: status launcher",
        )
        if launcher_content is None or launcher_source is None:
            runtime_current = False
        else:
            if PROJECT_STATUS_MARKER.encode() not in launcher_content:
                push("warn", "project: status launcher is not managed")
                runtime_current = False
            elif launcher_content != launcher_source:
                push(
                    "warn",
                    "project: status launcher is stale — refresh it with the project contracts",
                )
                runtime_current = False
            else:
                push("ok", "project: status launcher current")
    try:
        _validate_directory_destination(
            project / HOOKS_DIRECTORY, "project runtime parent directory"
        )
        _validate_directory_destination(runtime, "project runtime directory")
    except InstallerError as error:
        push("fail", f"project: unsafe runtime — {error}")
        runtime_current = False
    else:
        for name in PROJECT_RUNTIME_SCRIPTS:
            destination = runtime / name
            if pinned and not _lexists(destination):
                continue  # a valid older selected runtime lacks helpers added later
            if destination.is_symlink():
                push("fail", f"project: runtime {name} is a symlink")
                runtime_current = False
                continue
            if not destination.is_file():
                push("fail", f"project: missing runtime {name}")
                runtime_current = False
                continue
            content = read_project_file(destination, f"project: runtime {name}")
            if content is None:
                runtime_current = False
                continue
            source = read_project_file(
                (runtime if pinned else source_root / "scripts") / name, f"package: runtime {name}"
            )
            if source is None:
                runtime_current = False
                continue
            if PROJECT_RUNTIME_MARKER.encode() not in content:
                push("warn", f"project: runtime {name} is not managed")
                runtime_current = False
            elif content != source:
                push(
                    "warn",
                    f"project: runtime {name} is stale — refresh it with the project contracts",
                )
                runtime_current = False
            else:
                push("ok", f"project: runtime {name} current")

    guard_installed = any(
        _lexists(project / HOOKS_DIRECTORY / name) for name in GUARD_SCRIPTS
    )
    native_wired_targets = set()
    for target in targets:
        contract = _native_guard_contract(target, project)
        if contract is not None and (
            contract[0].is_symlink()
            or _is_managed_hook_settings(contract[0])
        ):
            native_wired_targets.add(target)
    guard_wired = bool(native_wired_targets)
    unreadable_git_hooks = {}
    if _lexists(project / ".git"):
        hooks_dir = _git_hooks_directory(project)
        if hooks_dir is not None:
            for name in GIT_HOOK_NAMES:
                hook_path = hooks_dir / name
                if not _lexists(hook_path):
                    continue
                if hook_path.is_symlink():
                    guard_wired = True
                    continue
                try:
                    hook_text = hook_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
                except OSError as error:
                    unreadable_git_hooks[hook_path] = error
                else:
                    guard_wired = (
                        _is_managed_git_hook_content(hook_text) or guard_wired
                    )
    for hook_path, error in unreadable_git_hooks.items():
        label = _describe_project_path(project, hook_path)
        push("fail", f"hooks: {label} cannot be read: {error}")
    guard_installed = guard_installed or guard_wired
    if not guard_installed:
        push("note", "hooks: guard hooks not installed (opt in with --hooks; see HOOKS.md)")
    else:
        for name in GUARD_SCRIPTS:
            destination = project / HOOKS_DIRECTORY / name
            if destination.is_symlink():
                push("fail", f"hooks: {HOOKS_DIRECTORY}/{name} is a symlink")
                continue
            if not destination.is_file():
                push("fail", f"hooks: missing {HOOKS_DIRECTORY}/{name} — run --hooks-refresh")
                continue
            content = read_project_file(destination, f"hooks: {HOOKS_DIRECTORY}/{name}")
            if content is None:
                continue
            source = read_project_file(
                source_root / "scripts" / name, f"package: guard {name}"
            )
            if pinned:
                source = runtime_store.guard_launcher(name).encode()
            if source is None:
                continue
            if GUARD_MARKER.encode() not in content:
                push("warn", f"hooks: {HOOKS_DIRECTORY}/{name} is not a managed guard script")
            elif content != source:
                push("warn", f"hooks: {HOOKS_DIRECTORY}/{name} is stale — run --hooks-refresh")
            else:
                push("ok", f"hooks: {HOOKS_DIRECTORY}/{name} current")

        hosts = sync_skill_resources.RESOURCE_MANIFEST["hosts"]
        for target in targets:
            if target not in installed_targets and target not in native_wired_targets:
                continue
            contract = _native_guard_contract(target, project)
            if contract is None:
                if hosts[target].get("guard_tier") != "git-only":
                    push("fail", f"hooks: {target} declares a native guard without a health contract")
                continue
            settings, event, entry = contract
            if settings.is_symlink():
                push("fail", f"hooks: {target} native guard wiring is a symlink")
                continue
            if not settings.is_file():
                push("fail", f"hooks: {target} native guard wiring is missing — run --hooks-refresh-full")
                continue
            try:
                parsed = json.loads(settings.read_text(encoding="utf-8"))
                entries = parsed.get("hooks", {}).get(event)
                variants = [entry(candidate) for candidate in INTERPRETER_CANDIDATES]
                current = isinstance(entries, list) and any(
                    candidate in variants for candidate in entries
                )
            except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
                current = False
            if current:
                push("ok", f"hooks: {target} native guard wiring present")
            else:
                push("fail", f"hooks: {target} native guard wiring is stale — run --hooks-refresh-full")

        dot_git = project / ".git"
        if _lexists(dot_git):
            hooks_dir = _git_hooks_directory(project)
            if hooks_dir is None:
                push(
                    "fail",
                    "hooks: cannot resolve the git hooks directory (is git runnable?); git hooks unverified",
                )
            else:
                custom = not _same_path(hooks_dir, dot_git / "hooks")
                missing_from_custom = False
                for hook_name, generator in GIT_HOOKS:
                    hook_path = hooks_dir / hook_name
                    label = _describe_project_path(project, hook_path)
                    if hook_path in unreadable_git_hooks:
                        continue
                    if _hook_is_disabled(hooks_dir, hook_name):
                        push(
                            "ok",
                            f"hooks: {hook_name} is deliberately disabled "
                            f"({hook_name}.disabled* present in {hooks_dir})",
                        )
                        continue
                    if not _lexists(hook_path):
                        push(
                            "fail",
                            f"hooks: {hook_name} is missing from the effective git hooks directory "
                            f"{hooks_dir} — run --hooks-refresh-full",
                        )
                        if custom:
                            missing_from_custom = True
                    elif hook_path.is_symlink():
                        push("fail", f"hooks: {label} is a symlink")
                    else:
                        content = read_project_file(hook_path, f"hooks: {label}")
                        if content is None:
                            continue
                        hook_text = content.decode("utf-8", errors="replace")
                        if not _is_managed_git_hook_content(hook_text):
                            push("warn", f"hooks: {label} is not a managed GSD Path git hook")
                        elif not any(
                            hook_text == generator(
                                candidate, _lexists(_chained_hook_path(hook_path))
                            )
                            for candidate in INTERPRETER_CANDIDATES
                        ):
                            push("warn", f"hooks: {label} is stale — run --hooks-refresh-full")
                        elif not _is_executable(hook_path):
                            push(
                                "warn",
                                f"hooks: {label} is not executable — run --hooks-refresh-full",
                            )
                        else:
                            push("ok", f"hooks: {label} wired")
                if missing_from_custom:
                    push(
                        "warn",
                        f"hooks: core.hooksPath points this repository at {hooks_dir}, "
                        "but the guard hooks are not wired there",
                    )

    project_state = project / ".project"
    state_file = project_state / "STATE.md"
    if not project_state.is_dir():
        push("note", "state: no .project/ pipeline state (nothing started yet)")
    elif not state_file.is_file():
        push("warn", "state: .project/ exists but STATE.md is missing")
    else:
        try:
            state = _validated_project_state(source_root, project)
            if not runtime_current:
                raise InstallerError(
                    "project runtime status was not executed because the installed runtime is not current"
                )
            _validate_project_runtime_status(source_root, project)
            if not _project_runtime_matches(source_root, project):
                raise InstallerError("project runtime changed during doctor validation")
        except InstallerError as error:
            push("fail", f"state: {error}")
        else:
            push("ok", f"state: {state['phase']}/{state['status']}")
    return findings


def detect_installs(
    targets: Sequence[str], roots: Mapping[str, Path]
) -> List[TargetPlan]:
    return [
        TargetPlan(target, roots[target])
        for target in targets
        if _has_managed_install(roots[target])
    ]


def _planned_backup_roots(
    legacy_root: Optional[Path], deployments: Sequence[DeploymentPlan]
) -> List[Tuple[str, Path]]:
    transactions = []
    if legacy_root is not None and legacy_root.is_dir() and any(
        _is_managed_name(entry.name) for entry in legacy_root.iterdir()
    ):
        transactions.append(("Codex legacy backup", legacy_root))
    transactions.extend(
        (f"{'+'.join(plan.targets)} backup", plan.root)
        for plan in deployments
        if _managed_entry_count(plan)
    )

    planned = []
    reserved = []
    for label, root in transactions:
        backup = _backup_path(root, reserved)
        reserved.append(backup)
        planned.append((label, backup))
    return planned


def install(
    source_root: Path,
    plans: Sequence[TargetPlan],
    project: Optional[Path] = None,
    dry_run: bool = False,
    hooks: bool = False,
    migrate_legacy: bool = True,
    update: bool = False,
) -> List[str]:
    if hooks and project is None:
        raise InstallerError("--hooks requires --project")
    selected = [plan.name for plan in plans]
    interpreter = "python3"
    hooks_dir: Optional[Path] = None
    if project is not None and not hooks and not dry_run:
        interpreter = _required_python_runtime("--project", selected)
    elif hooks:
        interpreter, hooks_dir = _required_hook_runtime(project, "--hooks", selected)
    deployments = _deployment_plans(plans)
    adapters = list(dict.fromkeys(deployment.profile for deployment in deployments))
    validate_source(source_root, adapters)
    _validate_distinct_roots(deployments)
    for plan in plans:
        _validate_directory_destination(plan.root, f"{plan.name} skills root")
        if _paths_overlap(plan.root, source_root):
            raise InstallerError(
                f"{plan.name} skills root overlaps source repository: {plan.root}"
            )
    for deployment in deployments:
        if deployment.profile != "cursor":
            continue
        cursor_agent_root = deployment.root.parent / "agents"
        _validate_directory_destination(cursor_agent_root, "Cursor agent root")
        if _paths_overlap(cursor_agent_root, source_root):
            raise InstallerError(
                f"Cursor agent root overlaps source repository: {cursor_agent_root}"
            )
    legacy_root = (
        legacy_codex_root() if migrate_legacy and "codex" in selected else None
    )
    reserved_roots = [
        (f"{'+'.join(plan.targets)} skills root", plan.root) for plan in deployments
    ]
    reserved_roots.extend(
        ("Cursor agent root", plan.root.parent / "agents")
        for plan in deployments
        if plan.profile == "cursor"
    )
    if legacy_root is not None:
        codex_roots = [
            plan.root for plan in deployments if "codex" in plan.targets
        ]
        if any(_same_path(legacy_root, root) for root in codex_roots):
            legacy_root = None
        elif _paths_overlap(legacy_root, source_root):
            raise InstallerError(
                f"Codex legacy root overlaps source repository: {legacy_root}"
            )
        else:
            for label, root in reserved_roots:
                if _paths_overlap(legacy_root, root):
                    raise InstallerError(
                        f"Codex legacy root overlaps {label}: {legacy_root}, {root}"
                    )
    if legacy_root is not None:
        _validate_directory_destination(legacy_root, "Codex legacy skills root")

    planned_backups = _planned_backup_roots(legacy_root, deployments)
    mutation_roots = list(reserved_roots)
    if legacy_root is not None:
        mutation_roots.append(("Codex legacy skills root", legacy_root))
    for backup_label, backup in planned_backups:
        for root_label, root in mutation_roots:
            if _paths_overlap(backup, root):
                raise InstallerError(
                    f"{backup_label} overlaps {root_label}: {backup}, {root}"
                )

    if project is not None:
        _validate_directory_destination(project, "project path")
        _validate_project(
            source_root,
            project,
            selected,
            hooks,
            [*mutation_roots, *planned_backups],
            interpreter,
            hooks_dir,
            update,
        )

    results = []
    with tempfile.TemporaryDirectory(prefix="gsd-path-install-") as temporary:
        staging = Path(temporary)
        staged = []
        for index, plan in enumerate(deployments):
            staged_root = staging / f"{index}-{plan.profile}"
            staged.append(staged_root)
            staged_root.mkdir()
            stage_target(source_root, plan.profile, staged_root)

        if dry_run:
            if legacy_root is not None and legacy_root.is_dir():
                legacy_count = sum(
                    1 for entry in legacy_root.iterdir() if _is_managed_name(entry.name)
                )
                if legacy_count:
                    results.append(
                        f"codex-legacy: would back up {legacy_count} entries from {legacy_root}"
                    )
            for plan in deployments:
                _reject_router_alias_collisions(plan.root)
                count = _managed_entry_count(plan)
                suffix = f"; would back up {count} entries" if count else ""
                results.append(
                    _install_result(plan, dry_run=True, update=update) + suffix
                )
            if project is not None:
                results.append(
                    _project_result(
                        project, selected, hooks, interpreter, hooks_dir, update, True
                    )
                )
            _append_host_notes(results, selected)
            return results

        lock_roots = [plan.root for plan in deployments]
        if legacy_root is not None and legacy_root.is_dir():
            lock_roots.append(legacy_root)
        if project is not None:
            lock_roots.append(project / HOOKS_DIRECTORY)
        install_locks, lock_directories = _acquire_install_locks(lock_roots)
        target_transactions: List[TargetTransaction] = []
        project_transaction = ProjectTransaction()
        try:
            if project is not None:
                _validate_project(
                    source_root,
                    project,
                    selected,
                    hooks,
                    [*mutation_roots, *planned_backups],
                    interpreter,
                    hooks_dir,
                    update,
                )
            if legacy_root is not None and legacy_root.is_dir():
                legacy_transaction = TargetTransaction(legacy_root)
                target_transactions.append(legacy_transaction)
                _backup_existing(legacy_transaction)
                if legacy_transaction.backup is not None:
                    results.append(
                        "codex-legacy: backed up "
                        f"{len(legacy_transaction.moved)} entries to "
                        f"{legacy_transaction.backup}{LOCAL_EDITS_NOTE}"
                    )
            for index, plan in enumerate(deployments):
                transaction = TargetTransaction(plan.root)
                target_transactions.append(transaction)
                _apply_target(plan, staged[index], transaction)
                results.append(_install_result(plan, update=update))
                if transaction.backup is not None:
                    results.append(
                        f"{'+'.join(plan.targets)}: backed up "
                        f"{len(transaction.moved)} entries "
                        f"to {transaction.backup}{LOCAL_EDITS_NOTE}"
                    )
            if project is not None:
                result_line = _project_result(
                    project, selected, hooks, interpreter, hooks_dir, update, False
                )
                _apply_project(
                    source_root,
                    project,
                    selected,
                    hooks,
                    project_transaction,
                    interpreter,
                    hooks_dir,
                    update,
                )
                results.append(result_line)
        except (Exception, KeyboardInterrupt) as error:
            rollback_errors = []
            try:
                _rollback_project(project_transaction)
            except (Exception, KeyboardInterrupt) as rollback_error:
                rollback_errors.append(str(rollback_error))
            for transaction in reversed(target_transactions):
                try:
                    _rollback_target(transaction)
                except (Exception, KeyboardInterrupt) as rollback_error:
                    rollback_errors.append(str(rollback_error))
            detail = ""
            if rollback_errors:
                detail = f"; rollback incomplete: {'; '.join(rollback_errors)}"
            reason = "interrupted" if isinstance(error, KeyboardInterrupt) else str(error)
            raise InstallerError(
                f"installation failed and was rolled back: {reason}{detail}"
            ) from error
        finally:
            _release_install_locks(install_locks, lock_directories)
    _append_host_notes(results, selected)
    return results


def _is_installed_skill(skill_dir: Path) -> bool:
    """The desktop app's rule: a VERSION stamp or a SKILL.md that names gsd-path."""
    if (skill_dir / "VERSION").is_file():
        return True
    try:
        return "gsd-path" in (skill_dir / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def uninstall(plans: Sequence[TargetPlan], dry_run: bool = False) -> List[str]:
    """Remove installed skills only. Project contracts and hooks stay."""
    found = []
    for plan in _deployment_plans(plans):
        owned, kept = [], []
        names = sorted(entry.name for entry in plan.root.iterdir()) if plan.root.is_dir() else []
        for name in names:
            if not _is_managed_name(name):
                continue
            entry = plan.root / name
            if _is_managed_install_entry(plan.root, name) and _is_installed_skill(entry):
                owned.append(entry)
            else:
                kept.append(entry)
        agent = plan.root.parent / "agents" / CURSOR_AGENT_FILENAME
        if plan.profile == "cursor" and agent.is_file():
            owned.append(agent)
        found.append(("+".join(plan.targets), plan.root, owned, kept))
    results = []
    locks, created = _acquire_install_locks(
        [] if dry_run else [root for _, root, owned, _ in found if owned]
    )
    try:
        for label, root, owned, kept in found:
            results.extend(f"{label}: kept {entry} (not owned by GSD Path)" for entry in kept)
            for entry in owned:
                if not dry_run:
                    _remove_path(entry)
                results.append(f"{label}: {'would remove' if dry_run else 'removed'} {entry}")
            if not owned:
                results.append(f"{label}: nothing to remove ({root})")
    except OSError as error:
        raise InstallerError(
            f"uninstall stopped: {error}; fix the cause and run it again"
        ) from error
    finally:
        _release_install_locks(locks, created)
    return results


def _runtime_provenance(arguments, source_root: Path):
    """Owner-recorded provenance from --runtime-provenance-* upgrade flags.

    When the supplied source root is a git checkout and no patch reference
    was given, its HEAD sha is recorded with one best-effort rev-parse.
    Provenance is display/audit metadata on the runtime declaration only; it
    never joins the pinned digest or runtime validation.
    """
    supplied = (arguments.runtime_provenance_source, arguments.runtime_provenance_patch,
                arguments.runtime_provenance_note)
    recorded = {key: value for key, value in zip(runtime_store.PROVENANCE_KEYS, supplied) if value}
    if not recorded:
        return None
    if "patch_ref" not in recorded:
        try:
            head = subprocess.run(["git", "rev-parse", "--show-toplevel", "HEAD"], cwd=source_root,
                                  capture_output=True, encoding="utf-8", check=True)
            toplevel, _, sha = head.stdout.strip().partition("\n")
            if sha and Path(toplevel).resolve() == Path(source_root).resolve():
                recorded["patch_ref"] = sha
        except (OSError, subprocess.CalledProcessError):
            pass
    return recorded


UNINSTALL_CONFLICTS = (
    "update", "hooks", "hooks-init", "hooks-refresh", "hooks-refresh-full",
    "runtime-restore", "runtime-upgrade", "runtime-migrate", "doctor", "member-of",
)


def parser() -> argparse.ArgumentParser:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    for target in TARGETS:
        argument_parser.add_argument(f"--{target}", action="store_true")
        argument_parser.add_argument(f"--{target}-root", type=Path)
    argument_parser.add_argument("--adapter-request", action="store_true", help=argparse.SUPPRESS)
    argument_parser.add_argument("--all", action="store_true", dest="all_targets")
    argument_parser.add_argument("--update", action="store_true")
    argument_parser.add_argument(
        "--uninstall",
        action="store_true",
        help="remove installed GSD Path skills from the selected targets; "
        "keeps other skills, host settings, project contracts, and hooks",
    )
    argument_parser.add_argument("--local", action="store_true")
    argument_parser.add_argument("--dry-run", action="store_true")
    argument_parser.add_argument("--project", type=Path)
    argument_parser.add_argument("--member-of", type=Path)
    argument_parser.add_argument("--doctor", action="store_true")
    runtime_actions = argument_parser.add_mutually_exclusive_group()
    for action in ("restore", "upgrade", "migrate"):
        runtime_actions.add_argument(f"--runtime-{action}", action="store_true")
    argument_parser.add_argument("--runtime-provenance-source")
    argument_parser.add_argument("--runtime-provenance-patch")
    argument_parser.add_argument("--runtime-provenance-note")
    argument_parser.add_argument("--hooks", action="store_true")
    argument_parser.add_argument("--hooks-init", action="store_true")
    argument_parser.add_argument("--hooks-refresh", action="store_true")
    argument_parser.add_argument("--hooks-refresh-full", action="store_true")
    argument_parser.add_argument(
        "--source-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help=argparse.SUPPRESS,
    )
    return argument_parser


def _state_phase(project: Path) -> Optional[str]:
    """The frontmatter phase of an open milestone's STATE.md, if any (#551)."""
    state = project / ".project" / "STATE.md"
    try:
        text = state.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"(?m)^phase:\s*(.+)$", text)
    return match.group(1).strip().strip('"') if match else None


def runtime_upgrade_preflight(source_root: Path, project: Path) -> List[str]:
    """Warnings from running the incoming runtime's handoff checks (#551).

    Read-only gates from the source being installed run against the open
    milestone's existing artifacts; failures warn, never refuse — an upgrade
    is the owner's call. Each warning names the check and its file, and a
    Corrections-format failure names the migrate-corrections renumbering.
    """
    phase = _state_phase(project)
    if phase is None:
        return []
    checks: List[tuple] = []
    if (project / ".project" / "intent" / "INTENT.md").is_file():
        checks.append(("intent", ("intent",)))
    if phase == "plan":
        checks.append(("plan", ("plan",)))
    elif phase == "build":
        reviews = sorted((project / ".project" / "review").glob("wave-*.cycle*.md")) \
            if (project / ".project" / "review").is_dir() else []
        checks.extend((f"wave ({review.name})", ("wave", "--review", review.relative_to(project).as_posix()))
                      for review in reviews)
    elif phase == "ship":
        checks.append(("final", ("final",)))
    warnings = []
    for label, arguments in checks:
        completed = subprocess.run(
            [sys.executable, "-B", str(source_root / "scripts" / "check_handoffs.py"),
             *arguments, "--repo", str(project)],
            capture_output=True, encoding="utf-8", errors="replace",
        )
        if completed.returncode == 0:
            continue
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        message = detail[-1] if detail else "failed"
        warnings.append(f"preflight: {label} failed under the incoming runtime: {message}")
        if "Corrections entry is not numbered" in message:
            warnings.append(
                "preflight: run the migrate-corrections renumbering first — number "
                "`- <date>:` entries under ## Corrections as "
                "`- C<n> <date>: <ruling>` in file order; recovery gates accept "
                "the migrated form (#551)")
    return warnings


def main(argv: Optional[Sequence[str]] = None) -> int:
    argument_parser = parser()
    arguments = argument_parser.parse_args(argv)
    if arguments.adapter_request:
        try:
            request = json.load(sys.stdin)
            source = Path(request["source"])
            project = Path(request["project"])
            action = request["action"]
            if action == "install":
                plans = [TargetPlan(p["name"], Path(p["root"])) for p in request["plans"]]
                result = install(source, plans, project=project, dry_run=request["dryRun"],
                                 hooks=request["hooks"], migrate_legacy=request["migrateLegacy"],
                                 update=request["update"])
            elif action == "refresh":
                result = refresh_hooks(source, project, request["full"], request["dryRun"],
                                       request["selected"], request["initialize"])
            elif action == "doctor":
                result = doctor(source, request["targets"], lambda target: Path(request["roots"][target]), project)
            else:
                raise InstallerError("unknown installer adapter action")
            print(json.dumps(result))
            return 0
        except (InstallerError, OSError, ValueError, KeyError) as error:
            print(str(error), file=sys.stderr)
            return 1
    source_root = absolute_path(arguments.source_root)
    project = (
        absolute_path(arguments.project) if arguments.project is not None else None
    )
    if arguments.uninstall:
        conflicts = [
            f"--{name}" for name in UNINSTALL_CONFLICTS
            if getattr(arguments, name.replace("-", "_"))
        ]
        if conflicts:
            print(f"error: --uninstall cannot be combined with {', '.join(conflicts)}", file=sys.stderr)
            return 2
        if project is not None:
            print(
                "error: --uninstall removes installed skills only; project contracts and hooks "
                "are not removed (.project/, .gsd-path/, the AGENTS.md block, guard hooks). "
                "Run it without --project.",
                file=sys.stderr,
            )
            return 2
    runtime_action = next((action for action in ("restore", "upgrade", "migrate")
                           if getattr(arguments, "runtime_" + action)), None)
    provenance = _runtime_provenance(arguments, source_root)
    if provenance is not None and runtime_action != "upgrade":
        argument_parser.error("--runtime-provenance-* requires --runtime-upgrade")
    if runtime_action:
        if project is None:
            argument_parser.error(f"--runtime-{runtime_action} requires --project")
        try:
            _validate_project_git_root(project)
            if runtime_action in ("upgrade", "migrate"):
                # stdout, not stderr: the daemon surfaces the installer's
                # stdout tail on success, and the upgrade still succeeds.
                # The daemon's legacy-runtime path shells --runtime-migrate,
                # and the ruling covers the daemon path too (#551).
                for warning in runtime_upgrade_preflight(source_root, project):
                    print(warning)
            locks, created = ([], []) if arguments.dry_run else _acquire_install_locks([project / HOOKS_DIRECTORY])
            try:
                pin = runtime_store.operate(source_root, project, runtime_action,
                                            dry_run=arguments.dry_run, provenance=provenance)
            finally:
                _release_install_locks(locks, created)
            print(f"runtime: {runtime_action} {pin['version']} ({pin['digest']})"
                  + (" (dry run)" if arguments.dry_run else ""))
            if pin.get("backup"):
                print(f"legacy runtime backup: {pin['backup']}")
            return 0
        except (InstallerError, OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
    if arguments.member_of is not None:
        if project is None:
            argument_parser.error("--member-of requires --project")
        try:
            for line in install_member_hooks(
                absolute_path(arguments.member_of), project, arguments.dry_run
            ):
                print(line)
            return 0
        except (InstallerError, OSError, subprocess.CalledProcessError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
    if arguments.doctor:
        named = [target for target in TARGETS if getattr(arguments, target)]
        selected = named if named and not arguments.all_targets else list(TARGETS)

        def root_for(target: str) -> Path:
            override = getattr(arguments, f"{target}_root")
            if override is not None:
                return absolute_path(override)
            if arguments.local:
                return local_root(target, Path.cwd())
            return default_root(target)

        findings = doctor(source_root, selected, root_for, project)
        for finding in findings:
            level = finding["level"]
            text = finding["text"]
            if level == "fail":
                print(f"error: {text}", file=sys.stderr)
            elif level == "ok":
                print(text)
            else:
                print(f"note: {text}")
        failed = sum(finding["level"] == "fail" for finding in findings)
        print(
            f"{failed} problem{'s' if failed != 1 else ''} found."
            if failed
            else "Healthy."
        )
        return 1 if failed else 0
    hooks_init = arguments.hooks_init
    if hooks_init or arguments.hooks_refresh or arguments.hooks_refresh_full:
        if project is None:
            option = "--hooks-init" if hooks_init else "--hooks-refresh"
            print(f"error: {option} requires --project", file=sys.stderr)
            return 2
        try:
            selected = [
                target
                for target in TARGETS
                if arguments.all_targets or getattr(arguments, target)
            ]
            if hooks_init and not selected:
                print(
                    "error: --hooks-init requires at least one target or --all",
                    file=sys.stderr,
                )
                return 2
            problems = sync_skill_resources.mismatches(source_root)
            if problems:
                raise InstallerError(
                    "source resources are stale: " + "; ".join(problems)
                )
            refreshed = refresh_hooks(
                source_root,
                project,
                hooks_init or arguments.hooks_refresh_full,
                arguments.dry_run,
                selected,
                hooks_init,
            )
            notes = [line for line in refreshed if line.startswith("note:")]
            files = [line for line in refreshed if not line.startswith("note:")]
            if arguments.dry_run:
                prefix = "would initialize" if hooks_init else "would refresh"
            else:
                prefix = "initialized" if hooks_init else "refreshed"
            print(f"hooks: {prefix} {', '.join(files)}")
            for note in notes:
                print(note)
        except InstallerError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0
    selected = [
        target
        for target in TARGETS
        if arguments.all_targets or getattr(arguments, target)
    ]
    if not selected:
        if arguments.update:
            selected = list(TARGETS)
        else:
            argument_parser.error("select at least one target or --all")

    roots = {}
    for target in selected:
        override = getattr(arguments, f"{target}_root")
        roots[target] = (
            absolute_path(override)
            if override is not None
            else (
                local_root(target, Path.cwd())
                if arguments.local
                else default_root(target)
            )
        )
    plans = (
        detect_installs(selected, roots)
        if arguments.update
        else [TargetPlan(target, roots[target]) for target in selected]
    )
    if arguments.update and not plans:
        scope = "this project" if arguments.local else "global roots"
        print(
            "error: no existing GSD Path skills found to update "
            f"({scope}); run an install first, e.g. --all"
            + (" --local" if arguments.local else ""),
            file=sys.stderr,
        )
        return 1
    try:
        for result in uninstall(plans, arguments.dry_run) if arguments.uninstall else install(
            source_root,
            plans,
            project,
            arguments.dry_run,
            arguments.hooks,
            migrate_legacy=not arguments.local,
            update=arguments.update,
        ):
            print(result)
    except InstallerError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
