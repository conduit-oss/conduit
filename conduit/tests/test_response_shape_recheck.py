"""Real recheck must clear response_shape sites after an attribute-first rewrite.

Made-up ``acmekit`` fixtures only. Round-3/4 guidance rewrites ``rows[0]`` into
``rows.items[0]`` (and similar); the real ``remaining_breaks`` path used to keep
flagging those as container uses because ``.items[0]`` contains ``[``.
"""

from __future__ import annotations

import json
import textwrap
import zipfile
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import ImpactSite, SiteStatus
from conduit.apply.verify import remaining_breaks
from conduit.impact.intersect import _container_response_use
from conduit.impact.model import ApiChange
from conduit.outside_in.model import Chain


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


def _write_wheel(path: Path, version: str, files: dict[str, str]) -> None:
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
        archive.writestr(f"acmekit-{version}.dist-info/top_level.txt", "acmekit\n")
        for name, body in files.items():
            archive.writestr(name, textwrap.dedent(body).lstrip())


def _index(fixtures: Path, versions: tuple[str, str] = ("1.0", "2.0")) -> None:
    from_v, to_v = versions
    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    "acmekit": {
                        "from": from_v,
                        "to": to_v,
                        "wheels": {
                            from_v: f"wheels/acmekit-{from_v}-py3-none-any.whl",
                            to_v: f"wheels/acmekit-{to_v}-py3-none-any.whl",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def _query_fixtures(tmp_path: Path) -> Path:
    fixtures = tmp_path / "query-fixtures"
    wheels = fixtures / "wheels"
    _write_wheel(
        wheels / "acmekit-1.0-py3-none-any.whl",
        "1.0",
        {
            "acmekit/__init__.py": """
            class Query:
                def fetch(self, table):
                    return [{"id": 1}]
            """,
        },
    )
    _write_wheel(
        wheels / "acmekit-2.0-py3-none-any.whl",
        "2.0",
        {
            "acmekit/__init__.py": """
            class Rows:
                def __init__(self, items, table):
                    self.items = items
                    self.table = table

            class Query:
                def fetch(self, table):
                    return Rows([{"id": 1}], table)
            """,
        },
    )
    _index(fixtures)
    return fixtures


def _complete_fixtures(tmp_path: Path) -> Path:
    fixtures = tmp_path / "complete-fixtures"
    wheels = fixtures / "wheels"
    _write_wheel(
        wheels / "acmekit-1.0-py3-none-any.whl",
        "1.0",
        {
            "acmekit/__init__.py": """
            class Client:
                def complete(self, prompt):
                    return [{"text": "x"}]
            """,
        },
    )
    _write_wheel(
        wheels / "acmekit-2.0-py3-none-any.whl",
        "2.0",
        {
            "acmekit/__init__.py": """
            class Generation:
                def __init__(self, text):
                    self.text = text

            class Completion:
                def __init__(self, generations):
                    self.generations = generations

            class Client:
                def complete(self, prompt):
                    return Completion([Generation("x")])
            """,
        },
    )
    _index(fixtures)
    return fixtures


def _list_fixtures(tmp_path: Path) -> Path:
    fixtures = tmp_path / "list-fixtures"
    wheels = fixtures / "wheels"
    _write_wheel(
        wheels / "acmekit-1.0-py3-none-any.whl",
        "1.0",
        {
            "acmekit/__init__.py": """
            class Client:
                def list(self):
                    return {"data": [{"id": 1}], "total": 1}
            """,
        },
    )
    _write_wheel(
        wheels / "acmekit-2.0-py3-none-any.whl",
        "2.0",
        {
            "acmekit/__init__.py": """
            class Page:
                def __init__(self, data, total):
                    self.data = data
                    self.total = total

            class Client:
                def list(self):
                    return Page([{"id": 1}], 1)
            """,
        },
    )
    _index(fixtures)
    return fixtures


def _norm(source: str) -> str:
    return textwrap.dedent(source).lstrip()


def _repo(tmp_path: Path, name: str, source: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "app.py").write_text(_norm(source), encoding="utf-8")
    (root / "requirements.txt").write_text("acmekit==1.0\n", encoding="utf-8")
    return root


def _site(
    *,
    line: int,
    expr: str,
    change: str,
    symbol: str,
    old: str,
    new: str = "object",
) -> ImpactSite:
    return ImpactSite(
        path="app.py",
        line=line,
        expr=expr,
        dependency="acmekit",
        from_version="1.0",
        to_version="2.0",
        change=change,
        confidence="medium",
        source="wheel",
        kind="response_shape",
        symbol=symbol,
        old_signature=old,
        new_signature=new,
    )


def _response_shape_texts(found: list[tuple[str, str]]) -> list[str]:
    return [text for text, _symbol in found if "return changed from" in text]


# --- fixture 1: Query.fetch list → object with .items / .table ---


_QUERY_ORIGINAL = _norm(
    """
    from acmekit import Query

    def load():
        rows = Query().fetch("t")
        return rows[0]
    """
)

_QUERY_FIXED = _norm(
    """
    from acmekit import Query

    def load():
        rows = Query().fetch("t")
        return rows.items[0]
    """
)

_QUERY_WRONG = _norm(
    """
    from acmekit import Query

    def load():
        rows = Query().fetch("t")
        return rows.rows[0]
    """
)

_QUERY_CHANGE = (
    "Query.fetch return changed from a sequence to a typed object "
    "(attributes: items, table)"
)


def test_query_original_still_flags_index(tmp_path: Path):
    fixtures = _query_fixtures(tmp_path)
    root = _repo(tmp_path, "query-app", _QUERY_ORIGINAL)
    site = _site(
        line=5,
        expr="rows[0]",
        change=_QUERY_CHANGE,
        symbol="acmekit.Query.fetch",
        old="list",
    )
    found = remaining_breaks(
        root, site, _QUERY_ORIGINAL, span=(3, 5), fixtures=fixtures, allow_network=False
    )
    assert _response_shape_texts(found), found


def test_query_correct_rewrite_clears(tmp_path: Path):
    fixtures = _query_fixtures(tmp_path)
    root = _repo(tmp_path, "query-app", _QUERY_ORIGINAL)
    site = _site(
        line=5,
        expr="rows[0]",
        change=_QUERY_CHANGE,
        symbol="acmekit.Query.fetch",
        old="list",
    )
    found = remaining_breaks(
        root, site, _QUERY_FIXED, span=(3, 5), fixtures=fixtures, allow_network=False
    )
    assert found == [], found


def test_query_wrong_attr_still_breaks(tmp_path: Path):
    fixtures = _query_fixtures(tmp_path)
    root = _repo(tmp_path, "query-app", _QUERY_ORIGINAL)
    site = _site(
        line=5,
        expr="rows[0]",
        change=_QUERY_CHANGE,
        symbol="acmekit.Query.fetch",
        old="list",
    )
    found = remaining_breaks(
        root, site, _QUERY_WRONG, span=(3, 5), fixtures=fixtures, allow_network=False
    )
    assert found, found


# --- fixture 2: Client.complete list → object with .generations ---


_COMPLETE_ORIGINAL = _norm(
    """
    from acmekit import Client

    def read(prompt):
        r = Client().complete(prompt)
        return r[0]["text"]
    """
)

_COMPLETE_FIXED = _norm(
    """
    from acmekit import Client

    def read(prompt):
        r = Client().complete(prompt)
        return r.generations[0].text
    """
)

_COMPLETE_WRONG = _norm(
    """
    from acmekit import Client

    def read(prompt):
        r = Client().complete(prompt)
        return r.choices[0].text
    """
)

_COMPLETE_CHANGE = (
    "Client.complete return changed from a sequence to a typed object "
    "(attributes: generations)"
)


def test_complete_original_still_flags_index(tmp_path: Path):
    fixtures = _complete_fixtures(tmp_path)
    root = _repo(tmp_path, "complete-app", _COMPLETE_ORIGINAL)
    site = _site(
        line=5,
        expr='r[0]["text"]',
        change=_COMPLETE_CHANGE,
        symbol="acmekit.Client.complete",
        old="list",
    )
    found = remaining_breaks(
        root,
        site,
        _COMPLETE_ORIGINAL,
        span=(3, 5),
        fixtures=fixtures,
        allow_network=False,
    )
    assert _response_shape_texts(found), found


def test_complete_correct_rewrite_clears(tmp_path: Path):
    fixtures = _complete_fixtures(tmp_path)
    root = _repo(tmp_path, "complete-app", _COMPLETE_ORIGINAL)
    site = _site(
        line=5,
        expr='r[0]["text"]',
        change=_COMPLETE_CHANGE,
        symbol="acmekit.Client.complete",
        old="list",
    )
    found = remaining_breaks(
        root, site, _COMPLETE_FIXED, span=(3, 5), fixtures=fixtures, allow_network=False
    )
    assert found == [], found


def test_complete_wrong_attr_still_breaks(tmp_path: Path):
    fixtures = _complete_fixtures(tmp_path)
    root = _repo(tmp_path, "complete-app", _COMPLETE_ORIGINAL)
    site = _site(
        line=5,
        expr='r[0]["text"]',
        change=_COMPLETE_CHANGE,
        symbol="acmekit.Client.complete",
        old="list",
    )
    found = remaining_breaks(
        root, site, _COMPLETE_WRONG, span=(3, 5), fixtures=fixtures, allow_network=False
    )
    assert found, found


# --- fixture 3: Client.list dict → object with .data / .total ---


_LIST_ORIGINAL = _norm(
    """
    from acmekit import Client

    def first():
        page = Client().list()
        rows = page["data"]
        return page["data"][0]
    """
)

_LIST_FIXED = _norm(
    """
    from acmekit import Client

    def first():
        page = Client().list()
        rows = page.data
        return page.data[0]
    """
)

_LIST_WRONG = _norm(
    """
    from acmekit import Client

    def first():
        page = Client().list()
        rows = page.results
        return page.results[0]
    """
)

_LIST_CHANGE = (
    "Client.list return changed from a dict-like object to a typed object "
    "(attributes: data, total)"
)


def test_list_original_still_flags_key(tmp_path: Path):
    fixtures = _list_fixtures(tmp_path)
    root = _repo(tmp_path, "list-app", _LIST_ORIGINAL)
    site = _site(
        line=5,
        expr='page["data"]',
        change=_LIST_CHANGE,
        symbol="acmekit.Client.list",
        old="dict",
    )
    found = remaining_breaks(
        root, site, _LIST_ORIGINAL, span=(3, 6), fixtures=fixtures, allow_network=False
    )
    assert _response_shape_texts(found), found


def test_list_correct_rewrite_clears(tmp_path: Path):
    fixtures = _list_fixtures(tmp_path)
    root = _repo(tmp_path, "list-app", _LIST_ORIGINAL)
    site = _site(
        line=5,
        expr='page["data"]',
        change=_LIST_CHANGE,
        symbol="acmekit.Client.list",
        old="dict",
    )
    found = remaining_breaks(
        root, site, _LIST_FIXED, span=(3, 6), fixtures=fixtures, allow_network=False
    )
    assert found == [], found


def test_list_wrong_attr_still_breaks(tmp_path: Path):
    fixtures = _list_fixtures(tmp_path)
    root = _repo(tmp_path, "list-app", _LIST_ORIGINAL)
    site = _site(
        line=5,
        expr='page["data"]',
        change=_LIST_CHANGE,
        symbol="acmekit.Client.list",
        old="dict",
    )
    found = remaining_breaks(
        root, site, _LIST_WRONG, span=(3, 6), fixtures=fixtures, allow_network=False
    )
    assert found, found


# --- plain object without __getitem__: key access breaks; attr rewrite clears ---


def _write_acmesdk_wheel(path: Path, version: str, files: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"acmesdk-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: acmesdk\nVersion: {version}\n",
        )
        archive.writestr(
            f"acmesdk-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: conduit-fixtures\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"acmesdk-{version}.dist-info/top_level.txt", "acmesdk\n")
        for name, body in files.items():
            archive.writestr(name, textwrap.dedent(body).lstrip())


def _plain_obj_fixtures(tmp_path: Path) -> Path:
    fixtures = tmp_path / "plain-obj-fixtures"
    wheels = fixtures / "wheels"
    _write_acmesdk_wheel(
        wheels / "acmesdk-1.0-py3-none-any.whl",
        "1.0",
        {
            "acmesdk/__init__.py": """
            class Client:
                def get(self):
                    return {"name": "x"}
            """,
        },
    )
    _write_acmesdk_wheel(
        wheels / "acmesdk-2.0-py3-none-any.whl",
        "2.0",
        {
            "acmesdk/__init__.py": """
            class Obj:
                def __init__(self, name):
                    self.name = name

            class Client:
                def get(self):
                    return Obj("x")
            """,
        },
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
    return fixtures


_PLAIN_ORIGINAL = _norm(
    """
    from acmesdk import Client

    def read():
        r = Client().get()
        return r["name"]
    """
)

_PLAIN_FIXED = _norm(
    """
    from acmesdk import Client

    def read():
        r = Client().get()
        return r.name
    """
)

_PLAIN_CHANGE = (
    "Client.get return changed from a dict-like object to a typed object "
    "(attributes: name)"
)


def test_plain_obj_key_access_still_flags(tmp_path: Path):
    fixtures = _plain_obj_fixtures(tmp_path)
    root = tmp_path / "plain-app"
    root.mkdir()
    (root / "app.py").write_text(_PLAIN_ORIGINAL, encoding="utf-8")
    (root / "requirements.txt").write_text("acmesdk==1.0\n", encoding="utf-8")
    site = ImpactSite(
        path="app.py",
        line=5,
        expr='r["name"]',
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        change=_PLAIN_CHANGE,
        confidence="medium",
        source="wheel",
        kind="response_shape",
        symbol="acmesdk.Client.get",
        old_signature="dict",
        new_signature="object",
    )
    found = remaining_breaks(
        root, site, _PLAIN_ORIGINAL, span=(3, 5), fixtures=fixtures, allow_network=False
    )
    assert _response_shape_texts(found), found


def test_plain_obj_attr_rewrite_clears_recheck(tmp_path: Path):
    fixtures = _plain_obj_fixtures(tmp_path)
    root = tmp_path / "plain-app-fixed"
    root.mkdir()
    (root / "app.py").write_text(_PLAIN_ORIGINAL, encoding="utf-8")
    (root / "requirements.txt").write_text("acmesdk==1.0\n", encoding="utf-8")
    site = ImpactSite(
        path="app.py",
        line=5,
        expr='r["name"]',
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        change=_PLAIN_CHANGE,
        confidence="medium",
        source="wheel",
        kind="response_shape",
        symbol="acmesdk.Client.get",
        old_signature="dict",
        new_signature="object",
    )
    found = remaining_breaks(
        root, site, _PLAIN_FIXED, span=(3, 5), fixtures=fixtures, allow_network=False
    )
    assert found == [], found


# --- empty attributes policy + bracket-first still flagged ---


def _chain(fields: tuple[str, ...]) -> Chain:
    return Chain(
        service="",
        package="acmekit",
        call_rel="app.py",
        call_lineno=1,
        call_symbol="Query.fetch",
        call_expr="Query.fetch",
        hops=(),
        sdk_method="acmekit.Query.fetch",
        kind="python_response",
        params=(),
        site_keywords=(),
        response_fields=fields,
        confidence="high",
        via_wrapper=False,
    )


def _shape(old: str, attributes: tuple[str, ...] = ()) -> ApiChange:
    return ApiChange(
        kind="response_shape",
        symbol="acmekit.Query.fetch",
        old=old,
        new="object",
        detail="Query.fetch return changed",
        confidence="medium",
        source="wheel",
        attributes=attributes,
    )


def test_bracket_first_still_flagged_with_known_attrs():
    assert _container_response_use(_chain(("[0]",)), _shape("list", ("items", "table")))
    assert _container_response_use(
        _chain(('["data"]',)), _shape("dict", ("data", "total"))
    )


def test_bracket_not_flagged_when_new_type_is_subscriptable():
    change = ApiChange(
        kind="response_shape",
        symbol="acmesdk.Client.get",
        old="dict",
        new="object",
        detail="Client.get return changed",
        confidence="medium",
        source="wheel",
        attributes=("name",),
        subscriptable=True,
    )
    assert not _container_response_use(_chain(('["name"]',)), change)
    assert not _container_response_use(_chain((".name",)), change)


def test_known_good_attr_first_is_not_container_use():
    assert not _container_response_use(
        _chain((".items[0]",)), _shape("list", ("items", "table"))
    )
    assert not _container_response_use(
        _chain((".data", ".data[0]")), _shape("dict", ("data", "total"))
    )


def test_known_bad_attr_first_is_still_container_use():
    assert _container_response_use(
        _chain((".rows[0]",)), _shape("list", ("items", "table"))
    )
    assert _container_response_use(
        _chain((".results",)), _shape("dict", ("data", "total"))
    )


def test_empty_attrs_list_old_attr_first_clears():
    assert not _container_response_use(_chain((".items[0]",)), _shape("list", ()))


def test_empty_attrs_dict_old_attr_first_still_flags():
    assert _container_response_use(_chain((".data",)), _shape("dict", ()))


# --- end-to-end apply with real recheck ---


def test_apply_accepts_query_items_rewrite_on_first_attempt(tmp_path: Path):
    fixtures = _query_fixtures(tmp_path)
    root = _repo(tmp_path, "apply-query", _QUERY_ORIGINAL)
    payload = {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": _QUERY_CHANGE,
                "confidence": "medium",
                "source": "wheel",
                "kind": "response_shape",
                "symbol": "acmekit.Query.fetch",
                "old": "list",
                "new": "object",
                "sites": [
                    {
                        "path": "app.py",
                        "line": 5,
                        "expr": "rows[0]",
                        "confidence": "high",
                    },
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    fixed = _norm(
        """
        def load():
            rows = Query().fetch("t")
            return rows.items[0]
        """
    )
    client = FakeModelClient(
        responses=[
            json.dumps({"function_source": fixed, "new_imports": []}),
            "index items",
        ]
    )
    before = (root / "app.py").read_text(encoding="utf-8")
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=_settings(),
            write=True,
            client=client,
            recheck_impact=True,
            fixtures=fixtures,
        ),
    )
    (result,) = report.results
    assert result.attempts == 1, (result.attempts, result.status, result.error)
    assert result.status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (result.status, result.error)
    assert result.status != SiteStatus.NEEDS_HUMAN
    after = (root / "app.py").read_text(encoding="utf-8")
    assert after != before
    assert "rows.items[0]" in after
    assert "rows[0]" not in after.replace("rows.items[0]", "")
