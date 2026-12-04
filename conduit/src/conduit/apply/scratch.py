"""Scratch copies of the consumer tree for apply recheck / batch / tests.

Scratch directories must live *outside* the repo. When the process temp dir is
under the repo (``TMPDIR`` pointed at the tree, or tempfile falling back to
cwd), ``copytree(root, scratch)`` nests the scratch into itself.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_SCRATCH_IGNORE = (
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    "conduit-apply-recheck-*",
    "conduit-apply-batch-*",
    "conduit-apply-*",
)


def scratch_temp_parent(root: Path) -> Path:
    """Return a TemporaryDirectory parent that is not under ``root``.

    Prefer the system temp when it is safe. If that temp sits inside the repo,
    use the repo's parent (so the scratch is a sibling), or a fresh directory
    next to the repo when the parent is unusable.
    """
    root = root.resolve()
    system = Path(tempfile.gettempdir()).resolve()
    if not _is_under(system, root):
        return system
    parent = root.parent.resolve()
    if parent != root and not _is_under(parent, root):
        return parent
    sibling = parent / f".conduit-scratch-{root.name}"
    sibling.mkdir(exist_ok=True)
    return sibling


@contextmanager
def scratch_file_overlay(root: Path, rel: str, content: str) -> Iterator[Path]:
    """Yield a temp tree that contains only the patched file at ``rel``.

    The original ``root`` stays read-only. File-scoped recheck scans this
    overlay (one file) instead of copying the whole consumer tree.
    """
    with tempfile.TemporaryDirectory(
        prefix="conduit-apply-recheck-", dir=str(scratch_temp_parent(root))
    ) as tmp:
        overlay = Path(tmp) / "tree"
        target = overlay / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        yield overlay


def _is_under(path: Path, root: Path) -> bool:
    try:
        return path == root or path.is_relative_to(root)
    except (OSError, ValueError):
        return False
