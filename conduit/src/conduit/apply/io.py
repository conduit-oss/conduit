from __future__ import annotations

from pathlib import Path


def read_source(path: Path, *, errors: str | None = None) -> str:
    try:
        if errors is None:
            return path.read_text(encoding="utf-8")
        return path.read_text(encoding="utf-8", errors=errors)
    except OSError:
        return ""
