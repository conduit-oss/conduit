from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ContextBundle:
    change: Any
    guide: str
    sites: tuple[Any, ...]
    old_signatures: Mapping[str, str]
    new_signatures: Mapping[str, str]
    test_command: str
    protected_paths: tuple[str, ...]
    approx_tokens: int


def build_context_bundle(packet: Any, slice_: Any, project: Any) -> ContextBundle:
    change: Any = {}
    guide = ""
    sites: tuple[Any, ...] = ()
    old_signatures: dict[str, str] = {}
    new_signatures: dict[str, str] = {}
    test_command = ""
    protected_paths: tuple[str, ...] = ()
    approx_tokens = 0

    if isinstance(packet, Mapping):
        change = {
            "package": packet.get("package") or packet.get("dependency") or "",
            "from_version": packet.get("from_version") or "",
            "to_version": packet.get("to_version") or "",
            "ecosystem": packet.get("ecosystem") or "",
        }
        notes = packet.get("notes")
        if isinstance(notes, str):
            guide = notes
        elif isinstance(notes, list):
            guide = "\n".join(str(item) for item in notes)
        ignore = packet.get("ignore") or {}
        if isinstance(ignore, Mapping):
            paths = list(ignore.get("paths") or [])
            paths.extend(ignore.get("globs") or [])
            paths.extend(ignore.get("patterns") or [])
            protected_paths = tuple(str(item) for item in paths if item)

    if isinstance(slice_, (list, tuple)):
        sites = tuple(slice_)
    elif slice_ is not None:
        sites = (slice_,)

    if isinstance(project, Mapping):
        test_command = str(project.get("test_command") or project.get("test_cmd") or "")
        if project.get("protected_paths"):
            protected_paths = tuple(str(item) for item in project["protected_paths"])
        if project.get("guide"):
            guide = str(project["guide"])
        if project.get("old_signatures"):
            old_signatures = {
                str(k): str(v) for k, v in dict(project["old_signatures"]).items()
            }
        if project.get("new_signatures"):
            new_signatures = {
                str(k): str(v) for k, v in dict(project["new_signatures"]).items()
            }

    blob = f"{change!r}\n{guide}\n{sites!r}\n{old_signatures!r}\n{new_signatures!r}"
    approx_tokens = max(1, len(blob) // 4) if blob.strip() else 0
    return ContextBundle(
        change=change,
        guide=guide,
        sites=sites,
        old_signatures=old_signatures,
        new_signatures=new_signatures,
        test_command=test_command,
        protected_paths=protected_paths,
        approx_tokens=approx_tokens,
    )
