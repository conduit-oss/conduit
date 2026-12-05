from __future__ import annotations

import ast
import difflib
import importlib.machinery
import importlib.util
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ApiCandidate:
    path: str
    signature: str
    score: float
    kept_params: tuple[str, ...] = ()
    dropped_params: tuple[str, ...] = ()
    added_params: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApiDiffEntry:
    old_symbol: str
    old_signature: str
    candidates: tuple[ApiCandidate, ...] = ()


@dataclass(frozen=True)
class _SurfaceMember:
    path: str
    name: str
    kind: str
    signature: str
    params: tuple[str, ...] = ()
    owner: str = ""


def build_api_diff(
    *,
    old_symbols: Sequence[str],
    old_signatures: dict[str, str] | None = None,
    package: str = "",
    old_search_path: Sequence[str | Path] | None = None,
    new_search_path: Sequence[str | Path] | None = None,
    new_inventory: Sequence[str] | None = None,
    limit_per_symbol: int = 5,
) -> tuple[ApiDiffEntry, ...]:
    old_sigs = dict(old_signatures or {})
    old_surface = _surface(package, old_search_path)
    new_surface = _surface(package, new_search_path)
    if not new_surface and new_inventory:
        new_surface = _surface_from_names(new_inventory)
    wanted = [name for name in old_symbols if name]
    if not wanted and old_surface:
        missing = [
            member.path
            for member in old_surface
            if member.kind in {"class", "function", "method"}
            and not _still_present(member, new_surface)
        ]
        wanted = missing
    entries: list[ApiDiffEntry] = []
    seen: set[str] = set()
    for symbol in wanted:
        key = symbol.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        old_member = _lookup(old_surface, key)
        old_sig = old_sigs.get(key) or (old_member.signature if old_member else key)
        old_params = (
            old_member.params
            if old_member is not None
            else _params_from_signature(old_sig)
        )
        old_leaf = key.rsplit(".", 1)[-1]
        candidates = _rank_candidates(
            old_symbol=key,
            old_leaf=old_leaf,
            old_params=old_params,
            new_surface=new_surface,
            inventory=new_inventory or (),
            limit=limit_per_symbol,
        )
        if not candidates and not old_member:
            continue
        entries.append(
            ApiDiffEntry(
                old_symbol=key,
                old_signature=old_sig,
                candidates=tuple(candidates),
            )
        )
    return tuple(entries)


def format_api_diff(entries: Sequence[ApiDiffEntry], *, max_chars: int = 2400) -> str:
    if not entries:
        return ""
    lines = ["sdk_api_diff:"]
    for entry in entries:
        head = f"- {entry.old_symbol}"
        if entry.old_signature and entry.old_signature != entry.old_symbol:
            head += f"  ({entry.old_signature})"
        lines.append(head)
        if not entry.candidates:
            lines.append("    candidates: (none found)")
            continue
        for cand in entry.candidates:
            detail = f"    -> {cand.path}"
            if cand.signature:
                detail += f"  {cand.signature}"
            bits: list[str] = []
            if cand.kept_params:
                bits.append("kept " + ", ".join(cand.kept_params))
            if cand.dropped_params:
                bits.append("dropped " + ", ".join(cand.dropped_params))
            if cand.added_params:
                bits.append("added " + ", ".join(cand.added_params))
            if bits:
                detail += "  [" + "; ".join(bits) + "]"
            lines.append(detail)
    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 20].rstrip() + "\n… (api diff truncated)"


def api_diff_as_dicts(entries: Sequence[ApiDiffEntry]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for entry in entries:
        out.append(
            {
                "old_symbol": entry.old_symbol,
                "old_signature": entry.old_signature,
                "candidates": [
                    {
                        "path": cand.path,
                        "signature": cand.signature,
                        "score": cand.score,
                        "kept_params": list(cand.kept_params),
                        "dropped_params": list(cand.dropped_params),
                        "added_params": list(cand.added_params),
                    }
                    for cand in entry.candidates
                ],
            }
        )
    return out


def _surface(
    package: str, search_path: Sequence[str | Path] | None
) -> list[_SurfaceMember]:
    top = (package or "").strip().lower().replace("-", "_")
    if not top:
        return []
    sources = _package_sources(top, search_path)
    if not sources:
        return []
    members: list[_SurfaceMember] = []
    classes: dict[str, ast.ClassDef] = {}
    for module, text in sources.items():
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                dotted = f"{module}.{node.name}"
                classes[dotted] = node
                classes[node.name] = node
                members.append(
                    _SurfaceMember(
                        path=dotted,
                        name=node.name,
                        kind="class",
                        signature=node.name,
                        owner=module,
                    )
                )
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if item.name.startswith("_") and item.name != "__init__":
                            continue
                        params = _arg_names(item.args)
                        sig = f"{item.name}({ast.unparse(item.args)})"
                        members.append(
                            _SurfaceMember(
                                path=f"{dotted}.{item.name}",
                                name=item.name,
                                kind="method",
                                signature=sig,
                                params=params,
                                owner=dotted,
                            )
                        )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("_"):
                    continue
                params = _arg_names(node.args)
                members.append(
                    _SurfaceMember(
                        path=f"{module}.{node.name}",
                        name=node.name,
                        kind="function",
                        signature=f"{node.name}({ast.unparse(node.args)})",
                        params=params,
                        owner=module,
                    )
                )
    members.extend(_compose_attr_paths(sources, classes, members))
    return members


def _compose_attr_paths(
    sources: dict[str, str],
    classes: dict[str, ast.ClassDef],
    members: Sequence[_SurfaceMember],
) -> list[_SurfaceMember]:
    methods_by_owner: dict[str, list[_SurfaceMember]] = {}
    for member in members:
        if member.kind == "method":
            methods_by_owner.setdefault(member.owner, []).append(member)
    composed: list[_SurfaceMember] = []
    for module, text in sources.items():
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            owner = f"{module}.{node.name}"
            fields = _instance_fields(node)
            for field_name, type_name in fields.items():
                target = classes.get(type_name) or classes.get(f"{module}.{type_name}")
                if target is None:
                    continue
                target_path = f"{module}.{target.name}"
                for method in methods_by_owner.get(target_path, []):
                    if method.name == "__init__":
                        continue
                    path = f"{node.name}().{field_name}.{method.name}"
                    composed.append(
                        _SurfaceMember(
                            path=path,
                            name=method.name,
                            kind="composed",
                            signature=method.signature,
                            params=method.params,
                            owner=owner,
                        )
                    )
    return composed


def _instance_fields(node: ast.ClassDef) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in node.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if item.name != "__init__":
            continue
        for stmt in item.body:
            if not isinstance(stmt, ast.Assign):
                continue
            if len(stmt.targets) != 1:
                continue
            target = stmt.targets[0]
            if not (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
            ):
                continue
            type_name = _call_name(stmt.value)
            if type_name:
                fields[target.attr] = type_name
    return fields


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _surface_from_names(names: Sequence[str]) -> list[_SurfaceMember]:
    out: list[_SurfaceMember] = []
    for name in names:
        text = (name or "").strip()
        if not text:
            continue
        leaf = text.rsplit(".", 1)[-1]
        kind = "class" if leaf[:1].isupper() else "function"
        out.append(
            _SurfaceMember(path=text, name=leaf, kind=kind, signature=leaf, owner="")
        )
    return out


def _still_present(
    member: _SurfaceMember, new_surface: Sequence[_SurfaceMember]
) -> bool:
    return any(
        item.path == member.path or item.path.endswith("." + member.name)
        for item in new_surface
    )


def _lookup(surface: Sequence[_SurfaceMember], symbol: str) -> _SurfaceMember | None:
    want = symbol.strip()
    if not want:
        return None
    for item in surface:
        if item.path == want or item.path.endswith("." + want) or item.name == want:
            return item
    leaf = want.rsplit(".", 1)[-1]
    for item in surface:
        if item.name == leaf:
            return item
    return None


def _rank_candidates(
    *,
    old_symbol: str,
    old_leaf: str,
    old_params: Sequence[str],
    new_surface: Sequence[_SurfaceMember],
    inventory: Sequence[str],
    limit: int,
) -> list[ApiCandidate]:
    scored: list[ApiCandidate] = []
    seen: set[str] = set()
    pool = list(new_surface)
    for name in inventory:
        text = (name or "").strip()
        if not text or any(item.path == text for item in pool):
            continue
        pool.append(
            _SurfaceMember(
                path=text,
                name=text.rsplit(".", 1)[-1],
                kind="inventory",
                signature=text.rsplit(".", 1)[-1],
            )
        )
    old_owner = old_symbol.rsplit(".", 1)[0] if "." in old_symbol else ""
    old_owner_leaf = old_owner.rsplit(".", 1)[-1] if old_owner else ""
    for item in pool:
        if item.path in seen:
            continue
        if item.path == old_symbol:
            continue
        name_score = difflib.SequenceMatcher(
            None, item.name.lower(), old_leaf.lower()
        ).ratio()
        owner_score = 0.0
        if old_owner_leaf and item.owner:
            owner_leaf = item.owner.rsplit(".", 1)[-1]
            owner_score = difflib.SequenceMatcher(
                None, owner_leaf.lower(), old_owner_leaf.lower()
            ).ratio()
        path_score = difflib.SequenceMatcher(
            None, item.path.lower(), old_symbol.lower()
        ).ratio()
        kept, dropped, added = _param_delta(old_params, item.params)
        param_score = 0.0
        if old_params or item.params:
            union = max(1, len(set(old_params) | set(item.params)))
            param_score = len(kept) / union
        method_bonus = 0.35 if item.name == old_leaf else 0.0
        composed_bonus = (
            0.15 if item.kind == "composed" and item.name == old_leaf else 0.0
        )
        score = (
            0.45 * name_score
            + 0.2 * owner_score
            + 0.15 * path_score
            + 0.2 * param_score
            + method_bonus
            + composed_bonus
        )
        if score < 0.35 and item.name != old_leaf:
            continue
        seen.add(item.path)
        scored.append(
            ApiCandidate(
                path=item.path,
                signature=item.signature,
                score=round(score, 4),
                kept_params=tuple(kept),
                dropped_params=tuple(dropped),
                added_params=tuple(added),
            )
        )
    scored.sort(key=lambda item: (-item.score, item.path))
    return scored[: max(1, limit)]


def _param_delta(
    old_params: Sequence[str], new_params: Sequence[str]
) -> tuple[list[str], list[str], list[str]]:
    old = [name for name in old_params if name not in {"self", "cls"}]
    new = [name for name in new_params if name not in {"self", "cls"}]
    old_set = set(old)
    new_set = set(new)
    kept = [name for name in old if name in new_set]
    dropped = [name for name in old if name not in new_set]
    added = [name for name in new if name not in old_set]
    return kept, dropped, added


def _arg_names(args: ast.arguments) -> tuple[str, ...]:
    names: list[str] = []
    for arg in list(args.posonlyargs) + list(args.args):
        names.append(arg.arg)
    if args.vararg is not None:
        names.append(args.vararg.arg)
    for arg in args.kwonlyargs:
        names.append(arg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return tuple(names)


def _params_from_signature(signature: str) -> tuple[str, ...]:
    text = (signature or "").strip()
    if "(" not in text or ")" not in text:
        return ()
    inside = text[text.find("(") + 1 : text.rfind(")")]
    if not inside.strip():
        return ()
    names: list[str] = []
    for part in inside.split(","):
        token = part.strip()
        if not token or token.startswith("*"):
            continue
        token = token.split(":", 1)[0].strip()
        token = token.split("=", 1)[0].strip()
        if token:
            names.append(token)
    return tuple(names)


def _package_sources(
    top: str, search_path: Sequence[str | Path] | None
) -> dict[str, str]:
    try:
        if search_path is None:
            spec = importlib.util.find_spec(top)
        else:
            paths = [str(Path(item)) for item in search_path]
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
