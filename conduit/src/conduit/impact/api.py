"""Diff the public Python API of two wheels (or unpacked trees)."""

from __future__ import annotations

import ast
import re
import tempfile
import zipfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from conduit.analysis_cache import file_sha256, read_json, write_json
from conduit.impact.model import ApiChange

_SKIP_DIRS = {"tests", "test", "testing", "__pycache__"}
_IDENT = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")


@dataclass(frozen=True)
class Symbol:
    qualname: str
    params: tuple[str, ...]
    kwonly: tuple[str, ...]
    required: tuple[str, ...]
    deprecated: bool
    # How a callable binds: ``instance`` / ``classmethod`` / ``staticmethod``, or
    # empty for module-level functions and class objects.
    binding: str = ""
    # True when the defining node is ``async def`` (coroutine function).
    is_async: bool = False
    #: True when the body is only an unconditional raise (tombstone stub).
    raise_only_stub: bool = False
    #: Identifier tokens from the raised message (filtered later against the surface).
    stub_hints: tuple[str, ...] = ()
    #: Text of the raise message, when this is a raise-only stub.
    stub_message: str = ""


def diff_wheels(old: Path, new: Path) -> list[ApiChange]:
    """Removed, renamed, and signature-changed public callables, plus deprecations."""
    old = Path(old)
    new = Path(new)
    cache_key = _wheel_pair_key(old, new)
    if cache_key is not None:
        hit = read_json("diff", cache_key)
        if isinstance(hit, dict):
            restored = _diff_from_cache(hit)
            if restored is not None:
                return restored
    old_root = _materialize(old)
    new_root = _materialize(new)
    old_hash = file_sha256(old) if cache_key else None
    new_hash = file_sha256(new) if cache_key else None
    before_all = load_api(old_root, include_private=True, content_hash=old_hash)
    after_all = load_api(new_root, include_private=True, content_hash=new_hash)
    old_index = _index_tree(old_root)
    new_index = _index_tree(new_root)
    aliases = _public_aliases(old_index, set(before_all))
    new_aliases = _public_aliases(new_index, set(after_all))
    before = _public_symbols(before_all, aliases)
    after = _public_symbols(after_all, new_aliases)
    new_imports = _public_imports(new_index)
    new_values = _module_values(new_index)
    new_public = set(after) | {name for names in new_aliases.values() for name in names}
    new_public |= new_values
    # Public import bindings survive even when the source is private or unresolved
    # (``from ._impl import _helper as helper``).
    new_public |= new_imports
    # A re-export that still exists under the same public name was moved, not removed.
    aliases = {
        key: tuple(name for name in names if name not in new_public)
        for key, names in aliases.items()
    }
    old_returns = _return_kinds(old_index)
    new_returns = _return_kinds(new_index)
    new_owners = _method_owners(new_index)
    new_return_classes = _return_classes(new_index)
    new_typed = any(kind in _TYPED_KINDS for kind in _class_kinds(new_index).values())
    # Class moved modules (same simple name + overlapping public members): do not
    # treat unchanged members as removed; retarget real member breaks to the new path.
    relocated = _relocated_classes(
        before, after, old_index, new_index, aliases=new_aliases
    )
    changes: list[ApiChange] = []
    for name in sorted(before):
        sym = before[name]
        other = after.get(name)
        if other is None:
            # The defining path moved, but the same public name is still exported
            # (a compatibility star-import, ``from package.sync.collection import *``).
            # A callable that survives only as an import or module value changed
            # kind; that is not a removal (callers may still see a low-severity
            # hit elsewhere when the new binding is not callable).
            # Inherited methods resolved through a base in the new wheel also
            # survive: ``new_owners`` maps subclass.method → base.method.
            if name in new_public:
                continue
            if name not in new_owners:
                relocated_hit = _relocated_removal(
                    name, sym, before, after, relocated, aliases
                )
                if relocated_hit is not None:
                    changes.extend(relocated_hit)
                    continue
                changes.append(
                    _alias(
                        ApiChange(
                            kind="removed",
                            symbol=name,
                            old=name,
                            new="",
                            detail=f"{_short(name)} removed",
                            confidence="high",
                            source="wheel",
                        ),
                        aliases,
                    )
                )
        else:
            # Raise-only stubs are removals, not signature edits. Diffing params
            # would report param_removed (named params vanished into *args/**kwargs)
            # and leave empty candidates while the call still raises.
            if other.raise_only_stub and not sym.raise_only_stub:
                message = (other.stub_message or "").strip()
                detail = f"{_short(name)} removed"
                if message:
                    detail = f"{detail}: {message}"
                changes.append(
                    _alias(
                        ApiChange(
                            kind="removed",
                            symbol=name,
                            old=name,
                            new="",
                            detail=detail,
                            confidence="high",
                            source="wheel",
                        ),
                        aliases,
                    )
                )
            else:
                if other.deprecated and not sym.deprecated:
                    changes.append(
                        _alias(
                            ApiChange(
                                kind="deprecated",
                                symbol=name,
                                old=name,
                                new=name,
                                detail=f"{_short(name)} deprecated",
                                confidence="low",
                                source="wheel",
                            ),
                            aliases,
                        )
                    )
                changes.extend(_alias(item, aliases) for item in _signature(sym, other))
        shape = _response_shape_changed(
            name,
            old_returns,
            new_returns,
            other is None
            and name not in new_owners
            and name not in relocated
            and _relocated_owner(name, relocated) is None,
            new_typed,
            new_owners=new_owners,
        )
        if shape is not None:
            old_kind, new_kind = shape
            attr_qual = name
            if other is None:
                attr_qual = (new_owners or {}).get(name, "") or name
            else:
                inherited = (new_owners or {}).get(name, "")
                if inherited and name not in new_returns:
                    attr_qual = inherited
            fields = _return_type_public_attrs(new_index, attr_qual)
            if _return_type_is_subscriptable(
                new_index,
                attr_qual,
                new_return_classes,
                owners=new_owners,
            ):
                continue
            changes.append(
                _alias(
                    ApiChange(
                        kind="response_shape",
                        symbol=name,
                        old=old_kind,
                        new=new_kind,
                        detail=_response_shape_detail(name, old_kind, new_kind, fields),
                        confidence="medium",
                        source="wheel",
                        attributes=fields,
                    ),
                    aliases,
                )
            )
    old_values = _module_values(old_index)
    callable_names = set(before) | set(after)
    # Value surface for moves: same leaf under another public path is not a removal.
    value_surface = set(new_public) | set(new_values)
    by_relative, by_leaf = _public_suffix_index(value_surface)
    for name in sorted(old_values - new_values):
        if name in callable_names or name in new_public:
            continue
        dest = _unique_relative_leaf_dest(name, value_surface, by_relative=by_relative)
        if dest:
            changes.append(
                ApiChange(
                    kind="moved",
                    symbol=name,
                    old=name,
                    new=dest,
                    detail=f"{_short(name)} moved to {dest}",
                    confidence="high",
                    source="wheel",
                )
            )
            continue
        leaf = name.rsplit(".", 1)[-1]
        leaf_hits = [item for item in by_leaf.get(leaf, ()) if item != name]
        detail = f"{_short(name)} removed"
        if not leaf_hits:
            detail = (
                f"{detail}; no replacement in the new wheel "
                "(use the stdlib or remove the call)"
            )
        changes.append(
            ApiChange(
                kind="removed",
                symbol=name,
                old=name,
                new="",
                detail=detail,
                confidence="high",
                source="wheel",
            )
        )
    # A whole submodule gone from the new wheel: public names under it are
    # removals, unless the same relative leaf lives elsewhere (a move).
    gone_modules = _public_modules(old_index) - _public_modules(new_index)
    changes = _resolve_gone_module_symbols(
        changes,
        gone_modules,
        new_public,
        old_index=old_index,
        new_index=new_index,
        aliases=new_aliases,
    )
    from conduit.impact.candidates import format_symbol_signature, symbol_param_names

    publish = _instance_publish_paths(new_root, after, aliases=new_aliases)
    added_signatures: dict[str, str] = {}
    added_params: dict[str, tuple[str, ...]] = {}
    for name, sym in after.items():
        if name in before:
            continue
        display = publish.get(name, name)
        # Prefer a public re-export over a private defining path for the same symbol.
        display = _prefer_public_display(display, new_aliases)
        # Instance methods collapse onto one access path when re-exported.
        added_signatures.setdefault(
            display, format_symbol_signature(sym, display=display)
        )
        added_params.setdefault(display, symbol_param_names(sym))
    before_params = {name: symbol_param_names(sym) for name, sym in before.items()}
    stub_names = {name for name, sym in after.items() if sym.raise_only_stub}
    # Hints must name a real replacement on the new surface, not the stub itself.
    hint_surface = new_public - stub_names
    # Published candidate paths (Client().messages.create) expose attribute leaves
    # that are not always separate public symbols.
    for display in added_signatures:
        for part in display.replace("()", ".").split("."):
            base = part.split("(", 1)[0].strip()
            if base and not base.startswith("_"):
                hint_surface.add(base)
                hint_surface.add(display)
    stub_hints: dict[str, tuple[str, ...]] = {}
    for name, sym in after.items():
        if not sym.raise_only_stub:
            continue
        prior = before.get(name)
        if prior is not None and prior.raise_only_stub:
            continue
        grounded = _stub_hints_on_surface(sym.stub_hints, hint_surface)
        if grounded:
            stub_hints[name] = grounded
    for name, sym in before.items():
        if name in stub_hints:
            continue
        tokens = sym.stub_hints
        if not tokens:
            continue
        other = after.get(name)
        if (
            other is not None
            and not other.raise_only_stub
            and not other.deprecated
            and not sym.deprecated
        ):
            continue
        grounded = _stub_hints_on_surface(tokens, hint_surface)
        if grounded:
            stub_hints[name] = grounded
    for name, tokens in _getattr_migration_hints(new_index, hint_surface).items():
        if name in stub_hints or not tokens:
            continue
        stub_hints[name] = tokens
    for name, tokens in _doc_migration_hints(
        old_root, new_root, before, hint_surface
    ).items():
        if name in stub_hints or not tokens:
            continue
        stub_hints[name] = tokens
    diff = _WheelDiff(changes)
    # Rewrite old return-class paths through relocation so receivers bound from
    # stub-replaced constructors attribute to the new class, not the deleted module.
    diff.return_classes = _rewrite_return_classes(_return_classes(old_index), relocated)
    diff.methods = _method_owners(old_index)
    diff.surviving = new_public
    diff.added_signatures = added_signatures
    diff.added_params = added_params
    diff.before_params = before_params
    diff.stub_hints = stub_hints
    # Return kinds / fields keyed by defining path and by published candidate display.
    candidate_return_kinds: dict[str, str] = dict(new_returns)
    candidate_return_attrs: dict[str, tuple[str, ...]] = {}
    for name, kind in new_returns.items():
        fields = _return_type_public_attrs(new_index, name)
        if fields:
            candidate_return_attrs[name] = fields
    for name, display in publish.items():
        kind = new_returns.get(name, "")
        if not kind:
            continue
        candidate_return_kinds.setdefault(display, kind)
        fields = candidate_return_attrs.get(name) or _return_type_public_attrs(
            new_index, name
        )
        if fields:
            candidate_return_attrs.setdefault(display, fields)
            candidate_return_attrs.setdefault(name, fields)
    diff.old_return_kinds = dict(old_returns)
    diff.new_return_kinds = candidate_return_kinds
    diff.return_attrs = candidate_return_attrs
    diff.gone_modules = set(gone_modules)
    diff.relocated_classes = dict(relocated)
    if cache_key is not None:
        write_json("diff", cache_key, _diff_to_cache(diff))
    return diff


def _wheel_pair_key(old: Path, new: Path) -> str | None:
    from conduit.analysis_cache import cache_enabled

    if not cache_enabled():
        return None
    if not (old.is_file() and new.is_file()):
        return None
    if old.suffix != ".whl" or new.suffix != ".whl":
        return None
    return f"{file_sha256(old)}_{file_sha256(new)}"


def _diff_to_cache(diff: _WheelDiff) -> dict:
    return {
        "changes": [
            {
                "kind": item.kind,
                "symbol": item.symbol,
                "old": item.old,
                "new": item.new,
                "detail": item.detail,
                "confidence": item.confidence,
                "source": item.source,
                "service": item.service,
                "aliases": list(item.aliases),
                "attributes": list(item.attributes),
                "subscriptable": bool(item.subscriptable),
            }
            for item in diff
        ],
        "return_classes": {
            key: sorted(values) for key, values in diff.return_classes.items()
        },
        "methods": dict(diff.methods),
        "surviving": sorted(diff.surviving),
        "added_signatures": dict(diff.added_signatures),
        "added_params": {
            key: list(values) for key, values in diff.added_params.items()
        },
        "before_params": {
            key: list(values) for key, values in diff.before_params.items()
        },
        "stub_hints": {key: list(values) for key, values in diff.stub_hints.items()},
        "old_return_kinds": dict(diff.old_return_kinds),
        "new_return_kinds": dict(diff.new_return_kinds),
        "return_attrs": {
            key: list(values) for key, values in diff.return_attrs.items()
        },
        "gone_modules": sorted(diff.gone_modules),
        "relocated_classes": dict(diff.relocated_classes),
    }


def _diff_from_cache(payload: dict) -> _WheelDiff | None:
    raw = payload.get("changes")
    if not isinstance(raw, list):
        return None
    changes: list[ApiChange] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        changes.append(
            ApiChange(
                kind=str(item.get("kind") or ""),
                symbol=str(item.get("symbol") or ""),
                old=str(item.get("old") or ""),
                new=str(item.get("new") or ""),
                detail=str(item.get("detail") or ""),
                confidence=str(item.get("confidence") or ""),
                source=str(item.get("source") or ""),
                service=str(item.get("service") or ""),
                aliases=tuple(item.get("aliases") or ()),
                attributes=tuple(item.get("attributes") or ()),
                subscriptable=bool(item.get("subscriptable")),
            )
        )
    diff = _WheelDiff(changes)
    returns = payload.get("return_classes") or {}
    if isinstance(returns, dict):
        diff.return_classes = {
            str(key): set(values)
            for key, values in returns.items()
            if isinstance(values, list)
        }
    methods = payload.get("methods") or {}
    if isinstance(methods, dict):
        diff.methods = {str(key): str(value) for key, value in methods.items()}
    surviving = payload.get("surviving") or []
    if isinstance(surviving, list):
        diff.surviving = {str(name) for name in surviving}
    added = payload.get("added_signatures") or {}
    if isinstance(added, dict):
        diff.added_signatures = {str(key): str(value) for key, value in added.items()}
    added_params = payload.get("added_params") or {}
    if isinstance(added_params, dict):
        diff.added_params = {
            str(key): tuple(values) if isinstance(values, list) else ()
            for key, values in added_params.items()
        }
    before_params = payload.get("before_params") or {}
    if isinstance(before_params, dict):
        diff.before_params = {
            str(key): tuple(values) if isinstance(values, list) else ()
            for key, values in before_params.items()
        }
    stub_hints = payload.get("stub_hints") or {}
    if isinstance(stub_hints, dict):
        diff.stub_hints = {
            str(key): tuple(values) if isinstance(values, list) else ()
            for key, values in stub_hints.items()
        }
    old_kinds = payload.get("old_return_kinds") or {}
    if isinstance(old_kinds, dict):
        diff.old_return_kinds = {
            str(key): str(value) for key, value in old_kinds.items()
        }
    new_kinds = payload.get("new_return_kinds") or {}
    if isinstance(new_kinds, dict):
        diff.new_return_kinds = {
            str(key): str(value) for key, value in new_kinds.items()
        }
    return_attrs = payload.get("return_attrs") or {}
    if isinstance(return_attrs, dict):
        diff.return_attrs = {
            str(key): tuple(values) if isinstance(values, list) else ()
            for key, values in return_attrs.items()
        }
    gone = payload.get("gone_modules") or []
    if isinstance(gone, list):
        diff.gone_modules = {str(name) for name in gone}
    relocated = payload.get("relocated_classes") or {}
    if isinstance(relocated, dict):
        diff.relocated_classes = {
            str(key): str(value) for key, value in relocated.items()
        }
    return diff


class _WheelDiff(list):
    """A wheel diff plus the facts the matcher needs to follow returns.

    Callers that only iterate the changes keep working. ``return_classes``
    maps a function qualname to the class it constructs. ``methods`` maps
    ``Class.method`` to the base that defines it when the class itself does
    not. ``surviving`` is every public name the new wheel still exports.
    ``added_signatures`` maps qualnames present only in the newer wheel to a
    short signature string (for apply replacement candidates).
    ``added_params`` / ``before_params`` hold parameter names for scoring.
    ``stub_hints`` maps a raise-only stub qualname to public names grounded
    in the new surface (from the raise message).
    ``old_return_kinds`` / ``new_return_kinds`` classify callable returns
    (``list`` / ``dict`` / ``object`` / ``model``). ``return_attrs`` lists
    public attribute names on typed new returns (for apply rewrite guidance).
    ``gone_modules`` are public submodules present only in the older wheel.
    ``relocated_classes`` maps an old class qualname to its new-module home.
    """

    return_classes: dict[str, set[str]]
    methods: dict[str, str]
    surviving: set[str]
    added_signatures: dict[str, str]
    added_params: dict[str, tuple[str, ...]]
    before_params: dict[str, tuple[str, ...]]
    stub_hints: dict[str, tuple[str, ...]]
    old_return_kinds: dict[str, str]
    new_return_kinds: dict[str, str]
    return_attrs: dict[str, tuple[str, ...]]
    gone_modules: set[str]
    relocated_classes: dict[str, str]

    def __init__(self, changes: list[ApiChange]) -> None:
        super().__init__(changes)
        self.return_classes = {}
        self.methods = {}
        self.surviving = set()
        self.added_signatures = {}
        self.added_params = {}
        self.before_params = {}
        self.stub_hints = {}
        self.old_return_kinds = {}
        self.new_return_kinds = {}
        self.return_attrs = {}
        self.gone_modules = set()
        self.relocated_classes = {}


def load_api(
    path: Path,
    *,
    include_private: bool = False,
    content_hash: str | None = None,
) -> dict[str, Symbol]:
    path = Path(path)
    cache_key = _api_cache_key(
        path, include_private=include_private, content_hash=content_hash
    )
    if cache_key is not None:
        hit = read_json("api", cache_key)
        if isinstance(hit, dict):
            restored = _api_from_cache(hit)
            if restored is not None:
                return restored
    root = _materialize(path)
    found: dict[str, Symbol] = {}
    hidden: dict[str, Symbol] = {}
    # Every class, including private ones, so a public subclass can inherit.
    pool: dict[str, Symbol] = {}
    class_nodes: list[tuple[str, ast.ClassDef]] = []
    trees: list[tuple[str, str, ast.AST]] = []
    for py in sorted(root.rglob("*.py")):
        if not py.is_file() or _skipped(py, root):
            continue
        module = _module_name(py, root)
        if not module:
            continue
        leaf = module.split(".")[-1]
        private_mod = leaf.startswith("_") and py.name != "__init__.py"
        try:
            tree = ast.parse(py.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        package = module if py.name == "__init__.py" else module.rsplit(".", 1)[0]
        trees.append((module, package, tree))
        bucket = found if include_private or not private_mod else hidden
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{module}.{node.name}"
                symbol = _symbol(qual, node)
                # Private helpers stay in the pool so a public alias can re-export them.
                pool[qual] = symbol
                if _public(node.name):
                    bucket[qual] = symbol
            elif isinstance(node, ast.ClassDef):
                qual = f"{module}.{node.name}"
                class_nodes.append((qual, node))
                symbol = _symbol(qual, node)
                pool[qual] = symbol
                if _public(node.name):
                    bucket[qual] = symbol
                for child in _class_methods(node):
                    if not isinstance(
                        child, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) or not _public(child.name):
                        continue
                    method = f"{qual}.{child.name}"
                    copied = _symbol(method, child)
                    pool[method] = copied
                    if _public(node.name):
                        bucket[method] = copied
    _dynamic_members(pool, found, class_nodes, trees)
    _inherit_members(found, pool, class_nodes, trees)
    _apply_lazy_reexports(
        found,
        {**hidden, **pool, **found},
        [(module, tree) for module, _package, tree in trees],
    )
    _reexport_members(found, {**hidden, **pool, **found}, trees)
    if cache_key is not None and len(found) <= 20_000:
        write_json("api", cache_key, {name: asdict(sym) for name, sym in found.items()})
    return found


def _api_cache_key(
    path: Path,
    *,
    include_private: bool,
    content_hash: str | None = None,
) -> str | None:
    from conduit.analysis_cache import cache_enabled

    if not cache_enabled():
        return None
    digest = content_hash
    if digest is None:
        if not path.is_file() or path.suffix != ".whl":
            return None
        digest = file_sha256(path)
    scope = "all" if include_private else "pub"
    return f"{digest}-{scope}"


def _api_from_cache(payload: dict) -> dict[str, Symbol] | None:
    found: dict[str, Symbol] = {}
    for name, raw in payload.items():
        if not isinstance(raw, dict):
            return None
        found[str(name)] = Symbol(
            qualname=str(raw.get("qualname") or name),
            params=tuple(raw.get("params") or ()),
            kwonly=tuple(raw.get("kwonly") or ()),
            required=tuple(raw.get("required") or ()),
            deprecated=bool(raw.get("deprecated")),
            binding=str(raw.get("binding") or ""),
            is_async=bool(raw.get("is_async")),
            raise_only_stub=bool(raw.get("raise_only_stub")),
            stub_hints=tuple(raw.get("stub_hints") or ()),
            stub_message=str(raw.get("stub_message") or ""),
        )
    return found


def _class_methods(node: ast.ClassDef) -> list[ast.AST]:
    """Methods and assignments on the class, including ones under ``if``."""
    found: list[ast.AST] = []

    def walk(body: list[ast.stmt]) -> None:
        for child in body:
            if isinstance(
                child,
                (ast.FunctionDef, ast.AsyncFunctionDef, ast.Assign, ast.AnnAssign),
            ):
                found.append(child)
            elif isinstance(child, ast.If):
                walk(child.body)
                walk(child.orelse)
            elif isinstance(child, ast.Try):
                walk(child.body)
                walk(child.orelse)
                walk(child.finalbody)
                for handler in child.handlers:
                    walk(handler.body)

    walk(node.body)
    return found


def _clone(qual: str, sym: Symbol) -> Symbol:
    return Symbol(
        qual,
        sym.params,
        sym.kwonly,
        sym.required,
        sym.deprecated,
        sym.binding,
        sym.is_async,
        sym.raise_only_stub,
        sym.stub_hints,
        sym.stub_message,
    )


def _dynamic_members(
    pool: dict[str, Symbol],
    found: dict[str, Symbol],
    class_nodes: list[tuple[str, ast.ClassDef]],
    trees: list[tuple[str, str, ast.AST]],
) -> None:
    """Attributes added with ``Class.name = ...`` or ``setattr(Class, name, ...)``."""
    by_module: dict[str, dict[str, str]] = {}
    for qual, _node in class_nodes:
        module, _, name = qual.rpartition(".")
        by_module.setdefault(module, {})[name] = qual
    for module, package, tree in trees:
        bindings, _stars = _bind_imports(module, package, tree)
        classes = by_module.get(module, {})

        def resolve(
            expr: ast.AST,
            *,
            _classes: dict[str, str] = classes,
            _bindings: dict[str, str] = bindings,
        ) -> str:
            if isinstance(expr, ast.Name):
                if expr.id in _classes:
                    return _classes[expr.id]
                bound = _bindings.get(expr.id, "")
                return bound if bound in pool else ""
            if isinstance(expr, ast.Attribute):
                base = resolve(expr.value)
                qual = f"{base}.{expr.attr}" if base else ""
                return qual if qual in pool else ""
            return ""

        def adopt(
            qual: str,
            attr: str,
            value: ast.AST | None,
            *,
            _bindings: dict[str, str] = bindings,
            _module: str = module,
        ) -> None:
            if not qual or not _public(attr):
                return
            method = f"{qual}.{attr}"
            if method in pool:
                return
            source = ""
            if isinstance(value, ast.Name):
                source = _bindings.get(value.id) or f"{_module}.{value.id}"
            elif isinstance(value, ast.Attribute):
                source = resolve(value.value)
                source = f"{source}.{value.attr}" if source else ""
            origin = pool.get(source)
            copied = (
                _clone(method, origin)
                if origin is not None
                else Symbol(method, (), (), (), False)
            )
            pool[method] = copied
            if qual in found:
                found.setdefault(method, copied)

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and _callable_name(node) == "setattr"
                and len(node.args) >= 2
            ):
                if not isinstance(node.args[1], ast.Constant) or not isinstance(
                    node.args[1].value, str
                ):
                    continue
                adopt(
                    resolve(node.args[0]),
                    node.args[1].value,
                    node.args[2] if len(node.args) > 2 else None,
                )
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Attribute):
                        adopt(resolve(target.value), target.attr, node.value)
        for qual, class_node in class_nodes:
            if qual.rpartition(".")[0] != module:
                continue
            for child in _class_methods(class_node):
                if isinstance(child, ast.Assign):
                    for target in child.targets:
                        if isinstance(target, ast.Name):
                            adopt(qual, target.id, child.value)
                elif (
                    isinstance(child, ast.AnnAssign)
                    and isinstance(child.target, ast.Name)
                    and child.value is not None
                ):
                    adopt(qual, child.target.id, child.value)


def _inherit_members(
    found: dict[str, Symbol],
    pool: dict[str, Symbol],
    class_nodes: list[tuple[str, ast.ClassDef]],
    trees: list[tuple[str, str, ast.AST]],
) -> None:
    """Public methods a class inherits, including from a base in another module."""
    classes = {qual for qual, _node in class_nodes}
    bindings: dict[str, dict[str, str]] = {}
    for module, package, tree in trees:
        bound, _stars = _bind_imports(module, package, tree)
        bindings[module] = bound
    bases: dict[str, tuple[str, ...]] = {}
    for qual, node in class_nodes:
        module = qual.rpartition(".")[0]
        bound = bindings.get(module, {})
        resolved: list[str] = []
        for base in node.bases:
            while isinstance(base, ast.Subscript):
                base = base.value
            name = ""
            if isinstance(base, ast.Name):
                name = bound.get(base.id) or f"{module}.{base.id}"
            elif isinstance(base, ast.Attribute):
                name = _dotted_base(base, bound)
            if name in classes:
                resolved.append(name)
        bases[qual] = tuple(resolved)

    def members(qual: str, stack: set[str]) -> dict[str, Symbol]:
        if qual in stack:
            return {}
        stack.add(qual)
        own: dict[str, Symbol] = {}
        prefix = qual + "."
        for name, sym in pool.items():
            if name.startswith(prefix) and "." not in name[len(prefix) :]:
                own[name[len(prefix) :]] = sym
        for base in bases.get(qual, ()):
            for attr, sym in members(base, stack).items():
                own.setdefault(attr, sym)
        stack.remove(qual)
        return own

    for qual, _node in class_nodes:
        if qual not in found:
            continue
        for attr, sym in members(qual, set()).items():
            if not _public(attr):
                continue
            method = f"{qual}.{attr}"
            copied = _clone(method, sym)
            pool.setdefault(method, copied)
            found.setdefault(method, copied)


def _dotted_base(node: ast.Attribute, bindings: dict[str, str]) -> str:
    parts: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return ""
    root = bindings.get(current.id) or current.id
    return ".".join([root, *reversed(parts)])


def _reexport_members(
    found: dict[str, Symbol],
    pool: dict[str, Symbol],
    trees: list[tuple[str, str, ast.AST]],
) -> None:
    """Names a public module imports, including ``import *`` limited by ``__all__``."""
    stars: dict[str, tuple[str, ...]] = {}
    bindings: dict[str, dict[str, str]] = {}
    exported: dict[str, tuple[str, ...]] = {}
    for module, package, tree in trees:
        bound, starred = _bind_imports(module, package, tree)
        bindings[module] = bound
        stars[module] = starred
        exported[module] = _exported_names(tree)
    changed = True
    while changed:
        changed = False
        grouped = _children(pool)
        for module, bound in bindings.items():
            names = {
                name: target
                for name, target in bound.items()
                if _public(name) and "." not in name
            }
            for source in stars.get(module, ()):
                listed = exported.get(source) or ()
                if listed:
                    available = [name for name in listed if _public(name)]
                else:
                    prefix = source + "."
                    available = [
                        name[len(prefix) :]
                        for name in pool
                        if name.startswith(prefix)
                        and "." not in name[len(prefix) :]
                        and _public(name[len(prefix) :])
                    ]
                for name in available:
                    names.setdefault(name, f"{source}.{name}")
            for local, target in names.items():
                if _copy_export(found, pool, grouped, f"{module}.{local}", target):
                    changed = True


def _children(pool: dict[str, Symbol]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for name in pool:
        parent, _, _attr = name.rpartition(".")
        grouped.setdefault(parent, []).append(name)
    return grouped


def _copy_export(
    found: dict[str, Symbol],
    pool: dict[str, Symbol],
    grouped: dict[str, list[str]],
    public: str,
    source: str,
) -> bool:
    if not source or public == source or source not in pool:
        return False
    if any(part.startswith("_") for part in public.split(".")):
        return False
    added = False
    queue = [(source, public)]
    seen: set[str] = set()
    while queue:
        src, dest = queue.pop()
        if dest in seen:
            continue
        seen.add(dest)
        if any(part.startswith("_") for part in dest.split(".")):
            continue
        origin = pool.get(src)
        if origin is not None and dest not in found and dest != src:
            copied = _clone(dest, origin)
            found[dest] = copied
            pool.setdefault(dest, copied)
            added = True
        for child in grouped.get(src, ()):
            rest = child[len(src) + 1 :]
            if not rest or any(part.startswith("_") for part in rest.split(".")):
                continue
            queue.append((child, f"{dest}.{rest}"))
    return added


def _apply_lazy_reexports(
    found: dict[str, Symbol],
    all_symbols: dict[str, Symbol],
    trees: list[tuple[str, ast.AST]],
) -> None:
    """Copy symbols a module ``__getattr__`` loads from an import map.

    A map entry ``name -> (module, True)`` means ``pkg.name.Rest`` is
    ``module.Rest``. ``name -> (module, False)`` means ``pkg.name`` is
    ``module.name``. The public name is still exported.
    """
    for module, tree in trees:
        for name, (target, is_submodule) in _lazy_import_map(tree).items():
            if not _public(name) or not target:
                continue
            if is_submodule:
                prefix = target + "."
                for qual, sym in all_symbols.items():
                    if qual != target and not qual.startswith(prefix):
                        continue
                    rest = qual[len(target) :] if qual.startswith(prefix) else ""
                    if rest and any(
                        part.startswith("_") for part in rest.split(".") if part
                    ):
                        continue
                    public = f"{module}.{name}{rest}"
                    if any(part.startswith("_") for part in public.split(".")):
                        continue
                    found.setdefault(public, _clone(public, sym))
                continue
            qual = f"{target}.{name}"
            sym = all_symbols.get(qual)
            public = f"{module}.{name}"
            if sym is None:
                found.setdefault(public, Symbol(public, (), (), (), False, ""))
            else:
                found.setdefault(public, _clone(public, sym))


def _lazy_import_map(tree: ast.AST) -> dict[str, tuple[str, bool]]:
    """``name -> (module, is_submodule)`` read by module ``__getattr__``."""
    maps: dict[str, dict[str, tuple[str, bool]]] = {}
    for node in _module_level(tree):
        value: ast.AST | None = None
        names: list[str] = []
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            value = node.value
            names = [
                target.id for target in node.targets if isinstance(target, ast.Name)
            ]
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.value, ast.Dict)
            and isinstance(node.target, ast.Name)
        ):
            value = node.value
            names = [node.target.id]
        if value is None or not isinstance(value, ast.Dict):
            continue
        parsed = _parse_lazy_map(value)
        if not parsed:
            continue
        for name in names:
            maps[name] = parsed
    if not maps:
        return {}
    used: set[str] = set()
    for node in _module_level(tree):
        if (
            not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            or node.name != "__getattr__"
        ):
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Name) and child.id in maps:
                used.add(child.id)
            elif isinstance(child, ast.Attribute) and child.attr in maps:
                used.add(child.attr)
    merged: dict[str, tuple[str, bool]] = {}
    for name in used:
        merged.update(maps[name])
    return merged


def _parse_lazy_map(node: ast.Dict) -> dict[str, tuple[str, bool]] | None:
    if not node.keys or not node.values:
        return None
    found: dict[str, tuple[str, bool]] = {}
    for key, value in zip(node.keys, node.values):
        if (
            not isinstance(key, ast.Constant)
            or not isinstance(key.value, str)
            or not key.value
        ):
            return None
        if not isinstance(value, ast.Tuple) or len(value.elts) != 2:
            return None
        module, flag = value.elts
        if (
            not isinstance(module, ast.Constant)
            or not isinstance(module.value, str)
            or not module.value
        ):
            return None
        if not isinstance(flag, ast.Constant) or not isinstance(flag.value, bool):
            return None
        found[key.value] = (module.value, flag.value)
    return found or None


def public_identifiers(paths: list[Path]) -> set[str]:
    """Qualnames, class.method pairs, and parameter names from wheels or trees."""
    found: set[str] = set()
    for path in paths:
        if path is None:
            continue
        candidate = Path(path)
        if not candidate.is_file() and not candidate.is_dir():
            continue
        try:
            api = load_api(candidate)
        except Exception:  # noqa: BLE001, S112
            continue
        for qual, symbol in api.items():
            found.add(qual)
            parts = [part for part in qual.split(".") if part]
            if parts:
                found.add(parts[-1])
            if len(parts) >= 2:
                found.add(f"{parts[-2]}.{parts[-1]}")
            found.update(symbol.params)
            found.update(symbol.kwonly)
    return found


def _signature(old: Symbol, new: Symbol) -> list[ApiChange]:
    old_names = set(old.params) | set(old.kwonly)
    new_names = set(new.params) | set(new.kwonly)
    changes: list[ApiChange] = []
    consumed_old: set[str] = set()
    consumed_new: set[str] = set()
    for index, name in enumerate(old.params):
        if name in new_names:
            continue
        replacement = ""
        if index < len(new.params) and new.params[index] not in old_names:
            replacement = new.params[index]
        if replacement:
            consumed_old.add(name)
            consumed_new.add(replacement)
            changes.append(
                ApiChange(
                    kind="param_renamed",
                    symbol=old.qualname,
                    old=name,
                    new=replacement,
                    detail=(
                        f"parameter {name} renamed to {replacement} on {_short(old.qualname)}"
                    ),
                    confidence="medium",
                    source="wheel",
                )
            )
    for name in list(old.params) + list(old.kwonly):
        if name in consumed_old or name in new_names:
            continue
        changes.append(
            ApiChange(
                kind="param_removed",
                symbol=old.qualname,
                old=name,
                new="",
                detail=f"parameter {name} removed from {_short(old.qualname)}",
                confidence="high",
                source="wheel",
            )
        )
    for name in new.required:
        if name in old_names or name in consumed_new:
            continue
        changes.append(
            ApiChange(
                kind="param_added",
                symbol=old.qualname,
                old="",
                new=name,
                detail=f"required parameter {name} added on {_short(old.qualname)}",
                confidence="low",
                source="wheel",
            )
        )
    return changes


def _symbol(qualname: str, node: ast.AST) -> Symbol:
    if isinstance(node, ast.ClassDef):
        init = next(
            (
                child
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                and child.name == "__init__"
            ),
            None,
        )
        params, kwonly, required = _params(init) if init is not None else ((), (), ())
        return Symbol(
            qualname,
            params,
            kwonly,
            required,
            _deprecated(node) or (init is not None and _deprecated(init)),
            "",
        )
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    params, kwonly, required = _params(node)
    stub = is_raise_only_stub(node)
    hints = stub_message_hints(node) if stub else ()
    hints = _merge_hint_tokens(hints, warn_message_hints(node))
    message = stub_raise_message(node) if stub else ""
    return Symbol(
        qualname,
        params,
        kwonly,
        required,
        _deprecated(node),
        _binding_kind(node),
        isinstance(node, ast.AsyncFunctionDef),
        stub,
        hints,
        message,
    )


def is_raise_only_stub(node: ast.AST) -> bool:
    """True when a callable's body (ignoring docstring / plain assignments) only raises.

    Guard functions that raise conditionally, ``@abstractmethod`` methods, and
    ``NotImplementedError`` placeholders are not tombstones.
    """
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    if _is_abstractmethod(node):
        return False
    return _body_only_raises(node)


def stub_message_hints(node: ast.AST) -> tuple[str, ...]:
    """Identifier tokens mentioned in a raise-only stub's message / example."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return ()
    texts: list[str] = []
    for child in node.body:
        texts.extend(_string_texts(child))
    return _idents_from_texts(texts)


def warn_message_hints(node: ast.AST) -> tuple[str, ...]:
    """Identifier tokens from ``warnings.warn`` / ``warn`` deprecation messages."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return ()
    texts: list[str] = []
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        if not _is_warn_call(child):
            continue
        for arg in child.args[:1]:
            texts.extend(_string_texts(arg))
        for kw in child.keywords:
            if kw.arg in {None, "message"} and kw.value is not None:
                texts.extend(_string_texts(kw.value))
    return _idents_from_texts(texts)


def _is_warn_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "warn"
    if isinstance(func, ast.Attribute):
        return func.attr == "warn"
    return False


def _idents_from_texts(texts: Iterable[str]) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for match in _IDENT.finditer(text):
            name = match.group(1)
            if name in seen or name in _STUB_HINT_STOPWORDS:
                continue
            seen.add(name)
            found.append(name)
    return tuple(found)


def _merge_hint_tokens(*groups: Iterable[str]) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for name in group:
            if not name or name in seen:
                continue
            seen.add(name)
            found.append(name)
    return tuple(found)


def stub_raise_message(node: ast.AST) -> str:
    """Primary string argument of the unconditional raise, if any."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return ""
    body = _strip_stub_preamble(node.body)
    if len(body) != 1 or not isinstance(body[0], ast.Raise) or body[0].exc is None:
        return ""
    exc = body[0].exc
    if isinstance(exc, ast.Call):
        for arg in exc.args:
            texts = _string_texts(arg)
            if texts:
                return texts[0]
    return ""


def _stub_hints_on_surface(
    hints: tuple[str, ...], new_public: set[str]
) -> tuple[str, ...]:
    """Public surface names (by leaf) that appear in a stub raise message."""
    if not hints or not new_public:
        return ()
    by_leaf: dict[str, list[str]] = {}
    for name in new_public:
        leaf = name.rsplit(".", 1)[-1]
        by_leaf.setdefault(leaf, []).append(name)
    found: list[str] = []
    seen: set[str] = set()
    for hint in hints:
        for cand in by_leaf.get(hint, ()):
            if cand in seen:
                continue
            seen.add(cand)
            found.append(cand)
    # Prefer PascalCase client/type names first when several hints hit.
    found.sort(
        key=lambda name: (
            0 if name.rsplit(".", 1)[-1][:1].isupper() else 1,
            len(name),
        )
    )
    return tuple(found)


_MIGRATION_DOC_STEMS = (
    "CHANGELOG",
    "CHANGES",
    "HISTORY",
    "MIGRATION",
    "MIGRATE",
    "UPGRADING",
    "UPGRADE",
    "NEWS",
)


def _getattr_migration_hints(
    index: dict[str, _Mod],
    hint_surface: set[str],
) -> dict[str, tuple[str, ...]]:
    """``pkg.RemovedName`` → surface names mentioned in module ``__getattr__`` raises."""
    out: dict[str, tuple[str, ...]] = {}
    for mod in index.values():
        for node in _module_level(mod.tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name != "__getattr__":
                continue
            for old_leaf, texts in _getattr_raise_messages(node):
                tokens = _idents_from_texts(texts)
                grounded = _stub_hints_on_surface(tokens, hint_surface)
                if not grounded:
                    continue
                key = f"{mod.name}.{old_leaf}"
                if key not in out:
                    out[key] = grounded
    return out


def _getattr_raise_messages(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple[str, list[str]]]:
    """Pairs of ``(attribute_leaf, message texts)`` from ``__getattr__`` branches."""
    found: list[tuple[str, list[str]]] = []
    for child in ast.walk(node):
        if not isinstance(child, ast.If):
            continue
        leaves = _getattr_compared_names(child.test)
        if not leaves:
            continue
        texts: list[str] = []
        for stmt in child.body:
            if isinstance(stmt, ast.Raise):
                texts.extend(_string_texts(stmt))
        if not texts:
            continue
        for leaf in leaves:
            found.append((leaf, texts))
    return found


def _getattr_compared_names(test: ast.AST) -> list[str]:
    """Attribute names compared to ``__getattr__``'s argument (``name == \"X\"``)."""
    if isinstance(test, ast.Compare):
        return _getattr_compare_leaves(test)
    if isinstance(test, ast.BoolOp) and isinstance(test.op, (ast.Or, ast.And)):
        found: list[str] = []
        for value in test.values:
            found.extend(_getattr_compared_names(value))
        return found
    return []


def _getattr_compare_leaves(node: ast.Compare) -> list[str]:
    left = node.left
    if (
        isinstance(left, ast.Name)
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.Eq)
    ):
        comparator = node.comparators[0]
        if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
            return [comparator.value]
    if isinstance(left, ast.Constant) and isinstance(left.value, str):  # noqa: SIM102
        if len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
            return [left.value]
    if (
        isinstance(left, ast.Name)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.In,))
    ):
        comparator = node.comparators[0]
        if isinstance(comparator, (ast.Set, ast.Tuple, ast.List)):
            return [
                elt.value
                for elt in comparator.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
    return []


def _doc_migration_hints(
    old_root: Path,
    new_root: Path,
    before: dict[str, Symbol],
    hint_surface: set[str],
) -> dict[str, tuple[str, ...]]:
    """Grounded replacements named in CHANGELOG / MIGRATION docs in either wheel."""
    texts = _migration_doc_texts(old_root) + _migration_doc_texts(new_root)
    if not texts or not before:
        return {}
    blob = "\n".join(texts)
    out: dict[str, tuple[str, ...]] = {}
    for name in before:
        leaf = name.rsplit(".", 1)[-1]
        if not leaf or (leaf not in blob and name not in blob):
            continue
        snippets = _snippets_mentioning(blob, name, leaf)
        if not snippets:
            continue
        tokens = _idents_from_texts(snippets)
        grounded = _stub_hints_on_surface(tokens, hint_surface)
        if grounded:
            out[name] = grounded
    return out


def _migration_doc_texts(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(
            part.endswith(".dist-info") or part.endswith(".egg-info")  # noqa: PIE810
            for part in path.parts
        ):
            continue
        stem = path.stem.upper().replace("-", "_")
        if not any(  # noqa: SIM102
            stem == name or stem.startswith(name + "_") or stem.startswith(name)  # noqa: PIE810
            for name in _MIGRATION_DOC_STEMS
        ):
            # Also accept README sections is too broad; stick to migration filenames.
            if path.name.upper() not in {f"{n}.MD" for n in _MIGRATION_DOC_STEMS} | {
                f"{n}.RST" for n in _MIGRATION_DOC_STEMS
            } | {f"{n}.TXT" for n in _MIGRATION_DOC_STEMS}:
                continue
        if path.suffix.lower() not in {".md", ".rst", ".txt", ".markdown", ""}:
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        if text.strip():
            found.append(text)
    return found


def _snippets_mentioning(blob: str, qualname: str, leaf: str) -> list[str]:
    """Lines (plus neighbors) that mention the removed symbol or its leaf."""
    lines = blob.splitlines()
    hits: list[str] = []
    for index, line in enumerate(lines):
        if qualname in line or re.search(rf"(?<![\w.]){re.escape(leaf)}(?![\w])", line):
            start = max(0, index - 1)
            end = min(len(lines), index + 2)
            hits.append("\n".join(lines[start:end]))
    return hits


def _is_abstractmethod(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for deco in node.decorator_list:
        if _callable_name(deco) == "abstractmethod":
            return True
    return False


def _body_only_raises(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = _strip_stub_preamble(node.body)
    if len(body) != 1 or not isinstance(body[0], ast.Raise):
        return False
    # Any ``return`` elsewhere means this is not a pure tombstone.
    for child in _walk_function(node):
        if isinstance(child, ast.Return):
            return False
    return not _raises_not_implemented(body[0].exc)


def _strip_stub_preamble(body: list[ast.stmt]) -> list[ast.stmt]:
    """Drop a leading docstring and plain assignments used to build the message."""
    out = list(body)
    if out and isinstance(out[0], ast.Expr) and _is_docstring(out[0]):
        out = out[1:]
    while out and _is_plain_assignment(out[0]):
        out = out[1:]
    return out


def _raises_not_implemented(exc: ast.AST | None) -> bool:
    if exc is None:
        return False
    target = exc.func if isinstance(exc, ast.Call) else exc
    if isinstance(target, ast.Name):
        return target.id == "NotImplementedError"
    if isinstance(target, ast.Attribute):
        return target.attr == "NotImplementedError"
    return False


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_plain_assignment(node: ast.stmt) -> bool:
    """Allow string / example bindings used only to build the raise message."""
    if isinstance(node, ast.Assign):
        return _is_message_expr(node.value)
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return _is_message_expr(node.value)
    return False


def _is_message_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return True
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Name):
        return True
    if isinstance(node, ast.Attribute):
        return True
    if isinstance(node, ast.Call):
        return all(_is_message_expr(arg) for arg in node.args) and all(
            _is_message_expr(kw.value) for kw in node.keywords if kw.value is not None
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return _is_message_expr(node.left) and _is_message_expr(node.right)
    return False


def _string_texts(node: ast.AST) -> list[str]:
    found: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            found.append(child.value)
    return found


_STUB_HINT_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "be",
        "by",
        "call",
        "class",
        "client",
        "create",
        "def",
        "deprecated",
        "deprecation",
        "do",
        "else",
        "example",
        "for",
        "from",
        "get",
        "if",
        "import",
        "in",
        "instead",
        "instance",
        "is",
        "level",
        "longer",
        "method",
        "name",
        "no",
        "not",
        "now",
        "of",
        "or",
        "os",
        "package",
        "please",
        "return",
        "self",
        "something",
        "stacklevel",
        "stuff",
        "the",
        "there",
        "to",
        "top",
        "use",
        "warning",
        "warnings",
        "your",
    }
)


def _binding_kind(node: ast.AST) -> str:
    """``instance`` / ``classmethod`` / ``staticmethod``, or empty for plain functions."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return ""
    for deco in node.decorator_list:
        label = _callable_name(deco)
        if label == "classmethod":
            return "classmethod"
        if label == "staticmethod":
            return "staticmethod"
    args = [*node.args.posonlyargs, *node.args.args]
    if args and args[0].arg == "self":
        return "instance"
    if args and args[0].arg == "cls":
        return "classmethod"
    return ""


def _path_has_private_segment(name: str) -> bool:
    for part in name.split("."):
        base = part.split("(", 1)[0]
        if base.startswith("_") and not (base.startswith("__") and base.endswith("__")):
            return True
    return False


def _public_alias_name(qual: str, aliases: dict[str, tuple[str, ...]] | None) -> str:
    """Prefer a public re-export (``pkg.Client``) over ``pkg._client.Client``."""
    if not aliases:
        return qual
    names = list(aliases.get(qual, ()))
    public = [name for name in names if not _path_has_private_segment(name)]
    pool = public or names
    if not pool:
        return qual
    pool.sort(key=lambda name: (name.count("."), len(name), name))
    best = pool[0]
    if _path_has_private_segment(qual) and not _path_has_private_segment(best):
        return best
    if not _path_has_private_segment(qual):
        return qual
    return best


def _prefer_public_display(
    display: str, aliases: dict[str, tuple[str, ...]] | None
) -> str:
    """Rewrite ``pkg._mod.Name`` / ctor roots to a public alias when one exists."""
    if not aliases or not _path_has_private_segment(display):
        return display
    if "()" in display:
        root, _, rest = display.partition("()")
        public_root = _public_alias_name(root, aliases)
        if public_root != root:
            return f"{public_root}(){rest}"
        return display
    return _public_alias_name(display, aliases)


def _instance_publish_paths(
    root: Path,
    symbols: dict[str, Symbol],
    *,
    aliases: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, str]:
    """Map instance-method qualnames to ``Owner().attr.method`` access paths."""
    holders = _instance_holders(root)
    published: dict[str, str] = {}
    for name, sym in symbols.items():
        if sym.binding != "instance":
            continue
        owner, _, method = name.rpartition(".")
        if not owner or not method or method == "__init__":
            continue
        published[name] = _format_instance_access(
            owner, method, holders, symbols, aliases=aliases
        )
    return published


def _format_instance_access(
    owner: str,
    method: str,
    holders: dict[str, list[tuple[str, str]]],
    symbols: dict[str, Symbol],
    *,
    aliases: dict[str, tuple[str, ...]] | None = None,
) -> str:
    chain = _holder_chain(owner, holders)
    if not chain:
        # Re-exports keep the public owner name but holders are keyed by the
        # defining class; reuse a same-leaf holder chain when present.
        leaf = owner.rsplit(".", 1)[-1]
        alts = [held for held in holders if held.rsplit(".", 1)[-1] == leaf]
        alts.sort(
            key=lambda held: (
                -_path_prefix_len(owner, held),
                held.count("."),
                len(held),
            )
        )
        for held in alts:
            chain = _holder_chain(held, holders)
            if chain:
                break
    if not chain:
        return f"{_ctor_call(owner, symbols, aliases=aliases)}.{method}"
    root, _attr = chain[0]
    parts = [
        _ctor_call(root, symbols, aliases=aliases),
        *[attr for _holder, attr in chain],
        method,
    ]
    return ".".join(parts)


def _path_prefix_len(left: str, right: str) -> int:
    shared = 0
    for a, b in zip(left.split("."), right.split(".")):
        if a != b:
            break
        shared += 1
    return shared


def _ctor_call(
    qual: str,
    symbols: dict[str, Symbol],
    *,
    aliases: dict[str, tuple[str, ...]] | None = None,
) -> str:
    display = _public_alias_name(qual, aliases)
    sym = symbols.get(display) or symbols.get(qual)
    args = list(sym.required) if sym is not None else []
    return f"{display}({', '.join(args)})"


def _holder_chain(
    type_qual: str, holders: dict[str, list[tuple[str, str]]]
) -> list[tuple[str, str]]:
    """``[(root, attr), ...]`` walking down from a constructing owner to ``type_qual``.

    Empty when nothing holds ``type_qual`` — callers use ``Type().method`` instead.
    When several holders exist, prefer the longest chain to a root (e.g. Client.chat
    then completions, not a same-named sibling attribute on Client).
    """
    # parent_edge[held] = (holder, attr) chosen for the deepest path to a root.
    best_edges: list[tuple[str, str]] | None = None

    def walk(node: str, edges: list[tuple[str, str]], seen: set[str]) -> None:
        nonlocal best_edges
        parents = holders.get(node) or []
        if not parents:
            if edges and (best_edges is None or len(edges) > len(best_edges)):
                best_edges = list(edges)
            return
        for parent, attr in parents:
            if not parent or parent in seen or parent == node:
                continue
            edges.append((parent, attr))
            seen.add(parent)
            walk(parent, edges, seen)
            seen.discard(parent)
            edges.pop()

    walk(type_qual, [], {type_qual})
    if not best_edges:
        return []
    best_edges.reverse()
    return best_edges


def _instance_holders(root: Path) -> dict[str, list[tuple[str, str]]]:
    """``held_type -> [(holder_class, attr), ...]`` from ``__init__``, annotations, properties."""
    found: dict[str, list[tuple[str, str]]] = {}
    class_nodes: list[tuple[str, str, ast.ClassDef, dict[str, str]]] = []
    for py in sorted(root.rglob("*.py")):
        if not py.is_file() or _skipped(py, root):
            continue
        module = _module_name(py, root)
        if not module:
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        package = module if py.name == "__init__.py" else module.rsplit(".", 1)[0]
        bindings, _stars = _bind_imports(module, package, tree)
        local_classes = {
            node.name: f"{module}.{node.name}"
            for node in _module_level(tree)
            if isinstance(node, ast.ClassDef)
        }
        resolve_names = {**bindings, **local_classes}
        for node in _module_level(tree):
            if isinstance(node, ast.ClassDef) and _public(node.name):
                class_nodes.append(
                    (f"{module}.{node.name}", module, node, resolve_names)
                )

    class_set = {qual for qual, _module, _node, _names in class_nodes}

    def resolve(expr: ast.AST | None, names: dict[str, str]) -> str:
        if expr is None:
            return ""
        if isinstance(expr, ast.Call):
            return resolve(expr.func, names)
        if isinstance(expr, ast.Name):
            return names.get(expr.id) or ""
        if isinstance(expr, ast.Attribute):
            parts: list[str] = []
            cur: ast.AST = expr
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if not isinstance(cur, ast.Name):
                return ""
            root_name = names.get(cur.id) or cur.id
            return ".".join([root_name, *reversed(parts)])
        if isinstance(expr, ast.Subscript):
            return resolve(expr.value, names)
        return ""

    def add(held: str, holder: str, attr: str) -> None:
        if not held or not holder or not attr or not _public(attr):
            return
        if held not in class_set:
            leaf = held.rsplit(".", 1)[-1]
            matches = [qual for qual in class_set if qual.rsplit(".", 1)[-1] == leaf]
            if not matches:
                return
            # Prefer the defining module that shares the longest path prefix with
            # the unresolved name, then the shortest remaining qualname so
            # ``resources.Completions`` maps to ``resources.completions.Completions``
            # rather than ``resources.chat.completions.Completions``.
            prefix = held.rpartition(".")[0]

            def rank(qual: str) -> tuple[int, int, int]:
                shared = 0
                for a, b in zip(prefix.split("."), qual.split(".")):
                    if a != b:
                        break
                    shared += 1
                return (-shared, qual.count("."), len(qual))

            matches.sort(key=rank)
            if len(matches) > 1 and rank(matches[0]) == rank(matches[1]):
                return
            held = matches[0]
        bucket = found.setdefault(held, [])
        item = (holder, attr)
        if item not in bucket:
            bucket.append(item)

    for qual, _module, node, names in class_nodes:
        for child in _class_methods(node):
            if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                held = resolve(child.annotation, names)
                if held:
                    add(held, qual, child.target.id)
                if child.value is not None:
                    held = resolve(child.value, names)
                    if held:
                        add(held, qual, child.target.id)
            elif isinstance(child, ast.Assign):
                held = resolve(child.value, names)
                if not held:
                    continue
                for target in child.targets:
                    if isinstance(target, ast.Name) and _public(target.id):
                        add(held, qual, target.id)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name == "__init__":
                    for stmt in _walk_function(child):
                        if isinstance(stmt, ast.Assign):
                            for target in stmt.targets:
                                if (
                                    isinstance(target, ast.Attribute)
                                    and isinstance(target.value, ast.Name)
                                    and target.value.id == "self"
                                    and _public(target.attr)
                                ):
                                    held = resolve(stmt.value, names)
                                    if held:
                                        add(held, qual, target.attr)
                        elif (
                            isinstance(stmt, ast.AnnAssign)
                            and isinstance(stmt.target, ast.Attribute)
                            and isinstance(stmt.target.value, ast.Name)
                            and stmt.target.value.id == "self"
                            and _public(stmt.target.attr)
                        ):
                            held = resolve(stmt.value or stmt.annotation, names)
                            if held:
                                add(held, qual, stmt.target.attr)
                elif _is_property(child):
                    held = ""
                    if child.returns is not None:
                        held = resolve(child.returns, names)
                    if not held:
                        for expr in _return_exprs(child):
                            held = resolve(expr, names)
                            if held:
                                break
                    if held:
                        add(held, qual, child.name)
    return found


def _is_property(node: ast.AST) -> bool:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for deco in node.decorator_list:
        if _callable_name(deco) in {"property", "cached_property"}:
            return True
    return False


def _params(
    node: ast.AST | None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return (), (), ()
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    defaults = list(args.defaults)
    first_default = len(positional) - len(defaults)
    names: list[str] = []
    required: list[str] = []
    for index, arg in enumerate(positional):
        if arg.arg in {"self", "cls"}:
            continue
        names.append(arg.arg)
        if index < first_default:
            required.append(arg.arg)
    kwonly: list[str] = []
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        kwonly.append(arg.arg)
        if default is None:
            required.append(arg.arg)
    return tuple(names), tuple(kwonly), tuple(required)


def _deprecated(node: ast.AST) -> bool:
    for dec in getattr(node, "decorator_list", []) or []:
        if "deprecat" in _callable_name(dec).lower():
            return True
    doc = ast.get_docstring(node) or ""
    if "deprecat" in doc.lower():
        return True
    body = getattr(node, "body", []) or []
    for child in body:
        if not isinstance(child, ast.Expr) or not isinstance(child.value, ast.Call):
            continue
        func = child.value.func
        label = (
            func.attr
            if isinstance(func, ast.Attribute)
            else func.id
            if isinstance(func, ast.Name)
            else ""
        )
        if label != "warn":
            continue
        blob = ast.dump(child.value)
        if "Deprecation" in blob or "deprecat" in blob.lower():
            return True
    return False


def _callable_name(node: ast.AST) -> str:
    cur = node.func if isinstance(node, ast.Call) else node
    if isinstance(cur, ast.Name):
        return cur.id
    if isinstance(cur, ast.Attribute):
        return cur.attr
    return ""


def _public(name: str) -> bool:
    return bool(name) and not name.startswith("_")


def _public_symbols(
    symbols: dict[str, Symbol], aliases: dict[str, tuple[str, ...]]
) -> dict[str, Symbol]:
    """Public modules, plus names re-exported from a public module.

    SDKs often define a type in a private module and export it from the
    package init. The defining module is private; the export is the
    public surface. Private helpers that are not re-exported stay out.
    """
    exported = set(aliases)
    keep: dict[str, Symbol] = {}
    for name, sym in symbols.items():
        private = any(part.startswith("_") for part in name.split("."))
        if (
            private
            and name not in exported
            and not any(name.startswith(item + ".") for item in exported)
        ):
            continue
        keep[name] = sym
    return keep


def _short(qualname: str) -> str:
    parts = qualname.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return qualname


def _materialize(path: Path) -> Path:
    path = path.resolve()
    if path.is_dir():
        return path
    dest = Path(tempfile.mkdtemp(prefix="conduit-wheel-"))
    with zipfile.ZipFile(path) as archive:
        archive.extractall(dest)
    return dest


def _skipped(path: Path, root: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    if any(part.endswith((".dist-info", ".egg-info")) for part in parts):
        return True
    return any(
        part in _SKIP_DIRS or part.startswith("_") and part != "__init__.py"
        for part in parts[:-1]
    )


def _alias(change: ApiChange, aliases: dict[str, tuple[str, ...]]) -> ApiChange:
    found = aliases.get(change.symbol, ())
    if not found:
        return change
    return ApiChange(
        kind=change.kind,
        symbol=change.symbol,
        old=change.old,
        new=change.new,
        detail=change.detail,
        confidence=change.confidence,
        source=change.source,
        service=change.service,
        aliases=found,
        attributes=change.attributes,
        subscriptable=change.subscriptable,
    )


def _class_quals(mods: dict[str, _Mod]) -> set[str]:
    return {qual for mod in mods.values() for qual in mod.classes}


def _class_member_fingerprint(
    qual: str, symbols: dict[str, Symbol]
) -> dict[str, tuple[str, ...]]:
    """Public member name → (params..., kwonly...) for relocation comparison."""
    prefix = qual + "."
    found: dict[str, tuple[str, ...]] = {}
    for name, sym in symbols.items():
        if not name.startswith(prefix):
            continue
        member = name[len(prefix) :]
        if not member or "." in member or not _public(member):
            continue
        found[member] = tuple(sym.params) + tuple(f"*{item}" for item in sym.kwonly)
    return found


def _relocated_classes(
    before: dict[str, Symbol],
    after: dict[str, Symbol],
    old_index: dict[str, _Mod],
    new_index: dict[str, _Mod],
    *,
    aliases: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, str]:
    """Old class qualname → new class qualname when the type moved modules.

    A removed class relocates when a same-named class in the new wheel still
    carries overlapping public members (names + parameters). Signature changes
    or missing members are handled later under the new path.

    Plain exception classes (no public members) relocate on a unique same-leaf
    hit, or via ``_renamed_exception_dest`` when the leaf was renamed.
    Destinations prefer a public re-export (``pkg.Name``) over a private
    defining path (``pkg._mod.Name``) when ``aliases`` lists one.
    """
    old_classes = {qual for qual in _class_quals(old_index) if qual in before}
    new_classes = {qual for qual in _class_quals(new_index) if qual in after}
    old_bases = _class_base_map(old_index)
    new_bases = _class_base_map(new_index)
    by_leaf: dict[str, list[str]] = {}
    for qual in sorted(new_classes):
        by_leaf.setdefault(qual.rsplit(".", 1)[-1], []).append(qual)
    relocated: dict[str, str] = {}

    def _public_dest(dest: str) -> str:
        return _public_alias_name(dest, aliases) if dest else dest

    for old_qual in sorted(old_classes):
        if old_qual in after:
            continue
        leaf = old_qual.rsplit(".", 1)[-1]
        candidates = by_leaf.get(leaf, [])
        if not candidates:
            dest = _renamed_exception_dest(
                old_qual,
                old_index=old_index,
                new_index=new_index,
                new_public=set(after),
                old_bases=old_bases,
                new_bases=new_bases,
            )
            if dest:
                relocated[old_qual] = _public_dest(dest)
            continue
        old_fp = _class_member_fingerprint(old_qual, before)
        # Marker / exception types with no public members: a unique same-leaf
        # exception in the new wheel is a move; otherwise try a renamed match.
        if not old_fp:
            if (
                len(candidates) == 1
                and _is_exception_type(old_qual, old_bases)
                and _is_exception_type(candidates[0], new_bases)
            ):
                relocated[old_qual] = _public_dest(candidates[0])
            else:
                dest = _renamed_exception_dest(
                    old_qual,
                    old_index=old_index,
                    new_index=new_index,
                    new_public=set(after),
                    old_bases=old_bases,
                    new_bases=new_bases,
                )
                if dest:
                    relocated[old_qual] = _public_dest(dest)
            continue
        best = ""
        best_score = -1
        ambiguous = False
        for cand in candidates:
            new_fp = _class_member_fingerprint(cand, after)
            score = sum(1 for member, fp in old_fp.items() if new_fp.get(member) == fp)
            # Same-named class with no overlapping signatures is unrelated.
            if score == 0 and not (set(old_fp) & set(new_fp)):
                continue
            # Overlap on member *names* still counts as relocation when a
            # member was removed or its parameters changed.
            if score == 0:
                score = len(set(old_fp) & set(new_fp))
            if score == 0:
                continue
            if score > best_score:
                best_score = score
                best = cand
                ambiguous = False
            elif score == best_score:
                ambiguous = True
        if best and not ambiguous:
            relocated[old_qual] = _public_dest(best)
    return relocated


def _relocated_owner(name: str, relocated: dict[str, str]) -> str | None:
    """Owning class qualname when ``name`` is a member of a relocated class."""
    if name in relocated:
        return name
    for old_cls in relocated:
        if name.startswith(old_cls + "."):
            rest = name[len(old_cls) + 1 :]
            if rest and "." not in rest:
                return old_cls
    return None


def _relocated_removal(
    name: str,
    sym: Symbol,
    before: dict[str, Symbol],
    after: dict[str, Symbol],
    relocated: dict[str, str],
    aliases: dict[str, tuple[str, ...]],
) -> list[ApiChange] | None:
    """Handle a missing symbol that belongs to a relocated class.

    Returns an empty list when the symbol survives unchanged on the new class,
    a list of retargeted changes when a member really broke, or ``None`` when
    this name is not part of a relocation (caller should emit a normal removal).
    """
    owner = _relocated_owner(name, relocated)
    if owner is None:
        return None
    new_cls = relocated[owner]
    if name == owner:
        # Optional moved note for the class itself; members carry real breaks.
        # Plain exception/marker types keep kind ``removed`` (with ``new`` set)
        # so import/except sites still match; classes with members stay ``moved``.
        empty = not _class_member_fingerprint(owner, before)
        return [
            _alias(
                ApiChange(
                    kind="removed" if empty else "moved",
                    symbol=name,
                    old=name,
                    new=new_cls,
                    detail=f"{_short(name)} moved to {_short(new_cls)}",
                    confidence="low" if not empty else "high",
                    source="wheel",
                ),
                aliases,
            )
        ]
    member = name[len(owner) + 1 :]
    new_name = f"{new_cls}.{member}"
    other = after.get(new_name)
    if other is None:
        return [
            _alias(
                ApiChange(
                    kind="removed",
                    symbol=new_name,
                    old=new_name,
                    new="",
                    detail=f"{_short(new_name)} removed",
                    confidence="high",
                    source="wheel",
                ),
                aliases,
            )
        ]
    # Same parameters → unchanged member on the moved class.
    if (sym.params, sym.kwonly) == (other.params, other.kwonly):
        return []
    retargeted: list[ApiChange] = []
    for item in _signature(sym, other):
        retargeted.append(
            _alias(
                ApiChange(
                    kind=item.kind,
                    symbol=new_name,
                    old=item.old,
                    new=item.new,
                    detail=item.detail.replace(_short(name), _short(new_name)).replace(
                        name, new_name
                    ),
                    confidence=item.confidence,
                    source=item.source,
                    service=item.service,
                ),
                aliases,
            )
        )
    return retargeted


def _rewrite_return_classes(
    returns: dict[str, set[str]], relocated: dict[str, str]
) -> dict[str, set[str]]:
    """Point constructor→class maps at the relocated class path when applicable."""
    if not relocated:
        return returns
    rewritten: dict[str, set[str]] = {}
    for qual, classes in returns.items():
        rewritten[qual] = {relocated.get(klass, klass) for klass in classes}
    return rewritten


_CONTAINER_KINDS = frozenset({"dict", "list"})
_TYPED_KINDS = frozenset({"model", "object"})
_SEQUENCE_BASES = frozenset(
    {
        "list",
        "List",
        "tuple",
        "Tuple",
        "set",
        "Set",
        "frozenset",
        "FrozenSet",
        "UserList",
        "Sequence",
        "MutableSequence",
        "AbstractSet",
        "MutableSet",
    }
)
_MAPPING_BASES = frozenset(
    {
        "dict",
        "Dict",
        "OrderedDict",
        "defaultdict",
        "Mapping",
        "MutableMapping",
        "UserDict",
    }
)


def _response_shape_changed(
    name: str,
    old_returns: dict[str, str],
    new_returns: dict[str, str],
    removed: bool,
    new_typed: bool,
    *,
    new_owners: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    """Container (dict / sequence) then a non-subscriptable attribute object.

    ``BaseModel`` stays ``model``; any other attribute-shaped class is ``object``.
    When the new wheel defines the method only on a base class, ``new_owners``
    maps the subclass qualname to that defining path.
    """
    old_kind = old_returns.get(name, "")
    if old_kind not in _CONTAINER_KINDS:
        return None
    if removed:
        # Still exported via a base in the same wheel: treat as a shape change
        # on the surviving path, not a removal.
        inherited = _lookup_return_kind(name, new_returns, new_owners or {})
        if inherited in _TYPED_KINDS:
            return old_kind, inherited
        if not new_typed:
            return None
        return old_kind, "model"
    new_kind = _lookup_return_kind(name, new_returns, new_owners or {})
    if new_kind not in _TYPED_KINDS:
        return None
    return old_kind, new_kind


def _lookup_return_kind(
    name: str,
    returns: dict[str, str],
    owners: dict[str, str],
) -> str:
    """Return kind for ``name``, following inherited defining paths."""
    kind = returns.get(name, "")
    if kind:
        return kind
    defining = owners.get(name, "")
    return returns.get(defining, "") if defining else ""


def _response_shape_detail(
    name: str,
    old_kind: str,
    new_kind: str,
    fields: tuple[str, ...] = (),
) -> str:
    if old_kind == "list":
        prior = "a sequence"
    else:
        prior = "a dict-like object"
    detail = f"{_short(name)} return changed from {prior} to a typed object"
    if fields:
        detail += f" (attributes: {', '.join(fields)})"
    return detail


def _return_type_is_subscriptable(
    mods: dict[str, _Mod],
    qual: str,
    return_classes: dict[str, set[str]] | None = None,
    *,
    owners: dict[str, str] | None = None,
) -> bool:
    if not qual:
        return False
    classes = set((return_classes or {}).get(qual, ()))
    if not classes and owners:
        defining = owners.get(qual, "")
        if defining and return_classes:
            classes = set(return_classes.get(defining, ()))
    if not classes:
        for mod in mods.values():
            node = mod.functions.get(qual)
            if node is None or not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                continue
            if node.returns is not None:
                dotted = _dotted(mod, node.returns)
                resolved = _resolve_wheel_class(mods, dotted) if dotted else ""
                if resolved:
                    classes.add(resolved)
                elif dotted:
                    classes.add(dotted)
            assigns = _local_assigns(node)
            for expr in _return_exprs(node):
                classes |= _constructed_class_names(mod, expr, assigns, mods)
    for klass in classes:
        if _class_is_subscriptable(mods, klass):
            return True
    return False


def _constructed_class_names(
    mod: _Mod,
    expr: ast.AST | None,
    assigns: dict[str, list[ast.AST]],
    mods: dict[str, _Mod],
    *,
    depth: int = 0,
) -> set[str]:
    if expr is None or depth > 6:
        return set()
    if isinstance(expr, ast.Await):
        return _constructed_class_names(mod, expr.value, assigns, mods, depth=depth + 1)
    if isinstance(expr, ast.Call):
        dotted = _dotted(mod, expr.func)
        found: set[str] = set()
        if dotted:
            resolved = _resolve_wheel_class(mods, dotted) or dotted
            if _find_class(mods, resolved) is not None:
                found.add(resolved)
        if isinstance(expr.func, ast.Name) and expr.func.id in assigns:
            for bound in assigns[expr.func.id]:
                found |= _constructed_class_names(
                    mod, bound, assigns, mods, depth=depth + 1
                )
        return found
    if isinstance(expr, ast.Name) and expr.id in assigns:
        found = set()
        for bound in assigns[expr.id]:
            found |= _constructed_class_names(
                mod, bound, assigns, mods, depth=depth + 1
            )
        return found
    if isinstance(expr, (ast.Attribute, ast.Name)):
        dotted = _dotted(mod, expr)
        if dotted:
            resolved = _resolve_wheel_class(mods, dotted) or dotted
            if _find_class(mods, resolved) is not None:
                return {resolved}
    return set()


def _class_is_subscriptable(mods: dict[str, _Mod], qual: str) -> bool:
    if not qual:
        return False
    bases = _class_base_map(mods)
    resolved = _resolve_wheel_class(mods, qual) or qual
    queue = [resolved]
    seen: set[str] = set()
    while queue:
        current = queue.pop(0)
        if not current or current in seen:
            continue
        seen.add(current)
        if current.split(".")[-1] in _MAPPING_BASES:
            return True
        for mod in mods.values():
            if f"{current}.__getitem__" in mod.functions:
                return True
            node = mod.classes.get(current)
            if node is None:
                continue
            for child in node.body:
                if (
                    isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and child.name == "__getitem__"
                ):
                    return True
        for base in bases.get(current, ()):
            if not base:
                continue
            if base.split(".")[-1] in _MAPPING_BASES:
                return True
            queue.append(_resolve_wheel_class(mods, base) or base)
    return False


def _return_type_public_attrs(mods: dict[str, _Mod], qual: str) -> tuple[str, ...]:
    """Public attribute names of the value ``qual`` returns.

    Dynamic ``type(..., {keys})`` / ``SimpleNamespace(...)`` yields those keys.
    A constructed or annotated class yields its public fields and properties.
    When a top-level field is a sequence of typed objects, also include one
    level of element paths (``choices[0].message.content``).
    """
    if not qual:
        return ()
    for mod in mods.values():
        node = mod.functions.get(qual)
        if node is None or not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        found = _attrs_from_returns(mod, node, mods)
        if found:
            return found
        if node.returns is not None:
            dotted = _dotted(mod, node.returns)
            class_attrs = _class_public_attrs(mods, dotted)
            if class_attrs:
                return class_attrs
    return ()


def _attrs_from_returns(
    mod: _Mod,
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    mods: dict[str, _Mod],
) -> tuple[str, ...]:
    assigns = _local_assigns(node)
    seen: set[str] = set()
    ordered: list[str] = []
    for expr in _return_exprs(node):
        for name in _attrs_from_expr(mod, expr, assigns, mods, depth=0):
            if not name or name in seen:
                continue
            # Nested paths (``choices[0].message.content``) are guidance strings.
            head = name.split("[", 1)[0].split(".", 1)[0]
            if not _public(head):
                continue
            seen.add(name)
            ordered.append(name)
    return tuple(ordered)


def _attrs_from_expr(
    mod: _Mod,
    expr: ast.AST | None,
    assigns: dict[str, list[ast.AST]],
    mods: dict[str, _Mod],
    *,
    depth: int,
) -> list[str]:
    if expr is None or depth > 6:
        return []
    if isinstance(expr, ast.Await):
        return _attrs_from_expr(mod, expr.value, assigns, mods, depth=depth + 1)
    if isinstance(expr, ast.Call):
        dynamic = _dynamic_object_attr_names(expr)
        if dynamic:
            return dynamic
        dotted = _dotted(mod, expr.func)
        top = list(_class_public_attrs(mods, dotted))
        nested = _sequence_element_paths(
            mod, expr, assigns, mods, class_qual=dotted, depth=depth
        )
        return _unique_attrs(top + nested)
    if isinstance(expr, ast.Name) and expr.id in assigns:
        found: list[str] = []
        for value in assigns[expr.id]:
            found.extend(_attrs_from_expr(mod, value, assigns, mods, depth=depth + 1))
        return _unique_attrs(found)
    dotted = _dotted(mod, expr)
    if dotted:
        return list(_class_public_attrs(mods, dotted))
    return []


def _unique_attrs(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _dynamic_object_attr_names(node: ast.Call) -> list[str]:
    """Keys from ``type(..., {..})()`` / ``SimpleNamespace(...)`` constructions."""
    if isinstance(node.func, ast.Call) and _call_name_is(node.func.func, "type"):
        return _type_build_attr_names(node.func)
    if _call_name_is(node.func, "type"):
        return _type_build_attr_names(node)
    if _call_name_is(node.func, "SimpleNamespace"):
        return [
            kw.arg
            for kw in node.keywords
            if isinstance(kw.arg, str) and _public(kw.arg)
        ]
    return []


def _type_build_attr_names(node: ast.Call) -> list[str]:
    if not _call_name_is(node.func, "type") or len(node.args) < 3:
        return []
    namespace = node.args[2]
    if not isinstance(namespace, ast.Dict):
        return []
    out: list[str] = []
    for key, value in zip(namespace.keys, namespace.values):
        if not (
            isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and _public(key.value)
        ):
            continue
        name = key.value
        out.append(name)
        for path in _namespace_value_paths(value):
            if path.startswith("[0]"):
                out.append(f"{name}{path}")
            elif path.startswith(name):
                out.append(path)
            else:
                out.append(f"{name}.{path}")
    return out


def _namespace_value_paths(value: ast.AST | None) -> list[str]:
    """Nested guidance paths under a ``type(..., {field: value})`` entry."""
    if value is None:
        return []
    if isinstance(value, (ast.List, ast.Tuple)) and value.elts:
        nested: list[str] = []
        for elt in value.elts:
            for path in _object_field_paths_from_expr(elt, depth=0):
                nested.append(f"[0].{path}" if path else "[0]")
        return nested
    return [path for path in _object_field_paths_from_expr(value, depth=0) if path]


def _object_field_paths_from_expr(expr: ast.AST | None, *, depth: int) -> list[str]:
    """Dotted field paths for a dynamically built object expression."""
    if expr is None or depth > 6:
        return []
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Call) and _call_name_is(expr.func.func, "type"):
            return _type_build_nested_only(expr.func)
        if _call_name_is(expr.func, "type"):
            return _type_build_nested_only(expr)
        if _call_name_is(expr.func, "SimpleNamespace"):
            return [
                kw.arg
                for kw in expr.keywords
                if isinstance(kw.arg, str) and _public(kw.arg)
            ]
    return []


def _type_build_nested_only(node: ast.Call) -> list[str]:
    """Attribute paths inside a ``type`` namespace (no top-level duplication)."""
    if not _call_name_is(node.func, "type") or len(node.args) < 3:
        return []
    namespace = node.args[2]
    if not isinstance(namespace, ast.Dict):
        return []
    out: list[str] = []
    for key, value in zip(namespace.keys, namespace.values):
        if not (
            isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and _public(key.value)
        ):
            continue
        name = key.value
        nested = _namespace_value_paths(value)
        if nested:
            for path in nested:
                if path.startswith("[0]"):
                    out.append(f"{name}{path}")
                else:
                    out.append(f"{name}.{path}")
        else:
            out.append(name)
    return out


def _sequence_element_paths(
    mod: _Mod,
    call: ast.Call,
    assigns: dict[str, list[ast.AST]],
    mods: dict[str, _Mod],
    *,
    class_qual: str,
    depth: int,
) -> list[str]:
    """``field[0].…`` paths when a constructed field is a sequence of typed objects."""
    if not class_qual or depth > 6:
        return []
    init = _class_init(mods, class_qual)
    if init is None:
        return []
    bound = _bind_init_values(init, call)
    field_of = _init_self_fields(init)
    paths: list[str] = []
    for attr, param in field_of.items():
        value = bound.get(param)
        if value is None:
            continue
        for element_path in _sequence_element_attr_paths(
            mod, value, assigns, mods, depth=depth + 1
        ):
            paths.append(f"{attr}[0].{element_path}" if element_path else f"{attr}[0]")
    return paths


def _sequence_element_attr_paths(
    mod: _Mod,
    value: ast.AST | None,
    assigns: dict[str, list[ast.AST]],
    mods: dict[str, _Mod],
    *,
    depth: int,
) -> list[str]:
    if value is None or depth > 6:
        return []
    if isinstance(value, ast.Name) and value.id in assigns:
        found: list[str] = []
        for expr in assigns[value.id]:
            found.extend(
                _sequence_element_attr_paths(mod, expr, assigns, mods, depth=depth + 1)
            )
        return _unique_attrs(found)
    if isinstance(value, (ast.List, ast.Tuple)):
        found: list[str] = []
        for elt in value.elts:
            found.extend(_object_field_paths(mod, elt, assigns, mods, depth=depth + 1))
        return _unique_attrs(found)
    return []


def _object_field_paths(
    mod: _Mod,
    expr: ast.AST | None,
    assigns: dict[str, list[ast.AST]],
    mods: dict[str, _Mod],
    *,
    depth: int,
) -> list[str]:
    """Paths into a typed object (``body``, ``message.content``); no further sequences."""
    if expr is None or depth > 6:
        return []
    if isinstance(expr, ast.Await):
        return _object_field_paths(mod, expr.value, assigns, mods, depth=depth + 1)
    if isinstance(expr, ast.Name) and expr.id in assigns:
        found: list[str] = []
        for value in assigns[expr.id]:
            found.extend(
                _object_field_paths(mod, value, assigns, mods, depth=depth + 1)
            )
        return _unique_attrs(found)
    if isinstance(expr, ast.Call):
        dynamic = _object_field_paths_from_expr(expr, depth=depth)
        if dynamic:
            return dynamic
        dotted = _dotted(mod, expr.func)
        init = _class_init(mods, dotted)
        if init is None:
            return list(_class_public_attrs(mods, dotted))
        bound = _bind_init_values(init, expr)
        field_of = _init_self_fields(init)
        paths: list[str] = []
        for attr, param in field_of.items():
            if not _public(attr):
                continue
            child = bound.get(param)
            nested = (
                _object_field_paths(mod, child, assigns, mods, depth=depth + 1)
                if child is not None
                else []
            )
            if (
                nested
                and child is not None
                and _looks_like_object(child, assigns, mods, mod)
            ):
                for item in nested:
                    paths.append(f"{attr}.{item}")
            else:
                paths.append(attr)
        return paths or list(_class_public_attrs(mods, dotted))
    dotted = _dotted(mod, expr)
    if dotted:
        return list(_class_public_attrs(mods, dotted))
    return []


def _looks_like_object(
    expr: ast.AST,
    assigns: dict[str, list[ast.AST]],
    mods: dict[str, _Mod],
    mod: _Mod,
) -> bool:
    if isinstance(expr, ast.Call):
        if _dynamic_object_attr_names(expr):
            return True
        dotted = _dotted(mod, expr.func)
        return bool(dotted and _class_init(mods, dotted) is not None)
    if isinstance(expr, ast.Name) and expr.id in assigns:
        return any(
            _looks_like_object(value, assigns, mods, mod) for value in assigns[expr.id]
        )
    return False


def _class_init(
    mods: dict[str, _Mod], dotted: str
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    node = _find_class(mods, dotted)
    if node is None:
        return None
    for child in node.body:
        if (
            isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            and child.name == "__init__"
        ):
            return child
    return None


def _init_self_fields(init: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
    """``self.attr -> param`` when ``__init__`` assigns a parameter onto ``self``."""
    params = {arg.arg for arg in list(init.args.args) + list(init.args.kwonlyargs)}
    params.discard("self")
    fields: dict[str, str] = {}
    for stmt in _walk_function(init):
        if isinstance(stmt, ast.Assign):
            value_name = stmt.value.id if isinstance(stmt.value, ast.Name) else ""
            if value_name not in params:
                continue
            for target in stmt.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                    and _public(target.attr)
                ):
                    fields.setdefault(target.attr, value_name)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Attribute)
            and isinstance(stmt.target.value, ast.Name)
            and stmt.target.value.id == "self"
            and isinstance(stmt.value, ast.Name)
            and stmt.value.id in params
            and _public(stmt.target.attr)
        ):
            fields.setdefault(stmt.target.attr, stmt.value.id)
    return fields


def _bind_init_values(
    init: ast.FunctionDef | ast.AsyncFunctionDef, call: ast.Call
) -> dict[str, ast.AST]:
    """Map ``__init__`` parameter names to the values passed at ``call``."""
    positional = [arg.arg for arg in init.args.args if arg.arg != "self"]
    bound: dict[str, ast.AST] = {}
    for index, arg in enumerate(call.args):
        if index < len(positional):
            bound[positional[index]] = arg
    for keyword in call.keywords:
        if isinstance(keyword.arg, str):
            bound[keyword.arg] = keyword.value
    return bound


def _class_public_attrs(mods: dict[str, _Mod], dotted: str) -> tuple[str, ...]:
    """Public fields and properties of ``dotted``, including ``self.x`` in ``__init__``."""
    if not dotted:
        return ()
    node = _find_class(mods, dotted)
    if node is None:
        return ()
    seen: set[str] = set()
    ordered: list[str] = []

    def add(name: str) -> None:
        if name and name not in seen and _public(name):
            seen.add(name)
            ordered.append(name)

    for child in node.body:
        if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
            add(child.target.id)
        elif isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Name):
                    add(target.id)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_property(child):
                add(child.name)
            elif child.name == "__init__":
                for stmt in _walk_function(child):
                    if isinstance(stmt, ast.Assign):
                        for target in stmt.targets:
                            if (
                                isinstance(target, ast.Attribute)
                                and isinstance(target.value, ast.Name)
                                and target.value.id == "self"
                            ):
                                add(target.attr)
                    elif (
                        isinstance(stmt, ast.AnnAssign)
                        and isinstance(stmt.target, ast.Attribute)
                        and isinstance(stmt.target.value, ast.Name)
                        and stmt.target.value.id == "self"
                    ):
                        add(stmt.target.attr)
    return tuple(ordered)


def _find_class(mods: dict[str, _Mod], dotted: str) -> ast.ClassDef | None:
    for mod in mods.values():
        node = mod.classes.get(dotted)
        if node is not None:
            return node
    leaf = dotted.rsplit(".", 1)[-1]
    matches = [
        node
        for mod in mods.values()
        for qual, node in mod.classes.items()
        if qual.rsplit(".", 1)[-1] == leaf
    ]
    return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class _Mod:
    name: str
    package: str
    tree: ast.AST
    bindings: dict[str, str]
    stars: tuple[str, ...]
    defined: dict[str, str]
    classes: dict[str, ast.ClassDef]
    functions: dict[str, ast.AST]
    exported: tuple[str, ...]


def _index_tree(root: Path) -> dict[str, _Mod]:
    """Parse a wheel, including private modules, for re-exports and types."""
    mods: dict[str, _Mod] = {}
    for py in sorted(root.rglob("*.py")):
        if not py.is_file() or _skipped(py, root):
            continue
        module = _module_name(py, root)
        if not module:
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        package = module if py.name == "__init__.py" else module.rsplit(".", 1)[0]
        bindings, stars = _bind_imports(module, package, tree)
        defined, classes, functions = _definitions(module, tree)
        exported = _exported_names(tree)
        mods[module] = _Mod(
            name=module,
            package=package,
            tree=tree,
            bindings=bindings,
            stars=stars,
            defined=defined,
            classes=classes,
            functions=functions,
            exported=exported,
        )
    return mods


def _bind_imports(
    module: str, package: str, tree: ast.AST
) -> tuple[dict[str, str], tuple[str, ...]]:
    bindings: dict[str, str] = {}
    stars: list[str] = []
    for node in _module_level(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                bindings[local] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        base = _abs_module(package, node.level or 0, node.module or "")
        for alias in node.names:
            if alias.name == "*":
                if base:
                    stars.append(base)
                continue
            local = alias.asname or alias.name
            bindings[local] = f"{base}.{alias.name}" if base else alias.name
    return bindings, tuple(stars)


def _definitions(
    module: str, tree: ast.AST
) -> tuple[dict[str, str], dict[str, ast.ClassDef], dict[str, ast.AST]]:
    defined: dict[str, str] = {}
    classes: dict[str, ast.ClassDef] = {}
    functions: dict[str, ast.AST] = {}
    for node in _module_level(tree):
        if isinstance(node, ast.ClassDef):
            qual = f"{module}.{node.name}"
            # Private classes stay resolvable so a public ``as`` alias can find them.
            defined[node.name] = qual
            classes[qual] = node
            if not _public(node.name):
                continue
            for child in node.body:
                if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                # Dunder methods stay out of the public surface. ``__getitem__``
                # still has a return class, because ``client[name]`` is that call.
                if child.name in {"__init__", "__new__"}:
                    continue
                if child.name.startswith("_") and not (
                    child.name.startswith("__") and child.name.endswith("__")
                ):
                    method = f"{qual}.{child.name}"
                    functions[method] = child
                    continue
                if child.name.startswith("__"):
                    functions[f"{qual}.{child.name}"] = child
                    continue
                method = f"{qual}.{child.name}"
                functions[method] = child
                if _public(child.name):
                    defined[f"{node.name}.{child.name}"] = method
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = f"{module}.{node.name}"
            # Private helpers are defined so ``from ._mod import _fn as name`` resolves.
            defined[node.name] = qual
            functions[qual] = node
    return defined, classes, functions


def _public_imports(mods: dict[str, _Mod]) -> set[str]:
    """Public names a non-private module binds with ``import`` / ``from ... import``.

    The source may be private (``from ._impl import _helper as helper``). The
    local public name is still part of that module's export surface.
    """
    found: set[str] = set()
    for mod in mods.values():
        if any(part.startswith("_") for part in mod.name.split(".") if part):
            continue
        for local in mod.bindings:
            if not _public(local) or "." in local:
                continue
            found.add(f"{mod.name}.{local}")
    return found


def _module_values(mods: dict[str, _Mod]) -> set[str]:
    """Public data names assigned at module level (``pkg.api_base = ...``).

    Functions and classes are already in the callable surface. Names that
    start with ``_`` are not part of that surface.

    Public re-exports of those values (``from ._constants import HUMAN as HUMAN``,
    or ``from m import X``, listed in ``__all__`` when present) are part of the
    consumer-facing constant set, resolved against this wheel's own modules.
    Without that, a removed re-export is only visible as a private defining
    path and never matches ``pkg.HUMAN`` reads.

    Public submodules themselves (``pkg.sub``) are also part of the surface:
    ``import pkg.sub`` breaks when that file is gone, even with no attribute use.
    """
    found: set[str] = set()
    assigned = _assigned_value_locals(mods)
    for mod in mods.values():
        defined = {name for name in mod.defined if _public(name.split(".")[-1])}
        for node in _module_level(mod.tree):
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                if not _public(target.id) or target.id in defined:
                    continue
                found.add(f"{mod.name}.{target.id}")
        # Public module re-exports of data names (not callables/classes).
        if any(part.startswith("_") for part in mod.name.split(".") if part):
            continue
        allow = set(mod.exported) if mod.exported else None
        for local in mod.bindings:
            if not _public(local) or "." in local:
                continue
            if allow is not None and local not in allow:
                continue
            if _resolves_to_assigned_value(mods, mod.name, local, assigned):
                found.add(f"{mod.name}.{local}")
    found |= _public_modules(mods)
    return found


def _assigned_value_locals(mods: dict[str, _Mod]) -> dict[str, set[str]]:
    """Module → public names bound by assignment (not class/function defs)."""
    found: dict[str, set[str]] = {}
    for mod in mods.values():
        defined = {name for name in mod.defined if "." not in name}
        names: set[str] = set()
        for node in _module_level(mod.tree):
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                if not _public(target.id) or target.id in defined:
                    continue
                names.add(target.id)
        if names:
            found[mod.name] = names
    return found


def _resolves_to_assigned_value(
    mods: dict[str, _Mod],
    module: str,
    name: str,
    assigned: dict[str, set[str]],
    stack: set[tuple[str, str]] | None = None,
) -> bool:
    """True when ``module.name`` follows imports to a module-level data assignment."""
    key = (module, name)
    seen = stack if stack is not None else set()
    if key in seen or module not in mods:
        return False
    seen.add(key)
    mod = mods[module]
    if name in assigned.get(module, ()):
        return True
    if name in mod.defined:
        return False
    target = mod.bindings.get(name)
    if not target or "." not in target:
        return False
    src_mod, _, src_name = target.rpartition(".")
    return _resolves_to_assigned_value(mods, src_mod, src_name, assigned, seen)


def _public_modules(mods: dict[str, _Mod]) -> set[str]:
    """Public submodule paths present in the wheel (``pkg.sub``, not the top package)."""
    found: set[str] = set()
    for name in mods:
        parts = [part for part in name.split(".") if part]
        if len(parts) < 2:
            continue
        if any(part.startswith("_") for part in parts):
            continue
        found.add(name)
    return found


def _under_gone_module(symbol: str, gone_modules: set[str]) -> bool:
    """True when ``symbol`` is a removed submodule or a name defined under one."""
    if not symbol or not gone_modules:
        return False
    if symbol in gone_modules:
        return True
    parts = [part for part in symbol.split(".") if part]
    # Walk prefixes instead of scanning every gone module (large wheels).
    for index in range(len(parts) - 1, 0, -1):
        if ".".join(parts[:index]) in gone_modules:
            return True
    return False


def _public_suffix_index(
    new_public: set[str],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Relative-suffix and leaf indexes over ``new_public`` for gone-module moves."""
    by_relative: dict[str, list[str]] = {}
    by_leaf: dict[str, list[str]] = {}
    for name in new_public:
        parts = [part for part in name.split(".") if part]
        if not parts:
            continue
        by_leaf.setdefault(parts[-1], []).append(name)
        for start in range(1, len(parts)):
            by_relative.setdefault(".".join(parts[start:]), []).append(name)
        # ``name == relative`` when the new path has no package prefix.
        by_relative.setdefault(name, []).append(name)
    return by_relative, by_leaf


def _unique_relative_leaf_dest(
    symbol: str,
    new_public: set[str],
    *,
    by_relative: dict[str, list[str]] | None = None,
) -> str:
    """New-wheel path that uniquely ends with the package-relative leaf of ``symbol``.

    ``acmekit.util.logger`` → relative ``util.logger`` → ``acmekit.core.util.logger``
    when that suffix is unique on the new surface.
    """
    parts = [part for part in (symbol or "").split(".") if part]
    if len(parts) < 2:
        return ""
    package = parts[0]
    relative = ".".join(parts[1:])
    if by_relative is None:
        hits = sorted(
            name
            for name in new_public
            if name != symbol
            and name.startswith(package + ".")
            and (name.endswith("." + relative) or name == relative)
        )
    else:
        hits = sorted(
            name
            for name in by_relative.get(relative, ())
            if name != symbol and name.startswith(package + ".")
        )
    if len(hits) == 1:
        return hits[0]
    return ""


def _resolve_gone_module_symbols(
    changes: list[ApiChange],
    gone_modules: set[str],
    new_public: set[str],
    *,
    old_index: dict[str, _Mod] | None = None,
    new_index: dict[str, _Mod] | None = None,
    aliases: dict[str, tuple[str, ...]] | None = None,
) -> list[ApiChange]:
    """Turn gone-submodule removals into moves when a relative leaf still exists.

    Otherwise keep the removal and, when no same-leaf name remains anywhere on
    the new surface, try a renamed-exception match; if that also fails, tell
    apply the symbol has no replacement. Prefer a public re-export over a
    private defining path when ``aliases`` lists one.
    """
    if not gone_modules:
        return changes
    by_relative, by_leaf = _public_suffix_index(new_public)
    old_bases = _class_base_map(old_index) if old_index else {}
    new_bases = _class_base_map(new_index) if new_index else {}
    out: list[ApiChange] = []
    for change in changes:
        if change.kind != "removed" or (change.new or "").strip():
            out.append(change)
            continue
        symbol = change.symbol or change.old
        if not _under_gone_module(symbol, gone_modules):
            out.append(change)
            continue
        dest = _unique_relative_leaf_dest(symbol, new_public, by_relative=by_relative)
        if dest:
            dest = _public_alias_name(dest, aliases)
            out.append(
                ApiChange(
                    kind=change.kind,
                    symbol=change.symbol,
                    old=change.old or symbol,
                    new=dest,
                    detail=f"{_short(symbol)} moved to {dest}",
                    confidence=change.confidence,
                    source=change.source,
                    service=change.service,
                    aliases=change.aliases,
                )
            )
            continue
        leaf = symbol.rsplit(".", 1)[-1]
        leaf_hits = [name for name in by_leaf.get(leaf, ()) if name != symbol]
        if leaf_hits:
            out.append(change)
            continue
        if old_index is not None and new_index is not None:
            renamed = _renamed_exception_dest(
                symbol,
                old_index=old_index,
                new_index=new_index,
                new_public=new_public,
                old_bases=old_bases,
                new_bases=new_bases,
            )
            if renamed:
                renamed = _public_alias_name(renamed, aliases)
                out.append(
                    ApiChange(
                        kind=change.kind,
                        symbol=change.symbol,
                        old=change.old or symbol,
                        new=renamed,
                        detail=f"{_short(symbol)} moved to {renamed}",
                        confidence=change.confidence,
                        source=change.source,
                        service=change.service,
                        aliases=change.aliases,
                    )
                )
                continue
        detail = change.detail or f"{_short(symbol)} removed"
        if "no replacement" not in detail.lower():
            detail = (
                f"{detail}; no replacement in the new wheel "
                "(use the stdlib or remove the call)"
            )
        out.append(
            ApiChange(
                kind=change.kind,
                symbol=change.symbol,
                old=change.old,
                new=change.new,
                detail=detail,
                confidence=change.confidence,
                source=change.source,
                service=change.service,
                aliases=change.aliases,
            )
        )
    return out


_CAMEL_LEAF = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|$)|[a-z]+\d*|\d+")
_EXCEPTION_SUFFIX = frozenset({"error", "exception"})
_BUILTIN_EXCEPTIONS = frozenset(
    {
        "BaseException",
        "Exception",
        "ArithmeticError",
        "AssertionError",
        "AttributeError",
        "BufferError",
        "EOFError",
        "ImportError",
        "LookupError",
        "MemoryError",
        "NameError",
        "OSError",
        "ReferenceError",
        "RuntimeError",
        "StopAsyncIteration",
        "StopIteration",
        "SyntaxError",
        "SystemError",
        "SystemExit",
        "TypeError",
        "ValueError",
        "Warning",
        "FloatingPointError",
        "OverflowError",
        "ZeroDivisionError",
        "ModuleNotFoundError",
        "IndexError",
        "KeyError",
        "UnboundLocalError",
        "BlockingIOError",
        "ChildProcessError",
        "ConnectionError",
        "BrokenPipeError",
        "ConnectionAbortedError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "FileExistsError",
        "FileNotFoundError",
        "InterruptedError",
        "IsADirectoryError",
        "NotADirectoryError",
        "PermissionError",
        "ProcessLookupError",
        "TimeoutError",
        "NotImplementedError",
        "RecursionError",
        "IndentationError",
        "TabError",
        "UnicodeError",
        "UnicodeDecodeError",
        "UnicodeEncodeError",
        "UnicodeTranslateError",
        "EnvironmentError",
        "IOError",
        "WindowsError",
        "GeneratorExit",
        "KeyboardInterrupt",
    }
)


def _exception_leaf_tokens(leaf: str) -> frozenset[str]:
    """CamelCase tokens of a class leaf, ignoring Error/Exception and leading API."""
    pieces = _CAMEL_LEAF.findall(leaf) or ([leaf] if leaf else [])
    tokens = [piece.lower() for piece in pieces if piece]
    while tokens and tokens[-1] in _EXCEPTION_SUFFIX:
        tokens.pop()
    if tokens and tokens[0] == "api":
        tokens = tokens[1:]
    return frozenset(token for token in tokens if len(token) >= 2)


def _is_exception_type(qual: str, bases: dict[str, tuple[str, ...]]) -> bool:
    """True when ``qual`` subclasses a builtin exception in this wheel's hierarchy."""
    if not qual:
        return False
    queue = [qual]
    seen: set[str] = set()
    while queue:
        cur = queue.pop(0)
        if not cur or cur in seen:
            continue
        seen.add(cur)
        leaf = cur.rsplit(".", 1)[-1]
        if leaf in _BUILTIN_EXCEPTIONS or cur in _BUILTIN_EXCEPTIONS:
            return True
        queue.extend(bases.get(cur, ()))
    return False


def _exception_base_leaves(
    qual: str, bases: dict[str, tuple[str, ...]]
) -> frozenset[str]:
    """Simple names of every base reachable from ``qual`` (including builtins)."""
    found: set[str] = set()
    queue = list(bases.get(qual, ()))
    seen = {qual}
    while queue:
        cur = queue.pop(0)
        if not cur or cur in seen:
            continue
        seen.add(cur)
        found.add(cur.rsplit(".", 1)[-1])
        queue.extend(bases.get(cur, ()))
    return frozenset(found)


def _sibling_module_scores(
    old_qual: str,
    old_index: dict[str, _Mod],
    new_classes: set[str],
) -> dict[str, int]:
    """How many same-leaf siblings from the old module landed in each new module."""
    parts = old_qual.rsplit(".", 1)
    if len(parts) < 2:
        return {}
    old_mod, old_leaf = parts[0], parts[1]
    mod = old_index.get(old_mod)
    if mod is None:
        return {}
    sibling_leaves = {qual.rsplit(".", 1)[-1] for qual in mod.classes} - {old_leaf}
    if not sibling_leaves:
        return {}
    scores: dict[str, int] = {}
    for qual in new_classes:
        leaf = qual.rsplit(".", 1)[-1]
        if leaf not in sibling_leaves:
            continue
        dest_mod = qual.rsplit(".", 1)[0]
        scores[dest_mod] = scores.get(dest_mod, 0) + 1
    return scores


def _renamed_exception_dest(
    old_qual: str,
    *,
    old_index: dict[str, _Mod],
    new_index: dict[str, _Mod],
    new_public: set[str] | None = None,
    old_bases: dict[str, tuple[str, ...]] | None = None,
    new_bases: dict[str, tuple[str, ...]] | None = None,
) -> str:
    """Unique new exception whose leaf tokens contain the old leaf's tokens.

    Used when a removed class has no same-leaf hit. Prefers the same base-class
    chain and the module that received sibling classes. Empty when ambiguous
    or unrelated.
    """
    if not old_qual or "." not in old_qual:
        return ""
    old_classes = {qual for mod in old_index.values() for qual in mod.classes}
    if old_qual not in old_classes:
        return ""
    if old_bases is None:
        old_bases = _class_base_map(old_index)
    if new_bases is None:
        new_bases = _class_base_map(new_index)
    if not _is_exception_type(old_qual, old_bases):
        return ""
    old_leaf = old_qual.rsplit(".", 1)[-1]
    want = _exception_leaf_tokens(old_leaf)
    if not want:
        return ""
    new_classes = {qual for mod in new_index.values() for qual in mod.classes}
    if new_public is not None:
        new_classes = {qual for qual in new_classes if qual in new_public}
    hits: list[str] = []
    for qual in sorted(new_classes):
        leaf = qual.rsplit(".", 1)[-1]
        if leaf == old_leaf:
            continue
        if not _is_exception_type(qual, new_bases):
            continue
        have = _exception_leaf_tokens(leaf)
        if want <= have:
            hits.append(qual)
    if not hits:
        return ""
    if len(hits) == 1:
        return hits[0]
    old_base_leaves = _exception_base_leaves(old_qual, old_bases)
    sibling_scores = _sibling_module_scores(old_qual, old_index, new_classes)

    def rank(qual: str) -> tuple[int, int]:
        overlap = len(old_base_leaves & _exception_base_leaves(qual, new_bases))
        return (overlap, sibling_scores.get(qual.rsplit(".", 1)[0], 0))

    ranked = sorted(hits, key=lambda qual: (-rank(qual)[0], -rank(qual)[1], qual))
    if rank(ranked[0]) == rank(ranked[1]):
        return ""
    return ranked[0]


def _exported_names(tree: ast.AST) -> tuple[str, ...]:
    for node in _module_level(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "__all__"
            for target in node.targets
        ):
            continue
        if not isinstance(node.value, (ast.List, ast.Tuple)):
            continue
        names = [
            elt.value
            for elt in node.value.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        ]
        return tuple(names)
    return ()


def _module_level(tree: ast.AST):
    """Module statements, including those nested in ``if`` but not in defs."""
    stack = list(getattr(tree, "body", []) or [])
    while stack:
        node = stack.pop(0)
        if isinstance(node, ast.If):
            stack = list(node.body) + list(node.orelse) + stack
            continue
        yield node


def _abs_module(package: str, level: int, module: str) -> str:
    if level <= 0:
        return module
    parts = [part for part in package.split(".") if part]
    drop = level - 1
    if drop:
        parts = parts[:-drop] if drop <= len(parts) else []
    if module:
        parts.extend(part for part in module.split(".") if part)
    return ".".join(parts)


def _public_aliases(
    mods: dict[str, _Mod], symbols: set[str]
) -> dict[str, tuple[str, ...]]:
    """Map a defining qualname to public names from package and submodule re-exports."""
    found: dict[str, set[str]] = {}

    def lookup(module: str, name: str, stack: set[tuple[str, str]]) -> str | None:
        key = (module, name)
        if key in stack or module not in mods:
            return None
        stack.add(key)
        mod = mods[module]
        if name in mod.defined:
            return mod.defined[name]
        target = mod.bindings.get(name)
        if target and "." in target:
            src_mod, _, src_name = target.rpartition(".")
            resolved = lookup(src_mod, src_name, stack)
            if resolved:
                return resolved
        for source in mod.stars:
            resolved = lookup(source, name, stack)
            if resolved:
                return resolved
        return None

    for module, mod in mods.items():
        names = set(mod.bindings) | set(mod.defined)
        for source in mod.stars:
            src = mods.get(source)
            if src is None:
                continue
            names.update(src.exported or set(src.defined) | set(src.bindings))
        for name in names:
            if not name or name.startswith("_") or "." in name:
                continue
            target = lookup(module, name, set())
            if not target:
                continue
            public = f"{module}.{name}"
            if public != target:
                found.setdefault(target, set()).add(public)
            if target in mod.classes or any(
                item.startswith(target + ".") for item in symbols
            ):
                prefix = target + "."
                for symbol in symbols:
                    if not symbol.startswith(prefix):
                        continue
                    alias = public + "." + symbol[len(prefix) :]
                    if alias != symbol:
                        found.setdefault(symbol, set()).add(alias)
    return {key: tuple(sorted(value)) for key, value in found.items()}


def _return_classes(mods: dict[str, _Mod]) -> dict[str, set[str]]:
    """Class a function returns, from its annotation or ``return Class(...)``.

    A later call can use this to turn ``client.messages.create`` into
    ``Messages.create``, and a subscript into the class ``__getitem__`` returns.
    """
    classes = {qual for mod in mods.values() for qual in mod.classes}
    inverse: dict[str, str] = {}
    symbols = {
        symbol for mod in mods.values() for symbol in (*mod.functions, *mod.classes)
    }
    aliases = _public_aliases(mods, symbols)
    for defining, names in aliases.items():
        if defining in classes:
            for name in names:
                inverse.setdefault(name, defining)
    direct: dict[str, set[str]] = {}
    pending: dict[str, set[str]] = {}
    for mod in mods.values():
        for qual, node in mod.functions.items():
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            owner, _method = _owner_method(qual)
            local = _function_bindings(mod, node)
            binds = _name_binds(node)
            found: set[str] = set()
            calls: set[str] = set()
            if node.returns is not None:
                found |= _annotation_classes(mod, node.returns, classes, inverse, local)
            for expr in _return_exprs(node):
                klasses, called = _expr_classes(
                    mod, expr, binds, owner, classes, inverse, local, depth=0
                )
                found |= klasses
                calls |= called
            if found:
                direct[qual] = found
            if calls:
                pending[qual] = calls
    resolved = {key: set(value) for key, value in direct.items()}
    class_bases = _class_base_map(mods)
    for _ in range(len(pending) + 2):
        changed = False
        for qual, called in pending.items():
            found = set(resolved.get(qual, ()))
            for target in called:
                inherited = set(resolved.get(target, ()))
                if not inherited:
                    owner, method = _owner_method(target)
                    inherited = _base_return_classes(
                        owner, method, mods, resolved, bases=class_bases
                    )
                if inherited - found:
                    found |= inherited
                    changed = True
            if found and found != resolved.get(qual):
                resolved[qual] = found
                changed = True
        if not changed:
            break
    found = {key: value for key, value in resolved.items() if value}
    # ``pkg.resource.method`` is the name a caller writes; the body lives on
    # ``pkg._mod.resource.method``. Both name the same return.
    for qual, klasses in list(found.items()):
        for alias in aliases.get(qual, ()):
            found.setdefault(alias, set()).update(klasses)
    return found


def _function_bindings(mod: _Mod, node: ast.AST) -> dict[str, str]:
    """Imports inside the function (``from .resources.messages import Messages``)."""
    found: dict[str, str] = {}
    for child in _walk_function(node):
        if isinstance(child, ast.ImportFrom):
            base = _abs_module(mod.package, child.level or 0, child.module or "")
            for alias in child.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                found[local] = f"{base}.{alias.name}" if base else alias.name
        elif isinstance(child, ast.Import):
            for alias in child.names:
                local = alias.asname or alias.name.split(".")[0]
                found[local] = alias.name if alias.asname else alias.name.split(".")[0]
    return found


def _annotation_classes(
    mod: _Mod,
    node: ast.AST,
    classes: set[str],
    inverse: dict[str, str],
    local: dict[str, str],
) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        resolved = _class_named(mod, node.value, classes, inverse, local)
        return {resolved} if resolved else set()
    if isinstance(node, ast.Name):
        dotted = local.get(node.id) or _dotted(mod, node)
        resolved = _class_named(mod, dotted, classes, inverse, local)
        return {resolved} if resolved else set()
    if isinstance(node, ast.Attribute):
        resolved = _class_named(mod, _dotted(mod, node), classes, inverse, local)
        return {resolved} if resolved else set()
    if isinstance(node, ast.Subscript):
        # Optional[Engine] / list[Engine]: the parameter, not the container.
        slice_node = node.slice
        return _annotation_classes(mod, slice_node, classes, inverse, local)
    if isinstance(node, ast.BinOp):
        return _annotation_classes(
            mod, node.left, classes, inverse, local
        ) | _annotation_classes(mod, node.right, classes, inverse, local)
    return set()


def _class_named(
    mod: _Mod,
    dotted: str,
    classes: set[str],
    inverse: dict[str, str],
    local: dict[str, str],
) -> str:
    if not dotted:
        return ""
    if dotted in local:
        dotted = local[dotted]
    if dotted in classes:
        return dotted
    if inverse.get(dotted) in classes:
        return inverse[dotted]
    tail = dotted.split(".")[-1]
    for candidate in (
        mod.defined.get(tail, ""),
        mod.bindings.get(tail, ""),
        local.get(tail, ""),
    ):
        if candidate in classes:
            return candidate
        if inverse.get(candidate) in classes:
            return inverse[candidate]
    return ""


def _expr_classes(
    mod: _Mod,
    expr: ast.AST | None,
    binds: dict[str, list[tuple[ast.AST, int | None]]],
    owner: str,
    classes: set[str],
    inverse: dict[str, str],
    local: dict[str, str],
    depth: int,
) -> tuple[set[str], set[str]]:
    """``(classes, called function qualnames)`` for one return expression."""
    if expr is None or depth > 8:
        return set(), set()
    if isinstance(expr, ast.Await):
        return _expr_classes(
            mod, expr.value, binds, owner, classes, inverse, local, depth + 1
        )
    if isinstance(expr, ast.Name):
        if expr.id in {"self", "cls"} and owner in classes:
            return {owner}, set()
        if expr.id in local:
            named = _class_named(mod, local[expr.id], classes, inverse, local)
            return ({named} if named else set()), set()
        found: set[str] = set()
        called: set[str] = set()
        for value, index in binds.get(expr.id, []):
            if index is None:
                klasses, more = _expr_classes(
                    mod, value, binds, owner, classes, inverse, local, depth + 1
                )
                found |= klasses
                called |= more
        if found or called:
            return found, called
        named = _class_named(mod, _dotted(mod, expr), classes, inverse, local)
        return ({named} if named else set()), set()
    if isinstance(expr, ast.Attribute):
        named = _class_named(mod, _dotted(mod, expr), classes, inverse, local)
        return ({named} if named else set()), set()
    if isinstance(expr, ast.Call):
        default = _mapping_default(expr)
        if default is not None:
            return _expr_classes(
                mod, default, binds, owner, classes, inverse, local, depth + 1
            )
        constructed = _class_named(
            mod, _dotted(mod, expr.func), classes, inverse, local
        )
        if (
            not constructed
            and isinstance(expr.func, ast.Name)
            and expr.func.id in {"cls", "self"}
        ):
            constructed = owner if owner in classes else ""
        if constructed:
            return {constructed}, set()
        if isinstance(expr.func, ast.Name) and expr.func.id not in {"self", "cls"}:
            klasses: set[str] = set()
            called: set[str] = set()
            for value, _index in binds.get(expr.func.id, []):
                more, more_calls = _expr_classes(
                    mod, value, binds, owner, classes, inverse, local, depth + 1
                )
                klasses |= more
                called |= more_calls
            if klasses or called:
                return klasses, called
        called_name = _called_qual(mod, expr.func, owner, local, classes, inverse)
        return set(), ({called_name} if called_name else set())
    if isinstance(expr, ast.IfExp):
        left, left_calls = _expr_classes(
            mod, expr.body, binds, owner, classes, inverse, local, depth + 1
        )
        right, right_calls = _expr_classes(
            mod, expr.orelse, binds, owner, classes, inverse, local, depth + 1
        )
        return left | right, left_calls | right_calls
    return set(), set()


def _called_qual(
    mod: _Mod,
    func: ast.AST,
    owner: str,
    local: dict[str, str],
    classes: set[str],
    inverse: dict[str, str],
) -> str:
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in {"self", "cls"}
    ):
        return f"{owner}.{func.attr}" if owner else ""
    if isinstance(func, ast.Name):
        return (
            local.get(func.id)
            or mod.defined.get(func.id)
            or mod.bindings.get(func.id, "")
        )
    if isinstance(func, ast.Attribute):
        dotted = _dotted(mod, func)
        receiver = _class_named(mod, _dotted(mod, func.value), classes, inverse, local)
        if receiver:
            return f"{receiver}.{func.attr}"
        return dotted
    return ""


def _class_base_map(mods: dict[str, _Mod]) -> dict[str, tuple[str, ...]]:
    """Qualname -> resolved base class names, computed once per wheel index."""
    classes = {qual for mod in mods.values() for qual in mod.classes}
    bases: dict[str, tuple[str, ...]] = {}
    for mod in mods.values():
        for qual, node in mod.classes.items():
            bases[qual] = tuple(
                _resolve_wheel_class(mods, raw, classes=classes) or raw
                for raw in (_base_name(mod, base) for base in node.bases)
            )
    return bases


def _base_return_classes(
    owner: str,
    method: str,
    mods: dict[str, _Mod],
    resolved: dict[str, set[str]],
    *,
    bases: dict[str, tuple[str, ...]] | None = None,
) -> set[str]:
    if not owner or not method:
        return set()
    if bases is None:
        bases = _class_base_map(mods)
    queue = list(bases.get(owner, ()))
    seen = {owner}
    while queue:
        base = queue.pop(0)
        if not base or base in seen:
            continue
        seen.add(base)
        found = resolved.get(f"{base}.{method}")
        if found:
            return set(found)
        queue.extend(bases.get(base, ()))
    return set()


def _class_kinds(mods: dict[str, _Mod]) -> dict[str, str]:
    """Container/model kinds for classes, following every same-wheel base.

    Re-export paths (``from pkg import SeqBase`` → ``pkg.SeqBase``) resolve to
    the defining class before ancestry is walked. Bases outside this wheel are
    ignored unless their tail is a known sequence/mapping/model name.
    """
    bases = _class_base_map(mods)
    kinds: dict[str, str] = {}
    pending = set(bases)
    while pending:
        progressed = False
        for qual in list(pending):
            kind = ""
            waiting = False
            for base in bases[qual]:
                if not base:
                    continue
                tail = base.split(".")[-1]
                if tail in _MAPPING_BASES:
                    kind = "dict"
                    continue
                if tail in _SEQUENCE_BASES:
                    if kind not in {"dict", "model"}:
                        kind = "list"
                    continue
                if _is_model_base(base):
                    kind = "model"
                    continue
                if base in bases and base not in kinds and base != qual:
                    waiting = True
                    continue
                parent = kinds.get(base, "")
                if parent == "model":
                    kind = "model"
                elif parent == "dict" and kind != "model":
                    kind = "dict"
                elif parent == "list" and kind not in {"dict", "model"}:
                    kind = "list"
            if waiting and not kind:
                continue
            kinds[qual] = kind
            pending.discard(qual)
            progressed = True
        if not progressed:
            for qual in pending:
                kinds[qual] = ""
            break
    # Annotation aliases (``from pkg import Gens`` → ``pkg.Gens``) need the
    # same kind as the defining class for Union member checks.
    for mod in mods.values():
        for local, target in mod.bindings.items():
            defining = _resolve_wheel_class(mods, target)
            if not defining or defining not in kinds:
                continue
            kinds.setdefault(f"{mod.name}.{local}", kinds[defining])
    return kinds


def _resolve_wheel_class(
    mods: dict[str, _Mod],
    dotted: str,
    *,
    classes: set[str] | None = None,
) -> str:
    """Defining class qualname in ``mods``, chasing package re-exports."""
    if not dotted:
        return ""
    if classes is None:
        classes = {qual for mod in mods.values() for qual in mod.classes}
    seen: set[str] = set()
    current = dotted
    while current and current not in classes and current not in seen:
        seen.add(current)
        module, sep, name = current.rpartition(".")
        if not sep or not name or module not in mods:
            break
        mod = mods[module]
        if name in mod.defined:
            current = mod.defined[name]
            continue
        target = mod.bindings.get(name)
        if target:
            current = target
            continue
        found = ""
        for source in mod.stars:
            src = mods.get(source)
            if src is None:
                continue
            if name in src.defined:
                found = src.defined[name]
                break
            nested = src.bindings.get(name)
            if nested:
                found = nested
                break
        if not found:
            break
        current = found
    return current if current in classes else ""


def _is_model_base(base: str) -> bool:
    return base.split(".")[-1] == "BaseModel"


def _base_name(mod: _Mod, node: ast.AST) -> str:
    """``class Child(Base["T"])`` still inherits from ``Base``."""
    while isinstance(node, ast.Subscript):
        node = node.value
    return _dotted(mod, node)


def _method_owners(mods: dict[str, _Mod]) -> dict[str, str]:
    """``Child.method`` → ``Base.method`` when the child does not define it."""
    methods: dict[str, set[str]] = {}
    bases: dict[str, tuple[str, ...]] = {}
    for mod in mods.values():
        for qual, node in mod.classes.items():
            bases[qual] = tuple(
                _resolve_wheel_class(mods, raw) or raw
                for raw in (_base_name(mod, base) for base in node.bases)
            )
        for qual in mod.functions:
            owner, method = _owner_method(qual)
            if owner and method:
                methods.setdefault(owner, set()).add(method)
    found: dict[str, str] = {}
    for owner in bases:
        own = methods.get(owner, set())
        seen_methods: set[str] = set()
        walked = {owner}
        queue = list(bases.get(owner, ()))
        while queue:
            base = queue.pop(0)
            if not base or base in walked:
                continue
            walked.add(base)
            for method in methods.get(base, ()):
                if method in own or method in seen_methods:
                    continue
                seen_methods.add(method)
                found[f"{owner}.{method}"] = f"{base}.{method}"
            queue.extend(bases.get(base, ()))
    return found


def _mapping_default(expr: ast.Call) -> ast.AST | None:
    """``kwargs.pop(key, Factory)`` may be the value held in that name.

    A method call on ``self`` or ``cls`` stays a call, so ``client.get`` is
    not replaced by its default argument.
    """
    func = expr.func
    if not isinstance(func, ast.Attribute) or func.attr not in {"get", "pop"}:
        return None
    if len(expr.args) < 2 or not isinstance(func.value, ast.Name):
        return None
    if func.value.id in {"self", "cls"}:
        return None
    return expr.args[1]


def _dotted(mod: _Mod, node: ast.AST | None) -> str:
    if isinstance(node, ast.Name):
        return mod.bindings.get(node.id) or (mod.defined.get(node.id) or node.id)
    if isinstance(node, ast.Attribute):
        base = _dotted(mod, node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _return_kinds(mods: dict[str, _Mod]) -> dict[str, str]:
    """``dict`` / ``list`` for containers; ``model`` / ``object`` for attribute shapes."""
    classes = _class_kinds(mods)
    hints: dict[str, set[str]] = {}
    supers: dict[str, tuple[str, str]] = {}
    for mod in mods.values():
        for qual, node in mod.functions.items():
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            hints[qual] = _return_hints(mod, node, classes, qual)
            owner, method = _owner_method(qual)
            delegated = _super_method(node)
            if owner and delegated:
                supers[qual] = (owner, delegated)
    kinds: dict[str, str] = {qual: "" for qual in hints}
    bases = {
        qual: tuple(
            _resolve_wheel_class(mods, raw) or raw
            for raw in (_base_name(mod, base) for base in node.bases)
        )
        for mod in mods.values()
        for qual, node in mod.classes.items()
    }
    known_kinds = _CONTAINER_KINDS | _TYPED_KINDS
    for _ in range(len(hints) + 2):
        changed = False
        for qual, items in hints.items():
            kind = kinds[qual]
            for item in items:
                if item in known_kinds:
                    kind = _prefer_kind(kind, item)
                elif item.startswith("fn:"):
                    target = item[3:]
                    inherited = kinds.get(target, "")
                    if not inherited:
                        inherited = _class_return_kind(target, classes)
                    if not inherited:
                        base_owner, base_method = _owner_method(target)
                        inherited = _base_method_kind(
                            base_owner, base_method, bases, kinds
                        )
                    kind = _prefer_kind(kind, inherited)
            owner_method = supers.get(qual)
            if owner_method:
                owner, method = owner_method
                kind = _prefer_kind(
                    kind, _base_method_kind(owner, method, bases, kinds)
                )
            if kind != kinds[qual]:
                kinds[qual] = kind
                changed = True
        if not changed:
            break
    # Subclass.method that only exists on a base still needs a return kind so
    # ``Client.generate`` compares against ``BaseClient.generate``.
    for child_qual, base_qual in _method_owners(mods).items():
        if kinds.get(child_qual):
            continue
        kind = kinds.get(base_qual, "")
        if kind:
            kinds[child_qual] = kind
    return {qual: kind for qual, kind in kinds.items() if kind}


def _class_return_kind(dotted: str, classes: dict[str, str]) -> str:
    """Kind of a constructed class, including plain attribute-shaped types."""
    if not dotted:
        return ""
    if dotted in classes:
        return classes[dotted] or "object"
    tail = dotted.split(".")[-1]
    for qual, kind in classes.items():
        if qual.rsplit(".", 1)[-1] == tail:
            return kind or "object"
    return ""


def _prefer_kind(current: str, new: str) -> str:
    if not new:
        return current
    # Prefer sequence over mapping when a list-of-dicts is both. Bare
    # ``object`` must not outrank a container: Union/body hints often mix a
    # sequence class with an attribute-shaped sibling, and response_shape
    # needs the container kind to fire. ``model`` still outranks containers.
    rank = {"object": 1, "dict": 2, "list": 3, "model": 4}
    if rank.get(new, 0) >= rank.get(current, 0):
        return new
    return current


def _owner_method(qual: str) -> tuple[str, str]:
    parts = qual.split(".")
    if len(parts) < 3:
        return "", ""
    return ".".join(parts[:-1]), parts[-1]


def _base_method_kind(
    owner: str,
    method: str,
    bases: dict[str, tuple[str, ...]],
    kinds: dict[str, str],
) -> str:
    seen: set[str] = set()
    queue = list(bases.get(owner, ()))
    while queue:
        base = queue.pop(0)
        if not base or base in seen:
            continue
        seen.add(base)
        kind = kinds.get(f"{base}.{method}", "")
        if kind:
            return kind
        queue.extend(bases.get(base, ()))
    return ""


def _return_hints(
    mod: _Mod, node: ast.AST, classes: dict[str, str], qual: str
) -> set[str]:
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    _expr_kinds.seen = set()
    found: set[str] = set()
    if node.returns is not None:
        found |= _expr_kinds(mod, node.returns, {}, classes)
    assigns = _local_assigns(node)
    for expr in _return_exprs(node):
        found |= _expr_kinds(mod, expr, assigns, classes)
    found |= _instance_call_hints(mod, node, qual)
    return found


def _local_assigns(node: ast.AST) -> dict[str, list[ast.AST]]:
    found: dict[str, list[ast.AST]] = {}
    for child in _walk_function(node):
        if isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(child.value)
        elif (
            isinstance(child, ast.AnnAssign)
            and isinstance(child.target, ast.Name)
            and child.value is not None
        ):
            found.setdefault(child.target.id, []).append(child.value)
    return found


def _return_exprs(node: ast.AST) -> list[ast.expr]:
    found: list[ast.expr] = []
    for child in _walk_function(node):
        if isinstance(child, ast.Return) and child.value is not None:
            found.append(child.value)
    return found


def _walk_function(node: ast.AST):
    """Statements in this function, not nested functions or classes."""
    stack = list(getattr(node, "body", []) or [])
    while stack:
        child = stack.pop()
        if isinstance(
            child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
        ):
            continue
        yield child
        stack.extend(list(ast.iter_child_nodes(child)))


def _expr_kinds(
    mod: _Mod,
    node: ast.AST | None,
    assigns: dict[str, list[ast.AST]],
    classes: dict[str, str],
) -> set[str]:
    if node is None:
        return set()
    if isinstance(node, ast.Await):
        return _expr_kinds(mod, node.value, assigns, classes)
    if isinstance(node, ast.Dict):
        return {"dict"}
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        found: set[str] = {"list"}
        for elt in node.elts:
            found |= _expr_kinds(mod, elt, assigns, classes)
        return found
    if isinstance(node, ast.IfExp):
        return _expr_kinds(mod, node.body, assigns, classes) | _expr_kinds(
            mod, node.orelse, assigns, classes
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        # ``X | Y`` union: container when any non-stream member is one.
        return _union_expr_kinds(mod, _union_members(node), assigns, classes)
    if isinstance(node, ast.Subscript):
        union_args = _typing_union_args(mod, node)
        if union_args is not None:
            return _union_expr_kinds(mod, union_args, assigns, classes)
        # ``list[Row]`` / ``Dict[str, T]``: the container, not only the parameter.
        outer = _expr_kinds(mod, node.value, assigns, classes)
        if outer:
            return outer
        return _expr_kinds(mod, node.slice, assigns, classes)
    if isinstance(node, ast.Name):
        if node.id in assigns and node.id not in _expr_kinds.seen:
            _expr_kinds.seen.add(node.id)
            try:
                found: set[str] = set()
                for expr in assigns[node.id]:
                    found |= _expr_kinds(mod, expr, assigns, classes)
                return found
            finally:
                _expr_kinds.seen.discard(node.id)
        return _named_kind(mod, _dotted(mod, node), classes)
    if isinstance(node, ast.Attribute):
        return _named_kind(mod, _dotted(mod, node), classes)
    if isinstance(node, ast.Call):
        dynamic = _dynamic_attr_object_kind(node)
        if dynamic:
            return {dynamic}
        found = _expr_kinds(mod, node.func, assigns, classes)
        # ``klass = SomeObject; return klass.construct_from(...)``
        if isinstance(node.func, ast.Attribute):
            found |= _expr_kinds(mod, node.func.value, assigns, classes)
        constructed = _constructed_return_kind(mod, node.func, classes)
        if constructed:
            found.add(constructed)
        for arg in list(node.args) + [kw.value for kw in node.keywords]:
            dotted = _dotted(mod, arg)
            if dotted:
                found |= _named_kind(mod, dotted, classes)
        return found
    return set()


def _typing_union_args(mod: _Mod, node: ast.Subscript) -> list[ast.AST] | None:
    """Members of ``Union[...]`` / ``Optional[...]``, else None."""
    head = _annotation_head(mod, node.value)
    if head == "Optional":
        return [node.slice]
    if head != "Union":
        return None
    if isinstance(node.slice, ast.Tuple):
        return list(node.slice.elts)
    return [node.slice]


def _annotation_head(mod: _Mod, node: ast.AST) -> str:
    dotted = _dotted(mod, node)
    return dotted.split(".")[-1] if dotted else ""


def _union_members(node: ast.AST) -> list[ast.AST]:
    """Flatten ``A | B | C`` into member nodes."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _union_members(node.left) + _union_members(node.right)
    return [node]


def _union_expr_kinds(
    mod: _Mod,
    members: list[ast.AST],
    assigns: dict[str, list[ast.AST]],
    classes: dict[str, str],
) -> set[str]:
    """Union/Optional kinds: container if any non-stream member is one."""
    containers: set[str] = set()
    others: set[str] = set()
    for member in members:
        if isinstance(member, ast.Constant) and member.value is None:
            continue
        if _is_stream_type(mod, member):
            continue
        kinds = _expr_kinds(mod, member, assigns, classes)
        for kind in kinds:
            if kind in _CONTAINER_KINDS:
                containers.add(kind)
            elif kind in _TYPED_KINDS or kind.startswith("fn:"):
                others.add(kind)
    if containers:
        # Prefer sequence when both a list and a mapping appear.
        if "list" in containers:
            return {"list"}
        return {"dict"}
    return others


def _is_stream_type(mod: _Mod, node: ast.AST) -> bool:
    """Names that look like streams / iterators / generators."""
    dotted = _dotted(mod, node)
    if not dotted and isinstance(node, ast.Subscript):
        dotted = _dotted(mod, node.value)
    tail = (dotted or "").split(".")[-1].lower()
    if not tail:
        return False
    return any(
        token in tail
        for token in ("stream", "iterator", "generator", "iterable", "asynciter")
    )


def _dynamic_attr_object_kind(node: ast.Call) -> str:
    """``type(name, bases, {fields})()`` / ``SimpleNamespace(...)`` → object."""
    # Instantiation of a dynamic class: ``type(...)()``.
    if isinstance(node.func, ast.Call):
        built = _type_build_attr_kind(node.func)
        if built:
            return built
    built = _type_build_attr_kind(node)
    if built:
        return built
    return _simple_namespace_kind(node)


def _type_build_attr_kind(node: ast.Call) -> str:
    """``type("Rows", (), {"items": ...})`` with string keys → attribute object."""
    if not _call_name_is(node.func, "type") or len(node.args) < 3:
        return ""
    namespace = node.args[2]
    if not isinstance(namespace, ast.Dict):
        return ""
    keys = [
        key.value
        for key in namespace.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    ]
    if not keys:
        return ""
    return "object"


def _simple_namespace_kind(node: ast.Call) -> str:
    if not _call_name_is(node.func, "SimpleNamespace"):
        return ""
    if node.keywords:
        return "object"
    return ""


def _call_name_is(func: ast.AST, name: str) -> bool:
    if isinstance(func, ast.Name):
        return func.id == name
    if isinstance(func, ast.Attribute):
        return func.attr == name
    return False


def _constructed_return_kind(mod: _Mod, func: ast.AST, classes: dict[str, str]) -> str:
    """``Rows()`` / ``Reply()`` → attribute object when the class is not a container."""
    dotted = _dotted(mod, func)
    if not dotted:
        return ""
    if dotted in classes:
        return classes[dotted] or "object"
    tail = dotted.split(".")[-1]
    resolved = mod.defined.get(tail, "")
    if resolved in classes:
        return classes[resolved] or "object"
    if resolved in mod.classes or (tail[:1].isupper() and tail in mod.defined):
        return "object"
    return ""


def _named_kind(mod: _Mod, dotted: str, classes: dict[str, str]) -> set[str]:
    if not dotted:
        return set()
    tail = dotted.split(".")[-1]
    if tail in _MAPPING_BASES:
        return {"dict"}
    if tail in _SEQUENCE_BASES:
        return {"list"}
    if dotted in classes:
        kind = classes[dotted]
        return {kind} if kind else {"object"}
    resolved = mod.defined.get(tail) if "." not in dotted else ""
    if resolved and resolved in classes:
        kind = classes[resolved]
        return {kind} if kind else {"object"}
    if dotted.split(".")[-1][:1].isupper() or "." in dotted:
        return {f"fn:{dotted}"}
    return set()


def _super_method(node: ast.AST) -> str:
    """Method name when the return is ``super().method()`` or a name bound to that call."""
    bound: dict[str, str] = {}
    for child in _walk_function(node):
        value = None
        target = None
        if (
            isinstance(child, ast.Assign)
            and len(child.targets) == 1
            and isinstance(child.targets[0], ast.Name)
        ):
            target = child.targets[0].id
            value = child.value
        elif isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
            target = child.target.id
            value = child.value
        method = _super_attr(value)
        if target and method:
            bound[target] = method
    for expr in _return_exprs(node):
        inner = expr.value if isinstance(expr, ast.Await) else expr
        method = _super_attr(inner)
        if method:
            return method
        if isinstance(inner, ast.Name) and inner.id in bound:
            return bound[inner.id]
    return ""


def _super_attr(expr: ast.AST | None) -> str:
    if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Attribute):
        return ""
    receiver = expr.func.value
    if (
        isinstance(receiver, ast.Call)
        and isinstance(receiver.func, ast.Name)
        and receiver.func.id == "super"
    ):
        return expr.func.attr
    return ""


def _instance_call_hints(mod: _Mod, node: ast.AST, qual: str) -> set[str]:
    """``fn:Class.method`` when a return calls a method on an instance of ``Class``.

    The class comes from ``cls()`` / ``ClassName()`` and from tuple slots of
    another method on the same class. The method body is classified on its
    own; this only links the call.
    """
    owner, _method = _owner_method(qual)
    if not owner:
        return set()
    binds = _name_binds(node)
    found: set[str] = set()
    for expr in _return_exprs(node):
        found |= _methods_on_return(mod, expr, binds, owner, depth=0)
    return found


def _methods_on_return(
    mod: _Mod,
    expr: ast.AST,
    binds: dict[str, list[tuple[ast.AST, int | None]]],
    owner: str,
    depth: int,
) -> set[str]:
    if depth > 6:
        return set()
    inner = expr.value if isinstance(expr, ast.Await) else expr
    if isinstance(inner, ast.Name):
        found: set[str] = set()
        for value, index in binds.get(inner.id, []):
            if index is None:
                found |= _methods_on_return(mod, value, binds, owner, depth + 1)
        return found
    if not isinstance(inner, ast.Call) or not isinstance(inner.func, ast.Attribute):
        return set()
    if _super_attr(inner):
        return set()
    klasses = _classes_of(mod, inner.func.value, binds, owner, depth)
    return {f"fn:{klass}.{inner.func.attr}" for klass in klasses}


def _classes_of(
    mod: _Mod,
    expr: ast.AST | None,
    binds: dict[str, list[tuple[ast.AST, int | None]]],
    owner: str,
    depth: int,
) -> set[str]:
    if expr is None or depth > 6:
        return set()
    inner = expr.value if isinstance(expr, ast.Await) else expr
    if isinstance(inner, ast.Name):
        if inner.id in {"self", "cls"}:
            return {owner}
        found: set[str] = set()
        for value, index in binds.get(inner.id, []):
            if index is None:
                found |= _classes_of(mod, value, binds, owner, depth + 1)
            else:
                found |= _slot_classes(mod, value, index, owner, depth + 1)
        return found
    if isinstance(inner, ast.Call):
        constructed = _constructed_class(mod, inner.func, owner)
        if constructed:
            return {constructed}
    return set()


def _slot_classes(
    mod: _Mod, expr: ast.AST, index: int, owner: str, depth: int
) -> set[str]:
    """Class of one element of a tuple returned by a call."""
    if depth > 6 or not isinstance(expr, ast.Call):
        return set()
    qual = _called_method(mod, expr.func, owner)
    target = mod.functions.get(qual)
    if target is None or not isinstance(
        target, (ast.FunctionDef, ast.AsyncFunctionDef)
    ):
        return set()
    target_owner, _name = _owner_method(qual)
    binds = _name_binds(target)
    found: set[str] = set()
    for item in _return_exprs(target):
        inner = item.value if isinstance(item, ast.Await) else item
        if isinstance(inner, (ast.Tuple, ast.List)):
            if index < len(inner.elts):
                found |= _classes_of(
                    mod, inner.elts[index], binds, target_owner or owner, depth + 1
                )
        elif index == 0:
            found |= _classes_of(mod, inner, binds, target_owner or owner, depth + 1)
    return found


def _called_method(mod: _Mod, func: ast.AST, owner: str) -> str:
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in {"self", "cls"}
    ):
        return f"{owner}.{func.attr}"
    if isinstance(func, ast.Name):
        return mod.defined.get(func.id, "")
    if isinstance(func, ast.Attribute):
        dotted = _dotted(mod, func)
        return dotted
    return ""


def _constructed_class(mod: _Mod, func: ast.AST, owner: str) -> str:
    if isinstance(func, ast.Name) and func.id in {"cls", "self"}:
        return owner
    if isinstance(func, ast.Name):
        qual = mod.defined.get(func.id) or ""
        if qual in mod.classes:
            return qual
        bound = mod.bindings.get(func.id, "")
        return bound if bound in mod.classes else ""
    if isinstance(func, ast.Attribute):
        dotted = _dotted(mod, func)
        return dotted if dotted in mod.classes else ""
    return ""


def _name_binds(node: ast.AST) -> dict[str, list[tuple[ast.AST, int | None]]]:
    found: dict[str, list[tuple[ast.AST, int | None]]] = {}
    for child in _walk_function(node):
        if isinstance(child, ast.Assign):
            for target in child.targets:
                _bind_target(found, target, child.value, None)
        elif isinstance(child, ast.AnnAssign) and child.value is not None:
            _bind_target(found, child.target, child.value, None)
    return found


def _bind_target(
    found: dict[str, list[tuple[ast.AST, int | None]]],
    target: ast.AST,
    value: ast.AST,
    index: int | None,
) -> None:
    if isinstance(target, ast.Name):
        found.setdefault(target.id, []).append((value, index))
        return
    if isinstance(target, (ast.Tuple, ast.List)) and index is None:
        if isinstance(value, (ast.Tuple, ast.List)):
            for slot, elt in enumerate(target.elts):
                if slot < len(value.elts):
                    _bind_target(found, elt, value.elts[slot], None)
        else:
            for slot, elt in enumerate(target.elts):
                _bind_target(found, elt, value, slot)


def _module_name(path: Path, root: Path) -> str:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return ""
    if rel.name == "__init__.py":
        rel = rel.parent
    else:
        rel = rel.with_suffix("")
    parts = [part for part in rel.parts if part]
    if not parts:
        return ""
    return ".".join(parts)
