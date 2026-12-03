"""Explicit ``impact --dep`` must analyze unused third-party packages.

Made-up ``acmesdk`` fixtures only. A repo that never imports the package is a
true negative: wheels still compare, ``diffed`` includes the name, impacts
stay empty, exit 0. Stdlib and the repo's own package remain refused.
"""

from __future__ import annotations

import json
import textwrap
import zipfile
from pathlib import Path

from conduit.main import app
from typer.testing import CliRunner

_OLD_ACMESDK = '''\
"""Invented SDK stub. Version 1.0."""

class Completion:
    @classmethod
    def create(cls, prompt: str = "") -> str:
        """Removed in 2.0."""
        return prompt


def ping() -> str:
    return "ok"
'''

_NEW_ACMESDK = '''\
"""Invented SDK stub. Version 2.0."""

def ping() -> str:
    return "ok"
'''


def _write_wheel(path: Path, version: str, source: str) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"acmesdk-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: acmesdk\nVersion: {version}\n",
        )
        archive.writestr(
            f"acmesdk-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: conduit-fixtures\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(
            f"acmesdk-{version}.dist-info/top_level.txt",
            "acmesdk\n",
        )
        archive.writestr("acmesdk/__init__.py", source)


def _acmesdk_fixtures(tmp_path: Path) -> Path:
    fixtures = tmp_path / "fixtures"
    wheels = fixtures / "wheels"
    wheels.mkdir(parents=True)
    _write_wheel(wheels / "acmesdk-1.0-py3-none-any.whl", "1.0", _OLD_ACMESDK)
    _write_wheel(wheels / "acmesdk-2.0-py3-none-any.whl", "2.0", _NEW_ACMESDK)
    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    "acmesdk": {
                        "from": "1.0",
                        "to": "2.0",
                        "wheels": {
                            "1.0": "wheels/acmesdk-1.0-py3-none-any.whl",
                            "2.0": "wheels/acmesdk-2.0-py3-none-any.whl",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return fixtures


def _invoke_acmesdk(root: Path, fixtures: Path):
    return CliRunner().invoke(
        app,
        [
            "impact",
            "--dep",
            "acmesdk",
            "--path",
            str(root),
            "--from",
            "1.0",
            "--to",
            "2.0",
            "--fixtures",
            str(fixtures),
            "--json",
        ],
    )


def test_explicit_dep_unused_repo_is_true_negative(tmp_path: Path):
    """Repo never imports acmesdk: compare wheels, empty impacts, exit 0."""
    root = tmp_path / "unused-app"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    fixtures = _acmesdk_fixtures(tmp_path)

    result = _invoke_acmesdk(root, fixtures)
    assert result.exit_code == 0, result.stdout
    assert "not an outside service" not in result.stdout
    payload = json.loads(result.stdout)
    assert payload["diffed"] == ["acmesdk"], payload
    assert payload["impacts"] == [], payload


def test_explicit_dep_stdlib_still_refused(tmp_path: Path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    fixtures = _acmesdk_fixtures(tmp_path)

    refused = CliRunner().invoke(
        app,
        [
            "impact",
            "--dep",
            "json",
            "--path",
            str(root),
            "--fixtures",
            str(fixtures),
            "--json",
        ],
    )
    assert refused.exit_code == 2, refused.stdout
    assert "not an outside service" in refused.stdout


def test_explicit_dep_self_package_still_refused(tmp_path: Path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    (root / "localpkg").mkdir()
    (root / "localpkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "localpkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    fixtures = _acmesdk_fixtures(tmp_path)

    refused = CliRunner().invoke(
        app,
        [
            "impact",
            "--dep",
            "localpkg",
            "--path",
            str(root),
            "--fixtures",
            str(fixtures),
            "--json",
        ],
    )
    assert refused.exit_code == 2, refused.stdout
    assert "not an outside service" in refused.stdout


def test_explicit_dep_stable_import_is_true_negative(tmp_path: Path):
    """Import present but only uses a stable symbol: empty impacts, exit 0."""
    root = tmp_path / "stable-app"
    root.mkdir()
    (root / "app.py").write_text(
        textwrap.dedent(
            """
            from acmesdk import ping


            def main():
                return ping()
            """
        ).lstrip(),
        encoding="utf-8",
    )
    fixtures = _acmesdk_fixtures(tmp_path)

    result = _invoke_acmesdk(root, fixtures)
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert "acmesdk" in payload["diffed"], payload
    assert payload["impacts"] == [], payload
