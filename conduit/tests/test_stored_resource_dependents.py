"""Stored removed resource classes must keep methods dependents still call.

Made-up ``acmekit`` fixtures only. When ``values["client"] = acmekit.Chat`` is
rewritten, a bare ``Client`` lacks ``create`` that ``base._generate`` still
calls; the apply context lists that method and rejects the bare store until
the rewrite keeps ``client.chat.completions`` (embeddings twin: ``embeddings``).
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.context import (
    assignment_storage_keys,
    build_context_pack,
    dependent_methods_on_stored,
)
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply.prompts import propose_messages


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def _chat_candidates() -> list[dict]:
    return [
        {"symbol": "acmekit.Client", "signature": "acmekit.Client()", "score": 0.95},
        {
            "symbol": "acmekit.Client().chat.completions.create",
            "signature": "acmekit.Client().chat.completions.create(*, messages, model)",
            "score": 0.9,
        },
        {
            "symbol": "acmekit.Client().embeddings.create",
            "signature": "acmekit.Client().embeddings.create(*, input, model)",
            "score": 0.8,
        },
    ]


def _embed_candidates() -> list[dict]:
    return [
        {"symbol": "acmekit.Client", "signature": "acmekit.Client()", "score": 0.95},
        {
            "symbol": "acmekit.Client().embeddings.create",
            "signature": "acmekit.Client().embeddings.create(*, input, model)",
            "score": 0.9,
        },
        {
            "symbol": "acmekit.Client().chat.completions.create",
            "signature": "acmekit.Client().chat.completions.create(*, messages, model)",
            "score": 0.8,
        },
    ]


def _payload(
    *,
    path: str,
    line: int,
    symbol: str,
    expr: str,
    change: str,
    candidates: list[dict],
) -> dict:
    return {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": change,
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": symbol,
                "old": symbol,
                "new": "",
                "candidates": candidates,
                "sites": [
                    {
                        "path": path,
                        "line": line,
                        "expr": expr,
                        "confidence": "high",
                    }
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }


def _chat_app(root: Path) -> None:
    _write(
        root,
        {
            "pkg/models/base.py": """
            from typing import Any

            class Model:
                client: Any

                def __init__(self, **values):
                    self.client = values.get("client")

                def _generate(self, **kwargs):
                    return self.client.create(**kwargs)
            """,
            "pkg/models/chat.py": """
            import acmekit
            from pkg.models.base import Model

            def _set_client(values):
                client = values.get("client")
                try:
                    values["client"] = acmekit.Chat
                except AttributeError:
                    raise ValueError("acmekit.Chat was removed")
                return values

            class Chat(Model):
                def __init__(self, **values):
                    values = _set_client(dict(values))
                    super().__init__(**values)
            """,
            "pkg/models/__init__.py": "",
            "pkg/__init__.py": "",
            "tests/test_chat.py": """
            from pkg.models.chat import Chat

            class _Completions:
                def create(self, *, messages, model):
                    return {"messages": messages, "model": model}

            class _Chat:
                def __init__(self):
                    self.completions = _Completions()

            class Client:
                def __init__(self):
                    self.chat = _Chat()

            def test_generate_uses_stored_create():
                out = Chat(client=Client())._generate(
                    messages=[{"role": "user", "content": "hi"}], model="m"
                )
                assert out["model"] == "m"
            """,
            "requirements.txt": "acmekit==1.0.0\n",
        },
    )


def _embed_app(root: Path) -> None:
    _write(
        root,
        {
            "pkg/models/base.py": """
            from typing import Any

            class Model:
                client: Any

                def __init__(self, **values):
                    self.client = values.get("client")

                def _generate(self, **kwargs):
                    return self.client.create(**kwargs)
            """,
            "pkg/models/embed.py": """
            import acmekit
            from pkg.models.base import Model

            def _set_client(values):
                client = values.get("client")
                try:
                    values["client"] = acmekit.Embed
                except AttributeError:
                    raise ValueError("acmekit.Embed was removed")
                return values

            class Embed(Model):
                def __init__(self, **values):
                    values = _set_client(dict(values))
                    super().__init__(**values)
            """,
            "pkg/models/__init__.py": "",
            "pkg/__init__.py": "",
            "tests/test_embed.py": """
            from pkg.models.embed import Embed

            class _Embeddings:
                def create(self, *, input, model):
                    return {"input": input, "model": model}

            class Client:
                def __init__(self):
                    self.embeddings = _Embeddings()

            def test_generate_uses_stored_create():
                out = Embed(client=Client())._generate(input="hi", model="m")
                assert out["model"] == "m"
            """,
            "requirements.txt": "acmekit==1.0.0\n",
        },
    )


def test_context_lists_dependent_create_on_stored_client(tmp_path: Path):
    root = tmp_path / "app"
    _chat_app(root)
    site = sites_from_payload(
        _payload(
            path="pkg/models/chat.py",
            line=7,
            symbol="acmekit.Chat",
            expr="acmekit.Chat",
            change="acmekit.Chat removed; use Client().chat.completions.create",
            candidates=_chat_candidates(),
        )
    )[0]
    assert assignment_storage_keys(
        (root / "pkg/models/chat.py").read_text(encoding="utf-8"), 7
    ) == ["client"]
    assert dependent_methods_on_stored(root, {"client"}) == ["create"]
    pack = build_context_pack(root, site)
    assert pack.release_diff.get("dependent_methods") == ["create"]
    owners = pack.release_diff.get("dependent_method_owners") or []
    assert any(
        row.get("method") == "create"
        and "chat.completions" in str(row.get("owner") or "")
        for row in owners
    ), owners
    # Prefer the candidate whose leaf is the dependent method.
    assert pack.candidates[0]["symbol"].endswith(".create")
    system = propose_messages(pack)[0][1]
    assert "dependent_methods" in system


def test_chat_bare_client_rejected_then_subresource_fixed(tmp_path: Path, monkeypatch):
    import conduit.apply.engine as engine

    monkeypatch.setattr(engine, "remaining_breaks", lambda *a, **k: [])
    root = tmp_path / "app"
    _chat_app(root)
    sites = sites_from_payload(
        _payload(
            path="pkg/models/chat.py",
            line=7,
            symbol="acmekit.Chat",
            expr="acmekit.Chat",
            change="acmekit.Chat removed; use Client().chat.completions.create",
            candidates=_chat_candidates(),
        )
    )
    bad = textwrap.dedent(
        """\
        def _set_client(values):
            client = values.get("client")
            try:
                values["client"] = client
            except AttributeError:
                raise ValueError("acmekit.Chat was removed")
            return values
        """
    )
    good = textwrap.dedent(
        """\
        def _set_client(values):
            client = values.get("client")
            try:
                values["client"] = client.chat.completions
            except AttributeError:
                raise ValueError("acmekit.Chat was removed")
            return values
        """
    )
    client = FakeModelClient(
        responses=[
            json.dumps({"function_source": bad, "new_imports": []}),
            json.dumps({"function_source": good, "new_imports": []}),
            "store chat.completions which has create",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3),
            write=True,
            client=client,
            recheck_impact=True,
            test_cmd="python3 -m pytest tests/test_chat.py -q",
        ),
    )
    (result,) = report.results
    assert result.attempts == 2, (result.attempts, result.error, result.status)
    assert result.status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
        SiteStatus.FIXED_UNVERIFIED,
    }, (result.status, result.error)
    feedback = client.calls[1]["turns"][-1].content
    assert "create" in feedback
    assert "chat.completions" in feedback
    assert "does not" in feedback
    text = (root / "pkg/models/chat.py").read_text(encoding="utf-8")
    assert "client.chat.completions" in text
    assert 'values["client"] = acmekit.Chat' not in text
    base = (root / "pkg/models/base.py").read_text(encoding="utf-8")
    assert "self.client.create" in base


def test_embed_bare_client_rejected_then_embeddings_fixed(tmp_path: Path, monkeypatch):
    import conduit.apply.engine as engine

    monkeypatch.setattr(engine, "remaining_breaks", lambda *a, **k: [])
    root = tmp_path / "app"
    _embed_app(root)
    sites = sites_from_payload(
        _payload(
            path="pkg/models/embed.py",
            line=7,
            symbol="acmekit.Embed",
            expr="acmekit.Embed",
            change="acmekit.Embed removed; use Client().embeddings.create",
            candidates=_embed_candidates(),
        )
    )
    bad = textwrap.dedent(
        """\
        def _set_client(values):
            client = values.get("client")
            try:
                values["client"] = client
            except AttributeError:
                raise ValueError("acmekit.Embed was removed")
            return values
        """
    )
    good = textwrap.dedent(
        """\
        def _set_client(values):
            client = values.get("client")
            try:
                values["client"] = client.embeddings
            except AttributeError:
                raise ValueError("acmekit.Embed was removed")
            return values
        """
    )
    client = FakeModelClient(
        responses=[
            json.dumps({"function_source": bad, "new_imports": []}),
            json.dumps({"function_source": good, "new_imports": []}),
            "store embeddings which has create",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3),
            write=True,
            client=client,
            recheck_impact=True,
            test_cmd="python3 -m pytest tests/test_embed.py -q",
        ),
    )
    (result,) = report.results
    assert result.attempts == 2, (result.attempts, result.error, result.status)
    assert result.status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
        SiteStatus.FIXED_UNVERIFIED,
    }, (result.status, result.error)
    feedback = client.calls[1]["turns"][-1].content
    assert "create" in feedback
    assert "embeddings" in feedback
    text = (root / "pkg/models/embed.py").read_text(encoding="utf-8")
    assert "client.embeddings" in text
    assert 'values["client"] = acmekit.Embed' not in text


def test_no_dependent_method_allows_bare_client(tmp_path: Path, monkeypatch):
    """When nothing calls a method on the stored value, bare client is accepted."""
    import conduit.apply.engine as engine

    monkeypatch.setattr(engine, "remaining_breaks", lambda *a, **k: [])
    root = tmp_path / "app"
    _write(
        root,
        {
            "pkg/holder.py": """
            import acmekit

            def bind(values):
                try:
                    values["client"] = acmekit.Chat
                except AttributeError:
                    raise ValueError("gone")
                return values
            """,
            "pkg/__init__.py": "",
            "pkg/use.py": """
            def label(values):
                return values.get("client")
            """,
        },
    )
    sites = sites_from_payload(
        _payload(
            path="pkg/holder.py",
            line=5,
            symbol="acmekit.Chat",
            expr="acmekit.Chat",
            change="acmekit.Chat removed",
            candidates=_chat_candidates(),
        )
    )
    pack = build_context_pack(root, sites[0])
    assert not pack.release_diff.get("dependent_methods")
    bare = textwrap.dedent(
        """\
        def bind(values):
            try:
                values["client"] = client
            except AttributeError:
                raise ValueError("gone")
            return values
        """
    )
    client = FakeModelClient(
        responses=[
            json.dumps({"function_source": bare, "new_imports": []}),
            "store bare client",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            client=client,
            recheck_impact=True,
        ),
    )
    (result,) = report.results
    assert result.attempts == 1, (result.attempts, result.error, result.status)
    assert result.status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (result.status, result.error)
    assert "values[\"client\"] = client" in (root / "pkg/holder.py").read_text(
        encoding="utf-8"
    )
