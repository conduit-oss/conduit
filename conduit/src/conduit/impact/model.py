"""Impact records: one real change and the call sites it hits."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ApiChange:
    """A difference between two released surfaces."""

    kind: str
    symbol: str
    old: str
    new: str
    detail: str
    confidence: str
    source: str
    service: str = ""
    #: Public names from the old wheel when ``symbol`` is the defining path.
    aliases: tuple[str, ...] = ()
    #: Public attribute names of the new return type (``response_shape`` only).
    attributes: tuple[str, ...] = ()
    #: True when the new return type still supports ``obj[key]`` (``response_shape``).
    subscriptable: bool = False


@dataclass(frozen=True)
class SiteHit:
    path: str
    line: int
    expr: str
    confidence: str
    #: True when this line only calls a wrapper. The SDK line is the primary hit.
    via_wrapper: bool = False

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "line": self.line,
            "expr": self.expr,
            "confidence": self.confidence,
            "via_wrapper": self.via_wrapper,
        }


@dataclass(frozen=True)
class Impact:
    dependency: str
    from_version: str
    to_version: str
    change: str
    confidence: str
    source: str
    sites: tuple[SiteHit, ...]
    #: ``deprecated`` is reported apart from breaks. Empty for a breaking change.
    kind: str = ""
    #: From the wheel/API diff entry (e.g. param rename old → new).
    symbol: str = ""
    old: str = ""
    new: str = ""
    #: Newer-wheel public callables that share tokens with ``symbol`` (when removed).
    candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    #: When a removed callable's top candidate returns a different shape
    #: (container → object/model): ``old_kind``, ``new_kind``, ``attributes``.
    return_shape: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        payload = {
            "dependency": self.dependency,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "change": self.change,
            "confidence": self.confidence,
            "source": self.source,
            "kind": self.kind,
            "symbol": self.symbol,
            "old": self.old,
            "new": self.new,
            "candidates": [dict(item) for item in self.candidates],
            "sites": [site.to_dict() for site in self.sites],
        }
        if self.return_shape:
            payload["return_shape"] = dict(self.return_shape)
        return payload
