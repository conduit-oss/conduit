from __future__ import annotations

import ast
import builtins
import difflib
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

from conduit.apply.inventory import (
    IMPORTS_FAILURE,
    package_root,
    unknown_sdk_imports,
)
from conduit.apply.signatures import new_release_wheel, unknown_keywords
from conduit.apply.testmap import changed_line_numbers
from conduit.impact.api import Symbol, diff_wheels, load_api

_MAX_SUGGESTIONS = 3
_BUILTIN_NAMES = frozenset(dir(builtins))
SURFACE_STAGE = "surface"
SURFACE_FAILURE = f"{SURFACE_STAGE}: unknown names from"


@lru_cache(maxsize=32)
def _cached_surface(
    dependency: str,
    from_version: str,
    to_version: str,
    fixtures: str,
    allow_network: bool,
) -> tuple[frozenset[str], str]:
    fix = Path(fixtures) if fixtures else None
    new = new_release_wheel(
        dependency, to_version, fixtures=fix, allow_network=allow_network
    )
    if new is None:
        return frozenset(), ""
    old = new_release_wheel(
        dependency, from_version, fixtures=fix, allow_network=allow_network
    )
    if old is not None:
        surviving = getattr(diff_wheels(old, new), "surviving", set()) or set()
        return frozenset(str(name) for name in surviving if name), str(new)
    return frozenset(_surface_from_new(new)), str(new)


def _surface_from_new(wheel: Path) -> set[str]:
    from conduit.impact.api import (
        _index_tree,
        _materialize,
        _module_values,
        _public_aliases,
        _public_imports,
        _public_symbols,
    )

    root = _materialize(Path(wheel))
    after_all = load_api(root, include_private=True)
    index = _index_tree(root)
    aliases = _public_aliases(index, set(after_all))
    after = _public_symbols(after_all, aliases)
    surface = set(after) | {name for names in aliases.values() for name in names}
    surface |= _module_values(index)
    surface |= _public_imports(index)
    return surface


def load_new_surface(
    dependency: str,
    from_version: str,
    to_version: str,
    *,
    fixtures: Path | None = None,
    allow_network: bool = False,
) -> tuple[set[str], Path | None]:
    fix = ""
    if fixtures is not None:
        try:
            fix = str(Path(fixtures).resolve())
        except OSError:
            fix = str(fixtures)
    names, wheel = _cached_surface(
        (dependency or "").lower(),
        from_version or "",
        to_version or "",
        fix,
        bool(allow_network),
    )
    return set(names), Path(wheel) if wheel else None


def clear_surface_cache() -> None:
    _cached_surface.cache_clear()


def surface_findings(
    original: str,
    patched: str,
    span: tuple[int, int],
    *,
    dependency: str,
    from_version: str,
    to_version: str,
    fixtures: Path | None = None,
    allow_network: bool = False,
    symbol: str = "",
    inventory: Iterable[str] = (),
    names_only: bool = False,
) -> list[str]:
    surface, wheel = load_new_surface(
        dependency,
        from_version,
        to_version,
        fixtures=fixtures,
        allow_network=allow_network,
    )
    if not surface and wheel is None:
        return []
    top = package_root(dependency)
    if not top:
        return []
    lines = _focus_lines(original, patched, span)
    findings: list[str] = []
    before_imports = set(unknown_sdk_imports(original, dependency, surface))
    unknown_imports = [
        name
        for name in unknown_sdk_imports(patched, dependency, surface)
        if name not in before_imports
    ]
    if unknown_imports:
        findings.append(
            _import_feedback(
                unknown_imports, inventory, dependency=dependency, surface=surface
            )
        )
    try:
        tree = ast.parse(patched)
    except SyntaxError:
        return findings
    bound = _bound_names(tree)
    api = load_api(wheel) if wheel is not None else {}
    bindings = _sdk_bindings(tree, top)
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0) or 0
        if line not in lines:
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in bound and node.id not in _BUILTIN_NAMES:
                findings.append(_unbound_feedback(node.id, surface, top))
        elif names_only:
            continue
        elif isinstance(node, ast.Attribute):
            chain = _attr_chain(node)
            if not chain:
                continue
            resolved = _resolve_chain(chain, bindings, top)
            if resolved and not _chain_on_surface(resolved, surface, api):
                findings.append(
                    _missing_feedback(resolved, surface, top, kind="attribute")
                )
        elif isinstance(node, ast.Call):
            keywords = tuple(kw.arg for kw in node.keywords if isinstance(kw.arg, str))
            if not keywords:
                continue
            target = _call_target(node, bindings, top, symbol, api)
            if not target:
                continue
            owner, rejected = unknown_keywords(wheel, target, keywords)
            if not rejected and target in api:
                accepted = set(api[target].params) | set(api[target].kwonly)
                rejected = [name for name in keywords if name and name not in accepted]
                owner = owner or ".".join(target.split(".")[-2:])
            if rejected:
                findings.append(
                    _kwarg_feedback(
                        rejected, owner or target, surface, api.get(target), top
                    )
                )
    return _dedupe(findings)


def format_surface_feedback(findings: list[str]) -> str:
    return "\n".join(findings)


def _focus_lines(original: str, patched: str, span: tuple[int, int]) -> set[int]:
    changed = changed_line_numbers(original, patched)
    focused = {n for n in changed if span[0] <= n <= span[1]}
    old_imports = _import_lines(original)
    new_imports = _import_lines(patched)
    for line, text in new_imports.items():
        if old_imports.get(line) != text:
            focused.add(line)
    if not focused:
        focused = set(range(span[0], span[1] + 1)) | set(new_imports)
    return focused


def _import_lines(source: str) -> dict[int, str]:
    out: dict[int, str] = {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return out
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            out[node.lineno] = ast.get_source_segment(source, node) or ""
    return out


def _bound_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                ):
                    names.add(arg.arg)
                if node.args.vararg:
                    names.add(node.args.vararg.arg)
                if node.args.kwarg:
                    names.add(node.args.kwarg.arg)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, ast.alias):
            names.add((node.asname or node.name).split(".")[0])
    return names


def _sdk_bindings(tree: ast.AST, top: str) -> dict[str, str]:
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == top or alias.name.startswith(top + "."):
                    local = alias.asname or alias.name.split(".")[0]
                    bound[local] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                continue
            if node.module != top and not node.module.startswith(top + "."):
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                bound[local] = f"{node.module}.{alias.name}"
    return bound


def _attr_chain(node: ast.Attribute) -> list[str]:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    else:
        return []
    parts.reverse()
    return parts


def _resolve_chain(parts: list[str], bindings: dict[str, str], top: str) -> str:
    if not parts:
        return ""
    head = parts[0]
    if head in bindings:
        base = bindings[head]
        rest = parts[1:]
        return ".".join([base, *rest]) if rest else base
    if head == top or head.startswith(top + "."):
        return ".".join(parts)
    return ""


def _chain_on_surface(resolved: str, surface: set[str], api: dict[str, Symbol]) -> bool:
    if not resolved:
        return True
    if resolved in surface or resolved in api:
        return True
    leaf = resolved.rsplit(".", 1)[-1]
    if leaf in surface:
        return True
    parts = resolved.split(".")
    for depth in range(len(parts), 1, -1):
        prefix = ".".join(parts[:depth])
        if prefix in surface or prefix in api:
            return True
        if any(name == prefix or name.startswith(prefix + ".") for name in surface):
            if depth == len(parts):
                return True
            # Intermediate module/class exists; keep checking full path via suffixes.
            break
    # Accept Class.attr when surface has pkg.Class.attr for any pkg prefix.
    if len(parts) >= 2:
        suffix = ".".join(parts[-2:])
        if any(name == suffix or name.endswith("." + suffix) for name in surface):
            return True
        if any(name.endswith("." + resolved) or name == resolved for name in surface):
            return True
    # Receiver.attr.method style: last two / three segments.
    for n in (3, 2):
        if len(parts) >= n:
            tail = ".".join(parts[-n:])
            if any(
                name.endswith("." + tail) or name == tail for name in (*surface, *api)
            ):
                return True
    return False


def _call_target(
    call: ast.Call,
    bindings: dict[str, str],
    top: str,
    symbol: str,
    api: dict[str, Symbol],
) -> str:
    chain = (
        _attr_chain(call.func)
        if isinstance(call.func, ast.Attribute)
        else ([call.func.id] if isinstance(call.func, ast.Name) else [])
    )
    if not chain:
        return ""
    resolved = _resolve_chain(chain, bindings, top)
    if resolved and resolved in api:
        return resolved
    if symbol and symbol in api:
        return symbol
    for depth in (3, 2, 1):
        if len(chain) < depth:
            continue
        leaf = ".".join(chain[-depth:])
        want = leaf.lower()
        hits = [
            name
            for name in api
            if name.lower() == want or name.lower().endswith("." + want)
        ]
        if len(hits) == 1:
            return hits[0]
        if hits:
            return min(hits, key=lambda item: (item.count("."), len(item)))
    return resolved


def _import_feedback(
    unknown: list[str],
    inventory: Iterable[str],
    *,
    dependency: str,
    surface: set[str],
) -> str:
    top = package_root(dependency) or dependency or "the target SDK"
    pool = [item for item in inventory if item]
    extra = [item for item in sorted(surface) if item and item not in pool]
    pool = pool + extra
    lines = [
        f"{IMPORTS_FAILURE} {top}: import only names from the new SDK release surface."
    ]
    for name in unknown:
        near = _suggestions(name, pool)
        if near:
            lines.append(f"- {name} (did you mean: {', '.join(near)}?)")
        else:
            lines.append(f"- {name}")
    lines.append(
        f"ImportError: cannot import name {unknown[0]!r} from {top!r} (imports stage)."
    )
    return "\n".join(lines)


def _missing_feedback(name: str, surface: set[str], top: str, *, kind: str) -> str:
    near = _suggestions(name, sorted(surface))
    tip = f" (did you mean: {', '.join(near)}?)" if near else ""
    return f"{SURFACE_FAILURE} {top}: {kind} {name} is not on the new SDK surface{tip}"


def _unbound_feedback(name: str, surface: set[str], top: str) -> str:
    near = _suggestions(name, sorted(surface))
    tip = f" (did you mean: {', '.join(near)}?)" if near else ""
    return f"{SURFACE_FAILURE} {top}: name {name!r} is unbound in the rewrite{tip}"


def _kwarg_feedback(
    rejected: list[str],
    owner: str,
    surface: set[str],
    symbol: Symbol | None,
    top: str,
) -> str:
    pool = sorted(surface)
    if symbol is not None:
        pool = list(symbol.params) + list(symbol.kwonly) + pool
    parts = []
    for name in rejected:
        near = _suggestions(name, pool)
        tip = f" (did you mean: {', '.join(near)}?)" if near else ""
        parts.append(f"{name}{tip}")
    joined = ", ".join(parts)
    return (
        f"{SURFACE_FAILURE} {top}: keyword {joined} is not a parameter of "
        f"{owner} on the new SDK surface"
    )


def _suggestions(name: str, pool: list[str]) -> list[str]:
    if not pool:
        return []
    leaf = name.rsplit(".", 1)[-1]
    near = difflib.get_close_matches(name, pool, n=_MAX_SUGGESTIONS, cutoff=0.4)
    if near:
        return near
    near = difflib.get_close_matches(leaf, pool, n=_MAX_SUGGESTIONS, cutoff=0.4)
    if near:
        return near
    leaves = [item.rsplit(".", 1)[-1] for item in pool]
    leaf_hits = difflib.get_close_matches(leaf, leaves, n=_MAX_SUGGESTIONS, cutoff=0.4)
    return [
        next((item for item in pool if item.endswith("." + hit) or item == hit), hit)
        for hit in leaf_hits
    ]


def _dedupe(findings: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in findings:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out
