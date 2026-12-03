"""Replacement candidates for removed symbols, derived from a wheel pair.

Candidates are public callables that appear only in the newer wheel. Ranking
uses shared name tokens, leaf-name match, real parameters vs empty class
signatures, and overlap with the removed symbol's parameters / call-site
kwargs. Prefer public package paths over private modules, and demote beta /
types-helper noise. No vendor tables.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from conduit.impact.api import Symbol

# Caps keep the context pack small for the model.
MAX_CANDIDATES = 8
MAX_SIGNATURE_CHARS = 160

_TOKEN_SPLIT = re.compile(r"[._]+")
_CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|$)|[a-z]+\d*|\d+")
_SKIP_PARAMS = frozenset({"self", "cls", "args", "kwargs"})
_PREVIEW_SEGMENTS = frozenset({"beta", "experimental", "realtime", "preview"})
_TYPE_HELPERS = frozenset(
    {"construct", "model_construct", "to_json", "to_dict", "model_dump", "model_dump_json", "copy"}
)


def _fold_plural(token: str) -> set[str]:
    """Simple singular/plural forms so completion ↔ completions match."""
    forms = {token}
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        forms.add(token[:-1])
    else:
        forms.add(token + "s")
    return forms


def symbol_tokens(name: str) -> frozenset[str]:
    """Lowercase path/CamelCase tokens of length >= 2, with plural folding."""
    found: set[str] = set()
    for part in _TOKEN_SPLIT.split(name):
        if not part:
            continue
        pieces = _CAMEL.findall(part)
        if not pieces:
            pieces = [part]
        for piece in pieces:
            if len(piece) < 2:
                continue
            found.update(_fold_plural(piece.lower()))
    return frozenset(found)


def leaf_name(symbol: str) -> str:
    return symbol.rsplit(".", 1)[-1]


def _segment_base(part: str) -> str:
    return part.split("(", 1)[0]


def path_has_private_segment(symbol: str) -> bool:
    """True when any dotted segment is a private module/name (``_foo``)."""
    for part in symbol.split("."):
        base = _segment_base(part)
        if base.startswith("_") and not (base.startswith("__") and base.endswith("__")):
            return True
    return False


def strip_private_segments(symbol: str) -> str:
    """Drop private ``_mod`` segments so public/private aliases compare equal."""
    kept: list[str] = []
    for part in symbol.split("."):
        base = _segment_base(part)
        if base.startswith("_") and not (base.startswith("__") and base.endswith("__")):
            continue
        kept.append(part)
    return ".".join(kept) if kept else symbol


def _preview_penalty(symbol: str) -> int:
    parts = {_segment_base(part).lower() for part in symbol.split(".")}
    return 1 if parts & _PREVIEW_SEGMENTS else 0


def _types_helper_penalty(symbol: str, removed_leaf: str) -> int:
    """Demote ``types.*`` BaseModel helpers unless the removed name is one."""
    leaf = leaf_name(symbol).lower()
    if leaf not in _TYPE_HELPERS:
        return 0
    if removed_leaf.lower() in _TYPE_HELPERS:
        return 0
    parts = [_segment_base(part).lower() for part in symbol.split(".")]
    if "types" not in parts:
        return 0
    return 1


def _async_leaf_stem(leaf: str) -> str | None:
    """``acreate`` → ``create`` when the name looks like an async alias."""
    if len(leaf) > 1 and leaf.startswith("a") and leaf[1:].isalpha():
        return leaf[1:]
    return None


def _leaf_match_score(candidate: str, removed_symbol: str) -> tuple[int, int]:
    """``(leaf_match, async_client_boost)`` for ranking."""
    removed_leaf = leaf_name(removed_symbol)
    cand_leaf = leaf_name(candidate)
    removed_forms = _fold_plural(removed_leaf.lower())
    cand_forms = _fold_plural(cand_leaf.lower())
    leaf_match = 1 if removed_forms & cand_forms else 0
    async_boost = 0
    stem = _async_leaf_stem(removed_leaf.lower())
    if stem and stem in cand_forms:
        leaf_match = 1
        # Prefer the async client when the old name was ``a*``.
        if any(_segment_base(part).startswith("Async") for part in candidate.split(".")):
            async_boost = 1
    elif leaf_match and not stem:
        # Sync removals prefer the non-Async client when both exist.
        if any(_segment_base(part).startswith("Async") for part in candidate.split(".")):
            async_boost = -1
    return leaf_match, async_boost


def _class_member_key(symbol: str) -> tuple[str, str]:
    """Stable ``(owner, member)`` key so private/public aliases collapse."""
    canonical = strip_private_segments(symbol)
    leaf = leaf_name(canonical).lower()
    parent = canonical.rsplit(".", 1)[0] if "." in canonical else canonical
    # Instance paths: owner is the constructor class leaf (``Client``).
    if "()" in parent:
        owner = _segment_base(parent.split("()", 1)[0].rsplit(".", 1)[-1]).lower()
        # Distinguish access chains under the same client (chat vs embeddings).
        chain = parent.split("()", 1)[-1].lstrip(".").lower()
        return (f"{owner}:{chain}", leaf)
    owner = _segment_base(parent.rsplit(".", 1)[-1]).lower()
    return (owner, leaf)


def format_symbol_signature(sym: Symbol, *, display: str | None = None) -> str:
    """Render ``name(params)``. ``display`` overrides the qualname (instance paths)."""
    params = list(sym.params)
    if sym.kwonly:
        params.append("*")
        params.extend(sym.kwonly)
    name = display or sym.qualname
    return f"{name}({', '.join(params)})"


def symbol_param_names(sym: Symbol) -> tuple[str, ...]:
    return tuple(name for name in (*sym.params, *sym.kwonly) if name not in _SKIP_PARAMS)


def pick_candidates(
    removed_symbol: str,
    added_signatures: dict[str, str],
    *,
    added_params: dict[str, tuple[str, ...]] | None = None,
    old_params: Iterable[str] | None = None,
    call_kwargs: Iterable[str] | None = None,
    limit: int = MAX_CANDIDATES,
) -> list[dict[str, str]]:
    """Return up to ``limit`` ``{symbol, signature}`` replacement rows.

    Prefer callables with real parameters, leaf-name matches, shared path
    tokens (package-root tokens that dominate the added set are down-weighted),
    and parameter overlap with the removed signature / call-site kwargs.
    Public package paths beat private modules; beta/types helpers are demoted.
    """
    want = symbol_tokens(removed_symbol)
    params_map = added_params or {}
    wanted_params = {
        name
        for name in (*(old_params or ()), *(call_kwargs or ()))
        if name and name not in _SKIP_PARAMS
    }
    if not added_signatures:
        return []
    if not want and not wanted_params:
        return []

    # Drop private-module paths when an equivalent public path is present.
    public_keys = {
        strip_private_segments(name)
        for name in added_signatures
        if not path_has_private_segment(name)
    }
    filtered = {
        name: signature
        for name, signature in added_signatures.items()
        if not (
            path_has_private_segment(name)
            and strip_private_segments(name) in public_keys
        )
    }
    if not filtered:
        filtered = dict(added_signatures)

    tokenized = {name: symbol_tokens(name) for name in filtered}
    df: Counter[str] = Counter()
    for toks in tokenized.values():
        df.update(toks)
    n = len(filtered)
    rare = {token for token, count in df.items() if count <= max(1, n // 2)}
    useful_want = (want & rare) or want

    removed_leaf = leaf_name(removed_symbol)
    scored: list[tuple[tuple[int, ...], str, str]] = []
    for name, signature in filtered.items():
        shared = useful_want & tokenized[name] if useful_want else frozenset()
        cand_params = {p for p in params_map.get(name, ()) if p not in _SKIP_PARAMS}
        # Fall back to parsing the signature string when params map is absent.
        if not cand_params:
            cand_params = _params_from_signature(signature)
        param_overlap = len(wanted_params & cand_params) if wanted_params else 0
        if not shared and param_overlap == 0:
            continue
        leaf_match, async_boost = _leaf_match_score(name, removed_symbol)
        n_params = len(cand_params)
        has_params = 1 if n_params > 0 else 0
        # Demote empty class/TypedDict-style signatures.
        empty_sig = 1 if n_params == 0 else 0
        is_public = 0 if path_has_private_segment(name) else 1
        score = (
            param_overlap,
            leaf_match,
            async_boost,
            is_public,
            -_preview_penalty(name),
            -_types_helper_penalty(name, removed_leaf),
            has_params,
            len(shared),
            sum(len(token) for token in shared),
            -empty_sig,
            -len(name),
            name,  # deterministic tie-break
        )
        scored.append((score, name, signature))
    scored.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str]] = set()
    for _score, name, signature in scored:
        key = _class_member_key(name)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        out.append(
            {
                "symbol": name,
                "signature": signature[:MAX_SIGNATURE_CHARS],
            }
        )
        if len(out) >= max(0, limit):
            break
    return out


def _params_from_signature(signature: str) -> set[str]:
    if "(" not in signature or not signature.endswith(")"):
        return set()
    inner = signature[signature.index("(") + 1 : -1].strip()
    if not inner:
        return set()
    names: set[str] = set()
    for part in inner.split(","):
        part = part.strip()
        if not part or part == "*":
            continue
        name = part.lstrip("*").split("=", 1)[0].strip()
        if name and name not in _SKIP_PARAMS:
            names.add(name)
    return names


def needs_replacement_candidates(*, kind: str, new: str) -> bool:
    """True when the impact has no named replacement in evidence."""
    if (new or "").strip():
        return False
    return kind in {"removed", "renamed"}
