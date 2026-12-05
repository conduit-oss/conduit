"""Per-test line hit map for targeted apply retries.

Built during the baseline run (optional). Maps ``source file + line`` to pytest
node ids so apply can retest only the tests that cover a rewrite. Collection
uses a small pytest plugin + line tracer (same idea as ``covered.py``). When
collection fails or the map is empty, callers fall back to the full suite.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_PLUGIN = r'''
"""Pytest plugin: publish the current node id for the line tracer."""

import os
import pytest


def pytest_runtest_setup(item):
    os.environ["CONDUIT_TEST_NODE"] = item.nodeid


def pytest_runtest_teardown(item, nextitem):
    os.environ.pop("CONDUIT_TEST_NODE", None)
'''

_RECORDER = r"""
import json as _json, os as _os, sys as _sys, threading as _threading, atexit as _atexit

def _conduit_testmap():
    watch = _json.loads(_os.environ.get("CONDUIT_TESTMAP_WATCH") or "{}")
    out = _os.environ.get("CONDUIT_TESTMAP_OUT") or ""
    if not watch or not out:
        return
    hits = {}
    known = {}

    def rel_of(filename):
        rel = known.get(filename, 0)
        if rel == 0:
            try:
                rel = watch.get(_os.path.realpath(filename))
            except Exception:
                rel = None
            known[filename] = rel
        return rel

    def tracer(frame, event, arg):
        rel = rel_of(frame.f_code.co_filename)
        if rel is None:
            return None

        def line(frame, event, arg):
            if event == "line":
                node = _os.environ.get("CONDUIT_TEST_NODE") or ""
                if node:
                    hits.setdefault(rel, {}).setdefault(str(frame.f_lineno), set()).add(node)
            return line

        return line

    def save():
        try:
            data = {
                "hits": {
                    rel: {lineno: sorted(nodes) for lineno, nodes in lines.items()}
                    for rel, lines in hits.items()
                }
            }
            path = _os.path.join(out, "%d.json" % _os.getpid())
            with open(path, "w", encoding="utf-8") as fh:
                _json.dump(data, fh)
        except Exception:
            pass

    _sys.settrace(tracer)
    _threading.settrace(tracer)
    _atexit.register(save)


_conduit_testmap()
del _conduit_testmap


def _conduit_chain():
    import importlib.machinery as _machinery
    import importlib.util as _util

    here = _os.path.dirname(_os.path.abspath(__file__))
    paths = [p for p in _sys.path if _os.path.abspath(p or ".") != here]
    spec = _machinery.PathFinder.find_spec("sitecustomize", paths)
    if spec is None or spec.loader is None or spec.origin == __file__:
        return
    module = _util.module_from_spec(spec)
    spec.loader.exec_module(module)


try:
    _conduit_chain()
except Exception:
    pass
del _conduit_chain
"""


@dataclass
class LineHitMap:
    """``rel_path -> line -> frozenset of pytest node ids``."""

    lines: dict[str, dict[int, set[str]]] = field(default_factory=dict)
    #: True when a recorder process wrote hits (collection did not silently fail).
    collected: bool = False

    def tests_for_lines(self, path: str, linenos: set[int]) -> set[str]:
        bucket = self.lines.get(path.replace("\\", "/"), {})
        found: set[str] = set()
        for lineno in linenos:
            found.update(bucket.get(lineno, ()))
        return found

    def tests_for_changes(self, changes: dict[str, set[int]]) -> list[str]:
        """Node ids covering any of the changed lines, sorted for stability."""
        found: set[str] = set()
        for path, linenos in changes.items():
            found.update(self.tests_for_lines(path, linenos))
        return sorted(found)

    def to_dict(self) -> dict[str, Any]:
        return {
            "collected": self.collected,
            "lines": {
                path: {
                    str(lineno): sorted(nodes)
                    for lineno, nodes in sorted(lines.items())
                }
                for path, lines in sorted(self.lines.items())
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> LineHitMap:
        if not data:
            return cls()
        lines: dict[str, dict[int, set[str]]] = {}
        for path, bucket in (data.get("lines") or {}).items():
            lines[str(path)] = {
                int(lineno): {str(n) for n in (nodes or [])}
                for lineno, nodes in bucket.items()
            }
        return cls(lines=lines, collected=bool(data.get("collected")))


@contextmanager
def collecting(cwd: Path, rels: list[str], env: dict[str, str]) -> Iterator[LineHitMap]:
    """Configure ``env`` to record per-test line hits for ``rels`` under ``cwd``."""
    result = LineHitMap()
    if not rels:
        yield result
        return
    with tempfile.TemporaryDirectory(prefix="conduit-testmap-") as tmp:
        home, out = Path(tmp) / "site", Path(tmp) / "out"
        home.mkdir()
        out.mkdir()
        (home / "sitecustomize.py").write_text(_RECORDER, encoding="utf-8")
        (home / "conduit_testmap_plugin.py").write_text(_PLUGIN, encoding="utf-8")
        watch = {os.path.realpath(cwd / rel): rel.replace("\\", "/") for rel in rels}
        env["CONDUIT_TESTMAP_WATCH"] = json.dumps(watch)
        env["CONDUIT_TESTMAP_OUT"] = str(out)
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(home), env.get("PYTHONPATH", "")) if part
        )
        # Load the plugin by module path on PYTHONPATH.
        env["PYTEST_ADDOPTS"] = (
            env.get("PYTEST_ADDOPTS", "") + " -p conduit_testmap_plugin"
        ).strip()
        try:
            yield result
        finally:
            for item in out.glob("*.json"):
                try:
                    data = json.loads(item.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                result.collected = True
                for rel, lines in (data.get("hits") or {}).items():
                    bucket = result.lines.setdefault(str(rel).replace("\\", "/"), {})
                    for lineno, nodes in lines.items():
                        bucket.setdefault(int(lineno), set()).update(
                            str(n) for n in nodes
                        )


def python_sources(root: Path, *, limit: int = 400) -> list[str]:
    """Shallow list of project ``.py`` files to watch (tests skipped)."""
    skip = {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        "node_modules",
        ".tox",
    }
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if any(part in skip for part in path.parts):
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", "checks/")) or "/tests/" in rel:
            # Still watch non-test app modules; tests themselves are not rewrite targets.
            continue
        found.append(rel)
        if len(found) >= limit:
            break
    return found


def changed_line_numbers(original: str, current: str) -> set[int]:
    """1-based line numbers that differ in ``current`` vs ``original``."""
    import difflib

    old, new = original.splitlines(), current.splitlines()
    out: set[int] = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(
        None, old, new, autojunk=False
    ).get_opcodes():
        if tag in ("replace", "insert"):
            out.update(range(j1 + 1, j2 + 1))
        elif tag == "delete":
            out.add(j1 + 1)
    return out


_IMPORT = re.compile(
    r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import|import\s+([A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)*))",
    re.MULTILINE,
)


def importing_test_files(root: Path, modules: set[str]) -> list[str]:
    """Pytest node prefixes (``path::``) for test files that import ``modules``."""
    if not modules:
        return []
    wanted = {name.split(".")[0] for name in modules if name}
    found: list[str] = []
    for path in sorted(root.rglob("test_*.py")) + sorted(root.rglob("*_test.py")):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        names: set[str] = set()
        for match in _IMPORT.finditer(text):
            if match.group(1):
                names.add(match.group(1).split(".")[0])
            elif match.group(2):
                for part in match.group(2).split(","):
                    names.add(part.strip().split(".")[0].split(" as ")[0].strip())
        if names & wanted:
            found.append(f"{rel}::")
    return found


def module_names_for_paths(paths: set[str]) -> set[str]:
    """Top-level module names for rewritten ``.py`` paths."""
    names: set[str] = set()
    for path in paths:
        rel = path.replace("\\", "/")
        if not rel.endswith(".py"):
            continue
        stem = rel[:-3]
        stem = stem.removesuffix("/__init__")
        top = stem.split("/")[0]
        if top:
            names.add(top)
    return names


_JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_JS_IMPORT = re.compile(
    r"""(?:import[ \t]+(?:type[ \t]+)?(?:[^"'`]+?[ \t]+from[ \t]+)?|require[ \t]*\([ \t]*|import[ \t]*\([ \t]*)['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_JS_TEST_GLOBS = (
    "*.test.js",
    "*.test.jsx",
    "*.test.ts",
    "*.test.tsx",
    "*.test.mjs",
    "*.test.cjs",
    "*.spec.js",
    "*.spec.jsx",
    "*.spec.ts",
    "*.spec.tsx",
    "*.spec.mjs",
    "*.spec.cjs",
)


def _strip_js_ext(path: str) -> str:
    lower = path.lower()
    for ext in _JS_EXTS:
        if lower.endswith(ext):
            return path[: -len(ext)]
    return path


def module_names_for_js_paths(paths: set[str]) -> set[str]:
    names: set[str] = set()
    for path in paths:
        rel = path.replace("\\", "/")
        if not rel.lower().endswith(_JS_EXTS):
            continue
        stem = _strip_js_ext(rel)
        if not stem:
            continue
        names.add(stem)
        names.add(stem.split("/")[-1])
    return names


def _js_import_keys(spec: str) -> set[str]:
    raw = (spec or "").strip().replace("\\", "/")
    if not raw or raw.startswith("node:"):
        return set()
    if raw.startswith("@") and raw.count("/") == 1:
        return {raw, raw.split("/")[-1]}
    stem = _strip_js_ext(raw)
    keys = {stem, stem.split("/")[-1]}
    if stem.startswith(("./", "../")):
        keys.add(stem.lstrip("./"))
        parts = [part for part in stem.split("/") if part not in {".", "..", ""}]
        if parts:
            keys.add("/".join(parts))
            keys.add(parts[-1])
    return {key for key in keys if key}


def importing_js_test_files(root: Path, modules: set[str]) -> list[str]:
    if not modules:
        return []
    wanted = {name for name in modules if name}
    skip = {".git", ".venv", "venv", "node_modules", "dist", "build"}
    found: list[str] = []
    seen: set[str] = set()
    paths: list[Path] = []
    for pattern in _JS_TEST_GLOBS:
        paths.extend(root.rglob(pattern))
    for folder in root.rglob("__tests__"):
        if not folder.is_dir():
            continue
        if any(part in skip for part in folder.parts):
            continue
        for child in folder.rglob("*"):
            if child.is_file() and child.suffix.lower() in {
                ".js",
                ".jsx",
                ".ts",
                ".tsx",
                ".mjs",
                ".cjs",
            }:
                paths.append(child)
    for path in sorted(set(paths), key=lambda item: item.as_posix()):
        if any(part in skip for part in path.parts):
            continue
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel in seen:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        names: set[str] = set()
        for match in _JS_IMPORT.finditer(text):
            names.update(_js_import_keys(match.group(1)))
        if names & wanted:
            seen.add(rel)
            found.append(rel)
    return found


def known_test_files(root: Path) -> set[str]:
    skip = {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".tox",
    }
    found: set[str] = set()
    for path in sorted(root.rglob("test_*.py")) + sorted(root.rglob("*_test.py")):
        if any(part in skip for part in path.parts):
            continue
        try:
            found.add(path.relative_to(root).as_posix())
        except ValueError:
            continue
    for pattern in _JS_TEST_GLOBS:
        for path in root.rglob(pattern):
            if any(part in skip for part in path.parts):
                continue
            try:
                found.add(path.relative_to(root).as_posix())
            except ValueError:
                continue
    for folder in root.rglob("__tests__"):
        if not folder.is_dir() or any(part in skip for part in folder.parts):
            continue
        for child in folder.rglob("*"):
            if not child.is_file():
                continue
            if child.suffix.lower() not in {
                ".js",
                ".jsx",
                ".ts",
                ".tsx",
                ".mjs",
                ".cjs",
                ".py",
            }:
                continue
            try:
                found.add(child.relative_to(root).as_posix())
            except ValueError:
                continue
    return found
