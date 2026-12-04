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


def _nested_gizmo_pair(tmp_path: Path) -> tuple[Path, Path]:
    old, new = tmp_path / "old", tmp_path / "new"
    _write_pkg(
        old,
        {
            "acmekit/__init__.py": """
            class Gizmo:
                @classmethod
                def build(cls, *, size):
                    return [{"text": "echo"}]
            """,
        },
    )
    _write_pkg(
        new,
        {
            "acmekit/__init__.py": """
            class Message:
                def __init__(self, content):
                    self.content = content

            class Choice:
                def __init__(self, message):
                    self.message = message

            class Built:
                def __init__(self, choices):
                    self.choices = choices

            class Layout:
                EXISTING = "ok"

                def __init__(self, kind="plain"):
                    self.kind = kind

            class Gizmos:
                def build(self, *, dimensions, layout=None):
                    return Built([Choice(Message(dimensions))])

            class Client:
                def __init__(self):
                    self.gizmos = Gizmos()
            """,
        },
    )
    return old, new


def _nested_return_shape_payload(attributes: list[str]) -> dict:
    return {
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
                "old": "Gizmo.build(cls, *, size)",
                "new": "Client().gizmos.build(self, *, dimensions, layout=None)",
                "return_shape": {
                    "old_kind": "list",
                    "new_kind": "object",
                    "attributes": list(attributes),
                },
                "candidates": [
                    {
                        "symbol": "acmekit.Client().gizmos.build",
                        "signature": "acmekit.Client().gizmos.build(*, dimensions, layout)",
                        "return_shape": {
                            "old_kind": "list",
                            "new_kind": "object",
                            "attributes": list(attributes),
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


def test_nested_return_shape_note_includes_element_path(tmp_path: Path):
    old, new = _nested_gizmo_pair(tmp_path)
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
    attrs = note.get("attributes") or []
    assert "choices" in attrs, note
    assert "choices[0].message.content" in attrs, note
    assert out[0].candidates[0].get("return_shape", {}).get("attributes")
    assert "choices[0].message.content" in (
        out[0].candidates[0].get("return_shape", {}).get("attributes") or []
    )


def test_nested_return_shape_fake_model_accepted(tmp_path: Path, monkeypatch):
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
    attrs = ["choices", "choices[0].message.content"]
    sites = sites_from_payload(_nested_return_shape_payload(attrs))
    fixed = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size)
            return result.choices[0].message.content
        """
    )
    client = FakeModelClient(
        responses=[
            json.dumps({"function_source": fixed, "new_imports": ["from acmekit import Client"]}),
            "uses nested path",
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
    assert "result.choices[0].message.content" in text
    assert 'result[0]["text"]' not in text
    prompt = client.calls[0]["turns"][0].content
    assert "choices[0].message.content" in prompt


def test_nested_return_shape_incomplete_rewrite_rejected(tmp_path: Path, monkeypatch):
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
    attrs = ["choices", "choices[0].message.content"]
    sites = sites_from_payload(_nested_return_shape_payload(attrs))
    bad = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size)
            return result.choices[0].text
        """
    )
    good = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size)
            return result.choices[0].message.content
        """
    )
    client = FakeModelClient(
        responses=[
            json.dumps({"function_source": bad, "new_imports": ["from acmekit import Client"]}),
            json.dumps({"function_source": good, "new_imports": ["from acmekit import Client"]}),
            "fixed nested path",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(root=root, settings=_settings(), write=True, client=client, recheck_impact=True),
    )
    (result,) = report.results
    assert result.attempts == 2, (result.attempts, result.error, result.status)
    assert result.status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (result.status, result.error)
    feedback = client.calls[1]["turns"][-1].content
    assert "choices[0].message.content" in feedback, feedback
    assert "result.choices[0].message.content" in (root / "mod.py").read_text(encoding="utf-8")


def _layout_pack(*, call_kwargs: list[str], source: str):
    from conduit.apply.models import ContextPack, ImpactSite

    site = ImpactSite(
        path="mod.py",
        line=2,
        expr="Gizmo.build",
        dependency="acmekit",
        from_version="1.0",
        to_version="2.0",
        change="Gizmo.build removed",
        confidence="high",
        source="wheel",
        kind="removed",
        symbol="acmekit.Gizmo.build",
        old_signature="Gizmo.build(cls, *, size)",
        new_signature="Client().gizmos.build(self, *, dimensions, layout=None)",
        return_shape={
            "old_kind": "list",
            "new_kind": "object",
            "attributes": ["choices", "choices[0].message.content"],
        },
    )
    return ContextPack(
        site=site,
        file_path="mod.py",
        imports="from acmekit import Gizmo",
        function_name="first",
        function_source=source,
        function_start_line=1,
        function_end_line=3,
        full_source=source,
        release_diff={
            "return_shape": site.return_shape,
            "kind": "removed",
            "call_kwargs": list(call_kwargs),
        },
        new_signature=site.new_signature,
        new_docstring="",
    )


def _install_layout_sdk(tmp_path: Path, monkeypatch) -> None:
    import sys

    sdk = tmp_path / "site"
    _write_pkg(
        sdk,
        {
            "acmekit/__init__.py": """
            class Layout:
                EXISTING = "ok"
                def __init__(self, kind="plain"):
                    self.kind = kind
            """,
        },
    )
    for key in list(sys.modules):
        if key == "acmekit" or key.startswith("acmekit."):
            sys.modules.pop(key, None)
    monkeypatch.syspath_prepend(str(sdk))


def test_drop_invented_layout_plain_attr(tmp_path: Path, monkeypatch):
    from conduit.apply.engine import _drop_fresh_literal_kwargs

    _install_layout_sdk(tmp_path, monkeypatch)
    source = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size, layout=Layout.plain)
            return result.choices[0].message.content
        """
    )
    pack = _layout_pack(call_kwargs=[], source=source)
    out = _drop_fresh_literal_kwargs(pack, source, (1, 3))
    assert "layout=" not in out, out
    assert "dimensions=size" in out


def test_drop_invented_layout_PLAIN_attr(tmp_path: Path, monkeypatch):
    from conduit.apply.engine import _drop_fresh_literal_kwargs

    _install_layout_sdk(tmp_path, monkeypatch)
    source = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size, layout=Layout.PLAIN)
            return result.choices[0].message.content
        """
    )
    pack = _layout_pack(call_kwargs=[], source=source)
    out = _drop_fresh_literal_kwargs(pack, source, (1, 3))
    assert "layout=" not in out, out


def test_keep_existing_layout_class_attr(tmp_path: Path, monkeypatch):
    from conduit.apply.engine import _drop_fresh_literal_kwargs

    _install_layout_sdk(tmp_path, monkeypatch)
    source = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size, layout=Layout.EXISTING)
            return result.choices[0].message.content
        """
    )
    pack = _layout_pack(call_kwargs=[], source=source)
    out = _drop_fresh_literal_kwargs(pack, source, (1, 3))
    assert "layout=Layout.EXISTING" in out, out


def test_keep_caller_supplied_layout_value():
    from conduit.apply.engine import _drop_fresh_literal_kwargs

    source = textwrap.dedent(
        """\
        def first(size, layout):
            result = Client().gizmos.build(dimensions=size, layout=layout)
            return result.choices[0].message.content
        """
    )
    pack = _layout_pack(call_kwargs=["size", "layout"], source=source)
    out = _drop_fresh_literal_kwargs(pack, source, (1, 3))
    assert "layout=layout" in out, out


def test_drop_fresh_constant_kwarg_still():
    from conduit.apply.engine import _drop_fresh_literal_kwargs

    source = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size, layout="plain")
            return result.choices[0].message.content
        """
    )
    pack = _layout_pack(call_kwargs=[], source=source)
    out = _drop_fresh_literal_kwargs(pack, source, (1, 3))
    assert "layout=" not in out, out
    assert "dimensions=size" in out
