"""Replacement candidates for removed symbols, derived from a wheel pair.

Candidates are public callables that appear only in the newer wheel. Ranking
uses same-owner novelty, shared name tokens, leaf-name match, real parameters
vs empty class signatures, and overlap with the removed symbol's parameters /
call-site kwargs. Prefer public package paths over private modules, and demote
beta / types-helper / event-namespace noise. No vendor tables.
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
MAX_SIGNATURE_CHARS = 400

_TOKEN_SPLIT = re.compile(r"[._]+")
_CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|$)|[a-z]+\d*|\d+")
_SKIP_PARAMS = frozenset({"self", "cls", "args", "kwargs"})
_PREVIEW_SEGMENTS = frozenset({"beta", "experimental", "realtime", "preview"})
_TYPE_HELPERS = frozenset(
    {"construct", "model_construct", "to_json", "to_dict", "model_dump", "model_dump_json", "copy"}
)
_NOISE_NAMESPACES = frozenset({"events", "webhooks", "testing", "mocks"})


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


def _owner_path(symbol: str) -> str:
    """Qualname owner: everything before the last segment, ignoring ``()``."""
    if "." not in symbol:
        return ""
    parent = symbol.rsplit(".", 1)[0]
    return ".".join(_segment_base(part) for part in parent.split(".")).lower()


def _same_owner_boost(candidate: str, removed_symbol: str) -> int:
    """1 when a new member shares the removed symbol's owner path."""
    removed_owner = _owner_path(removed_symbol)
    if not removed_owner:
        return 0
    return 1 if _owner_path(candidate) == removed_owner else 0


def _noise_namespace_penalty(symbol: str, removed_symbol: str) -> int:
    """Demote events/webhooks/testing/mocks unless the removal lives there."""
    removed_parts = {_segment_base(part).lower() for part in removed_symbol.split(".")}
    if removed_parts & _NOISE_NAMESPACES:
        return 0
    parts = {_segment_base(part).lower() for part in symbol.split(".")}
    return 1 if parts & _NOISE_NAMESPACES else 0


def format_symbol_signature(sym: Symbol, *, display: str | None = None) -> str:
    """Render ``name(params)``. ``display`` overrides the qualname (instance paths).

    Coroutine functions (``async def``) are prefixed with ``async `` so apply
    prompts and post-checks can require ``await`` at call sites.
    """
    args = (sym.args_text or "").strip()
    if not args:
        params = list(sym.params)
        if sym.kwonly:
            params.append("*")
            params.extend(sym.kwonly)
        args = ", ".join(params)
    name = display or sym.qualname
    rendered = f"{name}({args})"
    if sym.is_async:
        return f"async {rendered}"
    return rendered


def truncate_signature(signature: str, limit: int = MAX_SIGNATURE_CHARS) -> str:
    if len(signature) <= limit:
        return signature
    span = _call_arg_span(signature)
    if span is None:
        return _ellipsis_cut(signature, limit)
    open_paren, close_paren = span
    prefix = signature[: open_paren + 1]
    inner = signature[open_paren + 1 : close_paren]
    if len(prefix) + 4 > limit:
        return _ellipsis_cut(prefix, limit - 1) + ")"
    parts = _split_top_level(inner)
    kept: list[str] = []
    for part in parts:
        body = ", ".join(kept + [part])
        trial = f"{prefix}{body})"
        if len(trial) > limit:
            break
        kept.append(part)
    if not kept:
        budget = max(0, limit - len(prefix) - 4)
        if budget == 0:
            return f"{prefix}...)"
        return f"{prefix}{inner[:budget]}...)"
    body = ", ".join(kept)
    with_ellipsis = f"{prefix}{body}, ...)"
    if len(with_ellipsis) <= limit:
        return with_ellipsis
    while kept:
        kept.pop()
        if not kept:
            break
        body = ", ".join(kept)
        with_ellipsis = f"{prefix}{body}, ...)"
        if len(with_ellipsis) <= limit:
            return with_ellipsis
    return f"{prefix}...)"


def _ellipsis_cut(text: str, limit: int) -> str:
    cut = max(0, limit - 3)
    return text[:cut] + "..."


def _call_arg_span(signature: str) -> tuple[int, int] | None:
    opens: list[int] = []
    last: tuple[int, int] | None = None
    quote: str | None = None
    escape = False
    i = 0
    n = len(signature)
    while i < n:
        ch = signature[i]
        if quote is not None:
            if escape:
                escape = False
            elif ch == "\\" and quote in "'\"":
                escape = True
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "(":
            opens.append(i)
        elif ch == ")":
            if opens:
                start = opens.pop()
                if not opens:
                    last = (start, i)
        i += 1
    return last


def _split_top_level(inner: str) -> list[str]:
    if not inner.strip():
        return []
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    escape = False
    for char in inner:
        if quote is not None:
            buf.append(char)
            if escape:
                escape = False
            elif char == "\\" and quote in "'\"":
                escape = True
            elif char == quote:
                quote = None
            continue
        if char in "'\"":
            quote = char
            buf.append(char)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
            continue
        buf.append(char)
    part = "".join(buf).strip()
    if part:
        parts.append(part)
    return parts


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

    Prefer new members on the same owner, then callables with real parameters,
    leaf-name matches, shared path tokens (package-root tokens that dominate
    the added set are down-weighted), and parameter overlap with the removed
    signature / call-site kwargs. ``async`` is true when the signature was
    built from ``async def``.

    ``hint_names`` are public surface names grounded in a raise-only stub's
    message; matching added signatures (and their members) rank first.
    Public package paths beat private modules; beta/types helpers and
    event/webhook/test namespaces are demoted.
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
        if name in hinted_symbols:
            continue
        shared = useful_want & tokenized[name] if useful_want else frozenset()
        cand_params = {p for p in params_map.get(name, ()) if p not in _SKIP_PARAMS}
        # Fall back to parsing the signature string when params map is absent.
        if not cand_params:
            cand_params = _params_from_signature(signature)
        param_overlap = len(wanted_params & cand_params) if wanted_params else 0
        same_owner = _same_owner_boost(name, removed_symbol)
        # Keep same-owner additions even when rare-token overlap is empty.
        if not shared and param_overlap == 0 and not same_owner:
            continue
        leaf_match, async_boost = _leaf_match_score(name, removed_symbol)
        n_params = len(cand_params)
        has_params = 1 if n_params > 0 else 0
        # Demote empty class/TypedDict-style signatures.
        empty_sig = 1 if n_params == 0 else 0
        is_public = 0 if path_has_private_segment(name) else 1
        # Same-owner new members outrank leaf matches; kwargs stay secondary.
        score = (
            same_owner,
            param_overlap,
            leaf_match,
            async_boost,
            is_public,
            -_preview_penalty(name),
            -_types_helper_penalty(name, removed_leaf),
            -_noise_namespace_penalty(name, removed_symbol),
            has_params,
            len(shared),
            sum(len(token) for token in shared),
            -empty_sig,
            -len(name),
            name,  # deterministic tie-break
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
    seen_keys: set[tuple[str, str]] = {
        _class_member_key(str(row["symbol"])) for row in hinted
    }
    for _score, name, signature in scored:
        if len(out) >= max(0, limit):
            break
        key = _class_member_key(name)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        out.append(
            {
                "symbol": name,
                "signature": truncate_signature(signature),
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
        out.append({"symbol": symbol, "signature": truncate_signature(signature)})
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
    span = _call_arg_span(signature)
    if span is None:
        return set()
    open_paren, close_paren = span
    inner = signature[open_paren + 1 : close_paren].strip()
    if not inner:
        return set()
    names: set[str] = set()
    for part in _split_top_level(inner):
        if part in {"*", "/", "..."}:
            continue
        token = part.lstrip("*").split("=", 1)[0].split(":", 1)[0].strip()
        if token and token not in _SKIP_PARAMS:
            names.add(token)
    return names


def needs_replacement_candidates(*, kind: str, new: str) -> bool:
    """True when the impact has no named replacement in evidence."""
    if (new or "").strip():
        return False
    return kind in {"removed", "renamed"}


def under_removed_module(symbol: str, removed_symbols: Iterable[str]) -> bool:
    """True when ``symbol`` is a removed submodule or a name under one."""
    if not symbol:
        return False
    removed = {name for name in removed_symbols if name}
    if symbol in removed:
        return True
    return any(symbol.startswith(name + ".") for name in removed)


def pick_leaf_candidates(
    removed_symbol: str,
    added_signatures: dict[str, str],
    *,
    surface: Iterable[str] | None = None,
    limit: int = MAX_CANDIDATES,
) -> list[dict[str, object]]:
    """Candidates whose leaf equals the removed leaf; empty when none match.

    Used for symbols under a wholly removed submodule so token overlap with
    the package root cannot invent a replacement path.
    """
    want = leaf_name(removed_symbol)
    if not want:
        return []
    pool: dict[str, str] = dict(added_signatures or {})
    for name in surface or ():
        if name and name not in pool:
            pool[name] = name
    out: list[dict[str, object]] = []
    seen: set[str] = set()
    for name in sorted(pool):
        if leaf_name(name) != want or name == removed_symbol:
            continue
        if name in seen:
            continue
        seen.add(name)
        signature = truncate_signature(pool[name])
        out.append(
            {
                "symbol": name,
                "signature": signature,
                "async": _signature_is_async(signature),
            }
        )
        if len(out) >= max(0, limit):
            break
    return out
