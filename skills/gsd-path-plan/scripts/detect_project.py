#!/usr/bin/env python3
# gsd-path project runtime
"""Classify or initialize a working tree.

The router, define, and inspect phases call this instead of inferring
brownfield vs greenfield from a directory listing. classify is read-only.
initialize creates .project/STATE.md after classifying a new brownfield or
greenfield project.

Verdicts:

- owned — `.project/` is a real directory with a regular `STATE.md` and no
  unsafe project paths; route by that file, not detection
- orphan — `.project/` is unsafe, or it contains an entry without a safe
  regular `STATE.md`; the initializer's regular temporary state file and an
  ignored, untracked regular `.DS_Store` are exceptions
- brownfield — no owned state, `.project/` empty, absent, or containing only
  an ignored `.DS_Store`, and at least one in-scope signal (package/build
  manifest, source file, tracked signal in git, or substantive system
  documentation)
- greenfield — no owned state, `.project/` empty, absent, or containing only
  an ignored `.DS_Store`, and no signal

Ignored path components: `.git`, `node_modules`, vendored/generated trees,
build output, and managed GSD Path installation artifacts. `.project/` is
never a brownfield signal; it only decides owned vs orphan. A title-only root
README, with or without a Markdown suffix, is not substantive documentation.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys

# Runtime helpers must not modify their immutable installation.
sys.dont_write_bytecode = True
from datetime import date
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Iterable, NamedTuple, Optional, Sequence

try:
    from . import _common
except ImportError:
    import _common

try:
    import fcntl

    def lock_exclusive(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

except ImportError:  # Windows does not provide POSIX file locks.
    import errno
    import msvcrt
    import time

    def lock_exclusive(fd: int) -> None:
        delay = 0.01
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.25)


IGNORE_DIRS = {
    ".git",
    "node_modules",
    "dist",
    "build",
    "out",
    "target",
    "vendor",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "coverage",
    ".turbo",
    ".cache",
    "generated",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "bower_components",
}

MANIFEST_NAMES = {
    "package.json",
    "pnpm-workspace.yaml",
    "lerna.json",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "Pipfile",
    "Cargo.toml",
    "go.mod",
    "Gemfile",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "CMakeLists.txt",
    "Dockerfile",
    "Makefile",
    "makefile",
    "meson.build",
    "composer.json",
    "mix.exs",
    "Package.swift",
    "deno.json",
    "deno.jsonc",
    "flake.nix",
    "WORKSPACE",
    "WORKSPACE.bazel",
    "MODULE.bazel",
    "pubspec.yaml",
}

MANIFEST_SUFFIXES = {".csproj", ".fsproj", ".vbproj", ".sln"}

SOURCE_SUFFIXES = {
    ".py",
    ".pyi",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".kts",
    ".scala",
    ".rb",
    ".php",
    ".cs",
    ".fs",
    ".swift",
    ".m",
    ".mm",
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hpp",
    ".hxx",
    ".lua",
    ".ex",
    ".exs",
    ".erl",
    ".hs",
    ".ml",
    ".mli",
    ".clj",
    ".cljs",
    ".dart",
    ".html",
    ".css",
    ".sh",
    ".tf",
    ".zig",
    ".nim",
    ".vue",
    ".svelte",
    ".r",
    ".jl",
    ".sql",
}

MARKDOWN_SUFFIXES = {".md", ".mdx", ".markdown"}

GREENFIELD_DOC_STEMS = {
    "license",
    "licence",
    "copying",
}

MANAGED_EXACT_FILES = {
    "AGENTS.md",
    "WORKFLOW.md",
    ".claude/CLAUDE.md",
}

VERIFIED_INSTALLER_SKILL_ROOTS = {
    (".agents", "skills"),
    (".claude", "skills"),
    (".cursor", "skills"),
    (".github", "skills"),
    (".grok", "skills"),
    (".kiro", "skills"),
    (".kimi-code", "skills"),
    (".opencode", "skills"),
    (".qwen", "skills"),
}

ATX_TITLE = re.compile(r" {0,3}#{1,6}(?:[ \t]+.*)?")
SETEXT_UNDERLINE = re.compile(r" {0,3}(?:=+|-+)[ \t]*")
SETEXT_BLOCK_START = re.compile(
    r" {0,3}(?:>|[-+*](?:[ \t]+|$)|\d{1,9}[.)](?:[ \t]+|$)|"
    r"`{3,}|~{3,}|\[[^]]+\]:)"
)
HTML_BLOCK_START = re.compile(
    r" {0,3}(?:"
    r"<(?:script|pre|style|textarea)(?:[ \t]+|>|$)"
    r"|<!--|<\?|<![A-Z]|<!\[CDATA\["
    r"|</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|"
    r"col|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|"
    r"footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|"
    r"link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|search|"
    r"section|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul)"
    r"(?:[ \t]+|/?>|$)"
    r"|</?[A-Za-z][A-Za-z0-9-]*(?:[ \t]+[^>]*)?/?>[ \t]*$)",
    re.IGNORECASE,
)
REPARSE_NAME_SURROGATE = 0x20000000
_POSIX_ANCHORED_EVIDENCE_SUPPORTED = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
)
WINDOWS_ANCHORED_EVIDENCE_SUPPORTED = os.name == "nt"
ANCHORED_EVIDENCE_SUPPORTED = (
    _POSIX_ANCHORED_EVIDENCE_SUPPORTED or WINDOWS_ANCHORED_EVIDENCE_SUPPORTED
)
LISTDIR_DIR_FD_SUPPORTED = os.listdir in getattr(os, "supports_fd", ())
ANCHORED_STATE_CREATE_SUPPORTED = (
    _POSIX_ANCHORED_EVIDENCE_SUPPORTED
    and LISTDIR_DIR_FD_SUPPORTED
    and os.mkdir in getattr(os, "supports_dir_fd", ())
    and os.unlink in getattr(os, "supports_dir_fd", ())
    and os.link in getattr(os, "supports_dir_fd", ())
    and os.link in getattr(os, "supports_follow_symlinks", ())
)
# One definition lives in _common (#555); project detection keeps its stricter
# evidence posture on top of it.
GIT_OVERRIDE_VARS = _common.GIT_DISCOVERY_VARS
FRONTMATTER_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):[ \t]*(.*)$")
STATE_TEMP_NAME = ".STATE.md.gsd-path-tmp"


class DetectError(RuntimeError):
    pass


class GitIndexEntry(NamedTuple):
    path: str
    mode: int
    oid: str
    stage: int


def is_link_like_status(status: os.stat_result) -> bool:
    if stat.S_ISLNK(status.st_mode):
        return True
    if getattr(status, "st_reparse_tag", 0) & REPARSE_NAME_SURROGATE:
        return True
    return False


def is_link_like(path: Path, status: os.stat_result) -> bool:
    if is_link_like_status(status):
        return True
    if os.name != "nt":
        return False
    try:
        return is_link_like_status(os.lstat(path))
    except FileNotFoundError:
        return False
    except OSError as error:
        raise DetectError(f"cannot inspect link-like evidence: {path}: {error}") from error


def posix_relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def is_ignored(relative: str) -> bool:
    return any(part in IGNORE_DIRS for part in PurePosixPath(relative).parts)


def is_skill_bundle_name(name: str) -> bool:
    folded = name.casefold()
    return folded in {"ogsd", "gsd-path"} or folded.startswith(("ogsd-", "gsd-path-"))


def is_verified_installer_bundle(parts: tuple[str, ...]) -> bool:
    parent = tuple(part.casefold() for part in parts[:-1])
    return parent in VERIFIED_INSTALLER_SKILL_ROOTS


def has_safe_bundle_path(root: Path, parts: tuple[str, ...]) -> bool:
    current = root
    for part in parts:
        current /= part
        status = lstat_evidence(current, missing_ok=True)
        if (
            status is None
            or is_link_like(current, status)
            or not stat.S_ISDIR(status.st_mode)
        ):
            return False
    return True


def is_verified_skill_bundle(relative: str, root: Path) -> bool:
    parts = PurePosixPath(relative).parts
    if not parts:
        return False
    name = parts[-1]
    if not (is_skill_bundle_name(name) or (
        name.casefold() == "path" and is_verified_installer_bundle(parts)
    )):
        return False
    if not has_safe_bundle_path(root, parts):
        return False
    if is_verified_installer_bundle(parts):
        return True
    skill = root.joinpath(*parts) / "SKILL.md"
    status = lstat_evidence(skill, missing_ok=True)
    return status is not None and stat.S_ISREG(status.st_mode)


def is_managed_pipeline_directory(relative: str, root: Path) -> bool:
    return is_verified_skill_bundle(relative, root)


def is_verified_skill_bundle_at(relative: str, directory_fd: int, root: Path) -> bool:
    parts = PurePosixPath(relative).parts
    if not parts:
        return False
    if not (is_skill_bundle_name(parts[-1]) or (
        parts[-1].casefold() == "path" and is_verified_installer_bundle(parts)
    )):
        return False
    if is_verified_installer_bundle(parts):
        return True
    if _POSIX_ANCHORED_EVIDENCE_SUPPORTED:
        try:
            status = os.stat(
                "SKILL.md",
                dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            return False
        except OSError as error:
            raise DetectError(
                f"cannot inspect managed skill bundle: {relative}: {error}"
            ) from error
        return not is_link_like_status(status) and stat.S_ISREG(status.st_mode)
    skill_fd = None
    try:
        win = get_windows_handles()
        skill_fd = win.open_relative(
            directory_fd,
            "SKILL.md",
            _FILE_READ_ATTRIBUTES,
            _PIN_SHARE,
            _FILE_OPEN,
            0,
        )
        status = os.fstat(skill_fd)
    except FileNotFoundError:
        return False
    except OSError as error:
        if getattr(error, "winerror", None) == 2:
            return False
        raise DetectError(
            f"cannot inspect managed skill bundle: {relative}: {error}"
        ) from error
    finally:
        if skill_fd is not None:
            os.close(skill_fd)
    skill = root.joinpath(*parts) / "SKILL.md"
    return not is_link_like(skill, status) and stat.S_ISREG(status.st_mode)


def is_fixed_managed_pipeline_artifact(relative: str) -> bool:
    if relative in MANAGED_EXACT_FILES:
        return True
    parts = PurePosixPath(relative).parts
    if (
        len(parts) >= 2
        and parts[-2].casefold() == "agents"
        and parts[-1].casefold() == "gsd-path.md"
    ):
        return True
    if (
        (len(parts) == 2 or (len(parts) == 3 and parts[1] == "runtime"))
        and parts[0] == ".gsd-path"
        and PurePosixPath(parts[-1]).suffix.casefold() == ".py"
    ):
        return True
    return False


def is_managed_pipeline_artifact(relative: str, root: Path) -> bool:
    if is_fixed_managed_pipeline_artifact(relative):
        return True
    parts = PurePosixPath(relative).parts
    return any(
        is_verified_skill_bundle("/".join(parts[:end]), root)
        for end in range(1, len(parts))
    )


def git_environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in GIT_OVERRIDE_VARS:
        env.pop(key, None)
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def lstat_evidence(path: Path, *, missing_ok: bool) -> Optional[os.stat_result]:
    try:
        return os.lstat(path)
    except FileNotFoundError as error:
        if missing_ok:
            return None
        raise DetectError(f"filesystem evidence disappeared: {path}") from error
    except OSError as error:
        raise DetectError(
            f"cannot inspect filesystem evidence: {path}: {error}"
        ) from error


def read_regular_evidence(
    path: Path,
    root: Path,
    *,
    missing_ok: bool,
    evidence_name: str,
) -> Optional[str]:
    try:
        relative = path.relative_to(root)
    except ValueError as error:
        raise DetectError(
            f"{evidence_name} evidence escapes repo: {path}"
        ) from error
    if not relative.parts:
        raise DetectError(f"{evidence_name} evidence path is empty: {path}")
    if _POSIX_ANCHORED_EVIDENCE_SUPPORTED:
        return read_anchored_evidence(
            relative,
            root,
            missing_ok=missing_ok,
            evidence_name=evidence_name,
        )
    if WINDOWS_ANCHORED_EVIDENCE_SUPPORTED:
        return read_windows_anchored_evidence(
            relative,
            root,
            missing_ok=missing_ok,
            evidence_name=evidence_name,
        )
    return read_lstat_open_evidence(
        relative,
        root,
        missing_ok=missing_ok,
        evidence_name=evidence_name,
    )


def directory_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )


def listdir_anchored(dir_fd: int) -> list[str]:
    """List names through a fresh directory descriptor under dir_fd."""
    fresh = os.open(".", directory_flags(), dir_fd=dir_fd)
    try:
        if not os.path.samestat(os.fstat(fresh), os.fstat(dir_fd)):
            raise DetectError("anchored directory listing lost its identity")
        return os.listdir(fresh)
    finally:
        os.close(fresh)


def file_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )


def read_anchored_evidence(
    relative: Path,
    root: Path,
    *,
    missing_ok: bool,
    evidence_name: str,
) -> Optional[str]:
    directory_open = directory_flags()
    file_open = file_flags()
    descriptors = []
    try:
        descriptors.append(os.open(root, directory_open))
        if not stat.S_ISDIR(os.fstat(descriptors[-1]).st_mode):
            raise DetectError(f"repo evidence is not a directory: {root}")
        for index, part in enumerate(relative.parts):
            current = root.joinpath(*relative.parts[: index + 1])
            expected = os.stat(
                part,
                dir_fd=descriptors[-1],
                follow_symlinks=False,
            )
            if is_link_like(current, expected):
                raise DetectError(
                    f"link-like {evidence_name} evidence is not allowed: {current}"
                )
            final = index == len(relative.parts) - 1
            if not final and not stat.S_ISDIR(expected.st_mode):
                raise DetectError(
                    f"{evidence_name} evidence parent is not a directory: {current}"
                )
            if final and not stat.S_ISREG(expected.st_mode):
                raise DetectError(
                    f"{evidence_name} evidence is not a regular file: {current}"
                )
            flags = file_open if final else directory_open
            descriptor = os.open(part, flags, dir_fd=descriptors[-1])
            descriptors.append(descriptor)
            actual = os.fstat(descriptor)
            expected_kind = stat.S_ISREG if final else stat.S_ISDIR
            if not expected_kind(actual.st_mode) or not os.path.samestat(
                expected,
                actual,
            ):
                raise DetectError(
                    f"{evidence_name} evidence changed while reading: {current}"
                )
        with os.fdopen(descriptors.pop(), "rb") as stream:
            data = stream.read()
    except FileNotFoundError as error:
        if missing_ok:
            return None
        raise DetectError(f"filesystem evidence disappeared: {root / relative}") from error
    except DetectError:
        raise
    except OSError as error:
        raise DetectError(
            f"cannot read {evidence_name} evidence: {root / relative}"
        ) from error
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DetectError(
            f"cannot read {evidence_name} evidence: {root / relative}"
        ) from error


def read_lstat_open_evidence(
    relative: Path,
    root: Path,
    *,
    missing_ok: bool,
    evidence_name: str,
) -> Optional[str]:
    current = root
    expected = None
    try:
        for index, part in enumerate(relative.parts):
            current = current / part
            expected = os.stat(current, follow_symlinks=False)
            if is_link_like(current, expected):
                raise DetectError(
                    f"link-like {evidence_name} evidence is not allowed: {current}"
                )
            final = index == len(relative.parts) - 1
            if not final and not stat.S_ISDIR(expected.st_mode):
                raise DetectError(
                    f"{evidence_name} evidence parent is not a directory: {current}"
                )
            if final and not stat.S_ISREG(expected.st_mode):
                raise DetectError(
                    f"{evidence_name} evidence is not a regular file: {current}"
                )
        descriptor = os.open(current, file_flags())
        try:
            actual = os.fstat(descriptor)
            if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(
                expected,
                actual,
            ):
                raise DetectError(
                    f"{evidence_name} evidence changed while reading: {current}"
                )
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = None
                data = stream.read()
        finally:
            if descriptor is not None:
                os.close(descriptor)
    except FileNotFoundError as error:
        if missing_ok:
            return None
        raise DetectError(f"filesystem evidence disappeared: {current}") from error
    except DetectError:
        raise
    except OSError as error:
        raise DetectError(f"cannot read {evidence_name} evidence: {current}") from error
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DetectError(f"cannot read {evidence_name} evidence: {current}") from error


def is_thematic_break(line: str) -> bool:
    leading = len(line) - len(line.lstrip(" "))
    if leading > 3:
        return False
    compact = re.sub(r"[ \t]", "", line[leading:])
    return (
        len(compact) >= 3
        and compact[0] in "*-_"
        and all(character == compact[0] for character in compact)
    )


def is_setext_title(line: str) -> bool:
    indentation = line[: len(line) - len(line.lstrip(" \t"))]
    return not (
        len(indentation) > 3
        or "\t" in indentation
        or ATX_TITLE.fullmatch(line)
        or SETEXT_UNDERLINE.fullmatch(line)
        or SETEXT_BLOCK_START.match(line)
        or HTML_BLOCK_START.match(line)
        or is_thematic_break(line)
    )


def normalize_html_comments(text: str) -> tuple[str, bool]:
    output = []
    in_comment = False
    shares_content_line = False
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        ending = line[len(content) :]
        indentation = content[: len(content) - len(content.lstrip(" \t"))]
        if not in_comment and (len(indentation) > 3 or "\t" in indentation):
            output.append(line)
            continue
        visible = []
        cursor = 0
        line_has_comment = in_comment
        while cursor < len(content):
            if in_comment:
                closing = content.find("-->", cursor)
                if closing < 0:
                    cursor = len(content)
                    continue
                cursor = closing + 3
                in_comment = False
                continue
            opening = content.find("<!--", cursor)
            if opening < 0:
                visible.append(content[cursor:])
                cursor = len(content)
                continue
            line_has_comment = True
            visible.append(content[cursor:opening])
            cursor = opening + 4
            in_comment = True
        visible_line = "".join(visible)
        if line_has_comment and visible_line.strip():
            shares_content_line = True
        output.append(visible_line)
        if ending:
            output.append(ending)
        elif line_has_comment and not visible_line:
            output.append("\n")
    return "".join(output), shares_content_line


def markdown_has_body(text: str) -> bool:
    normalized, comment_shares_content = normalize_html_comments(text)
    if comment_shares_content:
        return True
    lines = [line.rstrip() for line in normalized.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return False
    if len(lines) == 1 and ATX_TITLE.fullmatch(lines[0]):
        return False
    if (
        len(lines) >= 2
        and all(line.strip() for line in lines)
        and SETEXT_UNDERLINE.fullmatch(lines[-1])
        and all(is_setext_title(line) for line in lines[:-1])
    ):
        return False
    return True


def file_kind(
    relative: str,
    root: Path,
    *,
    tracked: bool,
    index_oid: Optional[str] = None,
) -> Optional[str]:
    if (
        is_ignored(relative)
        or relative == ".project"
        or relative.startswith(".project/")
    ):
        return None
    relative_path = PurePosixPath(relative)
    path = root.joinpath(*relative_path.parts)
    name = relative_path.name
    stem = PurePosixPath(name).stem.casefold()
    suffix = PurePosixPath(name).suffix
    if name in MANIFEST_NAMES or suffix in MANIFEST_SUFFIXES:
        return "manifest"
    if suffix.casefold() in SOURCE_SUFFIXES:
        return "source"
    if (
        suffix.casefold() in MARKDOWN_SUFFIXES or name.casefold() == "readme"
    ) and stem not in GREENFIELD_DOC_STEMS:
        text = read_regular_evidence(
            path,
            root,
            missing_ok=tracked,
            evidence_name="Markdown",
        )
        if text is None and tracked:
            if index_oid is None:
                raise DetectError(f"missing staged Markdown blob identity: {relative}")
            text = read_git_index_blob(root, relative, index_oid)
        if text is None:
            return None
        if not markdown_has_body(text):
            return None
        return "docs"
    return None


def read_git_index_blob(root: Path, relative: str, oid: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "cat-file", "blob", oid],
            capture_output=True,
            check=False,
            env=git_environment(),
        )
    except OSError as error:
        raise DetectError(f"git cat-file failed: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        suffix = f": {detail}" if detail else ""
        raise DetectError(
            f"cannot read staged Markdown evidence: {relative}{suffix}"
        )
    try:
        return result.stdout.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DetectError(f"cannot read Markdown evidence: {relative}") from error


def parse_git_index_record(raw: bytes) -> GitIndexEntry:
    try:
        metadata, encoded_path = raw.split(b"\t", 1)
        encoded_mode, encoded_oid, encoded_stage = metadata.split(b" ")
    except ValueError as error:
        raise DetectError("git ls-files returned malformed staged data") from error
    if (
        re.fullmatch(rb"[0-7]{6}", encoded_mode) is None
        or re.fullmatch(rb"[0-9a-fA-F]+", encoded_oid) is None
        or re.fullmatch(rb"[0-3]", encoded_stage) is None
    ):
        raise DetectError("git ls-files returned malformed staged data")
    try:
        relative = encoded_path.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DetectError("git ls-files returned non-UTF-8 paths") from error
    return GitIndexEntry(
        path=validated_git_path(relative),
        mode=int(encoded_mode, 8),
        oid=encoded_oid.decode("ascii").lower(),
        stage=int(encoded_stage),
    )


def raise_walk_error(error: OSError) -> None:
    raise DetectError(f"cannot traverse filesystem evidence: {error}") from error


def iter_worktree_files(root: Path) -> Iterable[str]:
    if _POSIX_ANCHORED_EVIDENCE_SUPPORTED and LISTDIR_DIR_FD_SUPPORTED:
        yield from iter_worktree_files_anchored(root)
        return
    if WINDOWS_ANCHORED_EVIDENCE_SUPPORTED:
        yield from iter_worktree_files_windows_anchored(root)
        return
    for dirpath, dirnames, filenames in os.walk(
        root,
        followlinks=False,
        onerror=raise_walk_error,
    ):
        current = Path(dirpath)
        relative_dir = "" if current == root else posix_relative(current, root)
        kept_directories = []
        for name in dirnames:
            relative = f"{relative_dir}/{name}" if relative_dir else name
            if (
                is_ignored(relative)
                or name == ".project"
                or is_managed_pipeline_directory(relative, root)
            ):
                continue
            path = current / name
            status = lstat_evidence(path, missing_ok=False)
            if is_link_like(path, status):
                continue
            if not stat.S_ISDIR(status.st_mode):
                raise DetectError(f"walk entry is not a directory: {path}")
            kept_directories.append(name)
        dirnames[:] = kept_directories
        for name in filenames:
            path = current / name
            relative = f"{relative_dir}/{name}" if relative_dir else name
            if is_ignored(relative) or is_managed_pipeline_artifact(relative, root):
                continue
            status = lstat_evidence(path, missing_ok=False)
            if is_link_like(path, status) or not stat.S_ISREG(status.st_mode):
                continue
            yield relative


def iter_worktree_files_anchored(root: Path) -> Iterable[str]:
    flags = directory_flags()
    try:
        root_fd = os.open(root, flags)
    except OSError as error:
        raise DetectError(f"cannot traverse filesystem evidence: {error}") from error
    try:
        try:
            root_status = os.fstat(root_fd)
        except OSError as error:
            raise DetectError(f"cannot traverse filesystem evidence: {error}") from error
        if not stat.S_ISDIR(root_status.st_mode):
            raise DetectError(f"repo evidence is not a directory: {root}")
        yield from iter_from_dir_fd(root_fd, "", root)
    finally:
        os.close(root_fd)


def iter_from_dir_fd(
    dir_fd: int, relative_dir: str, root: Path
) -> Iterable[str]:
    try:
        names = listdir_anchored(dir_fd)
    except OSError as error:
        raise DetectError(f"cannot traverse filesystem evidence: {error}") from error
    for name in names:
        relative = f"{relative_dir}/{name}" if relative_dir else name
        if is_ignored(relative) or name == ".project":
            continue
        path = root.joinpath(*PurePosixPath(relative).parts)
        try:
            status = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError as error:
            raise DetectError(
                f"cannot inspect filesystem evidence: {relative}: {error}"
            ) from error
        if is_link_like(path, status):
            continue
        if stat.S_ISDIR(status.st_mode):
            try:
                child = os.open(name, directory_flags(), dir_fd=dir_fd)
            except OSError as error:
                raise DetectError(
                    f"cannot traverse filesystem evidence: {relative}: {error}"
                ) from error
            try:
                try:
                    actual = os.fstat(child)
                except OSError as error:
                    raise DetectError(
                        f"cannot traverse filesystem evidence: {relative}: {error}"
                    ) from error
                if not stat.S_ISDIR(actual.st_mode) or not os.path.samestat(
                    status, actual
                ):
                    raise DetectError(
                        f"filesystem evidence changed while traversing: {relative}"
                    )
                if is_verified_skill_bundle_at(relative, child, root):
                    continue
                yield from iter_from_dir_fd(child, relative, root)
            finally:
                os.close(child)
            continue
        if not stat.S_ISREG(status.st_mode):
            continue
        if is_fixed_managed_pipeline_artifact(relative):
            continue
        yield relative


def validated_git_path(relative: str) -> str:
    path = PurePosixPath(relative)
    if (
        relative == "."
        or path.is_absolute()
        or ".." in path.parts
        or (
            os.sep != "/"
            and (os.sep in relative or PureWindowsPath(relative).drive)
        )
    ):
        raise DetectError(f"git ls-files returned unsafe path: {relative!r}")
    return relative


def git_tracked_files(root: Path) -> tuple[GitIndexEntry, ...]:
    git_dir = root / ".git"
    git_status = lstat_evidence(git_dir, missing_ok=True)
    if git_status is None:
        return ()
    if is_link_like(git_dir, git_status):
        raise DetectError(f".git must be a real directory or pointer file: {git_dir}")
    if stat.S_ISREG(git_status.st_mode):
        pointer = read_regular_evidence(
            git_dir,
            root,
            missing_ok=False,
            evidence_name=".git pointer",
        )
        if pointer is None or re.fullmatch(
            r"gitdir: ([^\0\r\n]+)(?:\r?\n)?", pointer
        ) is None:
            raise DetectError(f".git must be a valid gitdir pointer file: {git_dir}")
    elif not stat.S_ISDIR(git_status.st_mode):
        raise DetectError(f".git must be a real directory or pointer file: {git_dir}")
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--stage", "-z"],
            capture_output=True,
            check=False,
            env=git_environment(),
        )
    except OSError as error:
        raise DetectError(f"git ls-files failed: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        suffix = f": {detail}" if detail else ""
        raise DetectError(f"git ls-files failed{suffix}")
    entries = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        entry = parse_git_index_record(raw)
        if is_ignored(entry.path):
            continue
        if entry.stage != 0:
            raise DetectError(f"git index contains unmerged entry: {entry.path}")
        if not stat.S_ISREG(entry.mode):
            continue
        entries.append(entry)
    return tuple(entries)


def staged_skill_bundle_prefixes(
    entries: Sequence[GitIndexEntry],
) -> frozenset[str]:
    prefixes = set()
    for entry in entries:
        parts = PurePosixPath(entry.path).parts
        for end in range(1, len(parts)):
            bundle_parts = parts[:end]
            if is_skill_bundle_name(
                bundle_parts[-1]
            ) and is_verified_installer_bundle(bundle_parts):
                prefixes.add("/".join(bundle_parts))
        if (
            len(parts) >= 2
            and parts[-1] == "SKILL.md"
            and is_skill_bundle_name(parts[-2])
        ):
            prefixes.add("/".join(parts[:-1]))
    return frozenset(prefixes)


def is_staged_skill_bundle_artifact(
    relative: str, prefixes: frozenset[str]
) -> bool:
    parts = PurePosixPath(relative).parts
    return any(
        "/".join(parts[:end]) in prefixes for end in range(1, len(parts))
    )


def ignored_junk(directory: Path, name: str, status: os.stat_result) -> bool:
    """Ignored, untracked OS junk. The caller's no-follow status decides the file type."""
    if (
        name not in _common.OS_JUNK_NAMES
        or is_link_like_status(status)
        or not stat.S_ISREG(status.st_mode)
    ):
        return False
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "check-ignore", "-q", "--", name],
            capture_output=True,
            check=False,
            env=git_environment(),
        )
    except OSError:
        return False
    return result.returncode == 0


def project_path_inventory(
    project: Path, root: Path
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    project_status = lstat_evidence(project, missing_ok=True)
    if project_status is None:
        return (), ()
    if is_link_like(project, project_status) or not stat.S_ISDIR(
        project_status.st_mode
    ):
        relative = posix_relative(project, root)
        return (relative,), (relative,)
    try:
        next(project.iterdir())
    except StopIteration:
        return (), ()
    except OSError:
        relative = posix_relative(project, root)
        return (relative,), (relative,)
    paths = []
    unsafe_paths = []
    for dirpath, dirnames, filenames in os.walk(
        project,
        followlinks=False,
        onerror=raise_walk_error,
    ):
        current = Path(dirpath)
        linked_directories = []
        for name in dirnames:
            path = current / name
            status = lstat_evidence(path, missing_ok=False)
            if is_link_like(path, status):
                linked_directories.append(name)
                unsafe_paths.append(posix_relative(path, root))
            elif not stat.S_ISDIR(status.st_mode):
                linked_directories.append(name)
                unsafe_paths.append(posix_relative(path, root))
        paths.extend(
            posix_relative(current / name, root) for name in linked_directories
        )
        dirnames[:] = [name for name in dirnames if name not in linked_directories]
        kept = []
        for name in filenames:
            path = current / name
            status = lstat_evidence(path, missing_ok=False)
            if ignored_junk(current, name, status):
                continue
            kept.append(name)
            relative = posix_relative(path, root)
            paths.append(relative)
            if is_link_like(path, status) or not stat.S_ISREG(status.st_mode):
                unsafe_paths.append(relative)
        if not kept and not dirnames and current != project:
            paths.append(posix_relative(current, root))
    if not paths:
        try:
            names = os.listdir(project)
        except OSError as error:
            raise DetectError(
                f"cannot list project evidence: {project}: {error}"
            ) from error
        paths = [
            posix_relative(project / name, root)
            for name in names
            if not ignored_junk(project, name, lstat_evidence(project / name, missing_ok=False))
        ]
    return tuple(sorted(paths)), tuple(sorted(unsafe_paths))


def frontmatter_scalar(raw: str) -> str:
    value = raw.strip()
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as error:
            raise DetectError("STATE.md has malformed frontmatter") from error
        if not isinstance(decoded, str):
            raise DetectError("STATE.md has malformed frontmatter")
        value = decoded
    elif value.startswith("'"):
        quoted = re.fullmatch(r"'((?:[^']|'')*)'", value)
        if quoted is None:
            raise DetectError("STATE.md has malformed frontmatter")
        value = quoted.group(1).replace("''", "'")
    else:
        value = re.sub(r"[ \t]+#.*$", "", value).rstrip()
        if not re.fullmatch(r"[^\s#\[\]{},]+", value):
            raise DetectError("STATE.md has malformed frontmatter")
    if not value:
        raise DetectError("STATE.md has malformed frontmatter")
    return value


def state_frontmatter(text: str) -> Optional[dict[str, str]]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return None
    try:
        end = lines.index("---", 1)
    except ValueError as error:
        raise DetectError("STATE.md frontmatter is not closed") from error
    fields = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = FRONTMATTER_FIELD_RE.fullmatch(line)
        if match is None:
            raise DetectError("STATE.md has malformed frontmatter")
        key = match.group(1)
        if key in fields:
            raise DetectError(f"STATE.md has duplicate frontmatter field: {key}")
        fields[key] = frontmatter_scalar(match.group(2))
    return fields


def pipeline_marker(state: Path, root: Path) -> Optional[str]:
    text = read_regular_evidence(
        state,
        root,
        missing_ok=False,
        evidence_name="state",
    )
    if text is None:
        raise DetectError(f"filesystem evidence disappeared: {state}")
    fields = state_frontmatter(text)
    return fields.get("pipeline") if fields is not None else None


def classify(repo: Path) -> dict:
    root = repo.resolve()
    root_status = lstat_evidence(root, missing_ok=True)
    if root_status is None or not stat.S_ISDIR(root_status.st_mode):
        raise DetectError(f"repo is not a directory: {root}")
    project = root / ".project"
    state = project / "STATE.md"
    orphan_paths, unsafe_paths = project_path_inventory(project, root)
    temporary_state_status = lstat_evidence(
        project / STATE_TEMP_NAME,
        missing_ok=True,
    )
    if (
        STATE_CREATE_SUPPORTED
        and orphan_paths == (f".project/{STATE_TEMP_NAME}",)
        and not unsafe_paths
        and temporary_state_status is not None
        and not is_link_like(project / STATE_TEMP_NAME, temporary_state_status)
        and stat.S_ISREG(temporary_state_status.st_mode)
        and temporary_state_status.st_nlink == 1
    ):
        orphan_paths = ()
    if unsafe_paths:
        return {
            "verdict": "orphan",
            "pipeline": None,
            "signals": [],
            "orphan_paths": list(unsafe_paths),
            "route": "recover-orphan",
        }
    project_status = lstat_evidence(project, missing_ok=True)
    if (
        project_status is not None
        and not is_link_like(project, project_status)
        and stat.S_ISDIR(project_status.st_mode)
    ):
        state_status = lstat_evidence(state, missing_ok=True)
        if (
            state_status is not None
            and not is_link_like(state, state_status)
            and stat.S_ISREG(state_status.st_mode)
        ):
            return {
                "verdict": "owned",
                "pipeline": pipeline_marker(state, root),
                "signals": [],
                "orphan_paths": [],
                "route": "existing-state",
            }
    if orphan_paths:
        return {
            "verdict": "orphan",
            "pipeline": None,
            "signals": [],
            "orphan_paths": list(orphan_paths),
            "route": "recover-orphan",
        }
    signals = []
    seen = set()
    for relative in iter_worktree_files(root):
        kind = file_kind(relative, root, tracked=False)
        if kind is None:
            continue
        item = (kind, relative)
        if item in seen:
            continue
        seen.add(item)
        signals.append({"kind": kind, "path": relative})
    tracked_entries = git_tracked_files(root)
    staged_bundles = staged_skill_bundle_prefixes(tracked_entries)
    for entry in tracked_entries:
        relative = entry.path
        if is_managed_pipeline_artifact(
            relative, root
        ) or is_staged_skill_bundle_artifact(relative, staged_bundles):
            continue
        kind = file_kind(
            relative,
            root,
            tracked=True,
            index_oid=entry.oid,
        )
        if kind is None:
            continue
        item = ("git", relative)
        if item in seen or (kind, relative) in seen:
            continue
        seen.add(item)
        signals.append({"kind": "git", "path": relative})
    signals.sort(key=lambda item: (item["kind"], item["path"]))
    if signals:
        return {
            "verdict": "brownfield",
            "pipeline": None,
            "signals": signals,
            "orphan_paths": [],
            "route": "inspect",
        }
    return {
        "verdict": "greenfield",
        "pipeline": None,
        "signals": [],
        "orphan_paths": [],
        "route": "define",
    }


def project_slug(root: Path) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", root.name.casefold()).strip("-")
    return slug or "project"


def filled_state_template(
    template: str, slug: str, phase: str, default_branch: str = "main"
) -> str:
    if "<slug>" not in template:
        raise DetectError("state template missing slug placeholder")
    text = template.replace("<slug>", slug)
    text, count = re.subn(
        r"(?m)^default_branch: main\b", lambda _: f"default_branch: {default_branch}", text, count=1
    )
    if count != 1:
        raise DetectError("state template missing default_branch: main line")
    text, count = re.subn(r"(?m)^phase: define\b", f"phase: {phase}", text, count=1)
    if count != 1:
        raise DetectError("state template missing phase: define line")
    stamp = f"{date.today().isoformat()} — {phase} — project initialized"
    text = text.replace("YYYY-MM-DD — <phase> — project initialized", stamp)
    if "<slug>" in text or "YYYY-MM-DD" in text:
        raise DetectError("state template placeholder remains")
    try:
        from .path_config import initial_state
    except ImportError:
        from path_config import initial_state
    try:
        return initial_state(text)
    except (OSError, ValueError, RuntimeError) as error:
        raise DetectError(str(error)) from error


def write_all(descriptor: int, payload: bytes) -> None:
    remaining = memoryview(payload)
    while remaining:
        written = os.write(descriptor, remaining)
        if written <= 0:
            raise DetectError("cannot create STATE.md: write made no progress")
        remaining = remaining[written:]


def rollback_created_state(
    project_fd: int,
    created_status: Optional[os.stat_result],
    name: str,
) -> None:
    if created_status is None:
        try:
            os.unlink(name, dir_fd=project_fd)
        except FileNotFoundError:
            return
        except OSError as error:
            raise DetectError(f"cannot roll back {name}: {error}") from error
        return
    try:
        current = os.stat(name, dir_fd=project_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as error:
        raise DetectError(f"cannot roll back {name}: {error}") from error
    if (
        is_link_like(Path(name), current)
        or not stat.S_ISREG(current.st_mode)
        or not os.path.samestat(created_status, current)
    ):
        return
    try:
        os.unlink(name, dir_fd=project_fd)
    except OSError as error:
        raise DetectError(f"cannot roll back {name}: {error}") from error


def close_file_descriptors(
    *descriptors: Optional[int],
) -> None:
    for descriptor in descriptors:
        if descriptor is None:
            continue
        try:
            os.close(descriptor)
        except OSError:
            pass


def project_entries(project_fd: int, project: Path) -> set:
    """Names in .project without ignored OS junk (Finder may add .DS_Store at any time)."""
    entries = set(listdir_anchored(project_fd))
    for name in entries & _common.OS_JUNK_NAMES:
        try:
            status = os.stat(name, dir_fd=project_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue  # Keep the name: the caller's comparison then fails closed.
        if ignored_junk(project, name, status):
            entries.discard(name)
    return entries


def _rollback_lookahead_directory(project_fd: int, next_status: os.stat_result) -> None:
    try:
        current = os.stat("next", dir_fd=project_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as error:
        raise DetectError(f"cannot roll back lookahead track: {error}") from error
    if (
        is_link_like(Path("next"), current)
        or not stat.S_ISDIR(current.st_mode)
        or not os.path.samestat(next_status, current)
    ):
        return
    try:
        os.rmdir("next", dir_fd=project_fd)
    except OSError as error:
        raise DetectError(f"cannot roll back lookahead track: {error}") from error


def _publish_new_file(dir_fd: int, directory: Path, payload: bytes) -> None:
    """Publish STATE.md as a new regular file inside the directory held by dir_fd."""
    create = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_BINARY", 0)
    state_fd = None
    created_status = None
    created_name = STATE_TEMP_NAME
    try:
        try:
            state_fd = os.open(STATE_TEMP_NAME, create, 0o644, dir_fd=dir_fd)
            lock_exclusive(state_fd)
        except OSError as error:
            raise DetectError(f"cannot reserve temporary STATE.md: {error}") from error
        created_status = os.fstat(state_fd)
        if is_link_like(directory / STATE_TEMP_NAME, created_status) or not stat.S_ISREG(
            created_status.st_mode
        ):
            raise DetectError("temporary STATE.md is not a regular file")
        if created_status.st_nlink != 1:
            raise DetectError("temporary STATE.md has an unexpected link count")
        try:
            named_temporary = os.stat(STATE_TEMP_NAME, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError as error:
            if "STATE.md" in listdir_anchored(dir_fd):
                raise DetectError("STATE.md already exists") from error
            raise DetectError("temporary STATE.md disappeared") from error
        if not os.path.samestat(created_status, named_temporary):
            raise DetectError("temporary STATE.md changed before writing")
        if "STATE.md" in listdir_anchored(dir_fd):
            raise DetectError("STATE.md already exists")
        os.ftruncate(state_fd, 0)
        write_all(state_fd, payload)
        os.fsync(state_fd)
        current_state = os.stat(STATE_TEMP_NAME, dir_fd=dir_fd, follow_symlinks=False)
        if (
            is_link_like(directory / STATE_TEMP_NAME, current_state)
            or not stat.S_ISREG(current_state.st_mode)
            or current_state.st_nlink != 1
            or not os.path.samestat(created_status, current_state)
        ):
            raise DetectError("temporary STATE.md changed while writing")
        if project_entries(dir_fd, directory) != {STATE_TEMP_NAME}:
            raise DetectError("lookahead track changed while creating STATE.md")
        try:
            os.link(
                STATE_TEMP_NAME,
                "STATE.md",
                src_dir_fd=dir_fd,
                dst_dir_fd=dir_fd,
                follow_symlinks=False,
            )
        except FileExistsError as error:
            raise DetectError("STATE.md already exists") from error
        created_name = "STATE.md"
        os.unlink(STATE_TEMP_NAME, dir_fd=dir_fd)
        published = os.stat("STATE.md", dir_fd=dir_fd, follow_symlinks=False)
        if published.st_nlink != 1 or not os.path.samestat(created_status, published):
            raise DetectError("STATE.md changed while publishing")
        if project_entries(dir_fd, directory) != {"STATE.md"}:
            raise DetectError("lookahead track changed while publishing STATE.md")
        os.fsync(dir_fd)
        closing = state_fd
        state_fd = None
        created_status = None
        try:
            os.close(closing)
        except OSError as error:
            raise DetectError(f"cannot close STATE.md: {error}") from error
    except BaseException:
        if state_fd is not None:
            rollback_created_state(dir_fd, created_status, created_name)
            try:
                os.close(state_fd)
            except OSError:
                pass
            state_fd = None
        raise


def _publish_lookahead_posix(root: Path, content: str, reclassify: Callable[[], str]) -> None:
    payload = content.encode("utf-8")
    flags = directory_flags()
    project = root / ".project"
    next_path = project / "next"
    root_status = lstat_evidence(root, missing_ok=False)
    project_status = lstat_evidence(project, missing_ok=False)
    if project_status is None or is_link_like(project, project_status) or not stat.S_ISDIR(
        project_status.st_mode
    ):
        raise DetectError("cannot create a lookahead track through a non-directory .project")
    root_fd = project_fd = next_fd = None
    next_status = None
    created = False
    try:
        try:
            root_fd = os.open(root, flags)
        except OSError as error:
            raise DetectError(f"cannot open repo for lookahead creation: {error}") from error
        opened_root = os.fstat(root_fd)
        if (
            is_link_like(root, opened_root)
            or not stat.S_ISDIR(opened_root.st_mode)
            or not os.path.samestat(root_status, opened_root)
        ):
            raise DetectError("repo changed while opening the lookahead track")
        try:
            project_fd = os.open(".project", flags, dir_fd=root_fd)
        except OSError as error:
            raise DetectError(f"cannot open .project for lookahead creation: {error}") from error
        opened_project = os.fstat(project_fd)
        if (
            is_link_like(project, opened_project)
            or not stat.S_ISDIR(opened_project.st_mode)
            or not os.path.samestat(project_status, opened_project)
        ):
            raise DetectError(".project changed while opening the lookahead track")
        lock_exclusive(project_fd)
        try:
            os.mkdir("next", dir_fd=project_fd)
            created = True
        except FileExistsError:
            pass  # A crash before STATE.md leaves an empty directory to adopt.
        except OSError as error:
            raise DetectError(f"cannot create lookahead track: {error}") from error
        named_next = os.stat("next", dir_fd=project_fd, follow_symlinks=False)
        next_status = named_next
        if is_link_like(next_path, named_next) or not stat.S_ISDIR(named_next.st_mode):
            raise DetectError("lookahead track is not a real directory")
        try:
            next_fd = os.open("next", flags, dir_fd=project_fd)
        except OSError as error:
            raise DetectError(f"cannot open lookahead track: {error}") from error
        opened_next = os.fstat(next_fd)
        if not stat.S_ISDIR(opened_next.st_mode) or not os.path.samestat(named_next, opened_next):
            raise DetectError("lookahead track changed while opening")
        lock_exclusive(next_fd)
        if not created and listdir_anchored(next_fd):
            raise DetectError("lookahead track is not absent or empty: .project/next")
        if reclassify() != "owned":
            raise DetectError("project classifier verdict is not owned")
        current_next = os.stat("next", dir_fd=project_fd, follow_symlinks=False)
        if (
            is_link_like(next_path, current_next)
            or not stat.S_ISDIR(current_next.st_mode)
            or not os.path.samestat(opened_next, current_next)
        ):
            raise DetectError("lookahead track changed after classification")
        if project_entries(next_fd, next_path):
            raise DetectError("lookahead track is not empty")
        _publish_new_file(next_fd, next_path, payload)
        next_status = None
    except BaseException as error:
        if created and project_fd is not None and next_status is not None:
            try:
                _rollback_lookahead_directory(project_fd, next_status)
            except DetectError as rollback_error:
                raise rollback_error from error
        if isinstance(error, DetectError):
            raise
        if isinstance(error, OSError):
            raise DetectError(f"cannot create lookahead STATE.md: {error}") from error
        raise
    finally:
        close_file_descriptors(next_fd, project_fd, root_fd)


def _publish_lookahead_windows(root: Path, content: str, reclassify: Callable[[], str]) -> None:
    win = _WindowsHandles()
    payload = content.encode("utf-8")
    project = root / ".project"
    next_path = project / "next"
    root_fd = project_fd = next_fd = state_fd = None
    next_status = None
    created = False
    delete_state = False
    with _common.directory_mutex(project):
        try:
            try:
                root_fd = win.open_root(root)
            except OSError as error:
                raise DetectError(f"cannot open repo for lookahead creation: {error}") from error
            try:
                project_fd = win.open_relative(
                    root_fd, ".project", _DIRECTORY_ACCESS, _PIN_SHARE,
                    _FILE_OPEN, _FILE_DIRECTORY_FILE,
                )
            except OSError as error:
                raise DetectError(
                    f"cannot open .project for lookahead creation: {error}"
                ) from error
            opened_project = os.fstat(project_fd)
            if is_link_like(project, opened_project) or not stat.S_ISDIR(opened_project.st_mode):
                raise DetectError("cannot create a lookahead track through a non-directory .project")
            try:
                next_fd = win.open_relative(
                    project_fd, "next", _DIRECTORY_ACCESS, _PIN_SHARE,
                    _FILE_CREATE, _FILE_DIRECTORY_FILE,
                )
                created = True
            except FileExistsError:
                # A crash before STATE.md leaves an empty directory to adopt.
                try:
                    next_fd = win.open_relative(
                        project_fd, "next", _DIRECTORY_ACCESS, _PIN_SHARE,
                        _FILE_OPEN, _FILE_DIRECTORY_FILE,
                    )
                except OSError as error:
                    raise DetectError(f"cannot open lookahead track: {error}") from error
            except OSError as error:
                raise DetectError(f"cannot create lookahead track: {error}") from error
            next_status = os.fstat(next_fd)
            if is_link_like(next_path, next_status) or not stat.S_ISDIR(next_status.st_mode):
                raise DetectError("lookahead track is not a real directory")
            if not created and os.listdir(next_path):
                raise DetectError("lookahead track is not absent or empty: .project/next")
            if reclassify() != "owned":
                raise DetectError("project classifier verdict is not owned")
            current_next = lstat_evidence(next_path, missing_ok=False)
            if (
                is_link_like(next_path, current_next)
                or not os.path.samestat(next_status, current_next)
            ):
                raise DetectError("lookahead track changed after classification")
            if windows_project_entries(next_path):
                raise DetectError("lookahead track is not empty")
            try:
                state_fd = win.open_relative(
                    next_fd, STATE_TEMP_NAME, _GENERIC_READ | _GENERIC_WRITE | _DELETE,
                    0, _FILE_CREATE, _FILE_NON_DIRECTORY_FILE,
                )
            except OSError as error:
                raise DetectError(f"cannot reserve temporary STATE.md: {error}") from error
            created_status = os.fstat(state_fd)
            if is_link_like(next_path / STATE_TEMP_NAME, created_status) or not stat.S_ISREG(
                created_status.st_mode
            ):
                raise DetectError("temporary STATE.md is not a regular file")
            if created_status.st_nlink != 1:
                raise DetectError("temporary STATE.md has an unexpected link count")
            delete_state = True
            if "STATE.md" in os.listdir(next_path):
                raise DetectError("STATE.md already exists")
            os.ftruncate(state_fd, 0)
            write_all(state_fd, payload)
            os.fsync(state_fd)
            if windows_project_entries(next_path) != {STATE_TEMP_NAME}:
                raise DetectError("lookahead track changed while creating STATE.md")
            try:
                win.rename_no_replace(state_fd, next_fd, "STATE.md")
            except OSError as error:
                if "STATE.md" in os.listdir(next_path):
                    raise DetectError("STATE.md already exists") from error
                raise DetectError(f"cannot publish STATE.md: {error}") from error
            published = lstat_evidence(next_path / "STATE.md", missing_ok=False)
            if (
                is_link_like(next_path / "STATE.md", published)
                or published.st_nlink != 1
                or not os.path.samestat(created_status, published)
            ):
                raise DetectError("STATE.md changed while publishing")
            if windows_project_entries(next_path) != {"STATE.md"}:
                raise DetectError("lookahead track changed while publishing STATE.md")
            delete_state = False
            next_status = None
        except BaseException as error:
            if state_fd is not None and delete_state:
                try:
                    win.delete_on_close(state_fd)
                except OSError as rollback_error:
                    raise DetectError(
                        f"cannot roll back lookahead STATE.md: {rollback_error}"
                    ) from error
            # Close the state handle before removing the directory: delete-on-close
            # removes the file at close, and a held directory cannot be removed.
            close_file_descriptors(state_fd, next_fd)
            state_fd = None
            next_fd = None
            if created and next_status is not None:
                current = lstat_evidence(next_path, missing_ok=True)
                if (
                    current is not None
                    and not is_link_like(next_path, current)
                    and stat.S_ISDIR(current.st_mode)
                    and os.path.samestat(next_status, current)
                ):
                    try:
                        os.rmdir(next_path)
                    except OSError as rollback_error:
                        raise DetectError(
                            f"cannot roll back lookahead track: {rollback_error}"
                        ) from error
            if isinstance(error, DetectError):
                raise
            if isinstance(error, OSError):
                raise DetectError(f"cannot create lookahead STATE.md: {error}") from error
            raise
        finally:
            close_file_descriptors(state_fd, next_fd, project_fd, root_fd)


def publish_lookahead_state(root: Path, content: str, reclassify: Callable[[], str]) -> None:
    """Create a real `.project/next/STATE.md` without following a symlink.

    An existing `.project/next` is adopted only when it is a real, empty
    directory, which a crash before STATE.md leaves behind. `reclassify` runs
    after the directory exists and before STATE.md is published. It must return
    `owned`. Any other result, or any error, removes the directory this call
    created, and leaves an adopted one in place.
    """
    root = root.resolve()
    if ANCHORED_STATE_CREATE_SUPPORTED:
        _publish_lookahead_posix(root, content, reclassify)
        return
    if WINDOWS_STATE_CREATE_SUPPORTED:
        _publish_lookahead_windows(root, content, reclassify)
        return
    raise DetectError("anchored no-follow lookahead creation is unavailable")


def write_state_anchored(
    root: Path,
    content: str,
    expected_root: os.stat_result,
    expected_project: Optional[os.stat_result],
) -> None:
    if WINDOWS_STATE_CREATE_SUPPORTED:
        write_state_windows(root, content, expected_root, expected_project)
        return
    if not ANCHORED_STATE_CREATE_SUPPORTED:
        raise DetectError("anchored no-follow STATE.md creation is unavailable")
    payload = content.encode("utf-8")
    flags = directory_flags()
    root_fd = None
    project_fd = None
    state_fd = None
    state_created = False
    created_status = None
    created_name = STATE_TEMP_NAME
    try:
        try:
            root_fd = os.open(root, flags)
        except OSError as error:
            raise DetectError(
                f"cannot open repo for STATE.md creation: {error}"
            ) from error
        opened_root = os.fstat(root_fd)
        if (
            is_link_like(root, opened_root)
            or not stat.S_ISDIR(opened_root.st_mode)
            or not os.path.samestat(expected_root, opened_root)
        ):
            raise DetectError("repo changed after classification")
        if expected_project is None:
            try:
                os.mkdir(".project", dir_fd=root_fd)
            except FileExistsError as error:
                raise DetectError(".project changed after classification") from error
            except OSError as error:
                raise DetectError(f"cannot create .project: {error}") from error
        try:
            named_project = os.stat(
                ".project",
                dir_fd=root_fd,
                follow_symlinks=False,
            )
        except OSError as error:
            raise DetectError(
                f"cannot inspect .project for STATE.md creation: {error}"
            ) from error
        if is_link_like(root / ".project", named_project) or not stat.S_ISDIR(
            named_project.st_mode
        ):
            raise DetectError("cannot create state through a non-directory .project")
        try:
            project_fd = os.open(".project", flags, dir_fd=root_fd)
        except OSError as error:
            raise DetectError(
                f"cannot open .project for STATE.md creation: {error}"
            ) from error
        opened_project = os.fstat(project_fd)
        if (
            not stat.S_ISDIR(opened_project.st_mode)
            or not os.path.samestat(named_project, opened_project)
            or (
                expected_project is not None
                and not os.path.samestat(expected_project, opened_project)
            )
        ):
            raise DetectError(".project changed after classification")
        lock_exclusive(project_fd)
        entries = project_entries(project_fd, root / ".project")
        if entries not in (set(), {STATE_TEMP_NAME}):
            raise DetectError(".project changed after classification")
        create = (
            os.O_CREAT
            | os.O_RDWR
            | os.O_NOFOLLOW
            | getattr(os, "O_BINARY", 0)
        )
        try:
            state_fd = os.open(STATE_TEMP_NAME, create, 0o644, dir_fd=project_fd)
            lock_exclusive(state_fd)
        except OSError as error:
            raise DetectError(f"cannot reserve temporary STATE.md: {error}") from error
        state_created = True
        created_status = os.fstat(state_fd)
        if is_link_like(
            root / ".project" / STATE_TEMP_NAME, created_status
        ) or not stat.S_ISREG(created_status.st_mode):
            raise DetectError("temporary STATE.md is not a regular file")
        if created_status.st_nlink != 1:
            raise DetectError("temporary STATE.md has an unexpected link count")
        try:
            named_temporary = os.stat(
                STATE_TEMP_NAME,
                dir_fd=project_fd,
                follow_symlinks=False,
            )
        except FileNotFoundError as error:
            if "STATE.md" in listdir_anchored(project_fd):
                raise DetectError("STATE.md already exists") from error
            raise DetectError("temporary STATE.md disappeared") from error
        if not os.path.samestat(created_status, named_temporary):
            raise DetectError("temporary STATE.md changed before writing")
        if "STATE.md" in listdir_anchored(project_fd):
            raise DetectError("STATE.md already exists")
        os.ftruncate(state_fd, 0)
        write_all(state_fd, payload)
        os.fsync(state_fd)
        current_root = lstat_evidence(root, missing_ok=False)
        current_project = os.stat(
            ".project",
            dir_fd=root_fd,
            follow_symlinks=False,
        )
        current_project_fd = os.fstat(project_fd)
        current_state = os.stat(
            STATE_TEMP_NAME,
            dir_fd=project_fd,
            follow_symlinks=False,
        )
        if (
            is_link_like(root, current_root)
            or not os.path.samestat(opened_root, current_root)
            or is_link_like(root / ".project", current_project)
            or not stat.S_ISDIR(current_project.st_mode)
            or not os.path.samestat(opened_project, current_project)
            or not os.path.samestat(opened_project, current_project_fd)
        ):
            raise DetectError("project identity changed while creating STATE.md")
        if (
            is_link_like(root / ".project" / STATE_TEMP_NAME, current_state)
            or not stat.S_ISREG(current_state.st_mode)
            or current_state.st_nlink != 1
            or not os.path.samestat(created_status, current_state)
        ):
            raise DetectError("temporary STATE.md changed while writing")
        if project_entries(project_fd, root / ".project") != {STATE_TEMP_NAME}:
            raise DetectError(".project contents changed while creating STATE.md")
        try:
            os.link(
                STATE_TEMP_NAME,
                "STATE.md",
                src_dir_fd=project_fd,
                dst_dir_fd=project_fd,
                follow_symlinks=False,
            )
        except FileExistsError as error:
            raise DetectError("STATE.md already exists") from error
        created_name = "STATE.md"
        os.unlink(
            STATE_TEMP_NAME,
            dir_fd=project_fd,
        )
        published = os.stat("STATE.md", dir_fd=project_fd, follow_symlinks=False)
        if published.st_nlink != 1 or not os.path.samestat(created_status, published):
            raise DetectError("STATE.md changed while publishing")
        if project_entries(project_fd, root / ".project") != {"STATE.md"}:
            raise DetectError(".project contents changed while publishing STATE.md")
        os.fsync(project_fd)
        closing_state_fd = state_fd
        state_fd = None
        try:
            os.close(closing_state_fd)
        except OSError as error:
            raise DetectError(f"cannot close STATE.md: {error}") from error
    except BaseException as error:
        if state_created and project_fd is not None:
            try:
                rollback_created_state(
                    project_fd,
                    created_status,
                    created_name,
                )
            except DetectError as rollback_error:
                raise rollback_error from error
        if isinstance(error, DetectError):
            raise
        if isinstance(error, OSError):
            raise DetectError(f"cannot create STATE.md: {error}") from error
        raise
    finally:
        close_file_descriptors(state_fd, project_fd, root_fd)


# --- Windows anchored creation ------------------------------------------------
# Windows has no dir_fd, O_NOFOLLOW, or O_DIRECTORY. Handles give the same
# guarantee (docs/adr/0004-windows-anchored-state.md):
# - each directory is opened without following a reparse point and held
#   without FILE_SHARE_DELETE, so it cannot be renamed or replaced while held;
# - children are opened relative to the held parent handle (NtCreateFile with
#   a RootDirectory), so no path is resolved again after it was checked;
# - STATE.md is published by renaming the temporary file's own handle without
#   replacing an existing name, and rollback deletes through that handle.

_FILE_LIST_DIRECTORY = 0x0001
_FILE_TRAVERSE = 0x0020
_FILE_READ_ATTRIBUTES = 0x0080
_DELETE = 0x00010000
_SYNCHRONIZE = 0x00100000
_GENERIC_WRITE = 0x40000000
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x1
_FILE_SHARE_WRITE = 0x2
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_OPEN = 1
_FILE_CREATE = 2
_FILE_OPEN_IF = 3
_FILE_DIRECTORY_FILE = 0x00000001
_FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
_FILE_NON_DIRECTORY_FILE = 0x00000040
_FILE_OPEN_REPARSE_POINT = 0x00200000
_OBJ_CASE_INSENSITIVE = 0x00000040
_FILE_RENAME_INFORMATION = 10
_FILE_DISPOSITION_INFO = 4
_DIRECTORY_ACCESS = _FILE_LIST_DIRECTORY | _FILE_TRAVERSE | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE
# Readers and writers may share a held directory; nobody may delete or rename it.
_PIN_SHARE = _FILE_SHARE_READ | _FILE_SHARE_WRITE

WINDOWS_STATE_CREATE_SUPPORTED = os.name == "nt"
STATE_CREATE_SUPPORTED = ANCHORED_STATE_CREATE_SUPPORTED or WINDOWS_STATE_CREATE_SUPPORTED


class _WindowsHandles:
    """kernel32/ntdll calls for the Windows anchored create, bound on first use."""

    def __init__(self) -> None:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class UnicodeString(ctypes.Structure):
            _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT),
                        ("Buffer", wintypes.LPWSTR)]

        class ObjectAttributes(ctypes.Structure):
            _fields_ = [("Length", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                        ("ObjectName", ctypes.POINTER(UnicodeString)),
                        ("Attributes", wintypes.ULONG), ("SecurityDescriptor", ctypes.c_void_p),
                        ("SecurityQualityOfService", ctypes.c_void_p)]

        class IoStatusBlock(ctypes.Structure):
            _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

        self.ctypes, self.wintypes, self.msvcrt = ctypes, wintypes, msvcrt
        self.UnicodeString, self.ObjectAttributes, self.IoStatusBlock = (
            UnicodeString, ObjectAttributes, IoStatusBlock)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.ntdll = ctypes.WinDLL("ntdll")
        self.kernel32.CreateFileW.restype = wintypes.HANDLE
        self.kernel32.CreateFileW.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        self.kernel32.SetFileInformationByHandle.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        self.ntdll.NtCreateFile.restype = ctypes.c_long
        self.ntdll.NtCreateFile.argtypes = (
            ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, ctypes.POINTER(ObjectAttributes),
            ctypes.POINTER(IoStatusBlock), ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG,
            wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG)
        self.ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG
        self.ntdll.RtlNtStatusToDosError.argtypes = (ctypes.c_long,)
        self.ntdll.NtSetInformationFile.restype = ctypes.c_long
        self.ntdll.NtSetInformationFile.argtypes = (
            wintypes.HANDLE, ctypes.POINTER(IoStatusBlock), ctypes.c_void_p, wintypes.ULONG,
            ctypes.c_int)

    def adopt(self, handle: int) -> int:
        """A CRT descriptor that owns handle, so os.fstat, os.write, and os.close apply."""
        try:
            descriptor = self.msvcrt.open_osfhandle(handle, 0)
        except OSError:
            self.kernel32.CloseHandle(self.wintypes.HANDLE(handle))
            raise
        # The CRT adopts handles in text mode, where os.write turns "\n" into "\r\n".
        self.msvcrt.setmode(descriptor, os.O_BINARY)
        return descriptor

    def open_root(self, path: Path) -> int:
        handle = self.kernel32.CreateFileW(
            str(path), _DIRECTORY_ACCESS, _PIN_SHARE, None, _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None)
        if handle is None or handle == self.wintypes.HANDLE(-1).value:
            raise self.ctypes.WinError(self.ctypes.get_last_error())
        return self.adopt(handle)

    def open_relative(
        self, parent_fd: int, name: str, access: int, share: int, disposition: int, options: int
    ) -> int:
        """Open name inside the directory held by parent_fd, never following a reparse point."""
        ctypes = self.ctypes
        buffer = ctypes.create_unicode_buffer(name)
        length = len(name) * ctypes.sizeof(ctypes.c_wchar)
        object_name = self.UnicodeString(length, length + ctypes.sizeof(ctypes.c_wchar),
                                         ctypes.cast(buffer, self.wintypes.LPWSTR))
        attributes = self.ObjectAttributes(
            ctypes.sizeof(self.ObjectAttributes), self.msvcrt.get_osfhandle(parent_fd),
            ctypes.pointer(object_name), _OBJ_CASE_INSENSITIVE, None, None)
        handle = self.wintypes.HANDLE()
        status = self.ntdll.NtCreateFile(
            ctypes.byref(handle), access | _SYNCHRONIZE, ctypes.byref(attributes),
            ctypes.byref(self.IoStatusBlock()), None, 0, share, disposition,
            options | _FILE_SYNCHRONOUS_IO_NONALERT | _FILE_OPEN_REPARSE_POINT, None, 0)
        if status < 0:
            raise ctypes.WinError(self.ntdll.RtlNtStatusToDosError(status))
        return self.adopt(handle.value)

    def rename_no_replace(self, fd: int, directory_fd: int, name: str) -> None:
        """Rename the file held by fd to name inside the directory held by directory_fd.

        The renameat equivalent; fails when name already exists.
        """
        ctypes, wintypes = self.ctypes, self.wintypes

        class RenameInformation(ctypes.Structure):
            _fields_ = [("ReplaceIfExists", wintypes.BOOLEAN), ("RootDirectory", wintypes.HANDLE),
                        ("FileNameLength", wintypes.ULONG),
                        ("FileName", wintypes.WCHAR * (len(name) + 1))]

        info = RenameInformation(False, self.msvcrt.get_osfhandle(directory_fd),
                                 len(name) * ctypes.sizeof(ctypes.c_wchar), name)
        status = self.ntdll.NtSetInformationFile(
            self.msvcrt.get_osfhandle(fd), ctypes.byref(self.IoStatusBlock()),
            ctypes.byref(info), ctypes.sizeof(info), _FILE_RENAME_INFORMATION)
        if status < 0:
            raise ctypes.WinError(self.ntdll.RtlNtStatusToDosError(status))

    def delete_on_close(self, fd: int) -> None:
        """Delete exactly the file held by fd when it closes, whatever its name is now."""
        ctypes = self.ctypes
        flag = ctypes.c_ubyte(1)
        if not self.kernel32.SetFileInformationByHandle(
                self.msvcrt.get_osfhandle(fd), _FILE_DISPOSITION_INFO,
                ctypes.byref(flag), ctypes.sizeof(flag)):
            raise ctypes.WinError(ctypes.get_last_error())


_WINDOWS_HANDLES: Optional[_WindowsHandles] = None


def get_windows_handles() -> _WindowsHandles:
    global _WINDOWS_HANDLES
    if _WINDOWS_HANDLES is None:
        _WINDOWS_HANDLES = _WindowsHandles()
    return _WINDOWS_HANDLES


def _windows_missing_ok(error: OSError) -> bool:
    return getattr(error, "winerror", None) in {2, 3}


def read_windows_anchored_evidence(
    relative: Path,
    root: Path,
    *,
    missing_ok: bool,
    evidence_name: str,
) -> Optional[str]:
    win = get_windows_handles()
    descriptors: list[int] = []
    try:
        descriptors.append(win.open_root(root))
        opened_root = os.fstat(descriptors[-1])
        if not stat.S_ISDIR(opened_root.st_mode):
            raise DetectError(f"repo evidence is not a directory: {root}")
        for index, part in enumerate(relative.parts):
            current = root.joinpath(*relative.parts[: index + 1])
            final = index == len(relative.parts) - 1
            access = _GENERIC_READ if final else _DIRECTORY_ACCESS
            options = _FILE_NON_DIRECTORY_FILE if final else _FILE_DIRECTORY_FILE
            try:
                descriptor = win.open_relative(
                    descriptors[-1],
                    part,
                    access,
                    _PIN_SHARE,
                    _FILE_OPEN,
                    options,
                )
            except OSError as error:
                if missing_ok and _windows_missing_ok(error):
                    return None
                raise DetectError(
                    f"filesystem evidence disappeared: {root / relative}"
                ) from error
            descriptors.append(descriptor)
            actual = os.fstat(descriptor)
            if is_link_like(current, actual):
                raise DetectError(
                    f"link-like {evidence_name} evidence is not allowed: {current}"
                )
            if final and not stat.S_ISREG(actual.st_mode):
                raise DetectError(
                    f"{evidence_name} evidence is not a regular file: {current}"
                )
            if not final and not stat.S_ISDIR(actual.st_mode):
                raise DetectError(
                    f"{evidence_name} evidence parent is not a directory: {current}"
                )
        with os.fdopen(descriptors.pop(), "rb") as stream:
            data = stream.read()
    except DetectError:
        raise
    except OSError as error:
        raise DetectError(
            f"cannot read {evidence_name} evidence: {root / relative}"
        ) from error
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DetectError(
            f"cannot read {evidence_name} evidence: {root / relative}"
        ) from error


def iter_worktree_files_windows_anchored(root: Path) -> Iterable[str]:
    win = get_windows_handles()
    try:
        root_fd = win.open_root(root)
    except OSError as error:
        raise DetectError(f"cannot traverse filesystem evidence: {error}") from error
    try:
        root_status = os.fstat(root_fd)
        if not stat.S_ISDIR(root_status.st_mode):
            raise DetectError(f"repo evidence is not a directory: {root}")
        yield from iter_from_windows_dir_fd(root_fd, "", root, win)
    finally:
        os.close(root_fd)


def iter_from_windows_dir_fd(
    dir_fd: int, relative_dir: str, root: Path, win: _WindowsHandles
) -> Iterable[str]:
    scan_dir = root if not relative_dir else root.joinpath(*PurePosixPath(relative_dir).parts)
    try:
        # Windows CPython cannot listdir(dir_fd); paths come from the pinned walk.
        names = os.listdir(scan_dir)
    except OSError as error:
        raise DetectError(f"cannot traverse filesystem evidence: {error}") from error
    for name in names:
        relative = f"{relative_dir}/{name}" if relative_dir else name
        if is_ignored(relative) or name == ".project":
            continue
        path = root.joinpath(*PurePosixPath(relative).parts)
        try:
            child_fd = win.open_relative(
                dir_fd,
                name,
                _DIRECTORY_ACCESS,
                _PIN_SHARE,
                _FILE_OPEN,
                _FILE_DIRECTORY_FILE,
            )
        except OSError:
            child_fd = None
        else:
            status = os.fstat(child_fd)
            if is_link_like(path, status):
                os.close(child_fd)
                continue
            if stat.S_ISDIR(status.st_mode):
                try:
                    if is_verified_skill_bundle_at(relative, child_fd, root):
                        continue
                    yield from iter_from_windows_dir_fd(
                        child_fd, relative, root, win
                    )
                finally:
                    os.close(child_fd)
                continue
            os.close(child_fd)
        try:
            file_fd = win.open_relative(
                dir_fd,
                name,
                _FILE_READ_ATTRIBUTES,
                _PIN_SHARE,
                _FILE_OPEN,
                _FILE_NON_DIRECTORY_FILE,
            )
        except OSError as error:
            raise DetectError(
                f"cannot inspect filesystem evidence: {relative}: {error}"
            ) from error
        try:
            status = os.fstat(file_fd)
            if is_link_like(path, status) or not stat.S_ISREG(status.st_mode):
                continue
            if is_fixed_managed_pipeline_artifact(relative):
                continue
            yield relative
        finally:
            os.close(file_fd)


def windows_project_entries(project: Path) -> set:
    """project_entries for a .project held open without delete sharing."""
    entries = set(os.listdir(project))
    for name in entries & _common.OS_JUNK_NAMES:
        try:
            status = os.stat(project / name, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if ignored_junk(project, name, status):
            entries.discard(name)
    return entries


def write_state_windows(
    root: Path,
    content: str,
    expected_root: os.stat_result,
    expected_project: Optional[os.stat_result],
) -> None:
    win = _WindowsHandles()
    payload = content.encode("utf-8")
    project = root / ".project"
    root_fd = project_fd = state_fd = None
    delete_on_failure = False
    # The same lock pipeline_state takes for this track.
    with _common.directory_mutex(project):
        try:
            try:
                root_fd = win.open_root(root)
            except OSError as error:
                raise DetectError(f"cannot open repo for STATE.md creation: {error}") from error
            opened_root = os.fstat(root_fd)
            if (
                is_link_like(root, opened_root)
                or not stat.S_ISDIR(opened_root.st_mode)
                or not os.path.samestat(expected_root, opened_root)
            ):
                raise DetectError("repo changed after classification")
            try:
                project_fd = win.open_relative(
                    root_fd, ".project", _DIRECTORY_ACCESS, _PIN_SHARE,
                    _FILE_CREATE if expected_project is None else _FILE_OPEN,
                    _FILE_DIRECTORY_FILE)
            except FileExistsError as error:
                raise DetectError(".project changed after classification") from error
            except OSError as error:
                raise DetectError(f"cannot open .project for STATE.md creation: {error}") from error
            opened_project = os.fstat(project_fd)
            if is_link_like(project, opened_project) or not stat.S_ISDIR(opened_project.st_mode):
                raise DetectError("cannot create state through a non-directory .project")
            if expected_project is not None and not os.path.samestat(expected_project, opened_project):
                raise DetectError(".project changed after classification")
            if windows_project_entries(project) not in (set(), {STATE_TEMP_NAME}):
                raise DetectError(".project changed after classification")
            try:
                # Share mode 0: nothing else may open the temporary file while it is held.
                state_fd = win.open_relative(
                    project_fd, STATE_TEMP_NAME, _GENERIC_READ | _GENERIC_WRITE | _DELETE,
                    0, _FILE_OPEN_IF, _FILE_NON_DIRECTORY_FILE)
            except OSError as error:
                raise DetectError(f"cannot reserve temporary STATE.md: {error}") from error
            created_status = os.fstat(state_fd)
            if is_link_like(project / STATE_TEMP_NAME, created_status) or not stat.S_ISREG(
                created_status.st_mode
            ):
                raise DetectError("temporary STATE.md is not a regular file")
            if created_status.st_nlink != 1:
                raise DetectError("temporary STATE.md has an unexpected link count")
            delete_on_failure = True
            if "STATE.md" in os.listdir(project):
                raise DetectError("STATE.md already exists")
            os.ftruncate(state_fd, 0)
            write_all(state_fd, payload)
            os.fsync(state_fd)
            current_root = lstat_evidence(root, missing_ok=False)
            current_project = lstat_evidence(project, missing_ok=False)
            if (
                is_link_like(root, current_root)
                or not os.path.samestat(opened_root, current_root)
                or is_link_like(project, current_project)
                or not os.path.samestat(opened_project, current_project)
            ):
                raise DetectError("project identity changed while creating STATE.md")
            current_state = os.fstat(state_fd)
            if current_state.st_nlink != 1 or not os.path.samestat(created_status, current_state):
                raise DetectError("temporary STATE.md changed while writing")
            if windows_project_entries(project) != {STATE_TEMP_NAME}:
                raise DetectError(".project contents changed while creating STATE.md")
            try:
                win.rename_no_replace(state_fd, project_fd, "STATE.md")
            except OSError as error:
                if "STATE.md" in os.listdir(project):
                    raise DetectError("STATE.md already exists") from error
                raise DetectError(f"cannot publish STATE.md: {error}") from error
            published = lstat_evidence(project / "STATE.md", missing_ok=False)
            if (
                is_link_like(project / "STATE.md", published)
                or published.st_nlink != 1
                or not os.path.samestat(created_status, published)
            ):
                raise DetectError("STATE.md changed while publishing")
            if windows_project_entries(project) != {"STATE.md"}:
                raise DetectError(".project contents changed while publishing STATE.md")
            delete_on_failure = False
            closing_state_fd, state_fd = state_fd, None
            try:
                os.close(closing_state_fd)
            except OSError as error:
                raise DetectError(f"cannot close STATE.md: {error}") from error
        except BaseException as error:
            if delete_on_failure and state_fd is not None:
                try:
                    win.delete_on_close(state_fd)
                except OSError as rollback_error:
                    raise DetectError(
                        f"cannot roll back STATE.md: {rollback_error}") from error
            if isinstance(error, DetectError):
                raise
            if isinstance(error, OSError):
                raise DetectError(f"cannot create STATE.md: {error}") from error
            raise
        finally:
            close_file_descriptors(state_fd, project_fd, root_fd)


def initialize(
    repo: Path, template: Path, phase: Optional[str] = None, *, require_git: bool = False
) -> dict:
    if phase is not None and phase not in {"inspect", "define"}:
        raise DetectError(f"initialize phase must be inspect or define: {phase}")
    try:
        raw = template.read_text(encoding="utf-8")
    except OSError as error:
        raise DetectError(f"cannot read state template: {error}") from error
    root = repo.resolve()
    root_status = lstat_evidence(root, missing_ok=True)
    if root_status is None or is_link_like(root, root_status) or not stat.S_ISDIR(
        root_status.st_mode
    ):
        raise DetectError(f"repo is not a directory: {root}")
    project_status = lstat_evidence(root / ".project", missing_ok=True)
    payload = classify(root)
    if payload["verdict"] not in {"brownfield", "greenfield"}:
        payload["wrote_state"] = False
        return payload
    if require_git:
        git = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            env=git_environment(), capture_output=True, encoding="utf-8", errors="replace", check=False,
        )
        if git.returncode != 0 or git.stdout.strip() != "true":
            return {**payload, "route": "setup-repository", "wrote_state": False}
    default_branch = _common.origin_default_branch(root)
    if not _common.valid_default_branch(default_branch):
        return {**payload, "wrote_state": False, "error": (
            f"origin default branch {default_branch!r} cannot be recorded in STATE.md: "
            "it is a GSD Path reserved name or it has a character that STATE frontmatter "
            "cannot hold. Rename the default branch, then run "
            "`git remote set-head origin --auto`."
        )}
    expected = "inspect" if payload["verdict"] == "brownfield" else "define"
    if phase is None:
        phase = expected
    elif phase != expected:
        raise DetectError(
            f"initialize phase {phase} does not match verdict {payload['verdict']}"
        )
    if not STATE_CREATE_SUPPORTED:
        payload["wrote_state"] = False
        payload["error"] = "anchored no-follow STATE.md creation is unavailable"
        return payload
    write_state_anchored(
        root,
        filled_state_template(raw, project_slug(root), phase, default_branch),
        root_status,
        project_status,
    )
    payload["wrote_state"] = True
    return payload


def emit(payload: dict, exit_code: int = 0) -> int:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return exit_code


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("command", choices=("classify", "initialize"))
    result.add_argument("--repo", type=Path, required=True)
    result.add_argument("--template", type=Path)
    result.add_argument("--phase", choices=("inspect", "define"))
    result.add_argument("--require-git", action="store_true")
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    arguments = parser().parse_args(argv)
    try:
        if arguments.command == "classify":
            return emit(classify(arguments.repo))
        if arguments.command == "initialize":
            if arguments.template is None:
                raise DetectError("initialize requires --template")
            payload = initialize(
                arguments.repo, arguments.template, arguments.phase,
                require_git=arguments.require_git
            )
            return emit(payload, 2 if payload.get("error") else 0)
        raise DetectError(f"unknown command: {arguments.command}")
    except DetectError as error:
        json.dump({"status": "error", "error": str(error)}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
