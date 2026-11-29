"""Static public-API inventory of an installed target SDK.

Before a fix prompt, ``build_allowlist`` walks the installed package with
``importlib.util.find_spec`` + AST (no package code executed). ``build_inventory``
then trims that surface to names related to the call site (hard cap ~30 names /
~600 tokens) for the propose prompt. After a rewrite, ``unknown_sdk_imports``
checks every import from that package against the full allowlist; misses become
feedback with real leaf-name relocations (exact match preferred; ``difflib``
fuzzy only as a labelled fallback) and count as the apply ``imports`` failure
stage once retries are exhausted.

When the package is not installed, both lists are empty and callers keep
existing behaviour (no prompt section, no import gate).
"""

from __future__ import annotations

import ast
import difflib
import importlib.machinery
import importlib.util
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from conduit.impact.candidates import symbol_tokens

#: Hard cap for names shown in the propose prompt.
MAX_INVENTORY = 30
#: Approximate token budget for the prompt inventory line (~4 chars/token).
MAX_INVENTORY_TOKENS = 600
#: How many near-miss suggestions to list per unknown name.
_MAX_SUGGESTIONS = 3
#: Hard cap for old→new leaf remaps shown in the propose line / gate feedback.
MAX_REMAP = 12
#: Label appended when only a spelling look-alike (not exact leaf) was found.
FUZZY_FALLBACK_LABEL = "fuzzy fallback"
#: Distinctive stage token for needs-human / eval bucketing (import failures).
IMPORTS_STAGE = "imports"
#: Phrase included in feedback and final errors so retries and reports match.
IMPORTS_FAILURE = f"{IMPORTS_STAGE}: unknown names from"
#: Prefix for the compact relocate line in the propose prompt.
REMAP_LINE_PREFIX = "sdk_name_moves: "

_IMPORT_FROM = re.compile(
    r"^\s*from\s+([\w.]+)\s+import\s+(.+)$", re.MULTILINE
)
_IMPORT = re.compile(r"^\s*import\s+([\w.,\s]+)$", re.MULTILINE)


def package_root(dependency: str) -> str:
    """Import root for a distribution name (``example-sdk`` → ``example_sdk``)."""
    return (dependency or "").strip().lower().replace("-", "_")


def build_allowlist(
    dependency: str,
    *,
    search_path: Iterable[str | Path] | None = None,
) -> list[str]:
    """Full public surface of the installed SDK (modules / classes / functions / constants).

    Respects ``__all__`` when present and skips ``_private``. Returns ``[]`` when
    the package cannot be found. Intended for the import gate, not the prompt.
    """
    top = package_root(dependency)
    if not top or not top.isidentifier():
        return []
    sources = _package_sources(top, search_path=search_path)
    if not sources:
        return []
    return sorted(_public_names(top, sources))


def build_inventory(
    dependency: str,
    *,
    related: Iterable[str] = (),
    file_imports: str = "",
    limit: int = MAX_INVENTORY,
    max_tokens: int = MAX_INVENTORY_TOKENS,
    search_path: Iterable[str | Path] | None = None,
    allowlist: Iterable[str] | None = None,
) -> list[str]:
    """Per-site trimmed inventory for the propose prompt.

    Keeps names the file already imports from the SDK, the old call's module
    path / attributes, and target-SDK names in the same submodule or fuzzy-
    matched to those references. Hard-capped by ``limit`` and ``max_tokens``.
    """
    top = package_root(dependency)
    if not top or not top.isidentifier():
        return []
    if allowlist is None:
        names = set(build_allowlist(dependency, search_path=search_path))
    else:
        names = {item for item in allowlist if item}
    if not names:
        return []
    hints = list(related) + _hints_from_imports(file_imports, top)
    return _select_related(names, hints, top=top, limit=limit, max_tokens=max_tokens)


def format_inventory_line(inventory: Iterable[str]) -> str:
    """One-line prompt fragment; empty string when there is nothing to show."""
    names = [item for item in inventory if item]
    if not names:
        return ""
    return "target_sdk_inventory: " + ", ".join(names)


def inventory_token_estimate(inventory: Iterable[str]) -> int:
    """Rough token cost of the inventory line (charged at most once per site)."""
    line = format_inventory_line(inventory)
    if not line:
        return 0
    return max(1, (len(line) + 3) // 4)


@dataclass(frozen=True)
class NameRemap:
    """One old dotted name relocated (or fuzzy-matched) in the installed target SDK."""

    old: str
    new: tuple[str, ...]
    exact: bool

    def format_pair(self) -> str:
        """Compact ``old -> new[, new…]``; appends the fuzzy label when not exact."""
        targets = ", ".join(self.new) if self.new else "?"
        if self.exact:
            return f"{self.old} -> {targets}"
        return f"{self.old} -> {targets} ({FUZZY_FALLBACK_LABEL})"


def index_by_leaf(allowlist: Iterable[str]) -> dict[str, list[str]]:
    """Public leaf name → sorted unique dotted paths in the installed SDK allowlist."""
    index: dict[str, list[str]] = {}
    for item in allowlist:
        if not item:
            continue
        leaf = item.rsplit(".", 1)[-1]
        if not leaf or leaf.startswith("_"):
            continue
        bucket = index.setdefault(leaf, [])
        if item not in bucket:
            bucket.append(item)
    for paths in index.values():
        paths.sort()
    return index


def remap_rejected_names(
    rejected: Iterable[str],
    allowlist: Iterable[str],
    *,
    source: str = "",
    dependency: str = "",
    limit: int = MAX_REMAP,
) -> list[NameRemap]:
    """Map rejected / removed dotted names to their new locations by leaf name.

    Prefers exact leaf matches in ``allowlist``. When a rejected name is only a
    module path (e.g. ``acmesdk.errors``), expands to the leaf names ``source``
    actually imports or attributes from that module. Names with no exact leaf
    fall back to ``difflib`` look-alikes labelled ``fuzzy fallback``. Capped at
    ``limit`` entries; ambiguous exact hits list every location in sorted order.
    """
    names = [item for item in allowlist if item]
    if not names:
        return []
    top = package_root(dependency)
    index = index_by_leaf(names)
    leaves_sorted = sorted(index)
    expanded = _expand_rejected(rejected, source=source, top=top, allowlist=set(names))
    out: list[NameRemap] = []
    seen_old: set[str] = set()
    cap = max(0, limit)
    for old in expanded:
        if len(out) >= cap:
            break
        if not old or old in seen_old:
            continue
        seen_old.add(old)
        leaf = old.rsplit(".", 1)[-1]
        exact_hits = [path for path in index.get(leaf, []) if path != old]
        if exact_hits:
            out.append(NameRemap(old=old, new=tuple(exact_hits), exact=True))
            continue
        fuzzy = _fuzzy_leaf_targets(leaf, leaves_sorted, index, exclude=old)
        if fuzzy:
            out.append(NameRemap(old=old, new=tuple(fuzzy), exact=False))
    return out


def collect_function_removed_names(
    *,
    dependency: str,
    allowlist: Iterable[str],
    imports: str = "",
    function_source: str = "",
    related: Iterable[str] = (),
) -> list[str]:
    """Old SDK dotted names used by the flagged function that are absent from the allowlist.

    Combines file import bindings, attribute chains in the function body, and
    related site symbols so the first propose prompt can show relocations early.
    """
    top = package_root(dependency)
    names = {item for item in allowlist if item}
    if not top or not names:
        return []
    candidates: list[str] = []
    seen: set[str] = set()

    def add(dotted: str) -> None:
        if not dotted or dotted in seen:
            return
        if not _belongs(dotted, top) and dotted != top:
            return
        if dotted in names:
            return
        leaf = dotted.rsplit(".", 1)[-1]
        # Root re-export still counts as valid (same rule as the import gate).
        if f"{top}.{leaf}" in names and dotted == f"{top}.{leaf}":
            return
        seen.add(dotted)
        candidates.append(dotted)

    for hint in related:
        text = (hint or "").strip()
        if text and (_belongs(text, top) or text == top):
            add(text)
    for dotted in _hints_from_imports(imports, top):
        add(dotted)
    for dotted in _attribute_sdk_names(function_source, top):
        add(dotted)
    return candidates


def format_remap_line(remaps: Iterable[NameRemap]) -> str:
    """One-line prompt fragment of old→new moves; empty when there is nothing to show."""
    pairs = [item.format_pair() for item in remaps if item.new]
    if not pairs:
        return ""
    return REMAP_LINE_PREFIX + "; ".join(pairs)


def remap_token_estimate(remaps: Iterable[NameRemap]) -> int:
    """Rough token cost of the remap line (charged at most once per site)."""
    line = format_remap_line(remaps)
    if not line:
        return 0
    return max(1, (len(line) + 3) // 4)


def unknown_sdk_imports(
    source: str,
    dependency: str,
    allowlist: Iterable[str],
) -> list[str]:
    """Dotted names imported from the target SDK that are not in ``allowlist``.

    Empty ``allowlist`` means the gate is off (package missing): always ``[]``.
    """
    names = {item for item in allowlist if item}
    top = package_root(dependency)
    if not names or not top:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    unknown: list[str] = []
    seen: set[str] = set()

    def add(target: str) -> None:
        if target and target not in names and target not in seen:
            seen.add(target)
            unknown.append(target)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _belongs(alias.name, top):
                    add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level or not _belongs(node.module or "", top):
                continue
            module = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    add(module)
                    continue
                dotted = f"{module}.{alias.name}" if module else alias.name
                # Accept the fully-qualified name, a re-export on the package root,
                # or the bare leaf when the allowlist listed it that way.
                if dotted in names or alias.name in names or f"{top}.{alias.name}" in names:
                    continue
                add(dotted)
    return unknown


def import_feedback(
    unknown: list[str],
    inventory: Iterable[str],
    *,
    dependency: str,
    allowlist: Iterable[str] | None = None,
    source: str = "",
) -> str:
    """Retry / needs-human text with exact leaf remaps; fuzzy spelling only as fallback."""
    top = package_root(dependency) or dependency or "the target SDK"
    pool = [item for item in inventory if item]
    full = [item for item in (allowlist or []) if item]
    if full:
        extra = [item for item in full if item not in pool]
        pool = pool + extra
    remaps = remap_rejected_names(
        unknown,
        full or pool,
        source=source,
        dependency=dependency,
        limit=MAX_REMAP,
    )
    lines = [
        (
            f"{IMPORTS_FAILURE} {top}: "
            "import only names from target_sdk_inventory (or real public names of that SDK)."
        )
    ]
    # Prefer the expanded remap keys (module → used leaves) when present.
    reported: set[str] = set()
    for item in remaps:
        lines.append(f"- {item.format_pair()}")
        reported.add(item.old)
        # Also mark the rejected module prefix so we do not double-list it as bare.
        parent = item.old.rsplit(".", 1)[0] if "." in item.old else ""
        if parent in unknown:
            reported.add(parent)
    for name in unknown:
        if name in reported or any(
            mapped.old.startswith(name + ".") for mapped in remaps
        ):
            continue
        near = difflib.get_close_matches(name, pool, n=_MAX_SUGGESTIONS, cutoff=0.4)
        if not near:
            leaf = name.rsplit(".", 1)[-1]
            near = difflib.get_close_matches(leaf, pool, n=_MAX_SUGGESTIONS, cutoff=0.4)
            if not near:
                leaves = [item.rsplit(".", 1)[-1] for item in pool]
                leaf_hits = difflib.get_close_matches(
                    leaf, leaves, n=_MAX_SUGGESTIONS, cutoff=0.4
                )
                near = [
                    next(
                        (item for item in pool if item.endswith("." + hit) or item == hit),
                        hit,
                    )
                    for hit in leaf_hits
                ]
        if near:
            lines.append(
                f"- {name} -> {', '.join(near)} ({FUZZY_FALLBACK_LABEL})"
            )
        else:
            lines.append(f"- {name}")
    lines.append(
        f"ImportError: cannot import name {unknown[0]!r} from {top!r} "
        f"({IMPORTS_STAGE} stage)."
    )
    return "\n".join(lines)


def _expand_rejected(
    rejected: Iterable[str],
    *,
    source: str,
    top: str,
    allowlist: set[str],
) -> list[str]:
    """Flatten rejected imports; expand bare modules into used leaf paths from ``source``."""
    out: list[str] = []
    seen: set[str] = set()
    for name in rejected:
        if not name or name in seen:
            continue
        leaves = leaves_used_from_module(source, name, top=top) if top else []
        if leaves and name not in allowlist:
            for leaf in leaves:
                dotted = f"{name}.{leaf}"
                if dotted not in seen:
                    seen.add(dotted)
                    out.append(dotted)
            seen.add(name)
            continue
        seen.add(name)
        out.append(name)
    return out


def leaves_used_from_module(source: str, module: str, *, top: str) -> list[str]:
    """Leaf names the repo source imports or attributes from ``module`` (deterministic)."""
    if not source or not module or not top:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[str] = []
    seen: set[str] = set()

    def add(leaf: str) -> None:
        if leaf and not leaf.startswith("_") and leaf not in seen and leaf.isidentifier():
            seen.add(leaf)
            found.append(leaf)

    # Local aliases that refer to ``module`` (import module as X / from pkg import mod as X).
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module or alias.name.startswith(module + "."):
                    aliases.add(alias.asname or alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            mod = node.module or ""
            if mod == module:
                for alias in node.names:
                    if alias.name != "*":
                        add(alias.name)
            elif _belongs(mod, top) and module.startswith(mod + "."):
                # from acmesdk import errors  → module acmesdk.errors
                tail = module[len(mod) + 1 :]
                head = tail.split(".", 1)[0]
                for alias in node.names:
                    local = alias.asname or alias.name
                    if alias.name == head or local == head:
                        aliases.add(local)
            elif module == mod or module.startswith(mod + "."):
                pass
    # Attribute chains: module.Leaf or alias.Leaf
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        dotted = _attr_dotted(node)
        if not dotted:
            continue
        if dotted.startswith(module + "."):
            rest = dotted[len(module) + 1 :]
            add(rest.split(".", 1)[0])
            continue
        for alias in aliases:
            if dotted.startswith(alias + "."):
                add(dotted[len(alias) + 1 :].split(".", 1)[0])
    return found


def _attr_dotted(node: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST | None = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _attribute_sdk_names(source: str, top: str) -> list[str]:
    """Dotted SDK attribute paths referenced in ``source`` (e.g. ``acmesdk.errors.X``)."""
    if not source or not top:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        dotted = _attr_dotted(node)
        if not dotted or not _belongs(dotted, top):
            continue
        if dotted not in seen:
            seen.add(dotted)
            out.append(dotted)
    return out


def _fuzzy_leaf_targets(
    leaf: str,
    leaves_sorted: Sequence[str],
    index: dict[str, list[str]],
    *,
    exclude: str,
) -> list[str]:
    """Nearest leaf-name look-alikes from the allowlist index (deterministic, capped)."""
    if not leaf or not leaves_sorted:
        return []
    hits = difflib.get_close_matches(leaf, list(leaves_sorted), n=_MAX_SUGGESTIONS, cutoff=0.6)
    targets: list[str] = []
    for hit in hits:
        for path in index.get(hit, []):
            if path != exclude and path not in targets:
                targets.append(path)
            if len(targets) >= _MAX_SUGGESTIONS:
                return targets
    return targets


def is_imports_failure(text: str) -> bool:
    """True when ``text`` is this gate's imports-stage failure (or a load ImportError)."""
    if not text:
        return False
    if IMPORTS_FAILURE in text or f"({IMPORTS_STAGE} stage)" in text:
        return True
    return any(
        token in text
        for token in ("ImportError", "ModuleNotFoundError", "cannot import name", "ERROR collecting")
    )


def _belongs(module: str, top: str) -> bool:
    return module == top or module.startswith(top + ".")


def _hints_from_imports(file_imports: str, top: str) -> list[str]:
    """Dotted SDK names referenced by the file's existing import lines."""
    if not file_imports or not top:
        return []
    out: list[str] = []
    for match in _IMPORT_FROM.finditer(file_imports):
        module = match.group(1).strip()
        if not _belongs(module, top):
            continue
        out.append(module)
        for part in match.group(2).split(","):
            token = part.strip().split(" as ", 1)[0].strip()
            if not token or token == "*":
                continue
            out.append(f"{module}.{token}")
    for match in _IMPORT.finditer(file_imports):
        for part in match.group(1).split(","):
            token = part.strip().split(" as ", 1)[0].strip()
            if _belongs(token, top):
                out.append(token)
    return out


def _package_sources(
    top: str, *, search_path: Iterable[str | Path] | None
) -> dict[str, str]:
    """``dotted module -> source text`` for ``top`` and submodules, or ``{}``."""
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
            return {top: _read(origin)}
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
            if rel.name == "__init__.py":
                parts = list(rel.parts[:-1])
            else:
                parts = list(rel.with_suffix("").parts)
            # Skip private packages/modules (_internal, _helpers.py).
            if any(part.startswith("_") for part in parts):
                continue
            dotted = ".".join([top, *parts]) if parts else top
            out.setdefault(dotted, _read(path))
    return out


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _public_names(top: str, sources: dict[str, str]) -> set[str]:
    names: set[str] = set()
    for module, text in sources.items():
        names.add(module)
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        exported = _all_names(tree)
        for node in _module_body(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if _keep(node.name, exported):
                    names.add(f"{module}.{node.name}")
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and _keep(target.id, exported):
                        names.add(f"{module}.{target.id}")
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if _keep(node.target.id, exported):
                    names.add(f"{module}.{node.target.id}")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    if local != "*" and _keep(local, exported):
                        names.add(f"{module}.{local}")
        if exported is not None:
            for name in exported:
                if name and not name.startswith("_"):
                    names.add(f"{module}.{name}")
                    if module == top:
                        names.add(f"{top}.{name}")
    return names


def _keep(name: str, exported: tuple[str, ...] | None) -> bool:
    if not name or name.startswith("_"):
        return False
    if exported is None:
        return True
    return name in exported


def _all_names(tree: ast.Module) -> tuple[str, ...] | None:
    """``__all__`` string entries when assigned at module level; else ``None``."""
    for node in _module_body(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets):
            continue
        if not isinstance(node.value, (ast.List, ast.Tuple)):
            return ()
        return tuple(
            elt.value
            for elt in node.value.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        )
    return None


def _module_body(tree: ast.Module):
    stack = list(tree.body)
    while stack:
        node = stack.pop(0)
        if isinstance(node, ast.If):
            stack = list(node.body) + list(node.orelse) + stack
            continue
        yield node


def _select_related(
    names: set[str],
    related: Iterable[str],
    *,
    top: str,
    limit: int,
    max_tokens: int,
) -> list[str]:
    """Keep only names tied to the site's modules / attributes; cap size and tokens."""
    hints = [item.strip() for item in related if item and str(item).strip()]
    if not hints:
        # No site signal: omit the prompt section rather than dumping the SDK.
        return []

    modules: set[str] = {top}
    leaves: set[str] = set()
    exact: set[str] = set()
    hint_tokens: set[str] = set()
    for hint in hints:
        exact.add(hint)
        hint_tokens |= set(symbol_tokens(hint))
        parts = [part for part in hint.split(".") if part]
        if not parts:
            continue
        leaves.add(parts[-1])
        # Module path prefixes (acmekit.client.Client -> acmekit, acmekit.client).
        if _belongs(parts[0], top) or parts[0] == top:
            for depth in range(1, len(parts) + 1):
                prefix = ".".join(parts[:depth])
                if prefix in names or any(item.startswith(prefix + ".") for item in names):
                    modules.add(prefix)
                # Parent modules of a symbol path.
                if depth < len(parts):
                    modules.add(prefix)
        elif len(parts) == 1:
            leaves.add(parts[0])

    scored: list[tuple[int, int, str]] = []
    for name in names:
        score = _relatedness(name, top=top, modules=modules, leaves=leaves, exact=exact, hint_tokens=hint_tokens)
        if score <= 0:
            continue
        scored.append((-score, name.count("."), name))
    scored.sort()

    out: list[str] = []
    used_tokens = 0
    overhead = len("target_sdk_inventory: ")
    for _score, _depth, name in scored:
        # +2 for ", " separators after the first name.
        extra = len(name) + (2 if out else 0)
        estimate = (overhead + used_tokens + extra + 3) // 4
        if len(out) >= max(0, limit) or estimate > max_tokens:
            break
        out.append(name)
        used_tokens += extra
    return out


def _relatedness(
    name: str,
    *,
    top: str,
    modules: set[str],
    leaves: set[str],
    exact: set[str],
    hint_tokens: set[str],
) -> int:
    """Higher is more relevant; 0 means drop from the prompt inventory."""
    if name in exact:
        return 100
    leaf = name.rsplit(".", 1)[-1]
    score = 0
    # Same submodule / module path the site references.
    for module in modules:
        if name == module:
            score = max(score, 80)
        elif name.startswith(module + "."):
            rest = name[len(module) + 1 :]
            # Direct child of a referenced module beats deep unrelated cousins.
            score = max(score, 70 if "." not in rest else 50)
        elif module.startswith(name + ".") and _belongs(name, top):
            score = max(score, 60)
    if leaf in leaves:
        score = max(score, 65)
    elif leaves:
        # Fuzzy leaf match (old_call ~ send is weak; Client ~ ClientX is strong).
        for target in leaves:
            ratio = difflib.SequenceMatcher(None, leaf.lower(), target.lower()).ratio()
            if ratio >= 0.6:
                score = max(score, int(40 * ratio))
    tokens = set(symbol_tokens(name))
    overlap = len(tokens & hint_tokens) if hint_tokens else 0
    if overlap:
        score = max(score, 20 + 5 * overlap)
    # Always allow the package root when anything else matched.
    if name == top and score == 0 and (modules or leaves or exact):
        return 10
    return score
