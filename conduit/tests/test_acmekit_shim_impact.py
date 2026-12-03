"""Impact follows Requires-Dist when ``--dep`` names a re-export shim.

Made-up ``acmekit`` / ``acmesdk`` fixtures only. Offline via ``--fixtures``.
"""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

from conduit.impact.api import diff_wheels
from conduit.impact.run import collect_impacts
from conduit.main import app
from conduit.outside_in.analyze import analyze_repo
from typer.testing import CliRunner

REPO = Path(__file__).resolve().parents[1]
SHIM = REPO / "tests" / "fixtures" / "acmekit-shim"
SHIM_REPO = SHIM / "repo"
SHIM_FIXTURES = SHIM


def _materialize_repo(tmp_path: Path) -> Path:
    """Copy the fixture app and record that ``acmesdk`` imports come from acmekit."""
    dest = tmp_path / "acmekit-shim-app"
    shutil.copytree(SHIM_REPO, dest)
    site = dest / ".venv" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    info = site / "acmekit-1.0.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: acmekit\nVersion: 1.0.0\nRequires-Dist: acmesdk==1.0.0\n",
        encoding="utf-8",
    )
    # The shim distribution owns the public import name ``acmesdk``.
    (info / "top_level.txt").write_text("acmesdk\nacmekit_backfill\n", encoding="utf-8")
    return dest


def _write_wheel(path: Path, name: str, version: str, requires: list[str], files: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    for req in requires:
        meta += f"Requires-Dist: {req}\n"
    pkgs = sorted({arc.split("/", 1)[0] for arc in files if arc.endswith(".py")})
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{name}-{version}.dist-info/METADATA", meta)
        archive.writestr(
            f"{name}-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: conduit-fixtures\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{name}-{version}.dist-info/top_level.txt", "\n".join(pkgs) + "\n")
        for arc, body in files.items():
            archive.writestr(arc, body)


def test_shim_acmekit_reports_removed_acmesdk_init(tmp_path: Path):
    """Diffing only the two acmekit shims is empty; following Requires-Dist is not."""
    shim_old = SHIM_FIXTURES / "wheels" / "acmekit-1.0.0-py3-none-any.whl"
    shim_new = SHIM_FIXTURES / "wheels" / "acmekit-2.0.0-py3-none-any.whl"
    assert list(diff_wheels(shim_old, shim_new)) == []

    root = _materialize_repo(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmekit",
            "--from",
            "1.0.0",
            "--to",
            "2.0.0",
            "--fixtures",
            str(SHIM_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["impacts"], payload
    removed = [
        item
        for item in payload["impacts"]
        if item["dependency"] == "acmekit" and "init" in item["change"] and "removed" in item["change"]
    ]
    assert removed, payload
    assert any(
        site["path"] == "app.py" and "acmesdk.init" in site["expr"]
        for item in removed
        for site in item["sites"]
    ), payload


def test_non_shim_package_diffs_own_wheel_without_extra_download(tmp_path: Path, monkeypatch):
    """A real API wheel still compares itself even when it pins another dist."""
    fixtures = tmp_path / "fixtures"
    wheels = fixtures / "wheels"
    _write_wheel(
        wheels / "acmekit-1.0.0-py3-none-any.whl",
        "acmekit",
        "1.0.0",
        ["acmesdk==1.0.0"],
        {
            "acmekit/__init__.py": (
                "class Client:\n"
                "    def complete(self, prompt: str) -> str:\n"
                "        return prompt\n"
            )
        },
    )
    _write_wheel(
        wheels / "acmekit-2.0.0-py3-none-any.whl",
        "acmekit",
        "2.0.0",
        ["acmesdk==2.0.0"],
        {
            "acmekit/__init__.py": (
                "class Client:\n"
                "    def generate(self, prompt: str) -> str:\n"
                "        return prompt\n"
            )
        },
    )
    # Implementation wheels exist; a mistaken shim follow would compare these instead.
    _write_wheel(
        wheels / "acmesdk-1.0.0-py3-none-any.whl",
        "acmesdk",
        "1.0.0",
        [],
        {"acmesdk/__init__.py": "def init(*, api_key=None):\n    return api_key\n"},
    )
    _write_wheel(
        wheels / "acmesdk-2.0.0-py3-none-any.whl",
        "acmesdk",
        "2.0.0",
        [],
        {"acmesdk/__init__.py": "class Client:\n    pass\n"},
    )
    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    "acmekit": {
                        "from": "1.0.0",
                        "to": "2.0.0",
                        "wheels": {
                            "1.0.0": "wheels/acmekit-1.0.0-py3-none-any.whl",
                            "2.0.0": "wheels/acmekit-2.0.0-py3-none-any.whl",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "app.py").write_text(
        "from acmekit import Client\n\n\ndef run(prompt: str) -> str:\n    return Client().complete(prompt)\n",
        encoding="utf-8",
    )
    (repo / "requirements.txt").write_text("acmekit==1.0.0\n", encoding="utf-8")

    downloads: list[tuple[str, str]] = []

    def _forbid_download(package: str, version: str, **_kwargs):
        downloads.append((package, version))
        raise AssertionError(f"unexpected download of {package}=={version}")

    monkeypatch.setattr("conduit.impact.run._download_wheel", _forbid_download)

    service_map = analyze_repo(repo, service="acmekit")
    impacts, _diffed, notes = collect_impacts(
        repo,
        service_map,
        fixtures=fixtures,
        dep="acmekit",
        from_version="1.0.0",
        to_version="2.0.0",
        allow_network=False,
    )
    assert notes == []
    assert downloads == []
    assert any("complete" in item.change and "removed" in item.change for item in impacts), impacts
    assert not any("init" in item.change for item in impacts), impacts
