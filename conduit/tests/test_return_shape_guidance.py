"""Return-shape guidance must reach the rewrite (removed + surviving callables).

Made-up ``acmekit`` fixtures only. Part 1: removed callable whose candidate
returns a typed object — impact carries a return_shape note and apply uses it.
Part 2: surviving method with response_shape — detail/feedback name attributes.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.impact.api import diff_wheels
from conduit.impact.model import Impact, SiteHit
from conduit.impact.run import _with_candidates


def _write_pkg(root: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def _gizmo_pair(tmp_path: Path) -> tuple[Path, Path]:
    old, new = tmp_path / "old", tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            class Gizmo:
                @classmethod
                def build(cls, *, size, label=None):
                    return [{"text": size}]
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmekit/__init__.py": """
            class Item:
                def __init__(self, body):
                    self.body = body

            class Built:
                def __init__(self, items):
                    self.items = items

            class Gizmos:
                def build(self, *, dimensions, label=None):
                    return Built([Item(dimensions)])

            class Client:
                def __init__(self):
                    self.gizmos = Gizmos()
            """,
        },
    )
    return old, new


def _query_pair(tmp_path: Path) -> tuple[Path, Path]:
    old, new = tmp_path / "old", tmp_path / "new"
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
            class Query:
                @classmethod
                def fetch(cls, table, *, select=None):
                    return type("Rows", (), {"items": [{"row": 1}], "table": table})()
            """,
        },
    )
    return old, new


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


def test_removed_callable_attaches_return_shape_note(tmp_path: Path):
    old, new = _gizmo_pair(tmp_path)
    changes = diff_wheels(old, new)
    impacts = [
        Impact(
            dependency="acmekit",
            from_version="1.0",
            to_version="2.0",
            change="Gizmo.build removed",
            confidence="high",
            source="wheel",
            sites=(SiteHit("app.py", 4, "Gizmo.build", "high"),),
            kind="removed",
            symbol="acmekit.Gizmo.build",
            old="acmekit.Gizmo.build",
            new="",
        )
    ]
    out = _with_candidates(
        impacts,
        getattr(changes, "added_signatures", {}) or {},
        added_params=getattr(changes, "added_params", {}) or {},
        before_params=getattr(changes, "before_params", {}) or {},
        old_return_kinds=getattr(changes, "old_return_kinds", {}) or {},
        new_return_kinds=getattr(changes, "new_return_kinds", {}) or {},
        return_attrs=getattr(changes, "return_attrs", {}) or {},
    )
    note = out[0].return_shape
    assert note.get("old_kind") == "list", note
    assert note.get("new_kind") == "object", note
    assert "items" in (note.get("attributes") or []), note
    assert out[0].candidates
    assert out[0].candidates[0].get("return_shape", {}).get("attributes")


def test_removed_callable_fake_model_uses_return_shape(tmp_path: Path, monkeypatch):
    import conduit.apply.engine as engine

    monkeypatch.setattr(engine, "remaining_breaks", lambda *a, **k: [])
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            from acmekit import Gizmo

            def first(size):
                result = Gizmo.build(size=size)
                return result[0]["text"]
            """
        ),
        encoding="utf-8",
    )
    payload = {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "Gizmo.build removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.Gizmo.build",
                "old": "Gizmo.build(cls, *, size, label=None)",
                "new": "Client().gizmos.build(self, *, dimensions, label=None)",
                "return_shape": {
                    "old_kind": "list",
                    "new_kind": "object",
                    "attributes": ["items"],
                },
                "candidates": [
                    {
                        "symbol": "acmekit.Client().gizmos.build",
                        "signature": "acmekit.Client().gizmos.build(*, dimensions, label)",
                        "return_shape": {
                            "old_kind": "list",
                            "new_kind": "object",
                            "attributes": ["items"],
                        },
                    }
                ],
                "sites": [
                    {"path": "mod.py", "line": 4, "expr": "Gizmo.build", "confidence": "high"},
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    sites = sites_from_payload(payload)
    fixed = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size)
            return result.items[0].body
        """
    )
    client = FakeModelClient(
        responses=[
            json.dumps({"function_source": fixed, "new_imports": ["from acmekit import Client"]}),
            "uses items attribute",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(root=root, settings=_settings(), write=True, client=client, recheck_impact=True),
    )
    (result,) = report.results
    assert result.status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (result.status, result.error)
    text = (root / "mod.py").read_text(encoding="utf-8")
    assert "result.items[0].body" in text
    assert 'result[0]["text"]' not in text
    prompt = client.calls[0]["turns"][0].content
    assert "items" in prompt
    assert "return_shape" in client.calls[0]["turns"][-1].content


def test_response_shape_detail_lists_attributes(tmp_path: Path):
    old, new = _query_pair(tmp_path)
    changes = diff_wheels(old, new)
    shaped = [
        item
        for item in changes
        if item.kind == "response_shape" and item.symbol.endswith("Query.fetch")
    ]
    assert shaped, changes
    detail = shaped[0].detail
    assert "items" in detail, detail
    assert "table" in detail, detail


def test_response_shape_fake_model_accepted_with_items(tmp_path: Path, monkeypatch):
    import conduit.apply.engine as engine

    monkeypatch.setattr(engine, "remaining_breaks", lambda *a, **k: [])
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            from acmekit import Query

            def load(table):
                rows = Query.fetch(table)
                return rows[0]
            """
        ),
        encoding="utf-8",
    )
    payload = {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": (
                    "Query.fetch return changed from a sequence to a typed object "
                    "(attributes: items, table)"
                ),
                "confidence": "medium",
                "source": "wheel",
                "kind": "response_shape",
                "symbol": "acmekit.Query.fetch",
                "old": "list",
                "new": "object",
                "sites": [
                    {"path": "mod.py", "line": 5, "expr": "rows[0]", "confidence": "high"},
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    sites = sites_from_payload(payload)
    fixed = textwrap.dedent(
        """\
        def load(table):
            rows = Query.fetch(table)
            return rows.items[0]
        """
    )
    client = FakeModelClient(
        responses=[
            json.dumps({"function_source": fixed, "new_imports": []}),
            "index items",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(root=root, settings=_settings(), write=True, client=client, recheck_impact=True),
    )
    (result,) = report.results
    assert result.attempts == 1, (result.attempts, result.error, result.status)
    assert result.status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (result.status, result.error)
    assert "rows.items[0]" in (root / "mod.py").read_text(encoding="utf-8")
    prompt = client.calls[0]["turns"][-1].content
    assert "items" in prompt


def test_response_shape_retry_feedback_names_items():
    from conduit.apply.models import ContextPack, ImpactSite
    from conduit.apply.engine import _with_return_shape_hint

    site = ImpactSite(
        path="mod.py",
        line=5,
        expr="rows[0]",
        dependency="acmekit",
        from_version="1.0",
        to_version="2.0",
        change="Query.fetch return changed from a sequence to a typed object",
        confidence="medium",
        source="wheel",
        kind="response_shape",
        symbol="acmekit.Query.fetch",
        old_signature="list",
        new_signature="object",
        return_shape={"old_kind": "list", "new_kind": "object", "attributes": ["items", "table"]},
    )
    pack = ContextPack(
        site=site,
        file_path="mod.py",
        imports="from acmekit import Query",
        function_name="load",
        function_source="def load(table):\n    rows = Query.fetch(table)\n    return rows[0]\n",
        function_start_line=3,
        function_end_line=5,
        full_source="",
        release_diff={"return_shape": site.return_shape, "kind": "response_shape"},
        new_signature="object",
        new_docstring="",
    )
    message = (
        "rewrite still breaks against the new release: "
        "mod.py:5 rows[0]: Query.fetch return changed from a sequence to a typed object"
    )
    out = _with_return_shape_hint(message, pack)
    assert "items" in out, out


def test_unchanged_return_emits_no_return_shape_note(tmp_path: Path):
    old, new = tmp_path / "old", tmp_path / "new"
    body = """
    class Client:
        def get(self):
            return {"a": 1}
    """
    _write_pkg(old, {"acmekit/__init__.py": body})
    _write_pkg(new, {"acmekit/__init__.py": body})
    changes = diff_wheels(old, new)
    assert not any(item.kind == "response_shape" for item in changes), changes
    impacts = [
        Impact(
            dependency="acmekit",
            from_version="1.0",
            to_version="2.0",
            change="nothing",
            confidence="high",
            source="wheel",
            sites=(SiteHit("app.py", 1, "Client.get", "high"),),
            kind="removed",
            symbol="acmekit.Client.get",
            old="acmekit.Client.get",
            new="",
        )
    ]
    out = _with_candidates(
        impacts,
        getattr(changes, "added_signatures", {}) or {},
        old_return_kinds=getattr(changes, "old_return_kinds", {}) or {},
        new_return_kinds=getattr(changes, "new_return_kinds", {}) or {},
        return_attrs=getattr(changes, "return_attrs", {}) or {},
    )
    assert not out[0].return_shape, out[0].return_shape
