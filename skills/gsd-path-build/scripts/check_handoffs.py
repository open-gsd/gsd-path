#!/usr/bin/env python3
# gsd-path project runtime
"""Validate the durable hand-off packets that bridge GSD Path phases."""

import argparse
import hashlib
import importlib
import json
import re
import subprocess
import sys

# Runtime helpers must not modify their immutable installation.
sys.dont_write_bytecode = True
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Sequence, Set, Tuple

if __package__:
    from .pipeline_state import PipelineStateError, load_state, next_program_number, _terminal_program_roadmap, _extension_roadmap
    from . import _common
    from .archive_milestone import (
        ArchiveError, canonical_wave_files, canonical_wave_panel_skip_files,
        canonical_wave_start_files,
        plan_review_panel_config, validate_panel_skip_receipt)
    from .discussion_validate import plan_wave_depths
else:
    try:
        from pipeline_state import PipelineStateError, load_state, next_program_number, _terminal_program_roadmap, _extension_roadmap
        import _common
        from archive_milestone import (
            ArchiveError, canonical_wave_files, canonical_wave_panel_skip_files,
            canonical_wave_start_files,
            plan_review_panel_config, validate_panel_skip_receipt)
        from discussion_validate import plan_wave_depths
    except ImportError:  # pragma: no cover - package imports used by tests
        from scripts.pipeline_state import PipelineStateError, load_state, next_program_number, _terminal_program_roadmap, _extension_roadmap
        from scripts import _common
        from scripts.archive_milestone import (
            ArchiveError, canonical_wave_files, canonical_wave_panel_skip_files,
            canonical_wave_start_files,
            plan_review_panel_config, validate_panel_skip_receipt)
        from scripts.discussion_validate import plan_wave_depths


PIPELINE = "gsd-path/v2"
DEFAULT_PROJECT_DIR = ".project"
STANDARD_DIMENSIONS = ("domain", "stack", "pitfalls", "similar")
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
DISPATCH_PATTERN = re.compile(
    r"^- `(?P<dimension>[^`]+)` — (?P<status>dispatched|skipped) "
    r"→ (?P<output>[^—]+) — (?P<reason>.+)$"
)
QUESTION_PATTERN = re.compile(
    r"^- (?P<fence>`+)(?!`)(?P<body>.+?)(?<!`)(?P=fence)(?!`) → "
    r"(?P<dimensions>`[^`,\s]+`(?:,\s*`[^`,\s]+`)*)$"
)
QUESTION_PREFIX = "[RESEARCH] "
FINDING_PATTERN = re.compile(r"^### (?P<id>P\d{3}) — (?P<title>.+)$")
CRITERION_LOCATOR_PATTERN = re.compile(r"^SC[1-9]\d*$")
COMMENT_PATTERN = re.compile(r"<!--.*?-->", re.DOTALL)
NUMBERED_ITEM_PATTERN = re.compile(r"^(\d+)\.\s+(\S.*)$")
COVERAGE_ROW_PATTERN = re.compile(
    r"^\|\s*(?P<criterion>SC[1-9]\d*)\s*\|\s*(?P<task>T\d{3})\s*"
    r"\|\s*(?P<acceptance>AC[1-9]\d*)\s*\|"
)
TASK_ID_PATTERN = re.compile(r"(?m)^id:\s*(T\d{3})\s*(?:#.*)?$")
TASK_FILE_NAME = re.compile(r"^(?P<id>T\d{3})-[a-z0-9][a-z0-9-]*\.md$")
OWNED_CRITERION_PATTERN = re.compile(r"^- (None|SC[1-9]\d*)$")
VERIFY_BLOCK_PATTERN = _common.VERIFY_BLOCK_PATTERN
FILES_FIELD_PATTERN = re.compile(r"^files:\s*(?P<value>[^#]*?)(?:\s+#.*)?$")
INLINE_LIST_PATTERN = _common.INLINE_LIST_PATTERN
LIST_ITEM_PATTERN = _common.LIST_ITEM_PATTERN
PLACEHOLDER_PATTERN = re.compile(r"(?<!\w)<[a-zA-Z][^<>\n]*>")
CODE_SPAN_PATTERN = re.compile(r"(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)")
VERIFY_PATH_SPLIT = re.compile(r"[=,:]")
APPROVED_INTENT_FIELD = "Approved intent:"
WAVE_REVIEW_NAME = re.compile(
    r"wave-(?P<wave>[1-9]\d*)\.cycle(?P<cycle>[1-9]\d*)"
    r"(?:\.(?P<lens>contract|adversarial))?\.md$"
)
VALID_REVIEW_DEPTHS = frozenset({"full", "deep", "verify-only"})


WAVE_SC_HEADING = re.compile(r"^### (SC[1-9]\d*) — (.+): (pass|fail)$")
WAVE_TASK_HEADING = re.compile(
    r"^## (?P<task>T\d{3}) — (?P<title>.+): (?P<verdict>pass|fail)$"
)
WAVE_FIELD_PATTERN = re.compile(r"(?m)^wave:\s*(\d+)\s*(?:#.*)?$")
PLAN_WAVE_HEADING = re.compile(r"(?m)^## Wave (?P<wave>\d+) — (?P<title>.+)$")
PLAN_TASK_ROW = re.compile(
    r"^\|\s*(?P<task>T\d{3})\s*\|\s*(?P<title>[^|]+?)\s*\|"
    r"\s*(?P<deps>[^|]+?)\s*\|\s*(?P<files>[^|]+?)\s*\|\s*$"
)
MILESTONE_HEADING = re.compile(
    r"(?m)^### (?P<id>M\d{3,}) — (?P<slug>\S.*?)\s*$"
)
SURFACE_HEADING = re.compile(
    r"(?m)^### (?P<surface>\S.*?) — (?P<task>T\d{3})\s*$"
)
SURFACE_CONTRACT_HEADING = re.compile(r"(?m)^## Surface contract\s*$")
# Spec-reach probes (see references/spec-probes.md). The closed edge taxonomy
# names the classic black-box categories; `none` records a criterion with no
# data-shape edge and must be dismissed with a reason.
EDGE_CATEGORIES = (
    "boundary",
    "adjacency",
    "empty",
    "encoding",
    "ordering",
    "precision",
    "idempotency",
    "concurrency",
)
EDGE_ID_PATTERN = re.compile(r"^E[1-9]\d*$")
PROHIBITION_ID_PATTERN = re.compile(r"^N[1-9]\d*$")
CRITERION_DISPOSITION_PATTERN = re.compile(r"^criterion\s+(SC[1-9]\d*)$")
TABLE_SEPARATOR_PATTERN = re.compile(r"^:?-+:?$")
GAP_NAME_PATTERN = re.compile(r"^final-gap-(?P<number>[1-9]\d*)\.md$")
GAP_HEADING_PATTERN = re.compile(
    r"^# Gap Review — (?P<number>[1-9]\d*): (?P<risk>\S.*)$"
)


def _source_pattern(project_dir: str) -> "re.Pattern[str]":
    return re.compile(
        rf"^{re.escape(project_dir)}/review/(?:FINAL\.md|final-gap-\d+\.md)$"
    )


def _project_dir(value: str) -> str:
    """Argparse type for --project-dir: a relative POSIX-style path."""

    path = PurePosixPath(value)
    if path.is_absolute():
        raise argparse.ArgumentTypeError(
            f"--project-dir must be a relative path, found absolute: {value}"
        )
    if ".." in path.parts:
        raise argparse.ArgumentTypeError(
            f"--project-dir must not contain '..', found: {value}"
        )
    return str(path)


class HandoffError(RuntimeError):
    """Raised when a phase hand-off is absent, stale, or incomplete."""


_strip_yaml_comment = _common.strip_yaml_comment


def _strip_quotes(value: str) -> str:
    cleaned = value.strip()
    if (
        len(cleaned) >= 2
        and cleaned[0] == cleaned[-1]
        and cleaned[0] in {"'", '"'}
    ):
        return cleaned[1:-1]
    return cleaned


def _reject_placeholder(value: str, label: str) -> None:
    placeholder = PLACEHOLDER_PATTERN.fullmatch(value.strip().strip("`"))
    if placeholder is None:
        placeholder = PLACEHOLDER_PATTERN.search(CODE_SPAN_PATTERN.sub(" ", value))
    if placeholder is not None:
        raise HandoffError(
            f"{label} still contains the placeholder {placeholder.group(0)}; "
            "replace it with the real value. A value cannot be only a placeholder; "
            "literal text such as an HTML tag must be inside a sentence, in backticks"
        )


def _strict_frontmatter(text: str, label: str) -> Dict[str, object]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise HandoffError(f"{label} is missing YAML frontmatter")
    values: Dict[str, object] = {}
    index = 1
    while index < len(lines):
        line = lines[index]
        if line == "---":
            for field in ('model', 'effort'):
                if field in values and (not isinstance(values[field], str) or not values[field].strip()):
                    raise HandoffError(f'{label}: {field} must be a nonempty scalar or inherit')
            return values
        if not line.strip() or line.lstrip().startswith("#"):
            index += 1
            continue
        match = re.fullmatch(r"([a-z_]+):\s*(.*)", line)
        if match is None:
            raise HandoffError(f"{label} has malformed frontmatter: {line}")
        key, raw = match.groups()
        if key in values:
            raise HandoffError(f"{label} repeats frontmatter field: {key}")
        raw = _strip_yaml_comment(raw)
        inline = INLINE_LIST_PATTERN.fullmatch(raw)
        if inline is not None:
            values[key] = [
                _strip_quotes(item)
                for item in inline.group("body").split(",")
                if item.strip()
            ]
            index += 1
            continue
        if raw:
            values[key] = _strip_quotes(raw)
            index += 1
            continue
        items: List[str] = []
        index += 1
        while index < len(lines):
            item = LIST_ITEM_PATTERN.fullmatch(lines[index])
            if item is None:
                break
            items.append(_strip_quotes(_strip_yaml_comment(item.group("value"))))
            index += 1
        values[key] = items
    raise HandoffError(f"{label} frontmatter is not closed")


def _read(root: Path, relative: str) -> str:
    path = root / relative
    if not path.is_file() or path.is_symlink():
        raise HandoffError(f"missing real hand-off file: {relative}")
    return _common.read_user_text(path)


def _require_pipeline(root: Path, project_dir: str) -> Dict[str, str]:
    try:
        state, _text, _path = load_state(root.resolve(), project_dir)
    except PipelineStateError as error:
        raise HandoffError(str(error)) from error
    return {
        key: "null" if value is None else value
        for key, value in state.json().items()
    }


def _require_state(root: Path, phase: str, status: str, project_dir: str) -> None:
    values = _require_pipeline(root, project_dir)
    if values.get("phase") != phase or values.get("status") != status:
        raise HandoffError(
            f"STATE.md must be {phase}/{status}, found "
            f"{values.get('phase', '<missing>')}/{values.get('status', '<missing>')}"
        )


def _require_state_one_of(
    root: Path,
    expected: Set[Tuple[str, str]],
    project_dir: str,
    approval_state=None,
) -> str:
    values = _require_pipeline(root, project_dir) if approval_state is None else approval_state.json()
    actual = (values["phase"], values["status"])
    if actual not in expected:
        rendered = ", ".join(f"{phase}/{status}" for phase, status in sorted(expected))
        raise HandoffError(
            f"STATE.md must be one of {rendered}, found {actual[0]}/{actual[1]}"
        )
    return actual[0]


def _line_value(text: str, label: str) -> str:
    match = re.search(rf"(?m)^{re.escape(label)}\s*(.+)$", text)
    if not match:
        raise HandoffError(f"missing {label.strip()}")
    # Bundled templates keep an inline HTML comment after some values
    # (`Lane: quick   <!-- ... -->`); the comment is not part of the value.
    value = match.group(1).split("<!--", 1)[0].strip().strip("`")
    if not value or value.startswith("<") or value.endswith(">"):
        raise HandoffError(f"{label.strip()} is empty or still a placeholder")
    return value


def _section(text: str, heading: str) -> str:
    body = _common.section_body(text, heading)
    if body is None:
        raise HandoffError(f"missing ## {heading} section")
    return body


def _non_placeholder(value: str, label: str) -> str:
    text = value.strip()
    cleaned = text.strip("`")
    if not cleaned or cleaned.casefold() in {"none", "n/a", "null"}:
        raise HandoffError(f"{label} is empty")
    # Scan the text with its code spans intact. Stripping a backtick from a value
    # that merely begins or ends with a code span unbalances every span after it,
    # which would make quoted code look unquoted.
    _reject_placeholder(text, label)
    return cleaned


def _unquoted(value: str) -> str:
    cleaned = value.strip()
    while (
        len(cleaned) >= 2
        and cleaned[0] == cleaned[-1]
        and cleaned[0] in "`\"'"
    ):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _surface_value(value: str, label: str) -> str:
    cleaned = _unquoted(value)
    if not cleaned or cleaned.casefold() in {"none", "n/a", "null"}:
        raise HandoffError(f"{label} is empty")
    if re.fullmatch(r"<[^<>]*>", cleaned):
        raise HandoffError(f"{label} is still a placeholder")
    return cleaned


def _evidence_field(text: str, field: str, relative: str) -> str:
    matches = re.findall(
        rf"(?m)^- \*\*{re.escape(field)}\*\*:\s*(.*)$", text
    )
    if len(matches) != 1:
        raise HandoffError(
            f"{relative} finding must contain exactly one {field} field"
        )
    return _non_placeholder(matches[0], f"{relative} finding {field}")


def _capture(errors: List[str], call):
    """Record a handoff failure and keep checking the rest of the evidence (#583)."""
    try:
        return call()
    except HandoffError as error:
        errors.append(str(error))
        return None


def _validate_evidence(
    root: Path,
    relative: str,
    dimension: str,
    assigned_questions: Sequence[str],
) -> List[str]:
    """Return every format error in one evidence file.

    The research gate allows one corrected redispatch. Stopping at the first
    problem made each later format error cost that redispatch (#583).
    """
    try:
        text = _read(root, relative)
    except HandoffError as error:
        return [str(error)]
    errors: List[str] = []
    if len(re.findall(rf"(?m)^# Evidence — {re.escape(dimension)}\s*$", text)) != 1:
        errors.append(f"{relative} must name evidence dimension {dimension}")
    dimension_values = re.findall(r"(?m)^Dimension:\s*(.*)$", text)
    if len(dimension_values) != 1:
        errors.append(f"{relative} Dimension must be {dimension}")
    else:
        parsed = _capture(
            errors, lambda: _non_placeholder(dimension_values[0], f"{relative} Dimension")
        )
        if parsed is not None and parsed != dimension:
            errors.append(f"{relative} Dimension must be {dimension}")
    question_values = re.findall(r"(?m)^Questions assigned:\s*(.*)$", text)
    expected_questions = "; ".join(assigned_questions) if assigned_questions else "none"
    if len(question_values) != 1 or question_values[0].strip() != expected_questions:
        errors.append(
            f"{relative} Questions assigned must be {expected_questions!r}"
        )

    headings = list(re.finditer(r"(?m)^## (?P<title>.+?)\s*$", text))
    findings = []
    for index, heading in enumerate(headings):
        title = heading.group("title")
        if not title.startswith("Finding"):
            continue
        if not title.startswith("Finding: "):
            errors.append(f"{relative} has a malformed Finding heading")
            continue
        _capture(
            errors,
            lambda title=title: _non_placeholder(
                title[len("Finding: ") :], f"{relative} finding heading"
            ),
        )
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        findings.append(text[heading.end() : end])
    if not findings:
        errors.append(f"{relative} has no findings")
    for finding in findings:
        for field in ("Claim", "Source", "Confidence", "Why it matters here"):
            value = _capture(
                errors, lambda field=field, finding=finding: _evidence_field(finding, field, relative)
            )
            if field == "Confidence" and value is not None and value not in {"high", "medium", "low"}:
                errors.append(f"{relative} finding has invalid Confidence: {value}")

    answer_headings = [
        (index, heading)
        for index, heading in enumerate(headings)
        if heading.group("title") == "Assigned questions — answers"
    ]
    if len(answer_headings) != 1:
        errors.append(
            f"{relative} must contain one ## Assigned questions — answers section"
        )
        return errors
    index, heading = answer_headings[0]
    end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
    answer_lines = [line.strip() for line in text[heading.end() : end].splitlines() if line.strip()]
    if not assigned_questions:
        if answer_lines != ["- none"]:
            errors.append(f"{relative} must record no assigned-question answers")
        return errors
    answers = []
    parsed_every_answer = True
    for line in answer_lines:
        match = re.fullmatch(r"- (?P<question>.+?) → (?P<answer>.+)", line)
        if match is None:
            errors.append(f"{relative} has a malformed assigned-question answer")
            parsed_every_answer = False
            continue
        question = match.group("question").strip()
        answer = _capture(
            errors,
            lambda question=question, match=match: _non_placeholder(
                match.group("answer"), f"{relative} answer for {question}"
            ),
        )
        if answer is None:
            parsed_every_answer = False
            continue
        answers.append((question, answer))
    if parsed_every_answer and [question for question, _answer in answers] != list(assigned_questions):
        errors.append(
            f"{relative} assigned-question answers do not match RESEARCH.md"
        )
    return errors


def _research_questions(intent: str) -> List[str]:
    return [
        match.group(1).strip()
        for match in re.finditer(r"(?m)^\s*- \[RESEARCH\] (.+?)\s*$", intent)
    ]


def _research_assignments(section: str) -> List[Tuple[str, List[str]]]:
    assignments = []
    lines = [line.strip() for line in section.splitlines() if line.strip()]
    if lines == ["- none"]:
        return assignments
    for line in lines:
        if line == "- none":
            raise HandoffError("RESEARCH.md mixes none with question assignments")
        match = QUESTION_PATTERN.fullmatch(line)
        if match is None:
            raise HandoffError("RESEARCH.md has a malformed question assignment")
        body = match.group("body")
        fence_length = len(match.group("fence"))
        if any(len(run) == fence_length for run in re.findall(r"`+", body)):
            raise HandoffError("RESEARCH.md has a malformed question assignment")
        if (
            body.startswith(" ")
            and body.endswith(" ")
            and body.strip(" ")
        ):
            body = body[1:-1]
        if not body.startswith(QUESTION_PREFIX):
            raise HandoffError("RESEARCH.md has a malformed question assignment")
        question = body[len(QUESTION_PREFIX) :]
        if not question:
            raise HandoffError("RESEARCH.md has a malformed question assignment")
        dimensions = re.findall(r"`([^`]+)`", match.group("dimensions"))
        if len(dimensions) != len(set(dimensions)):
            raise HandoffError("RESEARCH.md repeats a target in a question assignment")
        assignments.append((question, dimensions))
    return assignments


def validate_research(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR
) -> Dict[str, object]:
    """Validate the research-to-synthesis hand-off and return its summary."""

    # Research runs this before closing; decide runs it after its entry transition.
    _require_state_one_of(
        root, {("research", "active"), ("decide", "active")}, project_dir
    )
    return validate_research_artifacts(root, project_dir)


def validate_research_artifacts(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR
) -> Dict[str, object]:
    """Check research contents independently of the caller's state edge."""
    intent_path = f"{project_dir}/intent/INTENT.md"
    if not (root / intent_path).is_file():
        # CHARTER.md is program-level: it stays at the real .project/ top level.
        intent_path = f"{DEFAULT_PROJECT_DIR}/CHARTER.md"
    intent = _read(root, intent_path)
    handoff = _read(root, f"{project_dir}/research/RESEARCH.md")
    if _line_value(handoff, "Phase:") != "research":
        raise HandoffError("RESEARCH.md names the wrong phase")
    if _line_value(handoff, "Status:") != "complete":
        raise HandoffError("RESEARCH.md is not complete")
    if _line_value(handoff, "Intent:") != intent_path:
        raise HandoffError(f"RESEARCH.md must point to {intent_path}")

    dispatch_rows = []
    for line in _section(handoff, "Dispatch").splitlines():
        match = DISPATCH_PATTERN.fullmatch(line.strip())
        if match:
            dispatch_rows.append(
                (
                    match.group("dimension"),
                    match.group("status"),
                    match.group("output").strip().strip("`"),
                    _non_placeholder(match.group("reason"), "research reason"),
                )
            )
    if not dispatch_rows:
        raise HandoffError("RESEARCH.md has no dispatch rows")

    dimensions = [row[0] for row in dispatch_rows]
    if len(dimensions) != len(set(dimensions)):
        raise HandoffError("RESEARCH.md repeats a dimension")
    missing = sorted(set(STANDARD_DIMENSIONS) - set(dimensions))
    if missing:
        raise HandoffError("RESEARCH.md omits dimensions: " + ", ".join(missing))

    dispatched: List[str] = []
    skipped: List[str] = []
    evidence_outputs: Dict[str, str] = {}
    for dimension, status, output, _reason in dispatch_rows:
        if status == "dispatched":
            expected = f"{project_dir}/research/evidence-{dimension}.md"
            if output != expected:
                raise HandoffError(
                    f"{dimension} output must be {expected}, found {output}"
                )
            evidence_outputs[dimension] = output
            dispatched.append(dimension)
        else:
            if output.casefold() != "none":
                raise HandoffError(f"skipped {dimension} must not name an output")
            skipped.append(dimension)

    assignments = _research_assignments(_section(handoff, "Question assignments"))
    questions = _research_questions(intent)
    assigned_questions = [question for question, _dimensions in assignments]
    if len(assigned_questions) != len(set(assigned_questions)):
        raise HandoffError("RESEARCH.md repeats a question assignment")
    if sorted(assigned_questions) != sorted(questions):
        raise HandoffError("RESEARCH.md question assignments do not match the intent source")
    dispatched_set = set(dispatched)
    if any(
        dimension not in dispatched_set
        for _question, assigned_dimensions in assignments
        for dimension in assigned_dimensions
    ):
        raise HandoffError("every assigned question must target a dispatched dimension")
    evidence_errors: List[str] = []
    for dimension in dispatched:
        dimension_questions = [
            question
            for question, assigned_dimensions in assignments
            if dimension in assigned_dimensions
        ]
        if not dimension_questions:
            evidence_errors.append(f"dispatched {dimension} has no assigned research question")
            continue
        evidence_errors.extend(
            _validate_evidence(
                root,
                evidence_outputs[dimension],
                dimension,
                dimension_questions,
            )
        )
    if evidence_errors:
        raise HandoffError("\n".join(evidence_errors))

    return {
        "phase": "research",
        "dispatched": sorted(dispatched),
        "skipped": sorted(skipped),
        "questions": len(questions),
    }


def _finding_blocks(text: str) -> List[Tuple[str, str]]:
    # Match any `### P` heading so a malformed finding id becomes its own
    # block and fails FINDING_PATTERN instead of vanishing into the
    # previous block unvalidated.
    matches = list(re.finditer(r"(?m)^### P.*$", text))
    return [
        (match.group(0), text[match.end() : next_match.start() if next_match else len(text)])
        for match, next_match in zip(matches, matches[1:] + [None])
    ]


def _field(block: str, field: str) -> str:
    match = re.search(rf"(?m)^- \*\*{re.escape(field)}\*\*:\s*(.+)$", block)
    if not match:
        raise HandoffError(f"patch finding is missing {field}")
    return _non_placeholder(match.group(1), f"patch finding {field}")


def _raw_source_field(block: str, field: str, source: str) -> str:
    matches = _common.find_review_bullet_field_values(block.splitlines(), field)
    if not matches:
        raise HandoffError(f"{source} is missing {field}")
    if len(matches) != 1:
        raise HandoffError(f"{source} repeats {field}")
    return matches[0]


def _source_field(block: str, field: str, source: str) -> str:
    value = _raw_source_field(block, field, source).strip()
    if not value.strip("`"):
        raise HandoffError(f"{source} has an empty {field}; fill it in")
    _reject_placeholder(value, f"{source} {field}")
    return value.strip("`")


def _heading_block(text: str, heading: re.Match[str]) -> str:
    body = text[heading.end() :]
    next_heading = re.search(r"(?m)^#{2,3} ", body)
    return body[: next_heading.start() if next_heading else len(body)]


def _source_repair_fields(source: str, text: str, locator: str) -> Tuple[str, str]:
    if source.endswith("FINAL.md"):
        if not CRITERION_LOCATOR_PATTERN.fullmatch(locator):
            raise HandoffError(
                f"{source} locator must be an SC<n> id; copy the id from a "
                "criterion heading"
            )
        heading = re.search(rf"(?m)^### {re.escape(locator)} — .+$", text)
        if not heading:
            raise HandoffError(
                f"{source} has no criterion heading for locator {locator}; "
                "copy an SC<n> id from a heading"
            )
        block = _heading_block(text, heading)
        verdict = _source_field(block, "Verdict", source)
        if verdict not in {"not-met", "unverifiable"}:
            raise HandoffError(f"{source} locator {locator} is not a failed criterion")
        evidence = _source_field(block, "Finding", source)
        fix_direction = _source_field(block, "Fix direction", source)
    else:
        risk_lines = [line for line in text.splitlines() if line.startswith("Risk: ")]
        if not locator.startswith("Risk: ") or locator not in risk_lines:
            candidates = ", ".join(repr(line) for line in risk_lines) or "none found"
            raise HandoffError(
                f"{source} locator must equal a full 'Risk: ...' line from the "
                f"gap review; copy one of {candidates}"
            )
        block = _section(text, "Finding")
        evidence = _source_field(block, "Found", source)
        fix_direction = _source_field(block, "Fix direction", source)

    if evidence.casefold() == "none" or fix_direction.casefold() == "none":
        raise HandoffError(f"{source} locator {locator} has no repair evidence")
    return evidence, fix_direction


def _reviewed_head(text: str, source: str) -> str:
    if len(re.findall(r"(?m)^Reviewed HEAD:", text)) > 1:
        raise HandoffError(f"{source} repeats Reviewed HEAD")
    value = _line_value(text, "Reviewed HEAD:")
    if not SHA_PATTERN.fullmatch(value):
        raise HandoffError(
            f"{source} Reviewed HEAD must be the full 40-character commit SHA "
            f"from git rev-parse HEAD, not {value or 'empty'}"
        )
    return value


MEMBER_HEAD_PATTERN = re.compile(r"(?m)^Member reviewed HEAD:(.*)$")


def member_reviewed_heads(text: str, source: str) -> Dict[str, str]:
    """`Member reviewed HEAD: <member> <sha>` lines, one per member of a multi-repo milestone."""
    heads: Dict[str, str] = {}
    # Only the header binds heads; command output quoted in later sections cannot add one.
    for value in MEMBER_HEAD_PATTERN.findall(_strip_comments(text).split("\n## ", 1)[0]):
        name, _, sha = value.strip().partition(" ")
        if not name or not SHA_PATTERN.fullmatch(sha.strip()):
            raise HandoffError(
                f"{source} Member reviewed HEAD must be '<member> <full commit SHA>', not {value.strip() or 'empty'}"
            )
        if name in heads:
            raise HandoffError(f"{source} repeats Member reviewed HEAD for {name}")
        heads[name] = sha.strip()
    return heads


def _member_tips(root: Path) -> Dict[str, str]:
    """Each locked member's bound branch tip; empty when the milestone locks no member."""
    try:
        import isolation
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import isolation
    shown = isolation.run_git(root, "show", "HEAD:.project/build/members.json")
    if shown.returncode != 0:
        return {}
    # A review sidecar of the coordinator validates against the same member
    # markers (#467): the coordinator is the one the member marker names, so
    # repair advice never points at a disposable sidecar. Both locks are read
    # from committed state, and the coordinator's must agree with the reviewed
    # tree's, so a mutable primary cannot swap the branch under a reviewed final.
    try:
        members = json.loads(shown.stdout)["members"]
        if not members:
            return {}
        coordinator = _coordinator_for_member_markers(root, members[0]["name"])
        tips: Dict[str, str] = {}
        for item in members:
            checkout, _, entry = isolation._member_context(coordinator, item["name"], lock_at="HEAD")
            if entry != item:
                raise HandoffError(
                    "member lock differs between the reviewed tree and its "
                    f"coordinator for {item['name']}")
            tips[item["name"]] = isolation.git_output(
                checkout, "rev-parse", "--verify", f"refs/heads/{item['branch']}^{{commit}}")
    except isolation.IsolationError as error:
        raise HandoffError(str(error)) from error
    return tips


def _coordinator_for_member_markers(root: Path, name: str) -> Path:
    """The coordinator that the marker of member `name`, as listed in root's
    committed MEMBERS.md, names and verifies; it must share root's repository."""
    try:
        import isolation
        import members
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import isolation, members
    stale = f"member marker for {name} is missing or stale; run members.py repair --repo <coordinator>"
    shown = isolation.run_git(root, "show", "HEAD:.project/MEMBERS.md")
    if shown.returncode != 0:
        raise HandoffError(f"member {name} is not in MEMBERS.md")
    try:
        listed = {item["name"]: item for item in members.parse_members(shown.stdout)}
        if name not in listed:
            raise HandoffError(f"member {name} is not in MEMBERS.md")
        role = members.member_role(Path(listed[name]["checkout"]).resolve())
    except members.MembersError as error:
        raise HandoffError(str(error)) from error
    if role is None or role["name"] != name:
        raise HandoffError(stale)
    coordinator = Path(role["coordinator"])
    if isolation.common_git_dir(coordinator) != isolation.common_git_dir(root):
        raise HandoffError(
            f"member marker for {name} names a coordinator outside this repository: {coordinator}")
    return coordinator


def _strip_comments(text: str) -> str:
    # Code-span-preserving: criteria and reviews may quote marker comments
    # as inline code, and every comparison side must keep them (#548).
    return _common.strip_html_comments(text)


def _numbered_entries(section: str, *, continuations: bool = False) -> List[Tuple[int, str]]:
    """Each numbered item in document order; a repeated number stays a separate entry."""
    entries: List[Tuple[int, str]] = []
    open_item = False
    for line in _strip_comments(section).splitlines():
        match = NUMBERED_ITEM_PATTERN.fullmatch(line.strip())
        if not match:
            if continuations and open_item and line[:1].isspace() and line.strip():
                number, text = entries[-1]
                entries[-1] = (number, text + " " + line.strip())
            elif line.strip():
                open_item = False
            continue
        entries.append((int(match.group(1)), match.group(2).strip()))
        open_item = True
    return entries


CLAIM_ID_IN_REVIEW = re.compile(r"\b(?P<task>T\d{3})/(?P<kind>AC|IF)(?P<number>[1-9]\d*)\b")
CLAIM_DISPOSITION_LINE = re.compile(
    r"^- (?P<ids>[^—]+?) — disposition: "
    r"(?P<authority>[^:]*\b\d{4}-\d{2}-\d{2}\b[^:]*): (?P<reason>\S.*)$"
)


def _interface_bullets(task_text: str) -> Dict[int, str]:
    """The task's interface contract bullets, numbered by position."""
    try:
        section = _section(task_text, "Interface contract")
    except HandoffError:
        return {}
    bullets: Dict[int, str] = {}
    for line in _strip_comments(section).splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and stripped not in {"- None"}:
            bullets[len(bullets) + 1] = stripped[2:].strip()
        elif stripped and not stripped.startswith("- ") and bullets:
            # A continuation of the previous bullet joins it with one space.
            bullets[len(bullets)] += " " + stripped
    return bullets


def task_claims(task_text: str, task_id: str) -> Dict[str, str]:
    """Every acceptance and interface claim of a task under a stable id.

    `T012/AC3` names the third numbered item of `## Acceptance criteria`;
    `T012/IF2` the second bullet of `## Interface contract` (#474). The ids
    are stable for the life of the task file: numbering is position-derived.
    """
    claims: Dict[str, str] = {}
    try:
        section = _section(task_text, "Acceptance criteria")
    except HandoffError:
        section = None
    if section is not None:
        # Ids are positional: a frozen landed task may repeat a criterion
        # number (#374), and the third numbered item is still AC3.
        position = 0
        for line in _strip_comments(section).splitlines():
            match = NUMBERED_ITEM_PATTERN.fullmatch(line.strip())
            if match is None:
                continue
            position += 1
            claims[f"{task_id}/AC{position}"] = match.group(2).strip()
        try:
            joined = _numbered_items(section, continuations=True)
        except HandoffError:
            joined = {}
        if joined and sorted(joined) == list(range(1, len(joined) + 1)) and len(joined) == position:
            # Continuation lines below a numbered item join it (#374 wraps);
            # a repeated-number frozen task keeps its positional claims.
            for number, body in joined.items():
                claims[f"{task_id}/AC{number}"] = body
    for number, body in _interface_bullets(task_text).items():
        claims[f"{task_id}/IF{number}"] = body
    return claims


def _numbered_items(section: str, *, continuations: bool = False) -> Dict[int, str]:
    items: Dict[int, str] = {}
    for number, text in _numbered_entries(section, continuations=continuations):
        if number in items:
            raise HandoffError(f"repeated numbered item {number}")
        items[number] = text
    return items


CORRECTION_ENTRY = re.compile(r"^- (?P<id>C[1-9]\d*) (?P<date>\d{4}-\d{2}-\d{2}): (?P<text>\S.*)$")
CORRECTION_CITATION = re.compile(r"\b(?P<id>C[1-9]\d*)\b")
EXCLUDED_BY_LINE = re.compile(
    r"^- Excluded by (?P<correction>C[1-9]\d*): (?P<subclaim>\S.*)$"
)


def _corrections(intent: str) -> Dict[str, str]:
    """The numbered, append-only owner corrections of INTENT.md (#477).

    Each entry is `- C1 <YYYY-MM-DD>: <what the user said>` under
    `## Corrections`. Ids run contiguously from 1; the section is
    append-only, so a landed id never changes meaning.
    """
    body = _common.section_body(intent, "Corrections")
    corrections: Dict[str, str] = {}
    if body is None:
        return corrections
    for line in _strip_comments(body).splitlines():
        if not line.strip():
            continue
        if line.strip().casefold() in {"- none", "none"}:
            return {}
        match = CORRECTION_ENTRY.fullmatch(line.strip())
        if match is None:
            raise HandoffError(
                f"INTENT.md Corrections entry is not numbered: {line.strip()!r}; "
                "renumber entries as `- C1 <YYYY-MM-DD>: <ruling>` — a correction "
                "needs citable identity (#477). An INTENT approved before the "
                "numbered form may take the migrate-corrections renumbering: "
                "number `- <date>:` entries under ## Corrections as "
                "`- C<n> <date>: <ruling>` in file order; recovery gates accept "
                "the migrated form (#551)"
            )
        if match.group("id") in corrections:
            raise HandoffError(
                f"INTENT.md Corrections repeats {match.group('id')}; ids are "
                "append-only and never rewritten"
            )
        corrections[match.group("id")] = f"{match.group('date')}: {match.group('text')}"
    expected = [f"C{number}" for number in range(1, len(corrections) + 1)]
    if list(corrections) != expected:
        raise HandoffError("INTENT.md Corrections ids must be contiguous from 1")
    return corrections


def _success_criteria(intent: str) -> Dict[str, str]:
    items = _numbered_items(_section(intent, "Success criteria"), continuations=True)
    if not items:
        raise HandoffError("INTENT.md has no success criteria")
    expected = list(range(1, max(items) + 1))
    if sorted(items) != expected:
        raise HandoffError("INTENT.md success criteria must be contiguous from 1")
    # Issue #392: a review can quote a criterion without the markers of its sub-bullet lines.
    bare = _numbered_items(
        _section(_common.without_sub_bullet_markers(intent), "Success criteria"), continuations=True
    )
    return {f"SC{number}": _common.Criterion(text, bare[number]) for number, text in items.items()}


def _split_top_level_commas(value: str) -> List[str]:
    """Split on commas outside parentheses, brackets, and simple quoted strings."""

    parts: List[str] = []
    start = 0
    depth_paren = 0
    depth_bracket = 0
    quote: Optional[str] = None
    index = 0
    while index < len(value):
        character = value[index]
        if quote is not None:
            if character == quote:
                quote = None
            index += 1
            continue
        if character in {"'", '"'}:
            quote = character
            index += 1
            continue
        if character == "(":
            depth_paren += 1
        elif character == ")":
            depth_paren = max(0, depth_paren - 1)
        elif character == "[":
            depth_bracket += 1
        elif character == "]":
            depth_bracket = max(0, depth_bracket - 1)
        elif character == "," and depth_paren == 0 and depth_bracket == 0:
            parts.append(value[start:index])
            start = index + 1
        index += 1
    parts.append(value[start:])
    return parts


def _surfaces(text: str, label: str) -> List[str]:
    """Human-facing surfaces one milestone delivers; empty when `none`."""

    matches = re.findall(
        r"(?m)^Surfaces:\s*([^#]*?)(?:\s+#.*)?$", _strip_comments(text)
    )
    if not matches:
        raise HandoffError(f"{label} is missing Surfaces")
    if len(matches) != 1:
        raise HandoffError(f"{label} repeats Surfaces")
    value = _unquoted(matches[0])
    if value.casefold() == "none":
        return []
    _non_placeholder(value, f"{label} Surfaces")
    named: List[str] = []
    seen = set()
    for item in _split_top_level_commas(value):
        if not item.strip():
            continue
        surface = _unquoted(item)
        if surface.casefold() == "none":
            raise HandoffError(f"{label} Surfaces includes reserved value {surface}")
        _non_placeholder(surface, f"{label} Surfaces")
        key = surface.casefold()
        if key in seen:
            raise HandoffError(f"{label} Surfaces repeats {surface}")
        seen.add(key)
        named.append(surface)
    if not named:
        raise HandoffError(f"{label} Surfaces names no surface and is not none")
    return named


def _surface_keys(surfaces: Sequence[str]) -> List[str]:
    return sorted(surface.casefold() for surface in surfaces)


def _roadmap_surfaces(root: Path, milestone: str) -> Optional[List[str]]:
    """Surfaces the program roadmap declares for one milestone, when it has an entry."""

    # The program roadmap always lives at `.project/`; a lookahead track reads
    # program inputs from there, not from its own root.
    relative = f"{DEFAULT_PROJECT_DIR}/ROADMAP.md"
    if not (root / relative).is_file():
        return None
    matches = [
        block
        for _entry, slug, block, _raw in _milestone_blocks(_read(root, relative))
        if slug == milestone
    ]
    if not matches:
        raise HandoffError(f"ROADMAP.md is missing milestone slug {milestone}")
    if len(matches) > 1:
        raise HandoffError(f"ROADMAP.md repeats milestone slug {milestone}")
    return _surfaces(matches[0], f"ROADMAP.md {milestone}")


def _criterion_ids(value: str, label: str) -> List[str]:
    ids = [item.strip().strip("`") for item in value.split(",") if item.strip()]
    if not ids or any(not CRITERION_LOCATOR_PATTERN.fullmatch(item) for item in ids):
        raise HandoffError(f"{label} Criteria must name success criteria: {value}")
    if len(ids) != len(set(ids)):
        raise HandoffError(f"{label} Criteria repeats an id")
    return ids


def _surface_contract(
    plan: str, surfaces: Sequence[str]
) -> Dict[str, Tuple[str, List[str]]]:
    """Map each declared surface to the task that delivers it and its criteria."""

    if len(SURFACE_CONTRACT_HEADING.findall(plan)) > 1:
        raise HandoffError("PLAN.md repeats ## Surface contract")
    body = _strip_comments(_section(plan, "Surface contract"))
    headings = list(SURFACE_HEADING.finditer(body))
    if not surfaces:
        names = ", ".join(heading.group("surface") for heading in headings)
        if names:
            raise HandoffError(
                f"Surface contract names {names}, but INTENT.md declares no surfaces"
            )
        raise HandoffError(
            "PLAN.md has ## Surface contract but INTENT.md declares no surfaces"
        )
    blocks: Dict[str, Tuple[str, str]] = {}
    for heading in headings:
        heading_surface = heading.group("surface")
        key = heading_surface.casefold()
        if key in blocks:
            raise HandoffError(
                f"Surface contract repeats the {heading_surface} surface"
            )
        blocks[key] = (
            heading.group("task"),
            _heading_block(body, heading),
        )
    owners: Dict[str, Tuple[str, List[str]]] = {}
    surface_by_criterion: Dict[str, str] = {}
    for surface in surfaces:
        key = surface.casefold()
        if key not in blocks:
            raise HandoffError(f"Surface contract is missing the {surface} surface")
        task_id, block = blocks.pop(key)
        label = f"{surface} surface"
        for field in ("Entry", "States"):
            # Read the whole line: `#` is legal inside a route or a command.
            values = re.findall(rf"(?m)^{re.escape(field)}:\s*(.*)$", block)
            if len(values) > 1:
                raise HandoffError(f"{label} repeats {field}")
            if not values:
                raise HandoffError(f"missing {field}:")
            _surface_value(values[0], f"{label} {field}")
        walkthrough = _numbered_items(
            _roadmap_segment(block, "Walkthrough:", None, label)
        )
        if not walkthrough:
            raise HandoffError(f"{label} Walkthrough has no steps")
        for number, step in walkthrough.items():
            _surface_value(step, f"{label} Walkthrough step {number}")
        if len(re.findall(r"(?m)^Criteria:", block)) > 1:
            raise HandoffError(f"{label} repeats Criteria")
        criteria = _criterion_ids(_roadmap_field(block, "Criteria", label), label)
        for criterion in criteria:
            previous_surface = surface_by_criterion.get(criterion)
            if previous_surface is not None:
                raise HandoffError(
                    f"Surface contract {criterion} is shared by surfaces "
                    f"{previous_surface} and {surface}"
                )
            surface_by_criterion[criterion] = surface
        owners[surface] = (task_id, criteria)
    if blocks:
        raise HandoffError(
            "Surface contract names undeclared surfaces: "
            + ", ".join(sorted(blocks))
        )
    return owners


def _coverage_rows(plan: str) -> List[Tuple[str, str, str]]:
    body = _section(plan, "Intent coverage")
    rows: List[Tuple[str, str, str]] = []
    seen = set()
    for line in _strip_comments(body).splitlines():
        match = COVERAGE_ROW_PATTERN.match(line.strip())
        if not match:
            continue
        row = (
            match.group("criterion"),
            match.group("task"),
            match.group("acceptance"),
        )
        if row in seen:
            raise HandoffError(
                f"Intent coverage repeats {row[0]} {row[1]} {row[2]}"
            )
        seen.add(row)
        rows.append(row)
    if not rows:
        raise HandoffError("PLAN.md Intent coverage has no rows")
    return rows


def _probe_table(
    body: str, label: str, header: str, id_pattern: "re.Pattern[str]", width: int
) -> List[List[str]]:
    """Rows of one fixed-width probe table; the last cell keeps any `|` it holds."""

    rows: List[List[str]] = []
    for line in _strip_comments(body).splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            # A row that lost its leading pipe would otherwise vanish silently.
            if "|" in stripped and id_pattern.fullmatch(_unquoted(stripped.split("|", 1)[0])):
                raise HandoffError(f"{label} row must start with |: {stripped}")
            continue
        cells = [_unquoted(cell) for cell in stripped.strip("|").split("|")]
        first = cells[0] if cells else ""
        if first.casefold() == header.casefold() or all(
            TABLE_SEPARATOR_PATTERN.fullmatch(cell) for cell in cells if cell
        ):
            continue
        if not id_pattern.fullmatch(first):
            raise HandoffError(f"{label} has an invalid row: {stripped}")
        if len(cells) < width:
            raise HandoffError(f"{label} {first} needs {width} cells")
        rows.append(cells[: width - 1] + ["|".join(cells[width - 1 :]).strip()])
    ids = [row[0] for row in rows]
    repeated = sorted({value for value in ids if ids.count(value) > 1})
    if repeated:
        raise HandoffError(f"{label} repeats " + ", ".join(repeated))
    # id_pattern fixes a one-letter prefix, so the ids sort by their number.
    expected = [f"{ids[0][0]}{number}" for number in range(1, len(ids) + 1)] if ids else []
    if sorted(ids, key=lambda value: int(value[1:])) != expected:
        raise HandoffError(f"{label} ids must be contiguous from 1")
    return rows


def _probe_section(text: str, heading: str, label: str) -> Optional[str]:
    """Body of one exact `## <heading>` section; a near-miss heading is an error.

    The probe gates key on this heading, so a misspelled or re-levelled one
    must fail loudly instead of reading as an intent written before the probe.
    """

    live = _strip_comments(text)
    exact = re.findall(rf"(?m)^## {re.escape(heading)}[ \t]*$", live)
    near = [
        line.strip()
        for line in re.findall(rf"(?im)^[ \t]*#{{1,6}}[ \t]*{re.escape(heading)}\b.*$", live)
        if not re.fullmatch(rf"## {re.escape(heading)}", line.strip())
    ]
    if near:
        raise HandoffError(f"{label} heading {near[0]!r} must be exactly '## {heading}'")
    if len(exact) > 1:
        raise HandoffError(f"{label} repeats ## {heading}")
    if not exact:
        return None
    return _common.section_body(live, heading)


def _criterion_disposition(
    value: str, criteria: Dict[str, str], label: str
) -> Optional[str]:
    match = CRITERION_DISPOSITION_PATTERN.fullmatch(" ".join(value.split()))
    if match is None:
        return None
    target = match.group(1)
    if target not in criteria:
        raise HandoffError(f"{label} names unknown {target}")
    return target


def edge_coverage(
    intent: str, criteria: Dict[str, str]
) -> Optional[Dict[str, Dict[str, str]]]:
    """INTENT.md `## Edge coverage`, or None for an intent written before the probe.

    Each row rules on one applicable edge of one success criterion:
    `criterion SCn` (the edge is stated in a success criterion), `held-out`
    (a named test must pin the ruling in Detail), or `dismissed` (Detail says
    why it does not apply). Every criterion appears at least once, so a
    skipped walk is visible rather than silent.
    """

    label = "INTENT.md Edge coverage"
    body = _probe_section(intent, "Edge coverage", label)
    if body is None:
        return None
    edges: Dict[str, Dict[str, str]] = {}
    seen: Set[Tuple[str, str, str, str]] = set()
    categories: Dict[str, Set[str]] = {}
    for edge_id, criterion, category, disposition, detail in _probe_table(
        body, label, "Edge", EDGE_ID_PATTERN, 5
    ):
        row_label = f"{label} {edge_id}"
        if criterion not in criteria:
            raise HandoffError(f"{row_label} names unknown criterion {criterion or 'none'}")
        category = category.casefold()
        if category not in EDGE_CATEGORIES + ("none",):
            raise HandoffError(f"{row_label} has unknown category {category or 'none'}")
        disposition = " ".join(disposition.split())
        key = (criterion, category, disposition, _normalize_ws(detail))
        if key in seen:
            raise HandoffError(f"{row_label} repeats an earlier row")
        seen.add(key)
        categories.setdefault(criterion, set()).add(category)
        target = _criterion_disposition(disposition, criteria, row_label)
        if target is None and disposition not in {"held-out", "dismissed"}:
            raise HandoffError(
                f"{row_label} disposition must be criterion SCn, held-out, or dismissed"
            )
        if category == "none" and disposition != "dismissed":
            raise HandoffError(f"{row_label} category none must be dismissed")
        if target is None:
            detail = _non_placeholder(detail, f"{row_label} Detail")
        elif detail:
            _reject_placeholder(detail, f"{row_label} Detail")
        edges[edge_id] = {
            "criterion": criterion,
            "category": category,
            "disposition": "criterion" if target else disposition,
            "target": target or "",
            "detail": detail,
        }
    if not edges:
        raise HandoffError(f"{label} has no rows")
    for criterion, raised in categories.items():
        if "none" in raised and len(raised) > 1:
            raise HandoffError(f"{label} {criterion} mixes category none with edges")
    walked = {edge["criterion"] for edge in edges.values()}
    unwalked = [criterion for criterion in criteria if criterion not in walked]
    if unwalked:
        raise HandoffError(f"{label} does not walk " + ", ".join(unwalked))
    return edges


def prohibitions(
    intent: str, criteria: Dict[str, str]
) -> Optional[Dict[str, Dict[str, str]]]:
    """INTENT.md `## Prohibitions`, or None for an intent written before the probe.

    Each row names what one criterion must never silently become:
    `criterion SCn` (stated as a checkable success criterion), `judgment`
    (the final reviewer judges it; Detail says what to look for), or
    `dismissed`. Criterion `all` is allowed only for a dismissed row, so work
    no person touches needs one row instead of one per criterion.
    """

    label = "INTENT.md Prohibitions"
    body = _probe_section(intent, "Prohibitions", label)
    if body is None:
        return None
    rows: Dict[str, Dict[str, str]] = {}
    for prohibition_id, criterion, must_not, disposition, detail in _probe_table(
        body, label, "Prohibition", PROHIBITION_ID_PATTERN, 5
    ):
        row_label = f"{label} {prohibition_id}"
        disposition = " ".join(disposition.split())
        if criterion.casefold() == "all":
            if disposition != "dismissed":
                raise HandoffError(f"{row_label} criterion all must be dismissed")
            criterion = "all"
        elif criterion not in criteria:
            raise HandoffError(f"{row_label} names unknown criterion {criterion or 'none'}")
        target = _criterion_disposition(disposition, criteria, row_label)
        if target is None and disposition not in {"judgment", "dismissed"}:
            raise HandoffError(
                f"{row_label} disposition must be criterion SCn, judgment, or dismissed"
            )
        if disposition != "dismissed":
            must_not = _non_placeholder(must_not, f"{row_label} Must not")
        elif must_not:
            _reject_placeholder(must_not, f"{row_label} Must not")
        if target is None:
            detail = _non_placeholder(detail, f"{row_label} Detail")
        elif detail:
            _reject_placeholder(detail, f"{row_label} Detail")
        rows[prohibition_id] = {
            "criterion": criterion,
            "must_not": must_not,
            "disposition": "criterion" if target else disposition,
            "target": target or "",
            "detail": detail,
        }
    if not rows:
        raise HandoffError(f"{label} has no rows")
    walked = {row["criterion"] for row in rows.values()}
    if "all" in walked:
        # `all` records that no person is affected at all, so it stands alone.
        if len(rows) != 1 or next(iter(rows.values()))["must_not"].casefold() != "none":
            raise HandoffError(f"{label} criterion all must be the only row, with Must not none")
        return rows
    unwalked = [criterion for criterion in criteria if criterion not in walked]
    if unwalked:
        raise HandoffError(f"{label} does not walk " + ", ".join(unwalked))
    return rows


def evidence_tags(intent: str, criteria: Dict[str, str]) -> Dict[str, List[str]]:
    """Per criterion, the held-out edges and judgment prohibitions a `met` verdict must cite."""

    tags: Dict[str, List[str]] = {}
    for edge_id, edge in (edge_coverage(intent, criteria) or {}).items():
        if edge["disposition"] == "held-out":
            tags.setdefault(edge["criterion"], []).append(edge_id)
    for prohibition_id, row in (prohibitions(intent, criteria) or {}).items():
        if row["disposition"] == "judgment":
            tags.setdefault(row["criterion"], []).append(prohibition_id)
    return tags


def _cites(text: str, tag: str) -> bool:
    """A citation of an E#/N# id as a word, not inside a path, name, or longer id."""

    return re.search(rf"(?<![A-Za-z0-9_./\\-]){re.escape(tag)}(?![A-Za-z0-9_])", text) is not None


def _held_out_checks(plan: str) -> Dict[str, Tuple[str, str]]:
    body = _common.section_body(plan, "Held-out checks")
    if body is None:
        return {}
    label = "PLAN.md Held-out checks"
    checks: Dict[str, Tuple[str, str]] = {}
    for line in _strip_comments(body).splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if cells[0].casefold() == "edge" or all(
            TABLE_SEPARATOR_PATTERN.fullmatch(cell) for cell in cells if cell
        ):
            continue
        if len(cells) != 3 or not EDGE_ID_PATTERN.fullmatch(cells[0]):
            raise HandoffError(f"{label} has an invalid row: {stripped}")
        edge_id, task_id, test = (_unquoted(cell) for cell in cells)
        if edge_id in checks:
            raise HandoffError(f"{label} repeats {edge_id}")
        # A pytest-style node id (`tests/x.py::test_y`) names its file before `::`.
        test = _canonical_repo_path(test.split("::", 1)[0], f"{label} {edge_id} Test")
        checks[edge_id] = (task_id, test)
    return checks


def _verify_without_comments(task_text: str) -> str:
    body = _section(task_text, "Verify")
    block = VERIFY_BLOCK_PATTERN.search(body)
    if block is None:
        return ""
    return _normalize_ws(re.sub(r"(?m)(?:^|\s)#.*$", "", block.group("block")))


def _validate_held_out_checks(
    plan: str,
    edges: Optional[Dict[str, Dict[str, str]]],
    tasks: Dict[str, str],
) -> Dict[str, str]:
    """Each held-out edge maps to one task whose Verify runs the named test."""

    held_out = sorted(
        (edge_id for edge_id, edge in (edges or {}).items() if edge["disposition"] == "held-out"),
        key=lambda value: int(value[1:]),
    )
    checks = _held_out_checks(plan)
    label = "PLAN.md Held-out checks"
    missing = [edge_id for edge_id in held_out if edge_id not in checks]
    if missing:
        raise HandoffError(f"{label} omits held-out " + ", ".join(missing))
    extra = sorted(set(checks) - set(held_out), key=lambda value: int(value[1:]))
    if extra:
        raise HandoffError(f"{label} names edges that are not held-out: " + ", ".join(extra))
    for edge_id in held_out:
        task_id, test = checks[edge_id]
        if task_id not in tasks:
            raise HandoffError(f"{label} {edge_id} names unknown {task_id}")
        text = tasks[task_id]
        criterion = (edges or {})[edge_id]["criterion"]
        if criterion not in _owned_criteria(text, task_id):
            raise HandoffError(
                f"{label} {edge_id} belongs to {criterion}, which {task_id} does not own"
            )
        files = [_posix_path(path) for path in _frontmatter_files(text)]
        if test not in files:
            raise HandoffError(f"{label} {edge_id} test {test} is not listed in {task_id} files")
        if any(other != test and other.startswith(test + "/") for other in files):
            raise HandoffError(f"{label} {edge_id} test {test} names a directory, not a test file")
        if not _verify_mentions_a_file(_verify_without_comments(text), [test]):
            raise HandoffError(f"{task_id} Verify must run held-out test {test} for {edge_id}")
        acceptance = " ".join(_acceptance_items(text, task_id).values())
        if not _cites(acceptance, edge_id):
            raise HandoffError(f"{task_id} Acceptance criteria must state held-out {edge_id}")
    return {edge_id: checks[edge_id][0] for edge_id in held_out}


def validate_intent_probes(root: Path, project_dir: str = DEFAULT_PROJECT_DIR) -> None:
    """Probe-table check for leaving define; a no-op without INTENT.md or its tables."""

    path = root / _intent_path(project_dir)
    if not path.is_file():
        return
    intent = _read(root, _intent_path(project_dir))
    live = _strip_comments(intent)
    if not re.search(r"(?im)^[ \t]*#{1,6}[ \t]*(edge coverage|prohibitions)\b", live):
        return
    criteria = _success_criteria(intent)
    edge_coverage(intent, criteria)
    prohibitions(intent, criteria)


def validate_intent(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR
) -> Dict[str, object]:
    """Check INTENT.md success criteria and its spec-reach probe tables before approval."""

    intent = _read(root, _intent_path(project_dir))
    criteria = _success_criteria(intent)
    _surfaces(intent, "INTENT.md")
    _corrections(intent)
    edges = edge_coverage(intent, criteria)
    rows = prohibitions(intent, criteria)
    return {
        "phase": "define",
        "criteria": sorted(criteria, key=lambda value: int(value[2:])),
        "edge_coverage": "absent" if edges is None else len(edges),
        "held_out": sorted(
            (edge_id for edge_id, edge in (edges or {}).items() if edge["disposition"] == "held-out"),
            key=lambda value: int(value[1:]),
        ),
        "prohibitions": "absent" if rows is None else len(rows),
        "judgment": sorted(
            (row_id for row_id, row in (rows or {}).items() if row["disposition"] == "judgment"),
            key=lambda value: int(value[1:]),
        ),
    }


def _task_texts(root: Path, project_dir: str) -> Dict[str, str]:
    tasks_dir = root / project_dir / "tasks"
    if not tasks_dir.is_dir():
        raise HandoffError(f"missing {project_dir}/tasks")
    tasks: Dict[str, str] = {}
    for path in sorted(tasks_dir.iterdir()):
        if _common.is_ignored_junk(path):
            continue
        named = TASK_FILE_NAME.fullmatch(path.name)
        if named is None or not path.is_file() or path.is_symlink():
            raise HandoffError(f"non-canonical task artifact: {path.name}")
        text = path.read_text(encoding="utf-8")
        task_id = _strict_frontmatter(text, path.name).get("id")
        if not isinstance(task_id, str) or not re.fullmatch(r"T\d{3}", task_id):
            raise HandoffError(f"{path.name} is missing an id")
        if named.group("id") != task_id:
            raise HandoffError(f"{path.name} does not match task id {task_id}")
        if task_id in tasks:
            raise HandoffError(f"duplicate task id {task_id}")
        tasks[task_id] = text
    if not tasks:
        raise HandoffError(f"no task files in {project_dir}/tasks")
    return tasks


def _owned_criteria(task_text: str, task_id: str) -> List[str]:
    body = _section(task_text, "Intent coverage")
    owned: List[str] = []
    saw_none = False
    for line in _strip_comments(body).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = OWNED_CRITERION_PATTERN.fullmatch(stripped)
        if not match:
            raise HandoffError(f"{task_id} Intent coverage has an invalid line")
        value = match.group(1)
        if value == "None":
            saw_none = True
            continue
        owned.append(value)
    if saw_none and owned:
        raise HandoffError(f"{task_id} Intent coverage mixes None with SCs")
    if saw_none:
        return []
    if not owned:
        raise HandoffError(f"{task_id} Intent coverage is empty")
    if len(owned) != len(set(owned)):
        raise HandoffError(f"{task_id} repeats an owned criterion")
    return owned


def _acceptance_ids(task_text: str, task_id: str) -> Set[str]:
    items = _numbered_items(_section(task_text, "Acceptance criteria"))
    if not items:
        raise HandoffError(f"{task_id} has no acceptance criteria")
    return {f"AC{number}" for number in items}


def _has_verify(task_text: str) -> bool:
    body = _section(task_text, "Verify")
    block = VERIFY_BLOCK_PATTERN.search(body)
    return bool(block and block.group("block").strip())


def _normalize_ws(value: str) -> str:
    return " ".join(value.split())


def task_review_observation(item: str, task_text: str) -> str:
    """Separate a quoted acceptance criterion from its observed evidence."""
    item = _normalize_ws(item)
    section = _common.section_body(task_text, "Acceptance criteria")
    if section is not None:
        # Issue #374: frozen landed bytes may repeat a criterion number. Only the
        # criterion text matters here, so each repeated entry is still split
        # from its evidence and the evidence gets the same checks.
        criteria = [criterion for _number, criterion in _numbered_entries(section, continuations=True)]
        quoted = _common.quoted_criterion(item, criteria)
        if quoted is not None:
            return item[quoted[1] + len(" — ") :]
    # Issue #392: a quote can leave out the `- ` markers of the criterion's
    # sub-bullet lines, so read the criteria again without them.
    bare = _common.without_sub_bullet_markers(task_text)
    return item if bare == task_text else task_review_observation(item, bare)



def _verify_command(task_text: str) -> str:
    body = _section(task_text, "Verify")
    block = VERIFY_BLOCK_PATTERN.search(body)
    if block is None:
        return ""
    return _normalize_ws(block.group("block"))


def _frontmatter_files(task_text: str) -> List[str]:
    values = _strict_frontmatter(task_text, "task")
    raw = values.get("files")
    if raw is None:
        raise HandoffError("task is missing files")
    files = raw if isinstance(raw, list) else [raw]
    return [_canonical_repo_path(str(path), "task files") for path in files]


def _posix_path(value: str) -> str:
    stripped = value.strip().strip("/")
    if not stripped:
        return ""
    return str(PurePosixPath(stripped))


def _verify_mentions_a_file(command: str, files: Sequence[str]) -> bool:
    tokens: List[str] = []
    for raw in command.split():
        for piece in VERIFY_PATH_SPLIT.split(raw.strip("\"'")):
            normalized = _posix_path(piece)
            if normalized and normalized != ".":
                tokens.append(normalized)
    for path in files:
        needle = _posix_path(path)
        if not needle or needle == ".":
            continue
        for token in tokens:
            if token == needle or token.startswith(needle + "/"):
                return True
    return False


def _acceptance_items(task_text: str, task_id: str) -> Dict[int, str]:
    items = _numbered_items(_section(task_text, "Acceptance criteria"))
    if not items:
        raise HandoffError(f"{task_id} has no acceptance criteria")
    return items


def _task_wave(task_text: str, task_id: str) -> int:
    value = _task_scalar(task_text, task_id, "wave")
    if not value.isdigit() or int(value) < 1:
        raise HandoffError(f"{task_id} is missing a wave")
    return int(value)


def _task_scalar(task_text: str, task_id: str, field: str) -> str:
    value = _strict_frontmatter(task_text, task_id).get(field)
    if value is None:
        raise HandoffError(f"{task_id} is missing {field}")
    if not isinstance(value, str):
        raise HandoffError(f"{task_id} {field} must be a scalar")
    return value


def _inline_ids(value: str, prefix: str, label: str) -> List[str]:
    cleaned = value.strip().strip("`")
    if cleaned in {"", "—", "-", "[]"} or cleaned.casefold() == "none":
        return []
    inline = INLINE_LIST_PATTERN.fullmatch(cleaned)
    if inline:
        cleaned = inline.group("body")
    values = [item.strip().strip("`\"'") for item in cleaned.split(",")]
    digits = r"\d{3,}" if prefix == "M" else r"\d{3}"
    pattern = re.compile(re.escape(prefix) + digits)
    if not values or any(not pattern.fullmatch(item) for item in values):
        raise HandoffError(f"{label} has an invalid id list: {value}")
    if len(values) != len(set(values)):
        raise HandoffError(f"{label} repeats an id")
    return values


def _task_deps(task_text: str, task_id: str) -> List[str]:
    value = _strict_frontmatter(task_text, task_id).get("deps")
    if value is None:
        raise HandoffError(f"{task_id} is missing deps")
    if isinstance(value, list):
        rendered = ",".join(str(item) for item in value)
    else:
        rendered = str(value)
    return _inline_ids(rendered, "T", f"{task_id} deps")


def _dependency_reachable(graph: Dict[str, List[str]], start: str, target: str) -> bool:
    seen: Set[str] = set()
    pending = list(graph[start])
    while pending:
        task_id = pending.pop()
        if task_id in seen:
            continue
        if task_id == target:
            return True
        seen.add(task_id)
        pending.extend(graph[task_id])
    return False


def _canonical_repo_path(value: str, label: str) -> str:
    cleaned = value.strip().strip("`\"'")
    path = PurePosixPath(cleaned)
    if (
        not cleaned
        or cleaned == "."
        or "\\" in cleaned
        or path.is_absolute()
        or ".." in path.parts
        or path.as_posix() != cleaned
    ):
        raise HandoffError(f"{label} has an unsafe or non-canonical path: {value}")
    return cleaned


def _plan_files(value: str, task_id: str) -> List[str]:
    cleaned = value.strip().strip("`")
    files = [
        item.strip().strip("`\"'")
        for item in re.split(r"\s*(?:,|<br\s*/?>)\s*", cleaned)
        if item.strip()
    ]
    if not files or any("<" in item or ">" in item for item in files):
        raise HandoffError(f"PLAN.md {task_id} has an invalid Files cell")
    files = [
        _canonical_repo_path(item, f"PLAN.md {task_id} Files") for item in files
    ]
    if len(files) != len(set(files)):
        raise HandoffError(f"PLAN.md {task_id} repeats a file")
    return files


def _plan_waves(plan: str) -> Tuple[Dict[int, str], List[int]]:
    headings = list(PLAN_WAVE_HEADING.finditer(plan))
    if not headings:
        raise HandoffError("PLAN.md has no waves")
    waves = [int(heading.group("wave")) for heading in headings]
    if waves != list(range(1, len(waves) + 1)):
        raise HandoffError("PLAN.md wave numbers must be unique, ordered, and contiguous")

    depths: Dict[int, str] = {}
    for index, heading in enumerate(headings):
        wave = int(heading.group("wave"))
        end = headings[index + 1].start() if index + 1 < len(headings) else len(plan)
        block = plan[heading.end() : end]
        goal = re.search(r"(?m)^Goal:\s*(.+)$", block)
        depth = re.search(r"(?m)^Review depth:\s*(\S+)", block)
        if not goal:
            raise HandoffError(f"PLAN.md Wave {wave} is missing Goal")
        _non_placeholder(goal.group(1), f"PLAN.md Wave {wave} Goal")
        if not depth or depth.group(1) not in {"full", "deep", "verify-only"}:
            raise HandoffError(f"PLAN.md Wave {wave} has an invalid Review depth")
        if wave == 1 and depth.group(1) == "verify-only":
            raise HandoffError("PLAN.md Wave 1 Review depth must be full or deep")
        depths[wave] = depth.group(1)
    return depths, waves


def _require_task_title(task_id: str, text: str, *, initial: bool) -> None:
    """Refuse a title that the landing would make permanent (#603).

    A running build refuses only an unfilled title, the same as completion does.
    """
    title = _task_scalar(text, task_id, "title")
    if initial or PLACEHOLDER_PATTERN.fullmatch(title.strip().strip("`")):
        _reject_placeholder(title, f"{task_id} title")


def _require_task_structure(task_id: str, text: str, *, initial: bool) -> None:
    expected = {
        "status": "pending",
        "agent": "null",
        "base": "null",
        "worktree": "null",
        "task_branch": "null",
    }
    for field, value in expected.items():
        actual = _task_scalar(text, task_id, field)
        if initial and actual != value:
            raise HandoffError(f"{task_id} {field} must initially be {value}")
    for heading in ("Context", "Approach", "Interface contract", "Log"):
        body = _strip_comments(_section(text, heading)).strip()
        if not body:
            raise HandoffError(f"{task_id} {heading} is empty or still a placeholder")
        # Log is append-only narrative; editing landed tasks breaks their landing proof.
        # Key formats in that narrative may legitimately contain <name> notation.
        if heading != "Log":
            _reject_placeholder(body, f"{task_id} {heading}")


def _validate_task_graph(
    wave_depths: Dict[int, str], tasks: Dict[str, str], *, initial: bool
) -> Dict[str, Set[str]]:
    task_ids = list(tasks)
    expected = [f"T{number:03d}" for number in range(1, len(task_ids) + 1)]
    if task_ids != expected:
        raise HandoffError("task ids must be unique, ordered, and contiguous")

    graph: Dict[str, List[str]] = {}
    task_waves: Dict[str, int] = {}
    task_files: Dict[str, List[str]] = {}
    # `repo:` names the member a task changes; absent means the coordinator.
    task_repos: Dict[str, str] = {}
    for task_id, text in tasks.items():
        task_repos[task_id] = str(_strict_frontmatter(text, task_id).get("repo") or "")
        # Patch mode reopens planning beside landed tasks; only new tasks start clean.
        status = _task_scalar(text, task_id, "status")
        settled = status in ("done", "withdrawn")
        _require_task_structure(task_id, text, initial=initial and not settled)
        if not settled:
            _require_task_title(task_id, text, initial=initial)
        if status == "withdrawn" and not _common.withdrawn_citations(text):
            raise HandoffError(
                f"{task_id} is withdrawn without an owner citation; append a "
                "`- Withdrawn — <YYYY-MM-DD>: <owner ruling verbatim>` Log entry"
            )
        wave = _task_wave(text, task_id)
        deps = _task_deps(text, task_id)
        files = _frontmatter_files(text)
        if wave not in wave_depths:
            raise HandoffError(f"{task_id} names unknown Wave {wave}")
        graph[task_id] = deps
        task_waves[task_id] = wave
        task_files[task_id] = files
        for dependency in deps:
            if dependency not in tasks:
                raise HandoffError(f"{task_id} names unknown dependency {dependency}")
            if _task_wave(tasks[dependency], dependency) > wave:
                raise HandoffError(f"{task_id} depends on later-wave {dependency}")
            if (
                _task_scalar(tasks[dependency], dependency, "status") == "withdrawn"
                and status not in ("done", "withdrawn")
            ):
                raise HandoffError(
                    f"{task_id} depends on withdrawn {dependency}; "
                    "re-point the dependency or withdraw this task too"
                )

    # `supersedes` retires the regression Verify of an earlier task: the same overlap rule selects both.
    for task_id, text in tasks.items():
        superseded = _strict_frontmatter(text, task_id).get("supersedes", [])
        if (
            not isinstance(superseded, list)
            or any(not re.fullmatch(r"T\d{3}", item) for item in superseded)
            or len(superseded) != len(set(superseded))
        ):
            raise HandoffError(f"{task_id} supersedes must be a list of different task ids, for example [T001]")
        for earlier in superseded:
            if earlier not in tasks:
                raise HandoffError(f"{task_id} supersedes unknown task {earlier}")
            if task_waves[earlier] >= task_waves[task_id]:
                raise HandoffError(f"{task_id} supersedes {earlier}, which is not in an earlier wave")
            if task_repos[earlier] != task_repos[task_id]:
                raise HandoffError(f"{task_id} supersedes {earlier}, which is in another repo")
            if not _common.overlapping_paths(task_files[earlier], task_files[task_id]):
                raise HandoffError(f"{task_id} supersedes {earlier}, which shares no declared file with it")

    for index, left in enumerate(task_ids):
        for right in task_ids[index + 1 :]:
            if task_waves[left] != task_waves[right] or task_repos[left] != task_repos[right]:
                continue
            overlap = _common.overlapping_paths(task_files[left], task_files[right])
            if overlap:
                if (
                    _task_scalar(tasks[left], left, "status") == "done"
                    and _task_scalar(tasks[right], right, "status") == "done"
                ):
                    continue
                # Dependency-ordered tasks serialize safely; only unordered
                # same-wave overlap races on a shared file.
                if _dependency_reachable(graph, left, right) or _dependency_reachable(
                    graph, right, left
                ):
                    continue
                raise HandoffError(
                    f"same-wave file overlap between {left} and {right}: {', '.join(overlap)}"
                )

    visiting: Set[str] = set()
    visited: Set[str] = set()
    dependency_files: Dict[str, Set[str]] = {}
    dependency_pairs: Dict[str, Set[Tuple[str, str]]] = {}

    def visit(task_id: str) -> None:
        if task_id in visiting:
            raise HandoffError(f"dependency cycle includes {task_id}")
        if task_id in visited:
            return
        visiting.add(task_id)
        dependency_pairs[task_id] = set()
        for dependency in graph[task_id]:
            visit(dependency)
            dependency_pairs[task_id].update((task_repos[dependency], name) for name in task_files[dependency])
            dependency_pairs[task_id].update(dependency_pairs[dependency])
        # A dependency's files are supplied only within the same repo.
        dependency_files[task_id] = {
            name for repo, name in dependency_pairs[task_id] if repo == task_repos[task_id]
        }
        visiting.remove(task_id)
        visited.add(task_id)

    for task_id in graph:
        visit(task_id)
    return dependency_files


def plan_brief_inputs(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR, *, initial: bool = True
) -> Tuple[Dict[str, str], Dict[str, Set[str]]]:
    """Validate the plan graph, requiring clean unlanded tasks only at approval."""
    tasks = _task_texts(root, project_dir)
    wave_depths, _ = _plan_waves(_read(root, f"{project_dir}/plan/PLAN.md"))
    return tasks, _validate_task_graph(wave_depths, tasks, initial=initial)


def _intent_path(project_dir: str) -> str:
    return f"{project_dir}/intent/INTENT.md"


def _owned_by_wave(
    tasks: Dict[str, str], assigned: Dict[str, Set[str]], wave: int
) -> List[str]:
    owned: Set[str] = set()
    for task_id, text in tasks.items():
        # A withdrawn tombstone owns no criteria to review (#483).
        if _task_wave(text, task_id) == wave and (
            _strict_frontmatter(text, task_id).get("status") != "withdrawn"
        ):
            owned.update(assigned[task_id])
    return sorted(owned, key=lambda name: int(name[2:]))


def _named_field(block: str, field: str, label: str) -> str:
    match = re.search(rf"(?m)^- \*\*{re.escape(field)}\*\*:\s*(.+)$", block)
    if not match:
        raise HandoffError(f"{label} is missing {field}")
    return _non_placeholder(match.group(1), f"{label} {field}")


def validate_decide(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR
) -> Dict[str, object]:
    """Validate the structural synthesis contract without judging decisions."""

    _require_state(root, "decide", "active", project_dir)
    return validate_decide_artifacts(root, project_dir)


def validate_decide_artifacts(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR
) -> Dict[str, object]:
    """Check synthesis contents independently of the caller's state edge."""
    program_scope = (
        project_dir == DEFAULT_PROJECT_DIR
        and (root / project_dir / "CHARTER.md").is_file()
        and not (root / project_dir / "ROADMAP.md").exists()
    )
    relative = (
        f"{project_dir}/SYNTHESIS.md"
        if program_scope
        else f"{project_dir}/research/SYNTHESIS.md"
    )
    text = _read(root, relative)
    for heading in ("Settled", "Decisions", "For the planner", "User rulings", "Still unknown"):
        _section(text, heading)

    decision_section = _strip_comments(_section(text, "Decisions"))
    headings = list(re.finditer(r"(?m)^### (.+?)\s*$", decision_section))
    decisions: List[str] = []
    if not headings and not re.search(r"(?m)^- None\s*$", decision_section):
        raise HandoffError("SYNTHESIS.md Decisions must contain decision blocks or - None")
    for index, heading in enumerate(headings):
        title = _non_placeholder(heading.group(1), "SYNTHESIS.md decision heading")
        end = headings[index + 1].start() if index + 1 < len(headings) else len(decision_section)
        block = decision_section[heading.end() : end]
        label = f"SYNTHESIS.md decision {title}"
        _named_field(block, "Decision", label)
        _named_field(block, "Runner-up", label)
        _named_field(block, "Evidence", label)
        confidence = _named_field(block, "Confidence", label).split("—", 1)[0].strip()
        if confidence not in {"high", "medium", "low"}:
            raise HandoffError(f"{label} Confidence is invalid")
        decisions.append(title)

    planner = _section(text, "For the planner")
    for field in ("Wave-1 blockers", "Walking skeleton", "Pitfalls → tasks"):
        _named_field(planner, field, "SYNTHESIS.md For the planner")
    # A backticked marker mention is text, not a placeholder (#548).
    if re.search(r"<[^>\n]+>", _common.strip_code_spans(_strip_comments(text))):
        raise HandoffError("SYNTHESIS.md still contains a placeholder")
    return {"phase": "decide", "synthesis": relative, "decisions": decisions}


def _roadmap_field(
    block: str,
    field: str,
    milestone: str,
    *,
    allow_null: bool = False,
    allow_none: bool = False,
) -> str:
    match = re.search(rf"(?m)^{re.escape(field)}:\s*([^#]*?)(?:\s+#.*)?$", block)
    if not match:
        raise HandoffError(f"{milestone} is missing {field}")
    value = match.group(1).strip().strip("`\"'")
    if allow_null and value == "null":
        return value
    if allow_none and value.casefold() == "none":
        return value
    return _non_placeholder(value, f"{milestone} {field}")


def _roadmap_segment(block: str, start: str, end: Optional[str], milestone: str) -> str:
    terminator = rf"(?=^{re.escape(end)}\s*$)" if end else r"\Z"
    match = re.search(
        rf"(?ms)^{re.escape(start)}\s*$\n(?P<body>.*?){terminator}", block
    )
    if not match:
        raise HandoffError(f"{milestone} is missing {start}")
    return match.group("body")


def _roadmap_bullets(body: str, label: str, *, allow_none: bool) -> List[str]:
    values = [
        line.strip()[2:].strip()
        for line in body.splitlines()
        if line.strip().startswith("- ")
    ]
    if not values:
        raise HandoffError(f"{label} has no entries")
    for value in values:
        if "<" in value or ">" in value or (not allow_none and value.casefold() == "none"):
            raise HandoffError(f"{label} has an empty or placeholder entry")
    return values


def _milestone_blocks(text: str) -> List[Tuple[str, str, str, str]]:
    section = _section(text, "Milestones")
    searchable = COMMENT_PATTERN.sub(
        lambda match: re.sub(r"[^\n]", " ", match.group(0)),
        section,
    )
    headings = list(MILESTONE_HEADING.finditer(searchable))
    if not headings:
        raise HandoffError("ROADMAP.md has no milestones")
    blocks = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(section)
        blocks.append(
            (
                heading.group("id"),
                _non_placeholder(heading.group("slug"), f"{heading.group('id')} slug"),
                section[heading.end() : end],
                section[heading.start() : end],
            )
        )
    return blocks


def _commit_file(root: Path, rev: str, relative: str) -> Optional[str]:
    result = subprocess.run(
        ["git", "show", f"{rev}:{relative}"],
        cwd=root,
        capture_output=True,
        encoding="utf-8", errors="replace",
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _head_file(root: Path, relative: str) -> Optional[str]:
    return _commit_file(root, "HEAD", relative)


def validate_charter_correction(
    root: Path,
    project_dir: str = DEFAULT_PROJECT_DIR,
    *,
    base_rev: Optional[str] = None,
) -> Dict[str, object]:
    """Verify any change to committed CHARTER.md is append-only under ## Corrections."""
    del project_dir  # CHARTER.md is program-level at .project/CHARTER.md.
    relative = f"{DEFAULT_PROJECT_DIR}/CHARTER.md"
    if base_rev is None:
        project = root / DEFAULT_PROJECT_DIR
        if (project / "ROADMAP.md").exists() and not (project / "STATE.md").is_file():
            raise HandoffError("program charter correction requires STATE.md")
        if (project / "STATE.md").is_file():
            try:
                state = load_state(root)[0]
                finished = _terminal_program_roadmap(root, state, False)
                if finished:
                    if __package__:
                        from . import program
                    else:
                        import program
                    candidate = _extension_roadmap(project / "ROADMAP.md")
                    return program.landed_history(root, finished, candidate)[1]
            except PipelineStateError as error:
                raise HandoffError(str(error)) from error
        base_rev = "HEAD"
    path = root / relative
    before = _commit_file(root, base_rev, relative)
    if before is None and base_rev == "HEAD":
        return {"phase": "charter-correction", "changed": False, "added": 0}
    if not path.is_file() or path.is_symlink():
        raise HandoffError(f"missing real hand-off file: {relative}")
    index = _common.run_git(root, "ls-files", "--stage", "--", relative)
    committed = _common.run_git(root, "ls-tree", "HEAD", "--", relative)
    if index.returncode or committed.returncode:
        raise HandoffError("unable to read CHARTER.md Git mode")
    if path.stat().st_mode & 0o111 or any(
        row.startswith("100755 ") for row in (index.stdout + committed.stdout).splitlines()
    ):
        raise HandoffError("CHARTER.md must not be executable")
    if before is None:
        raise HandoffError("the fetched program is missing CHARTER.md")
    normalized = path.read_bytes().replace(b"\r\n", b"\n")
    if b"\r" in normalized:
        raise HandoffError("CHARTER.md amendment must not contain a lone carriage return")
    after = normalized.decode("utf-8")
    if after == before:
        return {"phase": "charter-correction", "changed": False, "added": 0}
    heading_re = re.compile(r"(?m)^## Corrections[ \t]*$")
    before_match = heading_re.search(before)
    after_match = heading_re.search(after)
    if after_match is None:
        raise HandoffError("CHARTER.md amendments must be appended under ## Corrections")
    if before_match is not None:
        before_prefix = before[: before_match.end()]
        after_prefix = after[: after_match.end()]
        if after_prefix != before_prefix:
            raise HandoffError(
                "CHARTER.md content outside ## Corrections is immutable; append rulings under ## Corrections"
            )
        before_tail = before[before_match.end() :]
        after_tail = after[after_match.end() :]
    else:
        prefix = after[: after_match.start()]
        if not prefix.startswith(before) or prefix[len(before):].strip("\n"):
            raise HandoffError(
                "CHARTER.md content outside ## Corrections is immutable; append rulings under ## Corrections"
            )
        before_tail = ""
        after_tail = after[after_match.end() :]
    if re.search(r"(?m)^[ \t]*#{1,6}(?:[ \t]|$)", _strip_comments(after_tail)):
        raise HandoffError("CHARTER.md ## Corrections must not add new top-level sections")
    amendment = after_tail[len(before_tail):]
    if not after_tail.startswith(before_tail) or (
        before_tail and not before_tail.endswith("\n") and not amendment.startswith("\n")
    ):
        raise HandoffError("CHARTER.md ## Corrections is append-only; existing entries cannot be edited or removed")
    rulings = []
    for line in _strip_comments(amendment).splitlines():
        if not line.strip():
            continue
        if line.startswith("- "):
            rulings.append(line[2:])
        elif rulings and line.startswith("  "):
            rulings[-1] += "\n" + line
        else:
            raise HandoffError("CHARTER.md ## Corrections entries must start with '- '")
    if not rulings or any(not ruling.strip() for ruling in rulings):
        raise HandoffError("CHARTER.md amendment must append nonempty rulings under ## Corrections")
    for ruling in rulings:
        _reject_placeholder(ruling, "CHARTER.md ## Corrections")
    return {"phase": "charter-correction", "changed": True, "added": len(rulings)}


def _without_roadmap_mutable_fields(block: str) -> str:
    return re.sub(r"(?m)^(?:Status|Archive|Integrated):.*\n?", "", block).strip()


def validate_roadmap(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR, *, candidate: Optional[str] = None,
    extension_base: Optional[str] = None, approval_state=None,
) -> Dict[str, object]:
    """Validate roadmap structure and dependency ordering."""

    # A milestone-boundary re-slice keeps its entering inspect or define state.
    phase = _require_state_one_of(
        root,
        {("roadmap", "active"), ("inspect", "active"), ("define", "active")},
        project_dir,
        approval_state,
    )
    if phase == "define":
        if __package__:
            from . import build_recovery
        else:
            import build_recovery
        try:
            # Define entered again after intent approval is not a boundary.
            reopened = (build_recovery.context(root.resolve()) or {}).get("active")
        except PipelineStateError as error:
            raise HandoffError(str(error)) from error
        if reopened:
            raise HandoffError("roadmap re-slice is not legal after intent approval")
    relative = f"{project_dir}/ROADMAP.md"
    text = _read(root, relative) if candidate is None else candidate.replace("\r\n", "\n")
    if re.search(r"(?m)^## Wave |^\|\s*Task\s*\||^Files:\s*", text):
        raise HandoffError("ROADMAP.md must not contain waves, tasks, or file lists")
    # A backticked marker mention is text, not a placeholder (#548).
    if re.search(r"<[^>\n]+>", _common.strip_code_spans(_strip_comments(text))):
        raise HandoffError("ROADMAP.md still contains a placeholder")

    blocks = _milestone_blocks(text)
    ids = [milestone for milestone, _, _, _ in blocks]
    previous = _head_file(root, relative)
    baseline = extension_base.replace("\r\n", "\n") if extension_base else previous
    prior = _milestone_blocks(baseline) if baseline else []
    expected: List[str] = []
    for key, _, block, _ in prior:
        if _roadmap_field(block, "Status", key) not in {"shipped", "abandoned"}:
            first = int(key[1:])
            break
        expected.append(key)
    else:
        last = max((int(key[1:]) for key in expected), default=0)
        first = last + 1
        if project_dir == ".project" and len(ids) > len(expected):
            try:
                first = next_program_number(root, last)
            except PipelineStateError as error:
                raise HandoffError(str(error)) from error
    expected.extend(f"M{first + index:03d}" for index in range(len(ids) - len(expected)))
    if ids != expected:
        raise HandoffError("ROADMAP.md milestone ids must be unique, ordered, and contiguous")

    dependencies: Dict[str, List[str]] = {}
    raw_by_id: Dict[str, str] = {}
    for index, (milestone, _slug, block, raw) in enumerate(blocks):
        raw_by_id[milestone] = raw
        _roadmap_field(block, "Goal", milestone)
        deps = _inline_ids(
            _roadmap_field(block, "Depends on", milestone),
            "M",
            f"{milestone} Depends on",
        )
        earlier = set(ids[:index])
        invalid = [dependency for dependency in deps if dependency not in earlier]
        if invalid:
            raise HandoffError(
                f"{milestone} dependencies must name earlier milestones: {', '.join(invalid)}"
            )
        dependencies[milestone] = deps
        status = _roadmap_field(block, "Status", milestone)
        if status not in {"pending", "active", "shipped", "abandoned"}:
            raise HandoffError(f"{milestone} Status is invalid")
        if status in {"pending", "active"}:
            _surfaces(block, milestone)
        _roadmap_field(block, "Archive", milestone, allow_null=True)
        _roadmap_field(block, "Integrated", milestone, allow_null=True)
        _roadmap_bullets(
            _roadmap_segment(block, "Scope: in", "Scope: out", milestone),
            f"{milestone} Scope: in",
            allow_none=False,
        )
        _roadmap_bullets(
            _roadmap_segment(block, "Scope: out", "Success criteria", milestone),
            f"{milestone} Scope: out",
            allow_none=True,
        )
        criteria = _numbered_items(
            _roadmap_segment(block, "Success criteria", "Risks", milestone)
        )
        if not criteria or sorted(criteria) != list(range(1, len(criteria) + 1)):
            raise HandoffError(f"{milestone} Success criteria must be contiguous from 1")
        _roadmap_bullets(
            _roadmap_segment(block, "Risks", "Open questions", milestone),
            f"{milestone} Risks",
            allow_none=False,
        )
        _roadmap_bullets(
            _roadmap_segment(block, "Open questions", None, milestone),
            f"{milestone} Open questions",
            allow_none=True,
        )

    if previous and previous != text:
        previous_blocks = {
            milestone: raw
            for milestone, _slug, _block, raw in _milestone_blocks(previous)
        }
        for milestone, old_block in previous_blocks.items():
            status = _roadmap_field(old_block, "Status", milestone)
            if milestone not in raw_by_id:
                raise HandoffError(f"ROADMAP.md removed existing {milestone}")
            new_block = raw_by_id[milestone]
            if (status == "abandoned" and previous.endswith(old_block) and not previous.endswith("\n")
                    and len(ids) > len(previous_blocks) and all(
                        _roadmap_field(raw, "Status", key) in {"shipped", "abandoned"}
                        for key, raw in previous_blocks.items()
                    )):
                old_block += "\n"
            if status == "abandoned" and new_block != old_block:
                raise HandoffError(f"ROADMAP.md changed abandoned {milestone}")
            shipped_changed = _without_roadmap_mutable_fields(
                new_block
            ) != _without_roadmap_mutable_fields(old_block)
            if status == "shipped" and shipped_changed:
                raise HandoffError(f"ROADMAP.md changed immutable content in shipped {milestone}")

    return {"phase": "roadmap", "milestones": ids, "dependencies": dependencies}


def _integrated_members(root: Path, state: Dict[str, str]) -> Set[str]:
    """Members this milestone already closed; a new task for one would need a second merge."""
    match = re.fullmatch(r"gsd-path/M(\d{3,})", state.get("branch") or "")
    common = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            capture_output=True, text=True, check=False)
    if match is None or common.returncode != 0:
        return set()
    if __package__:
        from . import members
    else:
        import members
    rows = members.milestone_member_close(Path(common.stdout.strip()), int(match.group(1)))
    return {row["name"] for row in rows if row.get("status") == "integrated"}


def project_prepare(plan: str) -> str:
    """Read the optional command only from the plan header."""
    header = re.split(r"(?m)^##\s", _common.strip_html_comments(plan), maxsplit=1)[0]
    lines = re.findall(r"(?m)^Project prepare:(.*)$", header)
    if not lines:
        return ""
    if len(lines) != 1:
        raise HandoffError("Project prepare must appear only once")
    command = lines[0].strip()
    span = re.fullmatch(r"(`+)( .+ )\1", command) or CODE_SPAN_PATTERN.match(command)
    if span and span.end() == len(command):
        width = len(span[1])
        command = command[width:-width].strip()
    if command.startswith("#"):
        raise HandoffError("Project prepare requires a command")
    _non_placeholder(command, "Project prepare")
    return command


def validate_plan(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR
) -> Dict[str, object]:
    """Validate INTENT success criteria against PLAN.md coverage and tasks."""

    _require_state_one_of(
        root,
        {("plan", "active"), ("build", "active")},
        project_dir,
    )
    intent = _read(root, _intent_path(project_dir))
    plan = _read(root, f"{project_dir}/plan/PLAN.md")
    criteria = _success_criteria(intent)
    rows = _coverage_rows(plan)
    tasks = _task_texts(root, project_dir)
    wave_depths, waves = _plan_waves(plan)
    # Build readiness owns task lifecycle validation; coverage must survive landings.
    state = _require_pipeline(root, project_dir)
    _validate_task_graph(wave_depths, tasks, initial=state["phase"] == "plan")
    integrated = _integrated_members(root, state)
    for task_id, text in tasks.items():
        repo = str(_strict_frontmatter(text, task_id).get("repo") or "")
        if repo in integrated and _task_scalar(text, task_id, "status") not in (
            "done",
            "withdrawn",
        ):
            raise HandoffError(
                f"{task_id} changes member {repo}, which is already integrated in this milestone; "
                "plan that change in a new milestone"
            )
    assigned: Dict[str, Set[str]] = {task_id: set() for task_id in tasks}
    covered = set()
    for criterion, task_id, acceptance in rows:
        if criterion not in criteria:
            raise HandoffError(f"Intent coverage names unknown {criterion}")
        if task_id not in tasks:
            raise HandoffError(f"Intent coverage names unknown {task_id}")
        if _task_scalar(tasks[task_id], task_id, "status") == "withdrawn":
            raise HandoffError(
                f"{criterion} is still owned by withdrawn {task_id}; re-own it "
                "from a remaining task or remove the criterion through a "
                "define-phase INTENT Correction"
            )
        items = _acceptance_items(tasks[task_id], task_id)
        number = int(acceptance[2:])
        if number not in items:
            raise HandoffError(f"{task_id} has no {acceptance}")
        if not _has_verify(tasks[task_id]):
            raise HandoffError(f"{task_id} Verify is empty")
        assigned[task_id].add(criterion)
        covered.add(criterion)
    missing = [criterion for criterion in criteria if criterion not in covered]
    if missing:
        raise HandoffError("Intent coverage omits " + ", ".join(missing))
    for task_id, text in tasks.items():
        owned = set(_owned_criteria(text, task_id))
        if owned != assigned[task_id]:
            raise HandoffError(f"{task_id} Intent coverage does not match PLAN.md")
    surfaces = _surfaces(intent, "INTENT.md")
    milestone = state.get("milestone", "null")
    if milestone != "null":
        declared = _roadmap_surfaces(root, milestone)
        if declared is not None and _surface_keys(declared) != _surface_keys(surfaces):
            raise HandoffError(
                f"INTENT.md Surfaces do not match ROADMAP.md {milestone}"
            )
    owners = (
        _surface_contract(plan, surfaces)
        if surfaces or SURFACE_CONTRACT_HEADING.search(plan)
        else {}
    )
    for surface, (task_id, owned_criteria) in owners.items():
        if task_id not in tasks:
            raise HandoffError(f"{surface} surface names unknown {task_id}")
        unowned = [
            criterion
            for criterion in owned_criteria
            if criterion not in assigned[task_id]
        ]
        if unowned:
            raise HandoffError(
                f"{surface} surface criteria are not owned by {task_id}: "
                + ", ".join(unowned)
            )
    project_prepare(plan)
    if "fix_review_depth" in plan:
        findings = _sibling("review_findings")
        try:
            findings.parse_config(plan)
        except findings.ReviewFindingsError as error:
            raise HandoffError(str(error)) from error
    project_verify = _normalize_ws(_line_value(plan, "Project verify:"))
    for task_id, text in tasks.items():
        command = _verify_command(text)
        if not command:
            continue
        if command == project_verify:
            named = any(
                project_verify in _normalize_ws(criteria[sc_id])
                for sc_id in assigned[task_id]
                if sc_id in criteria
            )
            if not named:
                raise HandoffError(f"{task_id} Verify must not copy Project verify")
            continue
        if not _verify_mentions_a_file(command, _frontmatter_files(text)):
            raise HandoffError(f"{task_id} Verify must name a path from files")
    edges = edge_coverage(intent, criteria)
    prohibitions(intent, criteria)
    held_out = _validate_held_out_checks(plan, edges, tasks)
    return {
        "phase": "plan",
        "criteria": sorted(criteria),
        "rows": len(rows),
        "tasks": len(tasks),
        "waves": waves,
        "surfaces": {surface: task for surface, (task, _) in owners.items()},
        "held_out": held_out,
    }


def validate_wave(
    root: Path,
    project_dir: str = DEFAULT_PROJECT_DIR,
    review: str = "",
) -> Dict[str, object]:
    """Validate one canonical wave review and its owned INTENT verdicts."""

    _require_state(root, "build", "active", project_dir)
    return validate_wave_evidence(root, project_dir, review)


def _uncovered_claims(
    section_lines: Sequence[str],
    task_text: str,
    task_id: str,
    corrections: Optional[Dict[str, str]] = None,
):
    """Claims a task review section leaves unaccounted for (#474).

    A claim is accounted for when a `- ✅`/`- ❌` marker line cites its
    stable id or copies it verbatim before an evidence separator, or when
    an authorized disposition line names it. One observation may cover
    several claims when each is identified. A disposition is authorized
    only by a numbered INTENT Correction it cites (#477): a disposition
    without a correction citation fails the review, and so does a
    citation of a correction that does not exist — a reviewer cannot mint
    a deferral.
    """
    claims = task_claims(task_text, task_id)
    if not claims:
        return []
    # Issue #392: a quote may drop the `- ` markers of the criterion's
    # sub-bullet lines, so a criterion is also read without them.
    bare_claims = task_claims(_common.without_sub_bullet_markers(task_text), task_id)
    covered: set = set()
    for line in section_lines:
        stripped = line.strip()
        disposition = CLAIM_DISPOSITION_LINE.fullmatch(stripped)
        if disposition is not None and re.search(r"[A-Za-z]", disposition.group("authority")):
            cited = disposition.group("ids")
            if corrections is not None:
                authority = " ".join(
                    (disposition.group("authority"), disposition.group("reason"))
                )
                referenced = [
                    match.group("id")
                    for match in CORRECTION_CITATION.finditer(authority)
                ]
                if not referenced:
                    raise HandoffError(
                        f"disposition of {cited.strip()} cites no INTENT Correction; "
                        "an authorized disposition names one, e.g. "
                        "`- <ids> — disposition: owner ruling 2026-10-26 (C1): <reason>`"
                    )
                missing = [
                    correction for correction in referenced
                    if correction not in corrections
                ]
                if missing:
                    raise HandoffError(
                        f"disposition of {cited.strip()} cites "
                        + ", ".join(missing)
                        + ", which INTENT.md Corrections does not define; "
                        "a disposition cannot create its own authority"
                    )
        elif stripped.startswith(("- ✅ ", "- ❌ ")):
            cited = stripped
        else:
            cited = ""
        for match in CLAIM_ID_IN_REVIEW.finditer(cited):
            covered.add(f"{match.group('task')}/{match.group('kind')}{match.group('number')}")
        if stripped.startswith(("- ✅ ", "- ❌ ")):
            # Reuse the canonical quote matcher: a criterion may itself
            # contain em dashes and may be quoted with or without its
            # sub-bullet markers (#374, #392).
            item = stripped[4:]
            for claim_id, body in claims.items():
                bare = bare_claims.get(claim_id, body)
                if _common.quoted_criterion(item, [body, bare]) is not None:
                    # A verbatim quote identifies the claim it quotes;
                    # supporting several claims requires naming each id.
                    covered.add(claim_id)
                    break
    return [(claim_id, body) for claim_id, body in claims.items() if claim_id not in covered]


def _sibling(name: str):
    return importlib.import_module(f"{__package__}.{name}" if __package__ else name)


def _new_cycle(root: Path, project_dir: str, wave: int, cycle: int, depth: str) -> str:
    """The way out of every refused review: a new cycle, which works at build/active."""
    if depth == "verify-only":
        name = f"{project_dir}/review/wave-{wave}.cycle{cycle}.md"
        return (f"write {name} from the recorded Verify evidence, run `check_handoffs.py wave "
                f"--repo {root} --review {name}`, and commit it")
    return (f"run `dispatch_driver.py review --repo {root} --wave {wave} --cycle {cycle} "
            "--child-command '<owner command>'`")


def review_field(text: str, name: str, label: str) -> str:
    """The value of a field that decides something in a review.

    It must stand on one line of its own, once, and outside comments, so that
    a person and each command read the same answer.
    """
    # ponytail: this uses the comment pattern of _common; an opener that is never closed hides the rest.
    visible = _common.strip_html_comments(text)
    opener = _common._COMMENT_OR_CODE_SPAN.sub(lambda span: " " * len(span.group()), visible).find("<!--")
    shown = re.findall(rf"(?m)^[^\S\n]*{re.escape(label)}(.*)$", visible if opener < 0 else visible[:opener])
    written = re.findall(rf"(?m)^[^\S\n]*(?:<!--[^\S\n]*)?{re.escape(label)}", text)
    if len(shown) != 1 or len(written) != 1:
        raise HandoffError(f"{name} must have exactly one `{label}` line, outside comments")
    value = shown[0].strip().strip("`")
    if not value or value.startswith("<") or value.endswith(">"):
        raise HandoffError(f"{name} {label.strip(':')} is empty or still a placeholder")
    return value


def product_fingerprint(root: Path, commit: str) -> str:
    """One value for all tracked files outside .project at a commit: path, mode and content.

    It is made from the tree that Git stores, so the line ends and the file
    modes of a checkout do not change it.
    """
    tree = _common.run_git(root, "ls-tree", "-r", "-z", "--full-tree", commit)
    if tree.returncode != 0:
        raise HandoffError(f"cannot read the product files at {commit}: {tree.stderr.strip()}")
    files = [entry for entry in tree.stdout.split("\0")
             if entry and not entry.split("\t", 1)[1].startswith(".project/")]
    return hashlib.sha256("\0".join(files).encode("utf-8", "surrogateescape")).hexdigest()


def start_review(root: Path, project_dir: str, wave: int, cycle: int, commit: str) -> Path:
    """Write the start record of a review cycle: which product files its reviewers get.

    It is committed before a reviewer starts, so every later reader knows that
    the cycle was started, also when no review was accepted.
    """
    path = root / project_dir / "review" / f"wave-{wave}.cycle{cycle}.started.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"wave": wave, "cycle": cycle, "fingerprint": product_fingerprint(root, commit)}
    _common.atomic_write(path, json.dumps(record) + "\n")
    return path


def _started_fingerprint(path: Path, wave: int, cycle: int, again: str) -> str:
    """The product files that the reviewers of a started cycle got."""
    try:
        record = json.loads(_common.read_user_text(path))
        fingerprint = record["fingerprint"]
        if (record["wave"], record["cycle"]) != (wave, cycle) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise HandoffError(f"{path.name} is not a start record that the driver writes; {again}") from error
    return fingerprint


def _recorded(root: Path, relative: str, head: str = "HEAD") -> List[Tuple[str, str]]:
    """The (commit, blob) versions of a path, newest first, since a commit added it.

    A deleted file that came back unchanged keeps its history. Another file
    that had the same name before, such as the review of an earlier milestone
    or the one a build recovery set aside, is not part of it.
    """
    log = _common.run_git(
        root, "-c", "log.showRoot=true", "log", "--first-parent", "-m", "--no-renames",
        "--raw", "--no-abbrev", "--format=%H", head, "--", relative)
    versions: List[Tuple[str, str]] = []
    commit = ""
    kept = _blob(root, relative) if head == "HEAD" else _common.run_git(
        root, "rev-parse", "--verify", "--quiet", f"{head}:{relative}").stdout.strip()
    for line in log.stdout.splitlines() if log.returncode == 0 else ():
        if not line.startswith(":"):
            commit = line or commit
            continue
        _old_mode, _mode, old, new, change = line.split("\t", 1)[0].split()
        if not change.startswith("D"):
            kept = new
            versions.append((commit, new))
        elif kept != old:
            break
    return versions


def _blob(root: Path, relative: str) -> str:
    """The Git object id of the file on disk."""
    return _common.run_git(root, "hash-object", "--", relative).stdout.strip()


def withdrawn_landing(root: Path, relative: str, head: str = "HEAD") -> Optional[Dict[str, str]]:
    """The landing of a task that the owner withdrew afterwards, or None when it never landed."""
    for commit, blob in reversed(_recorded(root, relative, head)):
        text = _common.run_git(root, "cat-file", "blob", blob).stdout
        if re.search(r"(?m)^status:[ \t]*done\b", text):
            return {"commit": commit, "base": str(_strict_frontmatter(text, relative).get("base"))}
    return None


def _restore(root: Path, project_dir: str, wave: int, cycle: int, bases: Set[str]) -> str:
    """The Git commands that bring back the lost review files of a cycle, or "" when there were none.

    A wave is reviewed only after its tasks started, so the search begins at
    the oldest task base and never reaches an earlier milestone.
    """
    commits = _common.run_git(root, "rev-list", "--first-parent", "HEAD").stdout.split()
    start = next((commit for commit in reversed(commits) if commit in bases), None)
    if start is None:
        return ""
    log = _common.run_git(
        root, "log", "--first-parent", "-m", "--no-renames", "--diff-filter=AM", "--name-only",
        "--format=%H", f"{start}..HEAD", "--", f"{project_dir}/review").stdout
    found: Dict[str, str] = {}
    commit = ""
    for line in filter(None, log.splitlines()):
        named = WAVE_REVIEW_NAME.fullmatch(PurePosixPath(line).name)
        if "/" not in line:
            commit = line
        elif named and (int(named.group("wave")), int(named.group("cycle"))) == (wave, cycle):
            found.setdefault(line, commit)
    return " && ".join(f"git checkout {commit} -- {path}" for path, commit in sorted(found.items()))


def _set_aside_cycles(root: Path, project_dir: str, wave: int) -> Set[int]:
    """The review cycles of a wave that a build recovery of this milestone set aside.

    The STATE Log names the recovery, its base proves the milestone, and the
    backup holds every review of that base, unchanged. A directory with the
    right name proves nothing.
    """
    recovery = _sibling("build_recovery")
    state = recovery.runtime()
    cycles: Set[int] = set()
    try:
        current, text, _path = load_state(root)
    except PipelineStateError:
        return cycles
    for line in text.splitlines():
        event = line.split(" — ", 2)[-1]
        if not event.startswith(recovery.MARKER):
            continue
        try:
            record = recovery._parse_recovery_record(json.loads(event[len(recovery.MARKER):]))
            before = recovery.checkpoint_runtime()._git_text_at(root, record["base"], ".project/STATE.md")
            if record["branch"] != current.branch or before is None or not (
                recovery._recovery_base_proves_milestone(
                    state._state_from_text(before), current, record["source"], False)
            ):
                continue
            backup = root / project_dir / "plan" / f"build-recovery-{record['base']}" / "review"
            recovery.validate_review_backup(root, record, backup)
        except (ValueError, state.PipelineStateError):
            continue
        cycles |= {item.cycle for item in canonical_wave_files(backup)
                   if item.wave == wave and item.lens != "panel"}
    return cycles


def _source_wave(tasks: Dict[str, str], task_id: str) -> int:
    """The wave whose review judges a task: a repair belongs to the wave that it repairs."""
    text = tasks[task_id]
    wave = _task_wave(text, task_id)
    if re.search(r"(?m)^## Review findings\s*$", text) is None:
        return wave
    earlier = [item for item in _task_deps(text, task_id)
               if item in tasks and _task_wave(tasks[item], item) < wave]
    if not earlier:
        return wave
    return _source_wave(tasks, max(earlier, key=lambda item: _task_wave(tasks[item], item)))


def _landings(root: Path, project_dir: str, head: str, archived: bool) -> Dict[str, str]:
    """The proven landing commit of each task, also of one that was withdrawn afterwards."""
    isolation = _sibling("isolation")
    folder = root / project_dir / "tasks"
    try:
        report = (isolation.verify_landed_task_files(root, sorted(folder.glob("T*.md")), ".project/tasks", head)
                  if archived else isolation.recover(root, Path(project_dir) / "tasks"))
    except (isolation.IsolationError, ValueError) as error:
        raise HandoffError(str(error)) from error
    landed = {}
    for task in report["tasks"]:
        found = task if task["verdict"] in isolation.LANDED_VERDICTS else (
            withdrawn_landing(root, str(task["task"]), head) if task.get("status") == "withdrawn" else None)
        if found:
            landed[str(task["task_id"])] = str(found["commit"])
    return landed


def _stale_review(root: Path, project_dir: str, wave: int, name: str, fingerprint: Optional[str],
                  tasks: Dict[str, str], withdrawn: Dict[str, str], archived: bool) -> Optional[str]:
    """Why a passing review does not cover the product files of its wave, or None.

    The fingerprint in the start record names the product files that the
    reviewers saw. The branch must hold that state, and after it only the
    proven landing of a task of another wave may change a file that a task of
    this wave names: that wave's own review covers it. A changed file that no
    task of the wave names does not count. A review without a start record (an
    older version, or written by the orchestrator) counts by its file alone.
    """
    relative = f"{project_dir}/review/{name}"
    versions = [] if archived else _recorded(root, relative)
    if versions:
        commit = versions[-1][0]
        parent = _common.run_git(root, "rev-parse", "--verify", "--quiet", f"{commit}^").stdout.strip() or commit
        for task_id, path in withdrawn.items():
            before = _common.run_git(root, "show", f"{parent}:{path}").stdout
            if not re.search(r"(?m)^status:[ \t]*withdrawn\b", before):
                return f"is older than the withdrawal of {task_id}, which had landed"
    if fingerprint is None:
        return None
    head = "HEAD"
    if archived:
        # Later milestones may change the same files: the final review names the head that shipped.
        final = f"{project_dir}/review/FINAL.md"
        head = _reviewed_head(_read(root, final), final)
    own = {task_id for task_id in tasks if _source_wave(tasks, task_id) == wave}
    # ponytail: member files live in another repository; final review binds their reviewed heads.
    files = sorted({
        name for task_id in own if not _strict_frontmatter(tasks[task_id], task_id).get("repo")
        for name in _frontmatter_files(tasks[task_id])
    })

    def commits(*arguments: str) -> List[str]:
        log = _common.run_git(root, *arguments)
        if log.returncode != 0:
            raise HandoffError(f"cannot read the history that {name} covers: {log.stderr.strip()}")
        return log.stdout.split()

    changed = commits("--literal-pathspecs", "log", "--first-parent", "-m", "--no-patch", "--format=%H",
                      head, "--", *files) if files else []
    landed: Optional[Dict[str, str]] = None
    # Each state of the product files, newest first; ponytail: without files of its own a wave reads the whole history.
    for commit in commits("rev-list", "--first-parent", head, "--", ".", ":(exclude).project"):
        if product_fingerprint(root, commit) == fingerprint:
            return None
        if commit not in changed:
            continue
        if landed is None:
            landed = _landings(root, project_dir, head, archived)
        if not any(landing == commit and task_id not in own for task_id, landing in landed.items()):
            return (f"is older than commit {commit[:12]}, which changed the files of the wave; "
                    "its reviewers saw other product files"
                    + (f"; undo it with `git revert --no-edit {commit[:12]}` or take it through the patch plan "
                       "(see SHIP.md), then repeat the final review" if archived else ""))
    return "is about product files that this branch does not hold"


def approved_intent(root: Path, project_dir: str) -> Optional[str]:
    """The record of the corrected intent that reviews must name, or None when this milestone corrected nothing."""
    state = root / DEFAULT_PROJECT_DIR / "STATE.md"
    if not state.exists() and not state.is_symlink():
        return None
    recovery = _sibling("build_recovery")
    try:
        if project_dir != DEFAULT_PROJECT_DIR:
            # Only the archive that is shipping belongs to the records of the current milestone.
            archive = load_state(root)[0].archive
            if archive is None or PurePosixPath(archive).name != PurePosixPath(project_dir).name:
                return None
        return recovery.require_approved_intent(root, root / _intent_path(project_dir))
    except recovery.runtime().PipelineStateError as error:
        raise HandoffError(str(error)) from error


def names_intent(text: str, approved: Optional[str]) -> bool:
    """A review counts only for the text that it was made for, and says so in one line."""
    if approved is None:
        return True
    try:
        return review_field(text, "review", APPROVED_INTENT_FIELD) == approved
    except HandoffError:
        return False


def _check_wave_file(root: Path, project_dir: str, name: str, wave: int, cycle: int, lens: Optional[str],
                     depth: str, tasks: Dict[str, str], live: Sequence[str], withdrawn: Sequence[str],
                     archived: bool, approved: Optional[str], again: str) -> Tuple[str, List[str]]:
    """Every check of one review file; returns its verdict and the criteria the wave owns."""
    intent = _read(root, _intent_path(project_dir))
    criteria = _success_criteria(intent)
    corrections = _corrections(intent)
    assigned: Dict[str, Set[str]] = {task_id: set() for task_id in tasks}
    for criterion, task_id, _acceptance in _coverage_rows(_read(root, f"{project_dir}/plan/PLAN.md")):
        if task_id in assigned and criterion in criteria:
            assigned[task_id].add(criterion)
    owned = _owned_by_wave(tasks, assigned, wave)
    text = _read(root, f"{project_dir}/review/{name}")
    lines = text.splitlines()
    heading = "# Review — wave"
    try:
        named = review_field(text, name, heading) == f"{wave}, cycle {cycle}"
    except HandoffError:
        named = False
    if not named:
        raise HandoffError(f"{name} heading does not match its filename; exactly one line, outside comments, "
                           f"must be `{heading} {wave}, cycle {cycle}`")
    if review_field(text, name, "Cycle:") != str(cycle):
        raise HandoffError(f"{name} Cycle field does not match its filename")
    if review_field(text, name, "Depth:") != depth:
        raise HandoffError(f"{name} Depth does not match PLAN.md")
    if not names_intent(text, approved):
        # Never say what is missing: a line that is pasted in would make an old review count.
        raise HandoffError(f"{name} is a review of an earlier version of the intent, so it does not count; {again}")
    lens_fields = re.findall(r"(?m)^Lens:[ \t]*(\S.*?)[ \t]*$", text)
    if lens is None and lens_fields and not archived:
        raise HandoffError(f"{name} must not declare a review lens")
    if lens is not None and review_field(text, name, "Lens:") != lens:
        raise HandoffError(f"{name} Lens field does not match its filename")
    overall = review_field(text, name, "Wave verdict:")
    if overall not in {"pass", "blocked"}:
        raise HandoffError(f"{name} Wave verdict is invalid")
    reviewed = review_field(text, name, "Tasks reviewed:")

    task_headings = []
    for index, line in enumerate(lines):
        match = WAVE_TASK_HEADING.fullmatch(line.rstrip())
        if match:
            task_headings.append((index, match))
    if not reviewed.isdigit() or int(reviewed) < 1 or len(task_headings) != int(reviewed):
        raise HandoffError(f"{name} Tasks reviewed does not match Wave {wave}")
    reviewed_tasks = [match.group("task") for _, match in task_headings]
    # A blocked review can stop before it saw every task. An archive cannot tell
    # whether a withdrawn task had landed; completion decided that.
    required = [] if overall == "blocked" else [*live, *([] if archived else withdrawn)]
    expected = [
        task_id for task_id in sorted({*live, *withdrawn}) if task_id in required or task_id in reviewed_tasks
    ]
    if reviewed_tasks != expected:
        wanted = ", ".join(sorted({*live, *([] if archived else withdrawn)}))
        raise HandoffError(f"{name} must review exactly {wanted} in task id order")
    task_verdicts = []
    for heading_index, match in task_headings:
        task_id = match.group("task")
        expected_title = _normalize_ws(_task_scalar(tasks[task_id], task_id, "title"))
        if _normalize_ws(match.group("title")) != expected_title:
            raise HandoffError(
                f"{name} title for {task_id} differs from task file; "
                f"expected the exact `title:` value: {expected_title}"
            )
        end = next(
            (
                index
                for index in range(heading_index + 1, len(lines))
                if lines[index].startswith("## ")
            ),
            len(lines),
        )
        verdict = match.group("verdict")
        marker = "✅" if verdict == "pass" else "❌"
        evidence = [
            line.strip()[len(f"- {marker} ") :]
            for line in lines[heading_index + 1 : end]
            if line.strip().startswith(f"- {marker} ")
        ]
        if not evidence:
            raise HandoffError(
                f"{name} task {task_id} lacks {verdict} evidence; "
                f"add a line that starts with `- {marker} ` under its heading"
            )
        for item in evidence:
            item = task_review_observation(item, tasks[task_id])
            _non_placeholder(item, f"{name} task {task_id} {verdict} evidence")
        # The claims of a withdrawn task bind nobody. An archive can come from a
        # release that did not ask for them.
        uncovered = [] if task_id in withdrawn or archived else _uncovered_claims(
            lines[heading_index + 1 : end], tasks[task_id], task_id, corrections
        )
        if uncovered:
            raise HandoffError(
                f"{name} task {task_id} does not account for "
                + "; ".join(f"{claim_id} ({body[:80]})" for claim_id, body in uncovered)
                + "; account for every claim with an evidence reference, a "
                "finding, or an authorized disposition "
                "(`- <ids> — disposition: <authority> <YYYY-MM-DD>: <reason>`)"
            )
        task_verdicts.append(verdict)

    if overall == "pass" and "fail" in task_verdicts:
        raise HandoffError(f"{name} Wave verdict is pass while a task failed")
    try:
        coverage = _section(text, "Intent coverage")
    except HandoffError:
        coverage = None
    if not owned:
        if coverage is not None and WAVE_SC_HEADING.search(_strip_comments(coverage)):
            raise HandoffError(f"{name} Intent coverage names SCs this wave does not own")
        return overall, []
    if coverage is None:
        raise HandoffError(f"{name} is missing ## Intent coverage")
    verdicts: Dict[str, str] = {}
    coverage_lines = _strip_comments(coverage).splitlines()
    for line in coverage_lines:
        if line.strip().startswith("### ") and not WAVE_SC_HEADING.fullmatch(line):
            raise HandoffError(
                f"{name} has an invalid Intent coverage heading: {line.strip()}; "
                "use `### SCn — <criterion>: pass` or `: fail` with an em dash (—)"
            )
    sc_headings = [
        (index, match)
        for index, line in enumerate(coverage_lines)
        if (match := WAVE_SC_HEADING.fullmatch(line)) is not None
    ]
    for position, (heading_index, match) in enumerate(sc_headings):
        sc_id, heading_text, verdict = match.groups()
        if sc_id in criteria and not _common.quotes_criterion(heading_text, criteria[sc_id]):
            raise HandoffError(f"{name} {sc_id} heading text differs from INTENT.md")
        if sc_id in verdicts:
            raise HandoffError(f"{name} Intent coverage repeats {sc_id}")
        end = (
            sc_headings[position + 1][0]
            if position + 1 < len(sc_headings)
            else len(coverage_lines)
        )
        marker = "✅" if verdict == "pass" else "❌"
        evidence = [
            line.strip()[len(f"- {marker} ") :]
            for line in coverage_lines[heading_index + 1 : end]
            if line.strip().startswith(f"- {marker} ")
        ]
        if not evidence:
            raise HandoffError(
                f"{name} {sc_id} lacks {verdict} evidence; "
                f"add a line that starts with `- {marker} ` under its heading"
            )
        for item in evidence:
            _non_placeholder(item, f"{name} {sc_id} {verdict} evidence")
        for line in coverage_lines[heading_index + 1 : end]:
            excluded = EXCLUDED_BY_LINE.fullmatch(line.strip())
            if excluded is None:
                continue
            if excluded.group("correction") not in corrections:
                raise HandoffError(
                    f"{name} {sc_id} excludes a subclaim by "
                    f"{excluded.group('correction')}, which INTENT.md "
                    "Corrections does not define; an exclusion cannot create "
                    "its own authority (#477)"
                )
            if verdict != "pass":
                raise HandoffError(
                    f"{name} {sc_id} excludes a subclaim but its verdict is "
                    f"{verdict}; an exclusion records retained scope, not a "
                    "failure"
                )
        verdicts[sc_id] = verdict
    if list(verdicts) != owned:
        raise HandoffError(
            f"{name} Intent coverage must cover exactly {', '.join(owned)} "
            "in ascending SC order"
        )
    if overall == "pass" and "fail" in verdicts.values():
        raise HandoffError(f"{name} Wave verdict is pass while an owned SC failed")
    return overall, owned


def wave_review(root: Path, project_dir: str, wave: int, *, cycle: Optional[int] = None,
                lens: Optional[str] = None, archived: bool = False) -> Optional[Dict[str, object]]:
    """Is this wave reviewed? The one answer for the driver, the wave gate, completion and the archive.

    The last started cycle decides. The driver commits a start record before it
    starts a reviewer, so a newer review that was refused, crashed or got lost
    still replaces an older pass. The last cycle must pass every check by
    itself, and the files it judged must be the ones its reviewers saw. Earlier
    cycles must be contiguous and can set the review depth. None means the wave
    needs no review of its own.

    `cycle` and `lens` name the one file that a gate call judges, because the
    lenses and the panel of a cycle arrive one after the other. An archive is
    judged by its own bytes and by the head that its final review names,
    because later milestones may change the same files.
    """
    plan = _read(root, f"{project_dir}/plan/PLAN.md")
    _numbers, depths = plan_wave_depths(plan)
    if wave not in depths:
        raise HandoffError(f"PLAN.md has no Wave {wave}")
    depth = depths[wave]
    tasks = _task_texts(root, project_dir)
    live: List[str] = []
    withdrawn: Dict[str, str] = {}
    waves = {task_id: _task_wave(text, task_id) for task_id, text in tasks.items()}
    stray = next((task_id for task_id, number in waves.items() if number not in depths), None)
    if stray:
        raise HandoffError(f"{stray} names unknown Wave {waves[stray]}")
    members = [task_id for task_id, number in waves.items() if number == wave]
    if not members:
        raise HandoffError(f"PLAN.md has no Wave {wave} tasks")
    for task_id in members:
        if _strict_frontmatter(tasks[task_id], task_id).get("status") != "withdrawn":
            _require_task_title(task_id, tasks[task_id], initial=False)
            live.append(task_id)
            continue
        # Exclusion is earned: an uncited tombstone is a dropped obligation (#483).
        if not _common.withdrawn_citations(tasks[task_id]):
            raise HandoffError(
                f"{task_id} is withdrawn without an owner citation; append a "
                "`- Withdrawn — <YYYY-MM-DD>: <owner ruling verbatim>` Log entry with the owner's real words"
            )
        path = next((root / project_dir / "tasks").glob(f"{task_id}-*.md")).relative_to(root).as_posix()
        # A task that landed left code behind, so the review must say what is there now.
        if archived or withdrawn_landing(root, path):
            withdrawn[task_id] = path
    review = root / project_dir / "review"
    artifacts = [item for item in canonical_wave_files(review) if item.wave == wave]
    started = {number: path for (owner, number), path in canonical_wave_start_files(review).items() if owner == wave}
    if cycle is None and not artifacts and not started and (archived or not withdrawn) and (
        # The next review cycle of its source wave judges a repair wave.
        all(re.search(r"(?m)^## Review findings\s*$", tasks[task_id]) for task_id in live)
    ):
        return None
    if not live and not withdrawn:
        raise HandoffError(
            f"Wave {wave} has only withdrawn tasks that never landed; it has no live work to review. "
            f"Remove its review: `git rm {project_dir}/review/wave-{wave}.cycle*` and commit"
        )
    written = {item.cycle for item in artifacts} | ({cycle} if cycle else set())
    if not written and not started:
        raise HandoffError(f"wave {wave} has no review cycle; "
                           + _new_cycle(root, project_dir, wave, 1, depth))
    last = max(written | set(started))
    missing = set(range(1, last)) - written
    if missing:
        # A cycle that a build recovery set aside keeps its number.
        missing -= _set_aside_cycles(root, project_dir, wave)
    if missing:
        number = min(missing)
        restore = "" if archived else _restore(root, project_dir, wave, number, {
            str(_strict_frontmatter(tasks[task_id], task_id).get("base")) for task_id in members})
        raise HandoffError(
            f"review cycles for wave {wave} are not contiguous: cycle {number} is missing; "
            + (f"restore it with `{restore}` and commit it" if restore
               else _new_cycle(root, project_dir, wave, number, depth)))
    if cycle is not None and cycle < last:
        name = f"wave-{wave}.cycle{cycle}{f'.{lens}' if lens else ''}.md"
        try:
            passed = review_field(_read(root, f"{project_dir}/review/{name}"), name, "Wave verdict:") == "pass"
        except HandoffError:
            passed = False
        return {"wave": wave, "cycle": cycle, "owned": [], "superseded": True,
                "verdict": "pass" if passed else "blocked"}

    if "fix_review_depth" in plan:
        findings = _sibling("review_findings")
        try:
            final = f"{project_dir}/review/FINAL.md"
            head = _reviewed_head(_read(root, final), final) if archived and last > 1 and depth == "deep" else "HEAD"
            depth = findings.cycle_depth(root, root / project_dir, plan, wave, last, depth=depth, head=head)
        except findings.ReviewFindingsError as error:
            raise HandoffError(str(error)) from error
    if last not in written:
        raise HandoffError(f"wave {wave} cycle {last} was started and has no accepted review; "
                           + _new_cycle(root, project_dir, wave, last, depth))
    again = _new_cycle(root, project_dir, wave, last + 1, depth)
    whole = cycle is None
    lenses = {item.lens for item in artifacts if item.cycle == last and item.lens != "panel"}
    if not whole:
        lenses.add(lens)
    wanted = {"contract", "adversarial"} if depth == "deep" else {None}
    if lenses - wanted or (whole and lenses != wanted):
        raise HandoffError(
            f"wave {wave} cycle {last} requires "
            + ("contract and adversarial reviews" if depth == "deep" else "one base review")
            + f" for PLAN depth {depth}; {again}")
    if whole:
        _check_panel(root, project_dir, wave, last, depth, again,
                     any(item.cycle == last and item.lens == "panel" for item in artifacts))
    fingerprint = _started_fingerprint(started[last], wave, last, again) if last in started else None
    approved = approved_intent(root, project_dir)
    verdicts = []
    owned: List[str] = []
    for item in sorted(lenses if whole else {lens}, key=lambda value: value or "", reverse=True):
        name = f"wave-{wave}.cycle{last}{f'.{item}' if item else ''}.md"
        try:
            verdict, owned = _check_wave_file(
                root, project_dir, name, wave, last, item, depth, tasks, live, list(withdrawn), archived, approved,
                again)
        except HandoffError as error:
            # A review that is not recorded yet can be corrected; a recorded one is history.
            if archived or str(error).endswith(again) or not _recorded(root, f"{project_dir}/review/{name}"):
                raise
            raise HandoffError(f"{error}; {again}") from error
        if verdict == "pass":
            stale = _stale_review(root, project_dir, wave, name, fingerprint, tasks, withdrawn, archived)
            if stale:
                raise HandoffError(f"{name} {stale}" + ("" if archived else f"; {again}"))
        verdicts.append(verdict)
    if whole and set(verdicts) != {"pass"}:
        raise HandoffError(f"last review cycle for wave {wave} did not pass; land its fixes, then {again}")
    return {"wave": wave, "cycle": last, "owned": owned, "verdict": verdicts[-1]}


def _check_panel(root: Path, project_dir: str, wave: int, cycle: int, depth: str, again: str,
                 has_panel: bool) -> None:
    mode = str(plan_review_panel_config(_read(root, f"{project_dir}/plan/PLAN.md"))["mode"])
    receipt = canonical_wave_panel_skip_files(root / project_dir / "review").get((wave, cycle))
    if mode == "off" or depth == "verify-only":
        if receipt is not None:
            raise HandoffError(f"unexpected skipped-panel receipt: {receipt.name}; {again}")
        return
    if has_panel == (receipt is not None):
        raise HandoffError(
            f"wave {wave} cycle {cycle} requires exactly one panel artifact "
            f"or canonical skipped-panel receipt; {again}")
    if receipt is not None:
        validate_panel_skip_receipt(receipt, mode)


def validate_wave_evidence(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR, review: str = ""
) -> Dict[str, object]:
    """Check a wave artifact independently of the caller's current phase."""

    if not review:
        raise HandoffError("wave validation requires --review")
    # Native Windows separators are accepted at the CLI boundary and
    # normalized before interpretation; every other restriction applies
    # unchanged (#470).
    normalized_review = review.replace("\\", "/")
    review_path = PurePosixPath(normalized_review)
    name = review_path.name
    named = WAVE_REVIEW_NAME.fullmatch(name)
    if not named:
        raise HandoffError(f"unrecognized wave review file: {name}")
    expected_review = PurePosixPath(project_dir) / "review" / name
    if review_path.is_absolute() or ".." in review_path.parts or review_path != expected_review:
        raise HandoffError(
            f"wave review must be the canonical path {expected_review.as_posix()}"
        )
    try:
        result = wave_review(root, project_dir, int(named.group("wave")),
                             cycle=int(named.group("cycle")), lens=named.group("lens"))
    except ArchiveError as error:
        raise HandoffError(str(error)) from error
    return {"phase": "wave", "review": review, **(result or {})}


def criterion_surfaces(root: Path, project_dir: str = DEFAULT_PROJECT_DIR) -> Dict[str, str]:
    """Map each surface-owned INTENT SC to the surface PLAN.md's contract lists it under."""

    surface_of: Dict[str, str] = {}
    surfaces = _surfaces(_read(root, _intent_path(project_dir)), "INTENT.md")
    if surfaces:
        plan = _read(root, f"{project_dir}/plan/PLAN.md")
        for surface, (_task, owned) in _surface_contract(plan, surfaces).items():
            for criterion in owned:
                surface_of[criterion] = surface
    return surface_of


def validate_final(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR, *, final_text: Optional[str] = None
) -> Dict[str, object]:
    """Require FINAL.md to give an evidenced verdict for every INTENT SC."""

    _require_state(root, "ship", "active", project_dir)
    approved_intent(root, project_dir)  # Reviewed HEAD binds the review to its commit, this binds the intent.
    intent = _read(root, _intent_path(project_dir))
    criteria = _success_criteria(intent)
    surface_of = criterion_surfaces(root, project_dir)
    tags = evidence_tags(intent, criteria)
    relative = f"{project_dir}/review/FINAL.md"
    text = _read(root, relative) if final_text is None else final_text
    reviewed_head = _reviewed_head(text, relative)
    head_result = subprocess.run(
        ("git", "-C", str(root), "rev-parse", "--verify", "HEAD"),
        capture_output=True,
        encoding="utf-8", errors="replace",
        check=False,
    )
    if head_result.returncode != 0:
        raise HandoffError("FINAL.md Reviewed HEAD cannot be checked because HEAD is missing")
    current_head = head_result.stdout.strip()
    if reviewed_head != current_head:
        raise HandoffError(
            f"FINAL.md Reviewed HEAD {reviewed_head} is not the current HEAD "
            f"{current_head}; re-run the final review on the current commit"
        )
    member_heads = member_reviewed_heads(text, relative)
    tips = _member_tips(root)
    if member_heads != tips:
        expected = ", ".join(f"{name} {tip}" for name, tip in tips.items()) or "none"
        raise HandoffError(
            f"FINAL.md Member reviewed HEAD lines must name each locked member head ({expected}); "
            "re-run the final review on the current member heads"
        )
    overall = _line_value(text, "Overall verdict:")
    if overall not in {"pass", "blocked"}:
        raise HandoffError("FINAL.md Overall verdict is invalid")
    text = _strip_comments(_section(text, "Success criteria"))
    blocks = list(
        re.finditer(r"(?m)^### (?P<id>SC[1-9]\d*) — (?P<title>.+)$", text)
    )
    expected = list(criteria)
    found = [match.group("id") for match in blocks]
    if sorted(found, key=lambda n: int(n[2:])) != expected:
        raise HandoffError("FINAL.md Success criteria must cover exactly " + ", ".join(expected))
    verdicts: Dict[str, str] = {}
    for index, heading in enumerate(blocks):
        sc_id = heading.group("id")
        if not _common.quotes_criterion(heading.group("title"), criteria[sc_id]):
            raise HandoffError(f"FINAL.md {sc_id} heading text differs from INTENT.md")
        end = blocks[index + 1].start() if index + 1 < len(blocks) else len(text)
        block = text[heading.end() : end]
        label = f"FINAL.md {sc_id}"
        verdict = _source_field(block, "Verdict", label)
        if verdict not in {"met", "not-met", "unverifiable"}:
            raise HandoffError(f"FINAL.md {sc_id} Verdict is invalid")
        verdicts[sc_id] = verdict
        surface = surface_of.get(sc_id)
        if surface is None:
            check = _source_field(block, "Check", label)
            observed = _source_field(block, "Observed", label)
        else:
            check = _unquoted(_raw_source_field(block, "Check", label))
            observed = _unquoted(_raw_source_field(block, "Observed", label))
        reference = _source_field(block, "Reference", label)
        finding = _source_field(block, "Finding", label)
        fix_direction = _source_field(block, "Fix direction", label)
        if surface is not None:
            named = _unquoted(_raw_source_field(block, "Surface", label))
            if _normalize_ws(named).casefold() != _normalize_ws(surface).casefold():
                raise HandoffError(f"FINAL.md {sc_id} Surface must name {surface}")
            if check.casefold() == "none":
                raise HandoffError(
                    f"FINAL.md {sc_id} lacks the walked Check for the {surface} surface"
                )
            _surface_value(check, f"FINAL.md {sc_id} surface Check")
            _surface_value(observed, f"FINAL.md {sc_id} surface Observed")
        if check.casefold() == "none" and reference.casefold() == "none":
            raise HandoffError(f"FINAL.md {sc_id} lacks a Check or Reference")
        if observed.casefold() == "none":
            raise HandoffError(f"FINAL.md {sc_id} lacks an Observed result")
        if verdict == "met":
            if finding.casefold() != "none" or fix_direction.casefold() != "none":
                raise HandoffError(
                    f"FINAL.md {sc_id} met verdict must have no Finding or Fix direction"
                )
            # Honest verifier: a spec-tagged criterion is met only on cited
            # evidence for each tag; otherwise the reviewer records unverifiable.
            cited = " ".join((check, observed, reference))
            uncited = [tag for tag in tags.get(sc_id, []) if not _cites(cited, tag)]
            if uncited:
                raise HandoffError(
                    f"FINAL.md {sc_id} is met without cited evidence for "
                    + ", ".join(uncited)
                    + "; cite each held-out check or judgment, or record unverifiable"
                )
        elif finding.casefold() == "none" or fix_direction.casefold() == "none":
            raise HandoffError(
                f"FINAL.md {sc_id} {verdict} verdict requires a Finding and Fix direction"
            )
        if overall == "pass" and verdict != "met":
            raise HandoffError(f"FINAL.md Overall verdict is pass while {sc_id} is {verdict}")
    review_dir = root / project_dir / "review"
    gaps: Dict[int, str] = {}
    for path in sorted(review_dir.glob("final-gap-*.md")):
        match = GAP_NAME_PATTERN.fullmatch(path.name)
        if not match or not path.is_file() or path.is_symlink():
            raise HandoffError(f"invalid final gap artifact: {path.name}")
        number = int(match.group("number"))
        if number in gaps:
            raise HandoffError(f"duplicate final gap number {number}")
        gap_relative = f"{project_dir}/review/{path.name}"
        gap = _read(root, gap_relative)
        heading = GAP_HEADING_PATTERN.fullmatch(gap.splitlines()[0] if gap else "")
        if not heading or int(heading.group("number")) != number:
            raise HandoffError(f"{gap_relative} heading does not match its file number")
        if _reviewed_head(gap, gap_relative) != reviewed_head:
            raise HandoffError(f"{gap_relative} Reviewed HEAD differs from FINAL.md")
        if member_reviewed_heads(gap, gap_relative) != member_heads:
            raise HandoffError(f"{gap_relative} Member reviewed HEAD lines differ from FINAL.md")
        verdict = _line_value(gap, "Gap verdict:")
        if verdict not in {"pass", "blocked"}:
            raise HandoffError(f"{gap_relative} Gap verdict is invalid")
        risk = _line_value(gap, "Risk:")
        if (
            _normalize_ws(heading.group("risk")).casefold()
            != _normalize_ws(risk).casefold()
        ):
            raise HandoffError(
                f"{gap_relative} heading risk does not match Risk field"
            )
        _line_value(gap, "Waves checked:")
        checked = _section(gap, "Checked evidence")
        check = _source_field(checked, "Check", gap_relative)
        observed = _source_field(checked, "Observed", gap_relative)
        reference = _source_field(checked, "Reference", gap_relative)
        if check.casefold() == "none" and reference.casefold() == "none":
            raise HandoffError(f"{gap_relative} lacks a Check or Reference")
        if observed.casefold() == "none":
            raise HandoffError(f"{gap_relative} lacks an Observed result")
        finding = _section(gap, "Finding")
        found_value = _source_field(finding, "Found", gap_relative)
        fix_direction = _source_field(finding, "Fix direction", gap_relative)
        if found_value.casefold() == "none":
            raise HandoffError(f"{gap_relative} lacks a Finding")
        if verdict == "pass" and fix_direction.casefold() != "none":
            raise HandoffError(f"{gap_relative} pass must use Fix direction: none")
        if verdict == "blocked" and fix_direction.casefold() == "none":
            raise HandoffError(f"{gap_relative} blocked verdict lacks a fix direction")
        gaps[number] = verdict

    expected_gaps = list(range(1, len(gaps) + 1))
    if sorted(gaps) != expected_gaps or not gaps:
        raise HandoffError("final gap artifacts must be present and contiguous from 1")
    if overall == "pass" and any(verdict != "pass" for verdict in gaps.values()):
        raise HandoffError("FINAL.md Overall verdict is pass while a final gap is blocked")
    all_evidence_passes = (
        all(verdict == "met" for verdict in verdicts.values())
        and all(verdict == "pass" for verdict in gaps.values())
    )
    expected_overall = "pass" if all_evidence_passes else "blocked"
    if overall != expected_overall:
        raise HandoffError(
            f"FINAL.md Overall verdict must be {expected_overall} for its SC and gap verdicts"
        )
    return {
        "phase": "ship",
        "criteria": expected,
        "verdict": overall,
        "reviewed_head": reviewed_head,
        "gaps": sorted(gaps),
    }


def _reopened_patch_plan(root: Path, project_dir: str) -> bool:
    """Whether the current stay in plan began with `patch plan reopened`.

    Every event is logged under the phase it leaves the track in, so the
    trailing run of `plan` log entries is the current stay in plan; its first
    entry is the transition into plan. `planning resumed` after a blocked
    patch planner stays inside that run.
    """

    try:
        _state, text, _path = load_state(root.resolve(), project_dir)
    except PipelineStateError as error:
        raise HandoffError(str(error)) from error
    entries = []
    for line in (_common.section_body(text, "Log") or "").splitlines():
        parts = line.split(" — ", 2)
        if line.startswith("- ") and len(parts) == 3:
            entries.append((parts[1].strip(), " ".join(parts[2].split())))
    stay = []
    for phase, event in reversed(entries):
        if phase != "plan":
            break
        stay.append(event)
    return bool(stay) and stay[-1] == "patch plan reopened"


def validate_patch_findings(
    root: Path, project_dir: str = DEFAULT_PROJECT_DIR
) -> Dict[str, object]:
    """Validate the review-to-patch hand-off and return its summary."""

    accepted = {("ship", "blocked")}
    if _reopened_patch_plan(root, project_dir):
        # Patch step 1 moves ship/blocked to plan/active before step 2 runs
        # this check, and a blocked patch planner resumes into plan/active.
        accepted.add(("plan", "active"))
    _require_state_one_of(root, accepted, project_dir)
    handoff = _read(root, f"{project_dir}/review/PATCH-FINDINGS.md")
    reviewed_head = _reviewed_head(handoff, "PATCH-FINDINGS.md")
    if _line_value(handoff, "State:") != "ship/blocked":
        raise HandoffError("PATCH-FINDINGS.md names the wrong state")

    blocks = _finding_blocks(handoff)
    if not blocks:
        raise HandoffError("PATCH-FINDINGS.md has no findings")
    source_pattern = _source_pattern(project_dir)
    ids = []
    sources = []
    for heading, block in blocks:
        match = FINDING_PATTERN.fullmatch(heading)
        if not match:
            raise HandoffError("patch finding headings must use P### ids")
        finding_id = match.group("id")
        ids.append(finding_id)
        source = _field(block, "Source").strip("`")
        if not source_pattern.fullmatch(source):
            raise HandoffError(f"invalid patch finding source: {source}")
        source_text = _read(root, source)
        source_head = _reviewed_head(source_text, source)
        if source_head != reviewed_head:
            raise HandoffError(f"{source} Reviewed HEAD differs from PATCH-FINDINGS.md")
        if source.endswith("FINAL.md"):
            if _line_value(source_text, "Overall verdict:") != "blocked":
                raise HandoffError("FINAL.md is not a blocked finding source")
        elif _line_value(source_text, "Gap verdict:") != "blocked":
            raise HandoffError(f"{source} is not a blocked finding source")
        locator = _field(block, "Locator")
        evidence = _field(block, "Evidence")
        fix_direction = _field(block, "Fix direction")
        source_evidence, source_fix_direction = _source_repair_fields(
            source, source_text, locator
        )
        if evidence != source_evidence:
            evidence_field = "Finding" if source.endswith("FINAL.md") else "Found"
            raise HandoffError(
                f"{source} locator {locator} Evidence must equal the source's "
                f"{evidence_field} field; copy it verbatim: {source_evidence!r}"
            )
        if fix_direction != source_fix_direction:
            raise HandoffError(
                f"{source} locator {locator} Fix direction must equal the source's "
                f"Fix direction field; copy it verbatim: {source_fix_direction!r}"
            )
        sources.append(source)

    expected_ids = [f"P{number:03d}" for number in range(1, len(ids) + 1)]
    if ids != expected_ids:
        raise HandoffError("patch finding ids must be contiguous and ordered")
    return {
        "phase": "ship",
        "reviewed_head": reviewed_head,
        "findings": ids,
        "sources": sorted(set(sources)),
    }


def parser() -> argparse.ArgumentParser:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument(
        "phase",
        choices=(
            "intent",
            "research",
            "decide",
            "roadmap",
            "charter-correction",
            "patch",
            "plan",
            "wave",
            "final",
            "effective-contract",
        ),
    )
    argument_parser.add_argument("--repo", type=Path, required=True)
    argument_parser.add_argument(
        "--project-dir",
        type=_project_dir,
        default=DEFAULT_PROJECT_DIR,
        help=(
            "relative POSIX-style project directory under --repo that holds the "
            "per-milestone artifacts (default: .project)"
        ),
    )
    argument_parser.add_argument(
        "--review",
        default="",
        help="repo-relative wave review path (required for phase wave)",
    )
    return argument_parser


def effective_contract(root: Path, project_dir: str = DEFAULT_PROJECT_DIR) -> Dict[str, object]:
    """The currently effective obligations, separated from deferrals (#477).

    Per owned success criterion: the original text, the subclaims current
    reviews exclude under approved corrections, and the resulting state —
    `original-claim` (nothing excluded) or `retained-scope` (at least one
    cited exclusion). Claim dispositions from current reviews list the
    claims, the cited correction, and `deferred`. The view derives only
    from the current INTENT Corrections and review files; superseded task
    history stays untouched.
    """
    intent = _read(root, _intent_path(project_dir))
    criteria = _success_criteria(intent)
    corrections = _corrections(intent)
    excluded_under: Dict[str, list] = {sc_id: [] for sc_id in criteria}
    dispositions: list = []
    review_dir = root / project_dir / "review"
    if review_dir.is_dir() and not review_dir.is_symlink():
        named = [
            (match.group("wave"), match.group("lens") or "", int(match.group("cycle")), path)
            for path in sorted(review_dir.iterdir())
            if path.is_file()
            and (match := WAVE_REVIEW_NAME.fullmatch(path.name)) is not None
        ]
        latest = {}
        for wave, lens, cycle, path in named:
            key = (wave, lens)
            if key not in latest or cycle > latest[key][0]:
                latest[key] = (cycle, path)
        for path in sorted((entry[1] for entry in latest.values()), key=lambda item: item.name):
            current_sc = None
            for line in _strip_comments(path.read_text(encoding="utf-8")).splitlines():
                heading = WAVE_SC_HEADING.fullmatch(line.strip())
                if heading is not None:
                    current_sc = heading.group(1)
                    continue
                excluded = EXCLUDED_BY_LINE.fullmatch(line.strip())
                if excluded is not None:
                    if current_sc in excluded_under and excluded.group("correction") in corrections:
                        excluded_under[current_sc].append({
                            "review": path.name,
                            "correction": excluded.group("correction"),
                            "subclaim": excluded.group("subclaim"),
                        })
                    continue
                disposition = CLAIM_DISPOSITION_LINE.fullmatch(line.strip())
                if disposition is not None and re.search(r"[A-Za-z]", disposition.group("authority")):
                    authority = " ".join((disposition.group("authority"), disposition.group("reason")))
                    cited = CORRECTION_CITATION.findall(authority)
                    if not cited or not all(correction in corrections for correction in cited):
                        continue
                    dispositions.append({
                        "state": "deferred",
                        "review": path.name,
                        "claims": [
                            f"{task}/{kind}{number}"
                            for task, kind, number
                            in CLAIM_ID_IN_REVIEW.findall(disposition.group("ids"))
                        ],
                        "corrections": cited,
                        "reason": disposition.group("reason"),
                    })
    effective = [
        {
            "criterion": sc_id,
            "original": text,
            "state": "retained-scope" if excluded_under[sc_id] else "original-claim",
            "excluded": excluded_under[sc_id],
        }
        for sc_id, text in criteria.items()
    ]
    return {
        "command": "effective-contract",
        "corrections": corrections,
        "criteria": effective,
        "dispositions": dispositions,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    arguments = parser().parse_args(argv)
    try:
        repo = arguments.repo.resolve()
        if arguments.phase == "wave":
            result = validate_wave(repo, arguments.project_dir, arguments.review)
        elif arguments.phase == "effective-contract":
            result = effective_contract(repo, arguments.project_dir)
        else:
            validators = {
                "intent": validate_intent,
                "research": validate_research,
                "decide": validate_decide,
                "roadmap": validate_roadmap,
                "charter-correction": validate_charter_correction,
                "patch": validate_patch_findings,
                "plan": validate_plan,
                "final": validate_final,
            }
            result = validators[arguments.phase](repo, arguments.project_dir)
    except HandoffError as error:
        print(f"handoff validation failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
