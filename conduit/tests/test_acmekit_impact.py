"""Impact accepts unclassified third-party SDKs the repo imports.

Uses the invented ``acmekit`` package under ``tests/fixtures/acmekit`` only.
No external eval repos. The analyzed app is copied into ``tmp_path`` so the
repo scanner does not skip a path that contains a ``tests`` segment.
"""

from __future__ import annotations

import json
import shutil
import textwrap
from pathlib import Path

from conduit.main import app
from conduit.outside_in.evidence import classify_distribution
from conduit.outside_in.specs import evidence_spec
from typer.testing import CliRunner

REPO = Path(__file__).resolve().parents[1]
ACMEKIT = REPO / "tests" / "fixtures" / "acmekit"
ACME_REPO = ACMEKIT / "repo"
ACME_FIXTURES = ACMEKIT  # index.json + wheels/


def _materialize_repo(tmp_path: Path) -> Path:
    """Copy the fixture app out of ``tests/`` so sources are scanned."""
    dest = tmp_path / "acmekit-app"
    shutil.copytree(ACME_REPO, dest)
    return dest


def test_acmekit_is_not_evidence_classified(tmp_path: Path):
    """Sanity: no I/O evidence, so the old gate would have refused it."""
    root = _materialize_repo(tmp_path)
    found = classify_distribution("acmekit", "1.0.0", root=root)
    assert found.service is False
    assert evidence_spec("acmekit", "1.0.0", root=root) is None


def test_impact_finds_acmekit_rename_call_sites(tmp_path: Path):
    root = _materialize_repo(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmekit",
            "--fixtures",
            str(ACME_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["impacts"], payload
    assert any(
        item["dependency"] == "acmekit" and "complete" in item["change"]
        for item in payload["impacts"]
    )
    assert any(
        site["path"] == "app.py" and "complete" in site["expr"]
        for item in payload["impacts"]
        for site in item["sites"]
    )


def test_impact_rejects_stdlib_pytest_and_self_package(tmp_path: Path):
    app_py = tmp_path / "app.py"
    app_py.write_text(
        textwrap.dedent(
            """
            import json
            import pytest
            import localpkg

            def run():
                return json.dumps(localpkg.VALUE)
            """
        ).lstrip(),
        encoding="utf-8",
    )
    (tmp_path / "localpkg").mkdir()
    (tmp_path / "localpkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text(
        "pytest==8.0.0\nlocalpkg==0.1.0\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "localpkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    for dep in ("json", "pytest", "localpkg"):
        refused = CliRunner().invoke(
            app,
            ["impact", "--path", str(tmp_path), "--dep", dep, "--fixtures", str(ACME_FIXTURES)],
        )
        assert refused.exit_code == 2, (dep, refused.stdout)
        assert "not an outside service" in refused.stdout, (dep, refused.stdout)


def _acmekit_app(tmp_path: Path, source: str) -> Path:
    """Write an acmekit app outside ``tests/`` so the scanner reads it."""
    dest = tmp_path / "acmekit-app"
    dest.mkdir()
    (dest / "app.py").write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
    (dest / "requirements.txt").write_text("acmekit==1.0.0\n", encoding="utf-8")
    return dest


def test_removed_submodule_import_is_an_impact(tmp_path: Path):
    """Repo A: ``import acmekit.error`` alone flags the removed submodule."""
    root = _acmekit_app(tmp_path, "import acmekit.error\n")
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmekit",
            "--fixtures",
            str(ACME_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["impacts"], payload
    module_hits = [
        item
        for item in payload["impacts"]
        if item["symbol"] == "acmekit.error" and item["kind"] == "removed"
    ]
    assert module_hits, payload["impacts"]
    assert any(
        site["path"] == "app.py" and site["line"] == 1
        for item in module_hits
        for site in item["sites"]
    )


def test_removed_submodule_import_as_alias_is_an_impact(tmp_path: Path):
    """``import acmekit.error as err`` also sites the removed module."""
    root = _acmekit_app(tmp_path, "import acmekit.error as err\n")
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmekit",
            "--fixtures",
            str(ACME_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert any(
        item["symbol"] == "acmekit.error" and item["kind"] == "removed"
        for item in payload["impacts"]
    ), payload


def test_removed_exception_on_submodule_still_listed(tmp_path: Path):
    """Repo B: ``except acmekit.error.RateLimitError`` still lists the class."""
    root = _acmekit_app(
        tmp_path,
        """
        import acmekit.error

        def run():
            try:
                raise RuntimeError("boom")
            except acmekit.error.RateLimitError:
                return "limited"
        """,
    )
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmekit",
            "--fixtures",
            str(ACME_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert any(
        item["symbol"] == "acmekit.error.RateLimitError" and item["kind"] == "removed"
        for item in payload["impacts"]
    ), payload
    assert any(
        item["symbol"] == "acmekit.error" and item["kind"] == "removed"
        for item in payload["impacts"]
    ), payload


def test_surviving_submodule_is_not_removed():
    """A submodule that still exists in the new wheel is not marked removed."""
    from conduit.impact.api import diff_wheels

    old = ACMEKIT / "wheels" / "acmekit-1.0.0-py3-none-any.whl"
    new = ACMEKIT / "wheels" / "acmekit-2.0.0-py3-none-any.whl"
    changes = diff_wheels(old, new)
    removed = {item.symbol for item in changes if item.kind == "removed"}
    assert "acmekit.error" in removed
    assert "acmekit.error.RateLimitError" in removed
    assert "acmekit.keep" not in removed
    assert "acmekit.keep.Keeper" not in removed


def test_removed_util_attrs_flag_attribute_chains(tmp_path: Path):
    """``import acmekit`` then ``acmekit.util.logger`` / ``log_info`` are sites."""
    root = _acmekit_app(
        tmp_path,
        """
        import acmekit
        import logging

        def quiet():
            acmekit.util.logger.setLevel(logging.WARNING)
            acmekit.util.log_info("x")
        """,
    )
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmekit",
            "--fixtures",
            str(ACME_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    by_symbol = {
        item["symbol"]: item
        for item in payload["impacts"]
        if item["kind"] == "removed" and item["symbol"] in {
            "acmekit.util.logger",
            "acmekit.util.log_info",
        }
    }
    assert set(by_symbol) == {"acmekit.util.logger", "acmekit.util.log_info"}, payload["impacts"]
    logger_sites = {(s["path"], s["line"]) for s in by_symbol["acmekit.util.logger"]["sites"]}
    info_sites = {(s["path"], s["line"]) for s in by_symbol["acmekit.util.log_info"]["sites"]}
    assert ("app.py", 5) in logger_sites, by_symbol["acmekit.util.logger"]
    assert ("app.py", 6) in info_sites, by_symbol["acmekit.util.log_info"]
    # Gone submodule attr with no same-leaf replacement: do not guess a path.
    assert by_symbol["acmekit.util.logger"]["candidates"] == []
    assert by_symbol["acmekit.util.log_info"]["candidates"] == []
    assert "no replacement" in by_symbol["acmekit.util.logger"]["change"].lower() or (
        "stdlib" in by_symbol["acmekit.util.logger"]["change"].lower()
    )


def test_import_acmekit_util_is_an_impact(tmp_path: Path):
    """``import acmekit.util`` alone sites the removed submodule."""
    root = _acmekit_app(tmp_path, "import acmekit.util\n")
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmekit",
            "--fixtures",
            str(ACME_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert any(
        item["symbol"] == "acmekit.util" and item["kind"] == "removed"
        for item in payload["impacts"]
    ), payload


def test_surviving_util_names_are_not_removed(tmp_path: Path):
    """A submodule that still exists with the same names is not a removal."""
    import zipfile

    from conduit.impact.api import diff_wheels

    fixtures = tmp_path / "fx"
    wheels = fixtures / "wheels"
    wheels.mkdir(parents=True)
    util_body = (
        "import logging\n"
        "logger = logging.getLogger('acmekit')\n"
        "def log_info(msg):\n"
        "    logger.info(msg)\n"
    )
    _write_acmekit_wheel(
        wheels / "acmekit-1.0.0-py3-none-any.whl",
        "1.0.0",
        {
            "acmekit/__init__.py": "",
            "acmekit/util.py": util_body,
        },
    )
    _write_acmekit_wheel(
        wheels / "acmekit-2.0.0-py3-none-any.whl",
        "2.0.0",
        {
            "acmekit/__init__.py": "",
            "acmekit/util.py": util_body,
        },
    )
    changes = diff_wheels(
        wheels / "acmekit-1.0.0-py3-none-any.whl",
        wheels / "acmekit-2.0.0-py3-none-any.whl",
    )
    removed = {item.symbol for item in changes if item.kind == "removed"}
    assert "acmekit.util" not in removed
    assert "acmekit.util.logger" not in removed
    assert "acmekit.util.log_info" not in removed


def test_moved_util_submodule_is_a_move_not_removal(tmp_path: Path):
    """``acmekit.util`` relocated to ``acmekit.core.util`` is a move, not removed."""
    from conduit.impact.api import diff_wheels

    fixtures = tmp_path / "fx"
    wheels = fixtures / "wheels"
    wheels.mkdir(parents=True)
    util_body = (
        "import logging\n"
        "logger = logging.getLogger('acmekit')\n"
        "def log_info(msg):\n"
        "    logger.info(msg)\n"
    )
    _write_acmekit_wheel(
        wheels / "acmekit-1.0.0-py3-none-any.whl",
        "1.0.0",
        {
            "acmekit/__init__.py": "",
            "acmekit/util.py": util_body,
        },
    )
    _write_acmekit_wheel(
        wheels / "acmekit-2.0.0-py3-none-any.whl",
        "2.0.0",
        {
            "acmekit/__init__.py": "",
            "acmekit/core/__init__.py": "",
            "acmekit/core/util.py": util_body,
        },
    )
    changes = diff_wheels(
        wheels / "acmekit-1.0.0-py3-none-any.whl",
        wheels / "acmekit-2.0.0-py3-none-any.whl",
    )
    removed = {
        item.symbol
        for item in changes
        if item.kind == "removed" and not (item.new or "").strip()
    }
    assert "acmekit.util" not in removed
    assert "acmekit.util.logger" not in removed
    assert "acmekit.util.log_info" not in removed
    moved = {
        item.symbol: item.new
        for item in changes
        if (item.new or "").strip()
        and item.symbol
        in {"acmekit.util", "acmekit.util.logger", "acmekit.util.log_info"}
    }
    assert moved["acmekit.util"] == "acmekit.core.util"
    assert moved["acmekit.util.logger"] == "acmekit.core.util.logger"
    assert moved["acmekit.util.log_info"] == "acmekit.core.util.log_info"


def _write_acmekit_wheel(path: Path, version: str, files: dict[str, str]) -> None:
    import zipfile

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"acmekit-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: acmekit\nVersion: {version}\n",
        )
        archive.writestr(
            f"acmekit-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: conduit-fixtures\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        for name, text in files.items():
            archive.writestr(name, text)
