"""Replacement candidates for removed symbols, derived from a wheel pair.

Candidates are public callables that appear only in the newer wheel. Ranking
uses shared name tokens, leaf-name match, real parameters vs empty class
signatures, and overlap with the removed symbol's parameters / call-site
kwargs. No vendor tables.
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


def format_symbol_signature(sym: Symbol, *, display: str | None = None) -> str:
    """Render ``name(params)``. ``display`` overrides the qualname (instance paths).

    Coroutine functions (``async def``) are prefixed with ``async `` so apply
    prompts and post-checks can require ``await`` at call sites.
    """
    params = list(sym.params)
    if sym.kwonly:
        params.append("*")
        params.extend(sym.kwonly)
    name = display or sym.qualname
    rendered = f"{name}({', '.join(params)})"
    if sym.is_async:
        return f"async {rendered}"
    return rendered


def symbol_param_names(sym: Symbol) -> tuple[str, ...]:
    return tuple(name for name in (*sym.params, *sym.kwonly) if name not in _SKIP_PARAMS)


def pick_candidates(
    removed_symbol: str,
    added_signatures: dict[str, str],
    *,
    added_params: dict[str, tuple[str, ...]] | None = None,
    old_params: Iterable[str] | None = None,
    call_kwargs: Iterable[str] | None = None,
    hint_names: Iterable[str] | None = None,
    limit: int = MAX_CANDIDATES,
) -> list[dict[str, object]]:
    """Return up to ``limit`` ``{symbol, signature, async}`` replacement rows.

    Prefer callables with real parameters, leaf-name matches, shared path
    tokens (package-root tokens that dominate the added set are down-weighted),
    and parameter overlap with the removed signature / call-site kwargs.
    ``async`` is true when the signature was built from ``async def``.

    ``hint_names`` are public surface names grounded in a raise-only stub's
    message; matching added signatures (and their members) rank first.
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

    hinted = stub_hint_candidates(hint_names or (), added_signatures, limit=limit)
    hinted_symbols = {row["symbol"] for row in hinted}
    if not want and not wanted_params and not hinted:
        return []

    tokenized = {name: symbol_tokens(name) for name in added_signatures}
    df: Counter[str] = Counter()
    for toks in tokenized.values():
        df.update(toks)
    n = len(added_signatures)
    rare = {token for token, count in df.items() if count <= max(1, n // 2)}
    useful_want = (want & rare) or want

    removed_leaf = _fold_plural(leaf_name(removed_symbol).lower())
    scored: list[tuple[tuple[int, ...], str, str]] = []
    for name, signature in added_signatures.items():
        if name in hinted_symbols:
            continue
        shared = useful_want & tokenized[name] if useful_want else frozenset()
        cand_params = {p for p in params_map.get(name, ()) if p not in _SKIP_PARAMS}
        # Fall back to parsing the signature string when params map is absent.
        if not cand_params:
            cand_params = _params_from_signature(signature)
        param_overlap = len(wanted_params & cand_params) if wanted_params else 0
        if not shared and param_overlap == 0:
            continue
        leaf = leaf_name(name).lower()
        leaf_match = 1 if leaf in removed_leaf or bool(_fold_plural(leaf) & removed_leaf) else 0
        n_params = len(cand_params)
        has_params = 1 if n_params > 0 else 0
        # Demote empty class/TypedDict-style signatures.
        empty_sig = 1 if n_params == 0 else 0
        score = (
            param_overlap,
            leaf_match,
            has_params,
            len(shared),
            sum(len(token) for token in shared),
            -empty_sig,
            -len(name),
        )
        scored.append((score, name, signature))
    scored.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, object]] = [
        {
            "symbol": row["symbol"],
            "signature": row["signature"],
            "async": _signature_is_async(str(row["signature"])),
        }
        for row in hinted
    ]
    for _score, name, signature in scored:
        if len(out) >= max(0, limit):
            break
        out.append(
            {
                "symbol": name,
                "signature": signature[:MAX_SIGNATURE_CHARS],
                "async": _signature_is_async(signature),
            }
        )
    return out[: max(0, limit)]


def stub_hint_candidates(
    hint_names: Iterable[str],
    added_signatures: dict[str, str],
    *,
    limit: int = MAX_CANDIDATES,
) -> list[dict[str, str]]:
    """Top-ranked candidates whose path mentions a stub-message surface name.

    Includes the hinted type itself and its members (``Hub(token).list_streams``).
    """
    leaves = [name.rsplit(".", 1)[-1] for name in hint_names if name]
    if not leaves or not added_signatures:
        return []
    ranked: list[tuple[tuple[int, ...], str, str]] = []
    for symbol, signature in added_signatures.items():
        hit_index = _hint_match_index(symbol, leaves)
        if hit_index is None:
            continue
        # Prefer the client/type constructor, then shorter member paths.
        ctor_first = 0 if _is_hint_constructor(symbol, leaves) else 1
        member_depth = symbol.count(").")
        ranked.append(
            (
                (hit_index, ctor_first, member_depth, len(symbol)),
                symbol,
                signature,
            )
        )
    ranked.sort(key=lambda item: item[0])
    out: list[dict[str, str]] = []
    for _score, symbol, signature in ranked[: max(0, limit)]:
        out.append({"symbol": symbol, "signature": signature[:MAX_SIGNATURE_CHARS]})
    return out


def _signature_is_async(signature: str) -> bool:
    return signature.lstrip().startswith("async ")


def _hint_match_index(symbol: str, leaves: list[str]) -> int | None:
    for index, leaf in enumerate(leaves):
        if _symbol_mentions_leaf(symbol, leaf):
            return index
    return None


def _symbol_mentions_leaf(symbol: str, leaf: str) -> bool:
    if not leaf:
        return False
    if f".{leaf}." in symbol or f".{leaf}(" in symbol:
        return True
    if symbol == leaf or symbol.startswith(f"{leaf}(") or symbol.startswith(f"{leaf}."):
        return True
    head = symbol.split("(", 1)[0]
    return leaf in head.split(".")


def _is_hint_constructor(symbol: str, leaves: list[str]) -> bool:
    """True for ``pkg.Hub(...)`` with no attribute after the call."""
    for leaf in leaves:
        token = f"{leaf}("
        start = 0
        while True:
            idx = symbol.find(token, start)
            if idx == -1:
                break
            if idx > 0 and (symbol[idx - 1].isalnum() or symbol[idx - 1] == "_"):
                start = idx + 1
                continue
            close = symbol.find(")", idx + len(token) - 1)
            if close == -1:
                return False
            return symbol[close + 1 :] == ""
        # Bare class qualname without a call still counts as the type itself.
        head = symbol.split("(", 1)[0]
        if head == leaf or head.endswith("." + leaf):
            return True
    return False


def _params_from_signature(signature: str) -> set[str]:
    signature = signature.strip()
    if signature.startswith("async "):
        signature = signature[6:].lstrip()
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
