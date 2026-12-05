from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from conduit.apply.testmap import (
    LineHitMap,
    importing_js_test_files,
    importing_test_files,
    known_test_files,
    module_names_for_js_paths,
    module_names_for_paths,
)
from conduit.apply.testrun import select_tests


@dataclass
class IterationTests:
    command: str | None
    targets: list[str] = field(default_factory=list)
    reason: str = ""
    mapped: list[str] = field(default_factory=list)
    requested: list[str] = field(default_factory=list)
    why: str = ""

    @property
    def scope(self) -> str:
        if self.command:
            return "targeted"
        return f"full({self.reason})" if self.reason else "full"

    def feedback_note(self) -> str:
        if self.command:
            shown = ", ".join(self.targets[:20])
            if len(self.targets) > 20:
                shown += f" (+{len(self.targets) - 20} more)"
            detail = self.why or "mapped covering tests"
            return f"Tests run (targeted): {shown}\nWhy selected: {detail}"
        detail = self.reason or "full suite"
        return f"Tests run: full suite ({detail})"


def validate_requested_tests(
    root: Path,
    requested: Sequence[str] | None,
    known_nodes: Collection[str] | None = None,
) -> list[str]:
    if not requested:
        return []
    files = known_test_files(root)
    nodes = {str(item) for item in (known_nodes or ())}
    kept: list[str] = []
    seen: set[str] = set()
    for raw in requested:
        item = str(raw or "").strip().replace("\\", "/")
        if not item or item in seen:
            continue
        file_part = item.split("::", 1)[0].rstrip(":")
        ok = item in nodes or item in files or file_part in files
        if not ok and file_part:
            candidate = root / file_part
            ok = candidate.is_file() and (
                file_part in files
                or file_part.endswith(
                    (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
                )
            )
            if ok and file_part.endswith(".py"):
                name = Path(file_part).name
                ok = name.startswith("test_") or name.endswith("_test.py")
        if not ok:
            continue
        seen.add(item)
        kept.append(item)
    return kept


def _append_unique(dest: list[str], items: Sequence[str]) -> None:
    for item in items:
        if not item:
            continue
        if item in dest:
            continue
        if item.endswith("::") and any(existing.startswith(item) for existing in dest):
            continue
        if any(
            item.startswith(existing) for existing in dest if existing.endswith("::")
        ):
            continue
        dest.append(item)


def mapped_tests_for_changes(
    root: Path,
    changed_lines: dict[str, set[int]] | None,
    line_hits: LineHitMap | None = None,
    *,
    changed_paths: set[str] | None = None,
) -> list[str]:
    mapped: list[str] = []
    hits = line_hits or LineHitMap()
    changes = {
        path.replace("\\", "/"): set(lines)
        for path, lines in (changed_lines or {}).items()
    }
    paths = {path.replace("\\", "/") for path in (changed_paths or set())} | set(
        changes
    )
    if hits.collected or hits.lines:
        _append_unique(mapped, hits.tests_for_changes(changes))
        modules = module_names_for_paths(set(changes) | paths)
        _append_unique(mapped, importing_test_files(root, modules))
    js_modules = module_names_for_js_paths(paths)
    _append_unique(mapped, importing_js_test_files(root, js_modules))
    return mapped


def select_iteration_tests(
    cmd: str,
    root: Path,
    *,
    changed_lines: dict[str, set[int]] | None = None,
    line_hits: LineHitMap | None = None,
    changed_paths: set[str] | None = None,
    requested: Sequence[str] | None = None,
    known_nodes: Collection[str] | None = None,
) -> IterationTests:
    hits = line_hits or LineHitMap()
    has_map = bool(hits.collected or hits.lines)
    mapped = mapped_tests_for_changes(
        root, changed_lines, hits, changed_paths=changed_paths
    )
    requested_ok = validate_requested_tests(root, requested, known_nodes)
    targets: list[str] = []
    _append_unique(targets, mapped)
    _append_unique(targets, requested_ok)
    if not targets:
        reason = "map-missing" if not has_map else "no-matching-tests"
        return IterationTests(None, [], reason, mapped, requested_ok, why=reason)
    narrowed = select_tests(cmd, targets)
    if not narrowed:
        return IterationTests(
            None, targets, "not-selectable", mapped, requested_ok, why="not-selectable"
        )
    parts: list[str] = []
    if mapped:
        parts.append("covering or import-mapped tests for changed files")
    if requested_ok:
        parts.append("model-requested tests")
    why = "; ".join(parts) if parts else "targeted"
    return IterationTests(narrowed, targets, "targeted", mapped, requested_ok, why=why)
