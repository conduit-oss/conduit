"""Shared types for ``conduit apply``."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class SiteStatus(str, Enum):
    FIXED_VERIFIED = "fixed (verified)"
    FIXED_UNVERIFIED = "fixed (unverified: no tests)"
    #: The tests pass, but none of them runs the changed lines: the fix is unproven.
    FIXED_NOT_COVERED = "fixed, not covered by tests"
    #: The rewrite is in place and the tests pass, but it drops data the original
    #: call passed. A person should look. Never "verified".
    FIXED_NEEDS_REVIEW = "fixed, needs review"
    NEEDS_HUMAN = "needs-human"
    DRY_RUN = "dry-run"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class ImpactSite:
    """One call site from impact JSON, with the parent change as evidence."""

    path: str
    line: int
    expr: str
    dependency: str
    from_version: str
    to_version: str
    change: str
    confidence: str
    source: str
    kind: str = ""
    #: Optional release-diff fields when present on the impact record.
    symbol: str = ""
    old_signature: str = ""
    new_signature: str = ""
    new_docstring: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    via_wrapper: bool = False

    @property
    def key(self) -> str:
        return f"{self.path}:{self.line}"


@dataclass
class ContextPack:
    site: ImpactSite
    file_path: str
    imports: str
    function_name: str
    function_source: str
    function_start_line: int
    function_end_line: int
    full_source: str
    release_diff: dict[str, Any]
    new_signature: str
    new_docstring: str
    candidates: list[dict[str, Any]] = field(default_factory=list)
    #: Batch only: values other rewritten sites now pass into this function.
    connected: list[dict[str, Any]] = field(default_factory=list)
    #: The def's own decorators. They stay in the file as they are; the model
    #: sees the def without them, and copies it returns are dropped.
    decorators: list[str] = field(default_factory=list)
    #: Other uses in this file of a name this site's change removes (see
    #: ``context.name_uses``), with the type that now reaches them when known.
    removed_name_uses: list[dict[str, Any]] = field(default_factory=list)
    #: Batch only: finished new code of the sites this one depends on.
    producer_rewrites: list[dict[str, Any]] = field(default_factory=list)
    #: Keys a repo function in the rewrite reads from a dict, when any call there
    #: does. Empty for every other site, and omitted from the prompt then.
    dict_key_hints: list[str] = field(default_factory=list)
    #: Per-site trimmed public names for the propose prompt (empty → omit section).
    sdk_inventory: list[str] = field(default_factory=list)
    #: Full installed-SDK public surface for the import gate (not put in the prompt).
    sdk_allowlist: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "site": {
                "path": self.site.path,
                "line": self.site.line,
                "expr": self.site.expr,
                "dependency": self.site.dependency,
                "from_version": self.site.from_version,
                "to_version": self.site.to_version,
                "change": self.site.change,
                "confidence": self.site.confidence,
                "source": self.site.source,
                "kind": self.site.kind,
                "symbol": self.site.symbol,
                "via_wrapper": self.site.via_wrapper,
            },
            "file_path": self.file_path,
            "imports": self.imports,
            "function_name": self.function_name,
            "function_source": self.function_source,
            "function_start_line": self.function_start_line,
            "function_end_line": self.function_end_line,
            "release_diff": self.release_diff,
            "new_signature": self.new_signature,
            "new_docstring": self.new_docstring,
            "candidates": list(self.candidates),
            "sdk_inventory": list(self.sdk_inventory),
        }

    def replay_dict(self) -> dict[str, Any]:
        """Inputs needed to rebuild ``propose_messages`` and the import gate.

        Written into ``apply.json`` as each result's ``replay`` block so a later
        ``python -m conduit.apply.replay`` run can exercise the propose step
        without re-running map/impact/tests across the whole repo.
        """
        return {
            "file_path": self.file_path,
            "full_source": self.full_source,
            "imports": self.imports,
            "function_name": self.function_name,
            "function_source": self.function_source,
            "function_start_line": self.function_start_line,
            "function_end_line": self.function_end_line,
            "release_diff": dict(self.release_diff),
            "new_signature": self.new_signature,
            "new_docstring": self.new_docstring,
            "candidates": list(self.candidates),
            "connected": list(self.connected),
            "decorators": list(self.decorators),
            "removed_name_uses": list(self.removed_name_uses),
            "producer_rewrites": list(self.producer_rewrites),
            "dict_key_hints": list(self.dict_key_hints),
            "sdk_inventory": list(self.sdk_inventory),
            "sdk_allowlist": list(self.sdk_allowlist),
            "site": {
                "path": self.site.path,
                "line": self.site.line,
                "expr": self.site.expr,
                "dependency": self.site.dependency,
                "from_version": self.site.from_version,
                "to_version": self.site.to_version,
                "change": self.site.change,
                "confidence": self.site.confidence,
                "source": self.site.source,
                "kind": self.site.kind,
                "symbol": self.site.symbol,
                "old_signature": self.site.old_signature,
                "new_signature": self.site.new_signature,
                "new_docstring": self.site.new_docstring,
                "evidence": dict(self.site.evidence),
                "candidates": list(self.site.candidates),
                "via_wrapper": self.site.via_wrapper,
            },
        }

    @classmethod
    def from_replay(cls, data: dict[str, Any]) -> ContextPack:
        """Rebuild a context pack from a ``replay`` block or site-fixture JSON."""
        raw = data.get("replay") if isinstance(data.get("replay"), dict) else data
        site_data = raw.get("site") if isinstance(raw.get("site"), dict) else {}
        # Minimal site fixtures may put flags at the top level.
        path = str(
            raw.get("file_path")
            or site_data.get("path")
            or raw.get("path")
            or "site.py"
        )
        line = int(raw.get("flagged_line") or site_data.get("line") or raw.get("line") or 1)
        expr = str(raw.get("flagged_expr") or site_data.get("expr") or raw.get("expr") or "")
        dependency = str(
            raw.get("dependency") or site_data.get("dependency") or "acmekit"
        )
        site = ImpactSite(
            path=path,
            line=line,
            expr=expr,
            dependency=dependency,
            from_version=str(
                raw.get("from_version") or site_data.get("from_version") or ""
            ),
            to_version=str(raw.get("to_version") or site_data.get("to_version") or ""),
            change=str(raw.get("change") or site_data.get("change") or ""),
            confidence=str(site_data.get("confidence") or "high"),
            source=str(site_data.get("source") or "replay"),
            kind=str(site_data.get("kind") or ""),
            symbol=str(site_data.get("symbol") or ""),
            old_signature=str(site_data.get("old_signature") or ""),
            new_signature=str(
                raw.get("new_signature") or site_data.get("new_signature") or ""
            ),
            new_docstring=str(
                raw.get("new_docstring") or site_data.get("new_docstring") or ""
            ),
            evidence=dict(site_data.get("evidence") or {}),
            candidates=tuple(site_data.get("candidates") or ()),
            via_wrapper=bool(site_data.get("via_wrapper") or False),
        )
        full_source = str(raw.get("full_source") or "")
        function_source = str(raw.get("function_source") or "")
        if not full_source and function_source:
            imports = str(raw.get("imports") or "")
            full_source = (imports.rstrip() + "\n\n" + function_source.lstrip()).lstrip()
        return cls(
            site=site,
            file_path=path,
            imports=str(raw.get("imports") or ""),
            function_name=str(raw.get("function_name") or ""),
            function_source=function_source,
            function_start_line=int(raw.get("function_start_line") or line),
            function_end_line=int(raw.get("function_end_line") or line),
            full_source=full_source,
            release_diff=dict(raw.get("release_diff") or {}),
            new_signature=str(raw.get("new_signature") or site.new_signature),
            new_docstring=str(raw.get("new_docstring") or site.new_docstring),
            candidates=list(raw.get("candidates") or site.candidates),
            connected=list(raw.get("connected") or []),
            decorators=list(raw.get("decorators") or []),
            removed_name_uses=list(raw.get("removed_name_uses") or []),
            producer_rewrites=list(raw.get("producer_rewrites") or []),
            dict_key_hints=list(raw.get("dict_key_hints") or []),
            sdk_inventory=list(raw.get("sdk_inventory") or []),
            sdk_allowlist=list(raw.get("sdk_allowlist") or []),
        )


@dataclass
class SiteResult:
    site: ImpactSite
    status: SiteStatus
    why: str = ""
    diff: str = ""
    attempts: int = 0
    error: str = ""
    context: ContextPack | None = None
    #: Arguments the original call passed that the rewrite no longer does, and
    #: the one-sentence note about them (also appended to ``why``).
    dropped: list[str] = field(default_factory=list)
    dropped_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "path": self.site.path,
            "line": self.site.line,
            "expr": self.site.expr,
            "change": self.site.change,
            "status": self.status.value,
            "why": self.why,
            "diff": self.diff,
            "attempts": self.attempts,
            "error": self.error,
            "via_wrapper": self.site.via_wrapper,
            "dropped": list(self.dropped),
            "dropped_note": self.dropped_note,
        }
        if self.context is not None:
            data["replay"] = self.context.replay_dict()
        return data
