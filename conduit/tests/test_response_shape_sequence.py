"""Sequence / mapping → attribute-object return shape breaks.

Made-up ``acmesdk`` fixtures only. Covers list→``.items`` object,
``UserList``→typed model, dict→model still firing, and unchanged returns.
"""

from __future__ import annotations

import json
import shutil
import textwrap
from pathlib import Path

from typer.testing import CliRunner

from conduit.impact.api import diff_wheels
from conduit.main import app

REPO = Path(__file__).resolve().parents[1]
ACMESDK = REPO / "tests" / "fixtures" / "acmesdk"
ACME_REPO = ACMESDK / "repo"
ACME_FIXTURES = ACMESDK
OLD_WHEEL = ACMESDK / "wheels" / "acmesdk-1.0-py3-none-any.whl"
NEW_WHEEL = ACMESDK / "wheels" / "acmesdk-2.0-py3-none-any.whl"


def _materialize_repo(tmp_path: Path) -> Path:
    dest = tmp_path / "acmesdk-app"
    shutil.copytree(ACME_REPO, dest)
    return dest


def test_list_return_to_items_object_emits_response_shape_site(tmp_path: Path):
    root = _materialize_repo(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmesdk",
            "--from",
            "1.0",
            "--to",
            "2.0",
            "--fixtures",
            str(ACME_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    shaped = [
        item
        for item in payload["impacts"]
        if item.get("kind") == "response_shape"
        and str(item.get("symbol") or "").endswith("Query.fetch")
    ]
    assert shaped, payload
    assert any(
        site["path"] == "app.py" and "rows[0]" in site["expr"]
        for item in shaped
        for site in item["sites"]
    ), shaped


def test_userlist_return_to_typed_model_emits_response_shape_site(tmp_path: Path):
    root = _materialize_repo(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "impact",
            "--path",
            str(root),
            "--dep",
            "acmesdk",
            "--from",
            "1.0",
            "--to",
            "2.0",
            "--fixtures",
            str(ACME_FIXTURES),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    shaped = [
        item
        for item in payload["impacts"]
        if item.get("kind") == "response_shape"
        and str(item.get("symbol") or "").endswith("Client.generate")
    ]
    assert shaped, payload
    assert any(
        site["path"] == "app.py" and "result[0]" in site["expr"]
        for item in shaped
        for site in item["sites"]
    ), shaped


def test_dict_to_model_still_emits_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    (old / "acmekit").mkdir(parents=True)
    (new / "acmekit").mkdir(parents=True)
    (old / "acmekit" / "__init__.py").write_text(
        textwrap.dedent(
            """
            class Client:
                def get(self):
                    return {"a": 1}
            """
        ).lstrip(),
        encoding="utf-8",
    )
    (new / "acmekit" / "__init__.py").write_text(
        textwrap.dedent(
            """
            class BaseModel:
                pass

            class Model(BaseModel):
                a: int

            class Client:
                def get(self):
                    return Model()
            """
        ).lstrip(),
        encoding="utf-8",
    )
    changes = diff_wheels(old, new)
    assert any(
        item.kind == "response_shape" and item.symbol.endswith("Client.get")
        for item in changes
    ), changes


def test_unchanged_return_does_not_emit_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    (old / "acmekit").mkdir(parents=True)
    (new / "acmekit").mkdir(parents=True)
    body = textwrap.dedent(
        """
        class Client:
            def get(self):
                return {"a": 1}
        """
    ).lstrip()
    (old / "acmekit" / "__init__.py").write_text(body, encoding="utf-8")
    (new / "acmekit" / "__init__.py").write_text(body, encoding="utf-8")
    changes = diff_wheels(old, new)
    assert not any(item.kind == "response_shape" for item in changes), changes


def test_fixture_wheels_diff_emits_shape_for_surviving_methods():
    changes = diff_wheels(OLD_WHEEL, NEW_WHEEL)
    shaped = {item.symbol for item in changes if item.kind == "response_shape"}
    assert any(name.endswith("Query.fetch") for name in shaped), shaped
    assert any(name.endswith("Client.generate") for name in shaped), shaped
