"""Manifest readers tolerate non-UTF-8 bytes (BOM / latin-1).

Made-up ``acmesdk`` pins only — no real third-party repos.
"""

from __future__ import annotations

from pathlib import Path

from conduit.deps.manifests import read_installed, read_installed_by_ecosystem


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
