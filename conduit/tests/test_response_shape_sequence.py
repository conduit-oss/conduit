"""Sequence / mapping → attribute-object return shape breaks.

Made-up ``acmesdk`` / ``acmekit`` fixtures only. Covers dynamic ``type(...)`` /
``SimpleNamespace`` objects, ``Union``/``Optional`` sequence members (including
multi-base sequence classes), inherited methods via MRO, dict→model still
firing, unchanged returns, and non-container unions.
"""

from __future__ import annotations

import json
import shutil
import textwrap
from pathlib import Path

from typer.testing import CliRunner

from conduit.impact.api import (
    _class_kinds,
    _index_tree,
    _method_owners,
    _return_kinds,
    diff_wheels,
)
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
        site["path"] == "app.py" and "r[0]" in site["expr"]
        for item in shaped
        for site in item["sites"]
    ), shaped


def test_multi_base_union_return_kinds_are_list_then_object(tmp_path: Path):
    """``Gens(UserList, Base)`` inside ``Union`` must stay a sequence kind."""
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            from acmekit.client import Client
            from acmekit.responses import Gens, StreamGens
            """,
            "acmekit/responses.py": """
            from collections import UserList

            class Base:
                pass

            class Item(Base, str):
                pass

            class Gens(UserList, Base):
                @property
                def items(self):
                    return self.data

            class StreamGens:
                def __iter__(self):
                    yield from ()
            """,
            "acmekit/client.py": """
            from typing import Union

            from acmekit.responses import Gens, StreamGens

            class Client:
                def generate(self, prompt, *, tags=None) -> Union[Gens, StreamGens]:
                    return Gens()
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmekit/__init__.py": """
            from acmekit.client import Client
            """,
            "acmekit/base_client.py": """
            class Generation:
                generations: list

            class BaseClient:
                def generate(self, *, prompt) -> Generation:
                    return Generation()
            """,
            "acmekit/client.py": """
            from acmekit.base_client import BaseClient

            class Client(BaseClient):
                pass
            """,
        },
    )
    old_index = _index_tree(old)
    new_index = _index_tree(new)
    assert _class_kinds(old_index).get("acmekit.responses.Gens") == "list"
    assert _return_kinds(old_index).get("acmekit.client.Client.generate") == "list"
    assert _return_kinds(new_index).get("acmekit.client.Client.generate") == "object"
    assert _method_owners(new_index).get("acmekit.client.Client.generate") == (
        "acmekit.base_client.BaseClient.generate"
    )
    shaped = [
        item
        for item in diff_wheels(old, new)
        if item.kind == "response_shape" and item.symbol.endswith("Client.generate")
    ]
    assert shaped, diff_wheels(old, new)


def test_reexported_sequence_base_among_mixins_is_list(tmp_path: Path):
    """Same-wheel sequence ancestry must follow package re-exports."""
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            from acmekit.seq import SeqBase
            from acmekit.client import Client
            from acmekit.responses import Gens, StreamGens
            """,
            "acmekit/seq.py": """
            from collections import UserList

            class SeqBase(UserList):
                pass
            """,
            "acmekit/responses.py": """
            from acmekit import SeqBase

            class Base:
                pass

            class Gens(SeqBase, Base):
                @property
                def items(self):
                    return self.data

            class StreamGens:
                def __iter__(self):
                    yield from ()
            """,
            "acmekit/client.py": """
            from typing import Union

            from acmekit.responses import Gens, StreamGens

            class Client:
                def generate(self, prompt, *, tags=None) -> Union[Gens, StreamGens]:
                    return Gens()
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmekit/__init__.py": """
            from acmekit.base_client import BaseClient
            from acmekit.client import Client
            """,
            "acmekit/base_client.py": """
            class Generation:
                generations: list

            class BaseClient:
                def generate(self, *, prompt) -> Generation:
                    return Generation()
            """,
            "acmekit/client.py": """
            from acmekit import BaseClient

            class Client(BaseClient):
                pass
            """,
        },
    )
    old_kinds = _class_kinds(_index_tree(old))
    assert old_kinds.get("acmekit.responses.Gens") == "list"
    assert (
        _return_kinds(_index_tree(old)).get("acmekit.client.Client.generate") == "list"
    )
    assert (
        _return_kinds(_index_tree(new)).get("acmekit.client.Client.generate")
        == "object"
    )
    assert any(
        item.kind == "response_shape" and item.symbol.endswith("Client.generate")
        for item in diff_wheels(old, new)
    )


def test_multi_base_without_sequence_ancestry_stays_object(tmp_path: Path):
    old = tmp_path / "old"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            from typing import Union

            class Base:
                pass

            class Other:
                pass

            class Alpha(Base, Other):
                pass

            class Beta:
                pass

            class Client:
                def get(self) -> Union[Alpha, Beta]:
                    return Alpha()
            """,
        },
    )
    kinds = _class_kinds(_index_tree(old))
    assert kinds.get("acmekit.Alpha") == ""
    assert _return_kinds(_index_tree(old)).get("acmekit.Client.get") == "object"


def test_single_base_sequence_without_union_still_emits_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            from collections import UserList

            class Rows(UserList):
                pass

            class Client:
                def fetch(self) -> Rows:
                    return Rows()
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmekit/__init__.py": """
            class Result:
                items: list

            class Client:
                def fetch(self) -> Result:
                    return Result()
            """,
        },
    )
    assert _return_kinds(_index_tree(old)).get("acmekit.Client.fetch") == "list"
    assert any(
        item.kind == "response_shape" and item.symbol.endswith("Client.fetch")
        for item in diff_wheels(old, new)
    )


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


def test_getitem_return_type_does_not_emit_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmesdk/__init__.py": """
            class Client:
                def get(self):
                    return {"name": "x"}
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmesdk/__init__.py": """
            class Obj:
                def __init__(self, name):
                    self.name = name

                def __getitem__(self, key):
                    return getattr(self, key)

            class Client:
                def get(self):
                    return Obj("x")
            """,
        },
    )
    changes = diff_wheels(old, new)
    assert not any(
        item.kind == "response_shape" and item.symbol.endswith("Client.get")
        for item in changes
    ), changes


def test_inherited_getitem_return_type_does_not_emit_response_shape(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmesdk/__init__.py": """
            class Client:
                def get(self):
                    return {"name": "x"}
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmesdk/__init__.py": """
            class Base:
                def __getitem__(self, key):
                    return getattr(self, key)

            class Obj(Base):
                def __init__(self, name):
                    self.name = name

            class Client:
                def get(self):
                    return Obj("x")
            """,
        },
    )
    changes = diff_wheels(old, new)
    assert not any(
        item.kind == "response_shape" and item.symbol.endswith("Client.get")
        for item in changes
    ), changes


def test_subscriptable_obj_consumer_has_zero_impacts(tmp_path: Path):
    fixtures = tmp_path / "sub-fixtures"
    wheels = fixtures / "wheels"
    wheels.mkdir(parents=True)
    import zipfile

    def _wheel(path: Path, version: str, body: str) -> None:
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(
                f"acmesdk-{version}.dist-info/METADATA",
                f"Metadata-Version: 2.1\nName: acmesdk\nVersion: {version}\n",
            )
            archive.writestr(
                f"acmesdk-{version}.dist-info/WHEEL",
                "Wheel-Version: 1.0\nGenerator: conduit-fixtures\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            )
            archive.writestr("acmesdk/__init__.py", textwrap.dedent(body).lstrip())

    _wheel(
        wheels / "acmesdk-1.0-py3-none-any.whl",
        "1.0",
        """
        class Client:
            def get(self):
                return {"name": "x"}
        """,
    )
    _wheel(
        wheels / "acmesdk-2.0-py3-none-any.whl",
        "2.0",
        """
        class Obj:
            def __init__(self, name):
                self.name = name

            def __getitem__(self, key):
                return getattr(self, key)

        class Client:
            def get(self):
                return Obj("x")
        """,
    )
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
    root = tmp_path / "app"
    root.mkdir()
    (root / "requirements.txt").write_text("acmesdk==1.0\n", encoding="utf-8")
    (root / "app.py").write_text(
        textwrap.dedent(
            """
            from acmesdk import Client

            def read():
                r = Client().get()
                return r["name"], r.name
            """
        ).lstrip(),
        encoding="utf-8",
    )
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
            str(fixtures),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    shaped = [
        item for item in payload["impacts"] if item.get("kind") == "response_shape"
    ]
    assert shaped == [], payload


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
