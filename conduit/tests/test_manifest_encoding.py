"""Manifest readers tolerate non-UTF-8 bytes (BOM / latin-1).

Made-up ``acmesdk`` / ``acmekit`` pins only — no real third-party repos.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from conduit.deps.manifests import read_installed, read_installed_by_ecosystem, read_text_lenient
from conduit.impact.versions import resolve_client_version
from conduit.outside_in.distributions import declared_distribution_names

_SRC = Path(__file__).resolve().parents[1] / "src" / "conduit"
_READER_MODULES = (
    _SRC / "outside_in" / "distributions.py",
    _SRC / "impact" / "versions.py",
    _SRC / "impact" / "eligible.py",
    _SRC / "impact" / "run.py",
)


def test_utf16_le_bom_requirements_parses_acmesdk(tmp_path: Path) -> None:
    body = "acmesdk==1.2.0\n".encode("utf-16")  # includes LE BOM
    (tmp_path / "requirements.txt").write_bytes(body)

    installed = read_installed(tmp_path)
    assert installed.get("acmesdk") == "1.2.0"

    by_eco = read_installed_by_ecosystem(tmp_path)
    assert by_eco["pypi"].get("acmesdk") == "1.2.0"


def test_latin1_comment_in_requirements_still_parses(tmp_path: Path) -> None:
    # 0xE9 is 'é' in latin-1 and is not valid UTF-8 alone.
    line = b"acmesdk==1.2.0  # caf\xe9 pin\n"
    (tmp_path / "requirements.txt").write_bytes(line)

    installed = read_installed(tmp_path)
    assert installed.get("acmesdk") == "1.2.0"


def test_declared_utf16_requirements(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_bytes(
        "acmesdk>=1.0\nrequests\n".encode("utf-16")
    )
    names = {n.lower() for n in declared_distribution_names(tmp_path)}
    assert "acmesdk" in names


def test_declared_latin1_comment_requirements(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_bytes(b"acmesdk\n# caf\xe9\n")
    names = {n.lower() for n in declared_distribution_names(tmp_path)}
    assert names == {"acmesdk"}


def test_declared_utf16_pyproject(tmp_path: Path) -> None:
    body = (
        '[project]\n'
        'name = "demo"\n'
        'dependencies = ["acmesdk>=1.0"]\n'
    ).encode("utf-16")
    (tmp_path / "pyproject.toml").write_bytes(body)
    names = {n.lower() for n in declared_distribution_names(tmp_path)}
    assert "acmesdk" in names


def test_declared_latin1_poetry_lock(tmp_path: Path) -> None:
    # Valid TOML package entry plus a latin-1 comment that strict UTF-8 rejects.
    body = b'[[package]]\nname = "acmesdk"\nversion = "1.0.0"\n# caf\xe9\n'
    (tmp_path / "poetry.lock").write_bytes(body)
    names = {n.lower() for n in declared_distribution_names(tmp_path)}
    assert "acmesdk" in names


def test_declared_utf16_pipfile_lock(tmp_path: Path) -> None:
    body = (
        '{\n'
        '  "default": {"acmesdk": {"version": "==1.0.0"}},\n'
        '  "develop": {}\n'
        '}\n'
    ).encode("utf-16")
    (tmp_path / "Pipfile.lock").write_bytes(body)
    names = {n.lower() for n in declared_distribution_names(tmp_path)}
    assert "acmesdk" in names


def test_declared_utf8_bom_requirements_strips_bom(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_bytes(b"\xef\xbb\xbfacmesdk\n")
    assert declared_distribution_names(tmp_path) == ["acmesdk"]


def test_versions_utf16_requirements_pin(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_bytes("acmesdk==1.4.2\n".encode("utf-16"))
    version, reason = resolve_client_version(tmp_path, "acmesdk", allow_network=False)
    assert version == "1.4.2"
    assert reason == ""


def test_read_text_lenient_strips_utf8_bom(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_bytes(b"\xef\xbb\xbfacmesdk==2.0\n")
    text = read_text_lenient(path)
    assert text is not None
    assert not text.startswith("\ufeff")
    assert text.startswith("acmesdk")


def test_repo_file_readers_do_not_catch_only_oserror_on_utf8() -> None:
    """Fail if distributions/versions/eligible/run still wrap strict UTF-8 reads in OSError-only."""
    offenders: list[str] = []
    for path in _READER_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            if not _catches_only_oserror(node):
                continue
            if _try_body_has_strict_utf8_read(node):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, (
        "repo-file readers must use read_text_lenient (or catch decode errors); "
        f"strict UTF-8 + except OSError only at: {offenders}"
    )


def _catches_only_oserror(node: ast.Try) -> bool:
    if not node.handlers:
        return False
    for handler in node.handlers:
        if handler.type is None:
            return False
        names = _exception_type_names(handler.type)
        if names != {"OSError"}:
            return False
    return True


def _exception_type_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    if isinstance(node, ast.Tuple):
        names: set[str] = set()
        for elt in node.elts:
            names |= _exception_type_names(elt)
        return names
    return set()


def _try_body_has_strict_utf8_read(node: ast.Try) -> bool:
    for child in node.body:
        for sub in ast.walk(child):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            if not isinstance(func, ast.Attribute) or func.attr != "read_text":
                continue
            for keyword in sub.keywords:
                if keyword.arg != "encoding":
                    continue
                if isinstance(keyword.value, ast.Constant) and keyword.value.value == "utf-8":
                    # errors= is fine (replace/ignore); bare utf-8 is the bug.
                    error_mode = next(
                        (kw.value for kw in sub.keywords if kw.arg == "errors"),
                        None,
                    )
                    if error_mode is None:
                        return True
    return False


def test_reader_modules_import_or_call_read_text_lenient() -> None:
    """Sanity: the four modules that used to crash must reference the shared helper."""
    for path in _READER_MODULES:
        source = path.read_text(encoding="utf-8")
        assert re.search(r"\bread_text_lenient\b", source), path.name
