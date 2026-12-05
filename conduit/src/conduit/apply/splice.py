"""Splice a rewritten function (+ optional imports) into a source file."""

from __future__ import annotations

import ast
import difflib
import json
import re
import textwrap
from dataclasses import dataclass

from conduit.apply.models import ContextPack


class PatchError(ValueError):
    pass


@dataclass(frozen=True)
class ModelEdit:
    function_source: str
    new_imports: tuple[str, ...]
    #: ``(line, old line text, new line text)`` for lines outside the rewritten
    #: function that still use a name the change removes. ``old`` is filled in
    #: by ``resolve_line_edits`` so a later rebuild finds the line by its text.
    line_edits: tuple[tuple[int, str, str], ...] = ()
    tests: tuple[str, ...] = ()


def _parse_tests_field(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        item = value.strip()
        return (item,) if item else ()
    if isinstance(value, list):
        return tuple(str(item).strip() for item in value if str(item).strip())
    raise PatchError("tests must be a list of strings or a string")


def parse_model_edit(text: str) -> ModelEdit:
    """Parse ``function_source`` + ``new_imports`` from JSON or fenced blocks."""
    raw = (text or "").strip()
    if not raw:
        raise PatchError("model reply is empty")

    candidate = raw
    fenced_json = re.search(
        r"```(?:json)?\s*\n(.*?)```", raw, re.DOTALL | re.IGNORECASE
    )
    if fenced_json:
        candidate = fenced_json.group(1).strip()
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and "function_source" in data:
        imports = data.get("new_imports") or []
        if isinstance(imports, str):
            import_lines = tuple(
                line.strip() for line in imports.splitlines() if line.strip()
            )
        elif isinstance(imports, list):
            import_lines = tuple(
                str(item).strip() for item in imports if str(item).strip()
            )
        else:
            raise PatchError("new_imports must be a list of strings or a string")
        edits: list[tuple[int, str, str]] = []
        for item in data.get("line_edits") or []:
            if (
                not isinstance(item, dict)
                or not str(item.get("line", "")).strip().isdigit()
            ):
                raise PatchError(
                    'line_edits items must be {"line": N, "new": "<the full new line>"}'
                )
            edits.append((int(str(item["line"]).strip()), "", str(item.get("new", ""))))
        tests = _parse_tests_field(data.get("tests"))
        return ModelEdit(
            function_source=str(data["function_source"]),
            new_imports=import_lines,
            line_edits=tuple(edits),
            tests=tests,
        )

    blocks = re.findall(
        r"```(?:python|py)?\s*\n(.*?)```", raw, re.DOTALL | re.IGNORECASE
    )
    if blocks:
        function_source = blocks[0].strip("\n")
        import_lines: tuple[str, ...] = ()
        if len(blocks) > 1:
            import_lines = tuple(
                line.strip() for line in blocks[1].splitlines() if line.strip()
            )
        return ModelEdit(function_source=function_source, new_imports=import_lines)

    raise PatchError(
        "model reply must be JSON with function_source and new_imports, "
        "or fenced python blocks for the function (and optional imports)"
    )


def validate_function_source(function_source: str, *, expected_name: str) -> str:
    """Require a single top-level function with ``expected_name``; return text + newline.

    A method comes back indented as it sits in its class; it is dedented here
    and re-indented to the original def when spliced. An empty
    ``expected_name`` is a module-level statement: any statements that parse,
    or nothing to delete it.
    """
    text = textwrap.dedent(function_source.strip("\n")) + "\n"
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise PatchError(f"rewritten function does not parse: {exc}") from exc
    if not expected_name:
        # An empty rewrite deletes the statement (an import nothing needs).
        return text if tree.body else ""
    defs = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    if len(defs) != 1 or len(tree.body) != 1:
        raise PatchError(
            "function_source must contain exactly one top-level function definition"
        )
    if defs[0].name != expected_name:
        raise PatchError(
            f"function_source defines {defs[0].name!r}, expected {expected_name!r}"
        )
    return text


def resolve_line_edits(pack: ContextPack, edit: ModelEdit) -> ModelEdit:
    """Pin each line edit to the text of the line it replaces.

    Only a line listed in ``removed_name_uses`` outside the rewritten function
    may change, one line for one line."""
    if not edit.line_edits:
        return edit
    allowed = {
        item["line"]
        for item in pack.removed_name_uses
        if not item.get("in_this_function")
    }
    lines = pack.full_source.splitlines()
    resolved: list[tuple[int, str, str]] = []
    for line, old, new in edit.line_edits:
        if old:
            resolved.append((line, old, new))
            continue
        if line not in allowed or not 0 < line <= len(lines):
            raise PatchError(
                f"line_edits may only change lines listed in removed_name_uses outside this function (got line {line})"
            )
        if "\n" in new.strip("\n") or not new.strip():
            raise PatchError(f"line_edits line {line}: give one full replacement line")
        resolved.append((line, lines[line - 1], new.strip("\n")))
    return ModelEdit(
        edit.function_source, edit.new_imports, tuple(resolved), edit.tests
    )


def _apply_line_edits(
    lines: list[str], edits: tuple[tuple[int, str, str], ...], skip: tuple[int, int]
) -> list[str]:
    """Replace each pinned line (outside ``skip``, 0-based [start, end)), nearest
    its recorded number. A line no longer there was rewritten since: left alone."""
    out = list(lines)
    for line, old, new in edits:
        hits = [
            index
            for index, text in enumerate(out)
            if not skip[0] <= index < skip[1]
            and text.rstrip("\r\n") == old.rstrip("\r\n")
        ]
        if not hits:
            continue
        index = min(hits, key=lambda at: abs(at + 1 - line))
        ending = out[index][len(out[index].rstrip("\r\n")) :] or "\n"
        out[index] = _leading_ws(old) + new.strip() + ending
    return out


def strip_kept_decorators(function_source: str, kept: list[str]) -> str:
    """Drop decorators the model repeated: the def's own stay in the file above it."""
    if not kept:
        return function_source
    try:
        tree = ast.parse(function_source)
    except SyntaxError:
        return function_source
    node = next(
        (
            item
            for item in tree.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        ),
        None,
    )
    if node is None or not node.decorator_list:
        return function_source
    remaining = list(kept)
    drop: set[int] = set()
    for deco in node.decorator_list:
        text = ast.unparse(deco)
        if text in remaining:
            remaining.remove(text)
            drop.update(range(deco.lineno - 1, (deco.end_lineno or deco.lineno)))
    if not drop:
        return function_source
    lines = function_source.splitlines(keepends=True)
    return "".join(line for index, line in enumerate(lines) if index not in drop)


def splice_edit(pack: ContextPack, edit: ModelEdit) -> tuple[str, str]:
    """Return ``(patched_source, unified_diff)`` built by Conduit (not the model)."""
    patched, diff, _span = splice_edit_with_span(pack, edit)
    return patched, diff


def splice_edit_with_span(
    pack: ContextPack, edit: ModelEdit
) -> tuple[str, str, tuple[int, int]]:
    """Like ``splice_edit`` plus the rewritten lines' 1-based span in the patch."""
    new_fn = validate_function_source(
        edit.function_source, expected_name=pack.function_name
    )
    if pack.function_name:
        new_fn = strip_kept_decorators(new_fn, pack.decorators)
    lines = pack.full_source.splitlines(keepends=True)
    start = pack.function_start_line - 1
    end = pack.function_end_line
    lines = _apply_line_edits(lines, edit.line_edits, (start, end))
    original_def = lines[start] if 0 <= start < len(lines) else ""
    indent = _leading_ws(original_def)
    fn_lines = _reindent_function_lines(new_fn, indent) if new_fn else []
    patched_lines = lines[:start] + fn_lines + lines[end:]
    patched = "".join(patched_lines)
    before = patched.count("\n")
    patched = add_imports(patched, edit.new_imports)
    shift = patched.count("\n") - before
    span = (start + 1 + shift, start + shift + max(len(fn_lines), 1))
    try:
        ast.parse(patched)
    except SyntaxError as exc:
        raise PatchError(f"patched file does not parse: {exc}") from exc
    diff = unified_diff_for(pack.file_path, pack.full_source, patched)
    return patched, diff, span


def add_imports(source: str, new_imports: tuple[str, ...]) -> str:
    """Insert import lines after the existing import block; skip duplicates.

    When a new ``from`` import binds a name, that bound name is removed from any
    older ``from <same top-level package>... import`` statement (the whole
    statement is dropped if it becomes empty). Matching uses the bound name
    (``as`` alias when present), so a moved-module remapping does not leave a
    stale import beside the new one.
    """
    if not new_imports:
        return source
    incoming: list[str] = []
    for line in new_imports:
        cleaned = line.strip()
        if not cleaned:
            continue
        if not cleaned.startswith(("import ", "from ")):
            raise PatchError(f"not an import line: {cleaned!r}")
        incoming.append(cleaned)
    if not incoming:
        return source
    # Drop superseded names first so a duplicate new line that replaced an older
    # same-package binding is re-inserted below instead of vanishing entirely.
    source = _drop_superseded_from_imports(source, incoming)
    existing = {_normalize_import(line) for line in _import_lines(source)}
    to_add: list[str] = []
    for cleaned in incoming:
        key = _normalize_import(cleaned)
        if key in existing:
            continue
        existing.add(key)
        to_add.append(cleaned)
    if not to_add:
        return source
    lines = source.splitlines(keepends=True)
    insert_at = _import_block_end(source)
    block = "".join(item + "\n" for item in to_add)
    return "".join(lines[:insert_at]) + block + "".join(lines[insert_at:])


def _new_from_bindings(new_imports: list[str]) -> dict[str, set[str]]:
    """Map top-level package → bound names introduced by new ``from`` imports."""
    out: dict[str, set[str]] = {}
    for line in new_imports:
        try:
            tree = ast.parse(line)
        except SyntaxError:
            continue
        if len(tree.body) != 1 or not isinstance(tree.body[0], ast.ImportFrom):
            continue
        stmt = tree.body[0]
        if stmt.level or not stmt.module:
            continue
        top = stmt.module.split(".", 1)[0]
        bucket = out.setdefault(top, set())
        for alias in stmt.names:
            if alias.name == "*":
                continue
            bucket.add(alias.asname or alias.name)
    return out


def _drop_superseded_from_imports(source: str, new_imports: list[str]) -> str:
    """Remove newly bound names from older same-package ``from`` imports."""
    bindings = _new_from_bindings(new_imports)
    if not bindings:
        return source
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source.splitlines(keepends=True)
    for stmt in sorted(
        (node for node in tree.body if isinstance(node, ast.ImportFrom)),
        key=lambda node: node.lineno,
        reverse=True,
    ):
        if stmt.level or not stmt.module or stmt.module == "__future__":
            continue
        bound_new = bindings.get(stmt.module.split(".", 1)[0])
        if not bound_new or any(alias.name == "*" for alias in stmt.names):
            continue
        kept = [
            alias
            for alias in stmt.names
            if (alias.asname or alias.name) not in bound_new
        ]
        if len(kept) == len(stmt.names):
            continue
        start = stmt.lineno - 1
        end = stmt.end_lineno or stmt.lineno
        if kept:
            text = ast.unparse(
                ast.ImportFrom(module=stmt.module, names=kept, level=stmt.level)
            )
            ending = lines[end - 1][len(lines[end - 1].rstrip("\r\n")) :] or "\n"
            indent = lines[start][: stmt.col_offset]
            lines[start:end] = [indent + text + ending]
        else:
            del lines[start:end]
    return "".join(lines)


def unified_diff_for(path: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _reindent_function_lines(function_source: str, indent: str) -> list[str]:
    lines = function_source.splitlines()
    non_empty = [line for line in lines if line.strip()]
    common = min((len(line) - len(line.lstrip(" \t")) for line in non_empty), default=0)
    out: list[str] = []
    for line in lines:
        stripped = line[common:] if len(line) >= common else line.lstrip(" \t")
        if stripped.strip():
            out.append(indent + stripped + "\n")
        else:
            out.append("\n")
    return out or [indent + "pass\n"]


def dedupe_added_imports(
    original: str, patched: str, span: tuple[int, int]
) -> tuple[str, tuple[int, int]]:
    """Drop module-level imports the rewrite duplicated; keep the first copy.

    Only removes a top-level import that is identical (normalized names/aliases)
    to an earlier top-level import when the extra copy was not already present
    in ``original``. Original duplicates, nested imports (functions / ``try`` /
    ``if TYPE_CHECKING``), and unrelated import order are left alone.
    """
    try:
        old_tree, new_tree = ast.parse(original), ast.parse(patched)
    except SyntaxError:
        return patched, span

    def fingerprints(tree: ast.Module) -> list[tuple[int, int, str]]:
        found: list[tuple[int, int, str]] = []
        for node in tree.body:
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            start = node.lineno
            end = getattr(node, "end_lineno", None) or start
            found.append((start, end, ast.unparse(node)))
        return found

    old_count: dict[str, int] = {}
    for _start, _end, key in fingerprints(old_tree):
        old_count[key] = old_count.get(key, 0) + 1

    seen: dict[str, int] = {}
    drop: set[int] = set()
    for start, end, key in fingerprints(new_tree):
        limit = max(old_count.get(key, 0), 1)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > limit:
            drop.update(range(start, end + 1))
    if not drop:
        return patched, span

    lines = patched.splitlines(keepends=True)
    removed_before = sum(1 for number in drop if number < span[0])
    kept = "".join(line for index, line in enumerate(lines, 1) if index not in drop)
    try:
        ast.parse(kept)
    except SyntaxError:
        return patched, span
    return kept, (span[0] - removed_before, span[1] - removed_before)


def _normalize_import(line: str) -> str:
    return " ".join(line.strip().split())


def _import_lines(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    found: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            start = node.lineno - 1
            end = getattr(node, "end_lineno", node.lineno) or node.lineno
            found.extend(lines[start:end])
    return found


def _import_block_end(source: str) -> int:
    """0-based line index after the last top-level import (or 0)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0
    end = 0
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            end = getattr(node, "end_lineno", node.lineno) or node.lineno
        elif isinstance(node, ast.Expr) and isinstance(
            getattr(node, "value", None), ast.Constant
        ):
            continue
        else:
            break
    return end
