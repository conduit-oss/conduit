from __future__ import annotations

import ast
import importlib
import importlib.machinery
import importlib.util
import inspect
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from conduit.apply.api_diff import (
    ApiDiffEntry,
    api_diff_as_dicts,
    build_api_diff,
    format_api_diff,
)
from conduit.apply.context import (
    ContextError,
    enclosing_function,
    module_imports,
    module_statement,
)
from conduit.apply.inventory import build_inventory, format_inventory_line
from conduit.apply.signatures import format_usage_example_block, usage_examples_for

ENV_TOKEN_LIMIT = "CONDUIT_CONTEXT_TOKEN_LIMIT"
DEFAULT_TOKEN_LIMIT = 8_000
CALL_SITE_RADIUS = 15


@dataclass(frozen=True)
class BundleChange:
    kind: str
    old: str
    new: str
    detail: str = ""


@dataclass(frozen=True)
class BundleGuide:
    text: str
    examples: tuple[str, ...] = ()


@dataclass(frozen=True)
class BundleSite:
    path: str
    line: int
    expr: str = ""
    symbol: str = ""
    function_name: str = ""
    function_source: str = ""
    function_signature: str = ""
    imports: str = ""
    downstream: tuple[dict[str, Any], ...] = ()
    edited: bool = False
    call_site_snippet: str = ""
    test_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class SignatureInfo:
    signature: str
    return_type: str = ""


@dataclass(frozen=True)
class NarrowingSlice:
    sites: tuple[BundleSite, ...] = ()
    change: BundleChange | None = None


@dataclass(frozen=True)
class ProjectContext:
    root: Path
    test_command: str = ""
    token_limit: int | None = None
    old_search_path: tuple[str | Path, ...] = ()
    new_search_path: tuple[str | Path, ...] = ()
    protected_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContextBundle:
    change: BundleChange
    guide: BundleGuide
    sites: tuple[BundleSite, ...]
    old_signatures: dict[str, SignatureInfo]
    new_signatures: dict[str, SignatureInfo]
    test_command: str
    protected_paths: tuple[str, ...]
    approx_tokens: int
    sdk_inventory: tuple[str, ...] = ()
    new_usage_example: str = ""
    api_diff: tuple[ApiDiffEntry, ...] = ()
    api_diff_text: str = ""


def build_context_bundle(packet: Any, slice_: Any, project: Any) -> ContextBundle:
    packet_map = _as_mapping(packet)
    project_ctx = _coerce_project(project)
    sites_in, change = _coerce_slice(slice_, packet_map)
    guide = _guide_from_packet(packet_map)
    root = project_ctx.root
    assembled = tuple(_assemble_site(root, site) for site in sites_in)
    symbols = _symbols_for(packet_map, assembled, change)
    package = str(packet_map.get("package") or "")
    old_sigs = introspect_signatures(
        symbols,
        search_path=project_ctx.old_search_path or None,
        package=package,
    )
    new_sigs = introspect_signatures(
        symbols,
        search_path=project_ctx.new_search_path or None,
        package=package,
    )
    test_command = project_ctx.test_command
    protected = _protected_paths(packet_map, project_ctx, root)
    sdk_inventory = _sdk_inventory_for(
        package, symbols, assembled, change, project_ctx.new_search_path
    )
    new_usage_example = _usage_example_for(symbols, change, project_ctx.new_search_path)
    api_diff = _api_diff_for(
        package,
        symbols,
        change,
        old_sigs,
        project_ctx.old_search_path,
        project_ctx.new_search_path,
        sdk_inventory,
    )
    api_diff_text = format_api_diff(api_diff)
    limit = _token_limit(project_ctx)
    sites = assembled
    guide_out = guide
    usage_out = new_usage_example
    tokens = _estimate_tokens(
        change,
        guide_out,
        sites,
        old_sigs,
        new_sigs,
        test_command,
        protected,
        sdk_inventory,
        usage_out,
        api_diff_text,
    )
    if limit is not None and tokens > limit:
        guide_out, usage_out, sites, api_diff_text = _fit_to_budget(
            change,
            guide_out,
            sites,
            old_sigs,
            new_sigs,
            test_command,
            protected,
            limit,
            sdk_inventory,
            usage_out,
            api_diff,
            api_diff_text,
        )
        tokens = _estimate_tokens(
            change,
            guide_out,
            sites,
            old_sigs,
            new_sigs,
            test_command,
            protected,
            sdk_inventory,
            usage_out,
            api_diff_text,
        )
    return ContextBundle(
        change=change,
        guide=guide_out,
        sites=sites,
        old_signatures=old_sigs,
        new_signatures=new_sigs,
        test_command=test_command,
        protected_paths=protected,
        approx_tokens=tokens,
        sdk_inventory=sdk_inventory,
        new_usage_example=usage_out,
        api_diff=api_diff,
        api_diff_text=api_diff_text,
    )


def introspect_signatures(
    symbols: Iterable[str],
    *,
    search_path: Sequence[str | Path] | None = None,
    package: str = "",
) -> dict[str, SignatureInfo]:
    out: dict[str, SignatureInfo] = {}
    paths = [Path(item) for item in search_path] if search_path else None
    for symbol in symbols:
        if not symbol or symbol in out:
            continue
        info = _introspect_one(symbol, paths)
        if info is None and package:
            info = _introspect_one(_qualify(package, symbol), paths)
        if info is not None:
            out[symbol] = info
    return out


def _introspect_one(
    symbol: str, search_path: Sequence[Path] | None
) -> SignatureInfo | None:
    live = _live_signature(symbol, search_path)
    if live is not None:
        return live
    return _ast_signature(symbol, search_path)


def _live_signature(
    symbol: str, search_path: Sequence[Path] | None
) -> SignatureInfo | None:
    parts = [part for part in symbol.split(".") if part]
    if len(parts) < 2:
        return None
    added: list[str] = []
    try:
        if search_path:
            for path in reversed(list(search_path)):
                text = str(path)
                if text not in sys.path:
                    sys.path.insert(0, text)
                    added.append(text)
        module = None
        remainder: list[str] = []
        for index in range(len(parts), 0, -1):
            name = ".".join(parts[:index])
            if importlib.util.find_spec(name) is None:
                continue
            try:
                module = importlib.import_module(name)
            except (ImportError, ModuleNotFoundError, AttributeError, ValueError):
                module = None
                continue
            remainder = parts[index:]
            break
        if module is None:
            return None
        target: Any = module
        for part in remainder:
            target = getattr(target, part)
        if not callable(target):
            return None
        try:
            sig = inspect.signature(target)
        except (TypeError, ValueError):
            return None
        return_type = ""
        annotation = sig.return_annotation
        if annotation is not inspect.Signature.empty:
            return_type = (
                getattr(annotation, "__name__", None)
                or getattr(annotation, "_name", None)
                or str(annotation)
            )
            return_type = return_type.removeprefix("typing.")
        rendered = f"{parts[-1]}{sig}"
        if return_type and "->" not in rendered:
            rendered = f"{rendered} -> {return_type}"
        return SignatureInfo(signature=rendered, return_type=return_type)
    except (ImportError, ModuleNotFoundError, AttributeError, TypeError, ValueError):
        return None
    finally:
        for text in added:
            try:
                sys.path.remove(text)
            except ValueError:
                pass
        if search_path and parts:
            top = parts[0]
            for key in list(sys.modules):
                if key == top or key.startswith(top + "."):
                    sys.modules.pop(key, None)


def _ast_signature(
    symbol: str, search_path: Sequence[Path] | None
) -> SignatureInfo | None:
    parts = [part for part in symbol.split(".") if part]
    if len(parts) < 2:
        return None
    sources = _package_sources(parts[0], search_path)
    if not sources:
        return None
    modules: dict[str, ast.Module] = {}
    for name, text in sources.items():
        try:
            modules[name] = ast.parse(text)
        except SyntaxError:
            continue
    node = _lookup_callable(modules, parts)
    if node is None:
        return None
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    sig = f"{node.name}({ast.unparse(node.args)})"
    return_type = ast.unparse(node.returns) if node.returns is not None else ""
    if return_type:
        sig = f"{sig} -> {return_type}"
    return SignatureInfo(signature=sig, return_type=return_type)


def _package_sources(top: str, search_path: Sequence[Path] | None) -> dict[str, str]:
    try:
        if search_path is None:
            spec = importlib.util.find_spec(top)
        else:
            paths = [str(path) for path in search_path]
            spec = importlib.machinery.PathFinder.find_spec(top, paths)
    except (ImportError, ModuleNotFoundError, ValueError, AttributeError):
        return {}
    if spec is None:
        return {}
    roots: list[Path] = []
    if spec.submodule_search_locations:
        roots.extend(Path(item) for item in spec.submodule_search_locations)
    elif spec.origin and spec.origin not in {"built-in", "frozen"}:
        origin = Path(spec.origin)
        if origin.is_file():
            try:
                return {top: origin.read_text(encoding="utf-8", errors="replace")}
            except OSError:
                return {}
    if not roots:
        return {}
    out: dict[str, str] = {}
    for root in roots:
        if not root.is_dir():
            continue
        init = root / "__init__.py"
        if init.is_file():
            out[top] = _read(init)
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root)
            if any(part.startswith("_") for part in rel.parts[:-1]):
                continue
            if rel.name == "__init__.py":
                parts = list(rel.parts[:-1])
            else:
                if rel.name.startswith("_"):
                    continue
                parts = list(rel.with_suffix("").parts)
            dotted = ".".join([top, *parts]) if parts else top
            out.setdefault(dotted, _read(path))
    return out


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _lookup_callable(
    modules: dict[str, ast.Module], parts: list[str]
) -> ast.AST | None:
    for owner_len in (2, 1):
        if len(parts) < owner_len + 0:
            continue
        tail = parts[-owner_len:]
        found: list[tuple[int, ast.AST]] = []
        for module_name, tree in modules.items():
            node = _lookup_in_module(tree, tail)
            if node is None:
                continue
            shared = _shared_prefix(module_name.split("."), parts)
            found.append((shared, node))
        if found:
            found.sort(key=lambda item: -item[0])
            return found[0][1]
    return None


def _lookup_in_module(tree: ast.Module, tail: list[str]) -> ast.AST | None:
    scope: list[ast.stmt] = list(tree.body)
    for index, name in enumerate(tail):
        last = index == len(tail) - 1
        matches = [
            node
            for node in scope
            if getattr(node, "name", None) == name
            and isinstance(
                node,
                (ast.FunctionDef, ast.AsyncFunctionDef) if last else ast.ClassDef,
            )
        ]
        if not matches:
            return None
        if last:
            return matches[-1]
        scope = list(matches[0].body)
    return None


def _shared_prefix(left: list[str], right: list[str]) -> int:
    count = 0
    for a, b in zip(left, right):
        if a != b:
            break
        count += 1
    return count


def _qualify(package: str, symbol: str) -> str:
    top = package.strip().lower().replace("-", "_")
    if not top or not symbol:
        return symbol
    if symbol == top or symbol.startswith(top + "."):
        return symbol
    return f"{top}.{symbol}"


def _assemble_site(root: Path, site: BundleSite) -> BundleSite:
    path = root / site.path
    if not path.is_file():
        return BundleSite(
            path=site.path,
            line=site.line,
            expr=site.expr,
            symbol=site.symbol,
            edited=site.edited,
            test_files=_test_files_for(root, site),
        )
    source = path.read_text(encoding="utf-8", errors="replace")
    snippet = _call_site_snippet(source, site.line)
    test_files = _test_files_for(root, site)
    try:
        span = enclosing_function(source, site.line) or module_statement(
            source, site.line
        )
    except ContextError:
        return BundleSite(
            path=site.path,
            line=site.line,
            expr=site.expr,
            symbol=site.symbol,
            call_site_snippet=snippet,
            test_files=test_files,
            edited=site.edited,
        )
    if span is None:
        return BundleSite(
            path=site.path,
            line=site.line,
            expr=site.expr,
            symbol=site.symbol,
            call_site_snippet=snippet,
            test_files=test_files,
            edited=site.edited,
        )
    name, body, start, end = span
    signature = _function_signature_text(body, name)
    imports = module_imports(source)
    downstream = _downstream_uses(source, site.line, start, end)
    return BundleSite(
        path=site.path,
        line=site.line,
        expr=site.expr,
        symbol=site.symbol,
        function_name=name,
        function_source=body,
        function_signature=signature,
        imports=imports,
        downstream=downstream,
        edited=site.edited,
        call_site_snippet=snippet,
        test_files=test_files,
    )


def _call_site_snippet(
    source: str, line: int, *, radius: int = CALL_SITE_RADIUS
) -> str:
    lines = source.splitlines()
    if not lines or line <= 0:
        return ""
    start = max(1, line - radius)
    end = min(len(lines), line + radius)
    chunk = lines[start - 1 : end]
    numbered = [f"{start + index}: {text}" for index, text in enumerate(chunk)]
    return "\n".join(numbered)


def _test_files_for(root: Path, site: BundleSite) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()

    def add(rel: str) -> None:
        text = rel.replace("\\", "/")
        if text and text not in seen:
            seen.add(text)
            found.append(text)

    stem = Path(site.path).stem
    module = Path(site.path).with_suffix("").as_posix().replace("/", ".")
    for path in sorted(root.rglob("*.py")):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        name = path.name
        if not (
            name.startswith("test_")
            or name.endswith("_test.py")
            or "/tests/" in f"/{rel}"
            or rel.startswith("tests/")
        ):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if (
            stem
            and (
                f"import {stem}" in text
                or f"from {stem} " in text
                or f"from {module} " in text
                or f"import {module}" in text
            )
        ) or (site.symbol and site.symbol.rsplit(".", 1)[-1] in text):
            add(rel)
    if not found:
        for path in sorted(root.rglob("test_*.py")):
            try:
                add(path.relative_to(root).as_posix())
            except ValueError:
                continue
            if len(found) >= 8:
                break
    return tuple(found[:12])


def _function_signature_text(body: str, name: str) -> str:
    if not body.strip():
        return name
    try:
        tree = ast.parse(body)
    except SyntaxError:
        first = body.splitlines()[0].strip() if body else name
        return first
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            text = f"{'async ' if isinstance(node, ast.AsyncFunctionDef) else ''}def {node.name}({ast.unparse(node.args)})"
            if node.returns is not None:
                text += f" -> {ast.unparse(node.returns)}"
            return text
    return body.splitlines()[0].strip() if body else name


def _downstream_uses(
    source: str, call_line: int, start_line: int, end_line: int
) -> tuple[dict[str, Any], ...]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ()
    lines = source.splitlines()
    bound: set[str] = set()
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if line != call_line:
            continue
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bound.add(target.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.value, ast.Call)
            and isinstance(node.target, ast.Name)
        ):
            bound.add(node.target.id)
    if not bound:
        return ()
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    found: dict[tuple[str, int], dict[str, Any]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Name) or node.id not in bound:
            continue
        if not isinstance(getattr(node, "ctx", None), ast.Load):
            continue
        line = getattr(node, "lineno", None)
        if line is None or line <= call_line or not (start_line <= line <= end_line):
            continue
        parent = parents.get(node)
        kind = "name"
        if isinstance(parent, ast.Attribute) and parent.value is node:
            kind = "attr"
        elif isinstance(parent, ast.Subscript) and parent.value is node:
            kind = "subscript"
        elif isinstance(parent, ast.Call) and parent.func is node:
            kind = "call"
        code = lines[line - 1].strip() if 0 < line <= len(lines) else ""
        found.setdefault(
            (node.id, line),
            {"name": node.id, "line": line, "code": code, "kind": kind},
        )
    return tuple(sorted(found.values(), key=lambda item: (item["line"], item["name"])))


def _guide_from_packet(packet: Mapping[str, Any]) -> BundleGuide:
    text = str(packet.get("notes") or "").strip()
    examples: list[str] = []
    raw_examples = packet.get("examples")
    if isinstance(raw_examples, (list, tuple)):
        for item in raw_examples:
            if isinstance(item, str) and item.strip():
                examples.append(item.strip())
            elif isinstance(item, Mapping):
                snippet = str(item.get("code") or item.get("text") or "").strip()
                if snippet:
                    examples.append(snippet)
    for rule in packet.get("rules") or []:
        if not isinstance(rule, Mapping):
            continue
        reason = str(rule.get("reason") or "").strip()
        if reason and reason not in examples and len(examples) < 8:
            examples.append(reason)
    for effect in packet.get("side_effects") or []:
        if not isinstance(effect, Mapping):
            continue
        detail = str(effect.get("detail") or "").strip()
        if detail and detail not in examples and len(examples) < 8:
            examples.append(detail)
    return BundleGuide(text=text, examples=tuple(examples))


def _change_from_packet(packet: Mapping[str, Any]) -> BundleChange:
    for rule in packet.get("rules") or []:
        if not isinstance(rule, Mapping):
            continue
        rtype = str(rule.get("type") or "")
        if rtype == "AST_CALL_REWRITE":
            return BundleChange(
                kind="method_renamed",
                old=str(rule.get("old_callee") or ""),
                new=str(rule.get("new_callee") or ""),
                detail=str(rule.get("reason") or ""),
            )
        if rtype == "AST_PARAM_RENAME":
            return BundleChange(
                kind="param_renamed",
                old=str(rule.get("old_param") or ""),
                new=str(rule.get("new_param") or ""),
                detail=str(rule.get("reason") or ""),
            )
        if rtype == "AST_PARAM_DROP":
            return BundleChange(
                kind="param_removed",
                old=str(rule.get("param") or ""),
                new="",
                detail=str(rule.get("reason") or ""),
            )
        if rtype == "AST_ATTR_RENAME":
            return BundleChange(
                kind="response_attr_renamed",
                old=str(rule.get("old_attr") or ""),
                new=str(rule.get("new_attr") or ""),
                detail=str(rule.get("reason") or ""),
            )
    package = str(packet.get("package") or "")
    return BundleChange(
        kind="version_bump",
        old=str(packet.get("from_version") or ""),
        new=str(packet.get("to_version") or ""),
        detail=f"{package} {packet.get('from_version') or ''} -> {packet.get('to_version') or ''}".strip(),
    )


def _coerce_slice(
    slice_: Any, packet: Mapping[str, Any]
) -> tuple[tuple[BundleSite, ...], BundleChange]:
    change = _change_from_packet(packet)
    if slice_ is None:
        return (), change
    if isinstance(slice_, NarrowingSlice):
        if slice_.change is not None:
            change = slice_.change
        return tuple(slice_.sites), change
    if hasattr(slice_, "affected"):
        sites: list[BundleSite] = []
        breaks: list[BundleChange] = []
        for item in slice_.affected or ():
            chain = getattr(item, "chain", None)
            item_breaks = getattr(item, "breaks", ()) or ()
            for br in item_breaks:
                breaks.append(
                    BundleChange(
                        kind=str(getattr(br, "kind", "") or ""),
                        old=str(getattr(br, "old", "") or ""),
                        new=str(getattr(br, "new", "") or ""),
                        detail=str(getattr(br, "detail", "") or ""),
                    )
                )
            if chain is None:
                continue
            sites.append(
                BundleSite(
                    path=str(getattr(chain, "call_rel", "") or ""),
                    line=int(getattr(chain, "call_lineno", 0) or 0),
                    expr=str(getattr(chain, "call_expr", "") or ""),
                    symbol=str(
                        getattr(chain, "sdk_method", None)
                        or getattr(chain, "call_symbol", "")
                        or ""
                    ),
                    edited=True,
                )
            )
        if breaks:
            change = breaks[0]
        return tuple(sites), change
    mapping = _as_mapping(slice_)
    raw_change = mapping.get("change")
    if raw_change is not None:
        change = _coerce_change(raw_change)
    elif mapping.get("breaks"):
        first = next(iter(mapping.get("breaks") or ()))
        change = _coerce_change(first)
    raw_sites = mapping.get("sites")
    if raw_sites is None and hasattr(slice_, "sites"):
        raw_sites = slice_.sites
    sites_out: list[BundleSite] = []
    for item in raw_sites or ():
        sites_out.append(_coerce_site(item))
    return tuple(sites_out), change


def _coerce_change(value: Any) -> BundleChange:
    if isinstance(value, BundleChange):
        return value
    mapping = _as_mapping(value)
    return BundleChange(
        kind=str(mapping.get("kind") or ""),
        old=str(mapping.get("old") or ""),
        new=str(mapping.get("new") or ""),
        detail=str(mapping.get("detail") or ""),
    )


def _coerce_site(value: Any) -> BundleSite:
    if isinstance(value, BundleSite):
        return value
    mapping = _as_mapping(value)
    return BundleSite(
        path=str(mapping.get("path") or mapping.get("call_rel") or ""),
        line=int(mapping.get("line") or mapping.get("call_lineno") or 0),
        expr=str(mapping.get("expr") or mapping.get("call_expr") or ""),
        symbol=str(mapping.get("symbol") or mapping.get("sdk_method") or ""),
        function_name=str(mapping.get("function_name") or ""),
        function_source=str(mapping.get("function_source") or ""),
        function_signature=str(mapping.get("function_signature") or ""),
        imports=str(mapping.get("imports") or ""),
        downstream=tuple(mapping.get("downstream") or ()),
        edited=bool(mapping.get("edited", False)),
    )


def _coerce_project(project: Any) -> ProjectContext:
    if isinstance(project, ProjectContext):
        return project
    if isinstance(project, (str, Path)):
        return ProjectContext(root=Path(project))
    mapping = _as_mapping(project)
    root = mapping.get("root")
    if root is None and hasattr(project, "root"):
        root = project.root
    if root is None:
        root = Path(".")
    test_command = (
        mapping.get("test_command")
        if "test_command" in mapping
        else mapping.get("test_cmd")
    )
    if test_command is None and hasattr(project, "test_command"):
        test_command = project.test_command
    if test_command is None and hasattr(project, "test_cmd"):
        test_command = project.test_cmd
    token_limit = mapping.get("token_limit")
    if token_limit is None and hasattr(project, "token_limit"):
        token_limit = project.token_limit
    old_path = mapping.get("old_search_path")
    if old_path is None and hasattr(project, "old_search_path"):
        old_path = project.old_search_path
    new_path = mapping.get("new_search_path")
    if new_path is None and hasattr(project, "new_search_path"):
        new_path = project.new_search_path
    protected = mapping.get("protected_paths")
    if protected is None and hasattr(project, "protected_paths"):
        protected = project.protected_paths
    return ProjectContext(
        root=Path(root),
        test_command=str(test_command or ""),
        token_limit=int(token_limit) if token_limit is not None else None,
        old_search_path=tuple(old_path or ()),
        new_search_path=tuple(new_path or ()),
        protected_paths=tuple(str(item) for item in (protected or ())),
    )


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if value is None:
        return {}
    if hasattr(value, "__dict__"):
        return {
            key: getattr(value, key)
            for key in dir(value)
            if not key.startswith("_") and not callable(getattr(value, key, None))
        }
    return {}


def _symbols_for(
    packet: Mapping[str, Any],
    sites: Sequence[BundleSite],
    change: BundleChange,
) -> list[str]:
    symbols: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        text = (name or "").strip()
        if text and text not in seen:
            seen.add(text)
            symbols.append(text)

    for site in sites:
        add(site.symbol)
    add(change.old)
    add(change.new)
    for rule in packet.get("rules") or []:
        if not isinstance(rule, Mapping):
            continue
        add(str(rule.get("old_callee") or ""))
        add(str(rule.get("new_callee") or ""))
        add(str(rule.get("function_target") or ""))
    return symbols


def _protected_paths(
    packet: Mapping[str, Any], project: ProjectContext, root: Path
) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()

    def add(path: str) -> None:
        text = path.strip().replace("\\", "/")
        if text and text not in seen:
            seen.add(text)
            found.append(text)

    for item in project.protected_paths:
        add(str(item))
    ignore = packet.get("ignore")
    if isinstance(ignore, Mapping):
        for item in ignore.get("paths") or []:
            add(str(item))
    if root.is_dir():
        for path in sorted(root.rglob("test_*.py")):
            add(path.relative_to(root).as_posix())
        for path in sorted(root.rglob("*_test.py")):
            add(path.relative_to(root).as_posix())
        tests_dir = root / "tests"
        if tests_dir.is_dir():
            for path in sorted(tests_dir.rglob("*.py")):
                add(path.relative_to(root).as_posix())
    return tuple(found)


def _token_limit(project: ProjectContext) -> int | None:
    if project.token_limit is not None:
        return project.token_limit if project.token_limit > 0 else None
    raw = os.environ.get(ENV_TOKEN_LIMIT)
    if raw is None or not raw.strip():
        return DEFAULT_TOKEN_LIMIT
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TOKEN_LIMIT
    return value if value > 0 else None


def _sdk_inventory_for(
    package: str,
    symbols: Sequence[str],
    sites: Sequence[BundleSite],
    change: BundleChange,
    search_path: Sequence[str | Path],
) -> tuple[str, ...]:
    if not package:
        return ()
    related = [
        *symbols,
        change.old,
        change.new,
        change.detail,
        *[site.expr for site in sites],
        *[site.symbol for site in sites],
    ]
    imports = "\n".join(site.imports for site in sites if site.imports)
    try:
        names = build_inventory(
            package,
            related=related,
            file_imports=imports,
            search_path=search_path or None,
        )
    except Exception:  # noqa: BLE001
        return ()
    return tuple(names)


def _usage_example_for(
    symbols: Sequence[str],
    change: BundleChange,
    search_path: Sequence[str | Path],
) -> str:
    ordered: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        text = (name or "").strip()
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)

    add(change.new)
    for symbol in symbols:
        add(symbol)
    add(change.old)
    if not ordered or not search_path:
        return ""
    try:
        examples = usage_examples_for(Path(search_path[0]), ordered)
        return format_usage_example_block(examples)
    except Exception:  # noqa: BLE001
        return ""


def _estimate_tokens(
    change: BundleChange,
    guide: BundleGuide,
    sites: Sequence[BundleSite],
    old_signatures: Mapping[str, SignatureInfo],
    new_signatures: Mapping[str, SignatureInfo],
    test_command: str,
    protected_paths: Sequence[str],
    sdk_inventory: Sequence[str] = (),
    new_usage_example: str = "",
    api_diff_text: str = "",
) -> int:
    chunks: list[str] = [
        change.kind,
        change.old,
        change.new,
        change.detail,
        guide.text,
        *guide.examples,
        test_command,
        *protected_paths,
        format_inventory_line(sdk_inventory),
        new_usage_example,
        api_diff_text,
    ]
    for site in sites:
        chunks.extend(
            [
                site.path,
                str(site.line),
                site.expr,
                site.symbol,
                site.function_name,
                site.function_source,
                site.function_signature,
                site.imports,
                site.call_site_snippet,
                *site.test_files,
            ]
        )
        for item in site.downstream:
            chunks.append(str(item.get("code") or ""))
    for table in (old_signatures, new_signatures):
        for symbol, info in table.items():
            chunks.append(symbol)
            chunks.append(info.signature)
            chunks.append(info.return_type)
    total = sum(len(chunk) for chunk in chunks if chunk)
    return max(1, (total + 3) // 4) if total else 0


def _api_diff_for(
    package: str,
    symbols: Sequence[str],
    change: BundleChange,
    old_signatures: Mapping[str, SignatureInfo],
    old_search_path: Sequence[str | Path],
    new_search_path: Sequence[str | Path],
    sdk_inventory: Sequence[str],
) -> tuple[ApiDiffEntry, ...]:
    old_syms = [item for item in symbols if item]
    if change.old and change.old not in old_syms:
        old_syms.insert(0, change.old)
    old_sig_map = {
        name: info.signature for name, info in old_signatures.items() if info.signature
    }
    try:
        return build_api_diff(
            old_symbols=old_syms,
            old_signatures=old_sig_map,
            package=package,
            old_search_path=old_search_path or None,
            new_search_path=new_search_path or None,
            new_inventory=sdk_inventory,
        )
    except Exception:  # noqa: BLE001
        return ()


def _fit_to_budget(
    change: BundleChange,
    guide: BundleGuide,
    sites: Sequence[BundleSite],
    old_signatures: Mapping[str, SignatureInfo],
    new_signatures: Mapping[str, SignatureInfo],
    test_command: str,
    protected_paths: Sequence[str],
    limit: int,
    sdk_inventory: Sequence[str],
    new_usage_example: str,
    api_diff: Sequence[ApiDiffEntry],
    api_diff_text: str,
) -> tuple[BundleGuide, str, tuple[BundleSite, ...], str]:
    guide_out = guide
    usage_out = new_usage_example
    sites_out = tuple(sites)
    diff_text = api_diff_text

    def tokens() -> int:
        return _estimate_tokens(
            change,
            guide_out,
            sites_out,
            old_signatures,
            new_signatures,
            test_command,
            protected_paths,
            sdk_inventory,
            usage_out,
            diff_text,
        )

    if tokens() > limit and usage_out:
        usage_out = ""
    if tokens() > limit and guide_out.examples:
        guide_out = BundleGuide(text=guide_out.text, examples=())
    if tokens() > limit:
        sites_out = _degrade_sites(
            sites_out,
            change,
            guide_out,
            old_signatures,
            new_signatures,
            test_command,
            protected_paths,
            limit,
            sdk_inventory,
            usage_out,
            diff_text,
        )
    if tokens() > limit and diff_text:
        diff_text = format_api_diff(api_diff, max_chars=max(200, limit))
    return guide_out, usage_out, sites_out, diff_text


def ordered_prompt_sections(bundle: ContextBundle) -> dict[str, Any]:
    task = {
        "change": {
            "kind": bundle.change.kind,
            "old": bundle.change.old,
            "new": bundle.change.new,
            "detail": bundle.change.detail,
        },
        "guide": bundle.guide.text,
    }
    api_diff = bundle.api_diff_text or format_api_diff(bundle.api_diff)
    call_sites = [
        {
            "path": site.path,
            "line": site.line,
            "expr": site.expr,
            "symbol": site.symbol,
            "snippet": site.call_site_snippet or site.function_source,
            "imports": site.imports,
        }
        for site in bundle.sites
    ]
    tests = {
        "test_command": bundle.test_command,
        "test_files": sorted(
            {name for site in bundle.sites for name in site.test_files if name}
            | set(bundle.protected_paths)
        ),
    }
    examples = {
        "guide_examples": list(bundle.guide.examples),
        "new_usage_example": bundle.new_usage_example,
        "sdk_inventory": list(bundle.sdk_inventory),
        "api_diff": api_diff_as_dicts(bundle.api_diff),
    }
    return {
        "task": task,
        "api_diff": api_diff,
        "call_sites": call_sites,
        "tests": tests,
        "examples": examples,
    }


def _degrade_sites(
    sites: Sequence[BundleSite],
    change: BundleChange,
    guide: BundleGuide,
    old_signatures: Mapping[str, SignatureInfo],
    new_signatures: Mapping[str, SignatureInfo],
    test_command: str,
    protected_paths: Sequence[str],
    limit: int,
    sdk_inventory: Sequence[str] = (),
    new_usage_example: str = "",
    api_diff_text: str = "",
) -> tuple[BundleSite, ...]:
    current = list(sites)
    distant_indexes = [index for index, site in enumerate(current) if not site.edited]
    for index in distant_indexes:
        site = current[index]
        if not site.function_source and not site.call_site_snippet:
            continue
        current[index] = BundleSite(
            path=site.path,
            line=site.line,
            expr=site.expr,
            symbol=site.symbol,
            function_name=site.function_name,
            function_source="",
            function_signature=site.function_signature or site.function_name,
            imports=site.imports,
            downstream=(),
            edited=False,
            call_site_snippet=site.call_site_snippet,
            test_files=site.test_files,
        )
        tokens = _estimate_tokens(
            change,
            guide,
            current,
            old_signatures,
            new_signatures,
            test_command,
            protected_paths,
            sdk_inventory,
            new_usage_example,
            api_diff_text,
        )
        if tokens <= limit:
            break
    return tuple(current)
