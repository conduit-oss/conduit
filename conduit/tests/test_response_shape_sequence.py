"""Sequence / mapping → attribute-object return shape breaks.

Made-up ``acmesdk`` / ``acmekit`` fixtures only. Covers dynamic ``type(...)`` /
``SimpleNamespace`` objects, ``Union``/``Optional`` sequence members, inherited
methods via MRO, dict→model still firing, unchanged returns, and non-container
unions.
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


def _write_pkg(root: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def test_dynamic_type_object_emits_response_shape_site(tmp_path: Path):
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


def test_union_return_with_inherited_method_emits_response_shape_site(tmp_path: Path):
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
        site["path"] == "app.py" and "resp[0]" in site["expr"]
        for item in shaped
        for site in item["sites"]
    ), shaped


def test_simple_namespace_return_emits_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            class Query:
                @classmethod
                def fetch(cls, table, *, columns=None):
                    return [{"row": 1}]
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmekit/__init__.py": """
            import types

            class Query:
                @classmethod
                def fetch(cls, table, *, columns=None):
                    return types.SimpleNamespace(items=[{"row": 1}], table=table)
            """,
        },
    )
    changes = diff_wheels(old, new)
    assert any(
        item.kind == "response_shape" and item.symbol.endswith("Query.fetch")
        for item in changes
    ), changes


def test_dict_to_model_still_emits_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            class Client:
                def get(self):
                    return {"a": 1}
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmekit/__init__.py": """
            class BaseModel:
                pass

            class Model(BaseModel):
                a: int

            class Client:
                def get(self):
                    return Model()
            """,
        },
    )
    changes = diff_wheels(old, new)
    assert any(
        item.kind == "response_shape" and item.symbol.endswith("Client.get")
        for item in changes
    ), changes


def test_unchanged_return_does_not_emit_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    body = """
    class Client:
        def get(self):
            return {"a": 1}
    """
    _write_pkg(old, {"acmekit/__init__.py": body})
    _write_pkg(new, {"acmekit/__init__.py": body})
    changes = diff_wheels(old, new)
    assert not any(item.kind == "response_shape" for item in changes), changes


def test_union_of_non_containers_does_not_emit_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            from typing import Union

            class Alpha:
                pass

            class Beta:
                pass

            class Client:
                def get(self) -> Union[Alpha, Beta]:
                    return Alpha()
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmekit/__init__.py": """
            class Gamma:
                value: int

            class Client:
                def get(self) -> Gamma:
                    return Gamma()
            """,
        },
    )
    changes = diff_wheels(old, new)
    assert not any(item.kind == "response_shape" for item in changes), changes


def test_fixture_wheels_diff_emits_shape_for_surviving_methods():
    changes = diff_wheels(OLD_WHEEL, NEW_WHEEL)
    shaped = {item.symbol for item in changes if item.kind == "response_shape"}
    assert any(name.endswith("Query.fetch") for name in shaped), shaped
    assert any(name.endswith("Client.generate") for name in shaped), shaped
