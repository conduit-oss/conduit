from __future__ import annotations

import textwrap

import pytest

from conduit.apply.config import TokenFactorySettings
from conduit.apply.engine import (
    ApplyConfig,
    PatchError,
    _constant_values,
    _drop_fresh_literal_kwargs,
    _reject_dropped_exception_candidate,
    _reject_incomplete_return_shape,
    _reject_leftover_removed_symbol,
    _reject_missing_await,
    _reject_unknown_sdk_imports,
)
from conduit.apply.mode import ENV_APPLY_MODE, apply_mode
from conduit.apply.models import ContextPack, ImpactSite


def _site(**kwargs) -> ImpactSite:
    base = {
        "path": "pkg/mod.py",
        "line": 4,
        "expr": "acmesdk.Thing.gone",
        "dependency": "acmesdk",
        "from_version": "1.0",
        "to_version": "2.0",
        "change": "acmesdk.Thing.gone removed",
        "confidence": "high",
        "source": "wheel",
        "kind": "removed",
        "symbol": "acmesdk.Thing.gone",
        "old_signature": "acmesdk.Thing.gone",
        "new_signature": "",
        "candidates": (),
    }
    base.update(kwargs)
    cands = base.get("candidates") or ()
    if isinstance(cands, list):
        base["candidates"] = tuple(cands)
    return ImpactSite(**base)


def _pack(site: ImpactSite, source: str, **kwargs) -> ContextPack:
    candidates = list(kwargs.pop("candidates", site.candidates or []))
    return ContextPack(
        site=site,
        file_path=kwargs.pop("file_path", site.path),
        imports=kwargs.pop("imports", "import acmesdk\n"),
        function_name=kwargs.pop("function_name", "safe"),
        function_source=kwargs.pop("function_source", ""),
        function_start_line=kwargs.pop("function_start_line", 1),
        function_end_line=kwargs.pop("function_end_line", max(site.line, 6)),
        full_source=source,
        release_diff=kwargs.pop("release_diff", {}),
        new_signature=kwargs.pop("new_signature", site.new_signature),
        new_docstring=kwargs.pop("new_docstring", ""),
        candidates=candidates,
        **kwargs,
    )


def test_apply_mode_defaults_to_loop(monkeypatch):
    monkeypatch.delenv(ENV_APPLY_MODE, raising=False)
    assert apply_mode() == "loop"
    monkeypatch.setenv(ENV_APPLY_MODE, "")
    assert apply_mode() == "loop"
    monkeypatch.setenv(ENV_APPLY_MODE, "weird")
    assert apply_mode() == "loop"
    monkeypatch.setenv(ENV_APPLY_MODE, "legacy")
    assert apply_mode() == "legacy"
    monkeypatch.setenv(ENV_APPLY_MODE, "LOOP")
    assert apply_mode() == "loop"
    monkeypatch.setenv(ENV_APPLY_MODE, "loop")
    assert apply_mode() == "loop"


def test_leftover_removed_symbol_legacy_rejects_loop_skips(monkeypatch):
    site = _site(expr="acmesdk.Thing.gone")
    patched = textwrap.dedent(
        """\
        import acmesdk

        def safe():
            acmesdk.Thing.gone = None
            return None
        """
    )
    span = (4, 4)
    monkeypatch.setenv(ENV_APPLY_MODE, "legacy")
    with pytest.raises(PatchError, match="removed name"):
        _reject_leftover_removed_symbol(site, patched, span)
    monkeypatch.setenv(ENV_APPLY_MODE, "loop")
    _reject_leftover_removed_symbol(site, patched, span)


def test_dropped_exception_legacy_rejects_loop_skips(monkeypatch):
    site = _site(
        expr="acmesdk.errors.Timeout",
        symbol="acmesdk.errors.Timeout",
        change="errors.Timeout moved to acmesdk.APITimeoutError",
        new_signature="acmesdk.APITimeoutError",
        candidates=(
            {"symbol": "acmesdk.APITimeoutError", "signature": "APITimeoutError"},
        ),
    )
    pack = _pack(
        site,
        "",
        candidates=[
            {"symbol": "acmesdk.APITimeoutError", "signature": "APITimeoutError"}
        ],
    )
    bare = textwrap.dedent(
        """\
        def safe(fn):
            try:
                return fn()
            except Exception:
                return None
        """
    )
    monkeypatch.setenv(ENV_APPLY_MODE, "legacy")
    with pytest.raises(PatchError, match="bare Exception"):
        _reject_dropped_exception_candidate(pack, bare)
    monkeypatch.setenv(ENV_APPLY_MODE, "loop")
    _reject_dropped_exception_candidate(pack, bare)


def test_incomplete_return_shape_legacy_rejects_loop_skips(monkeypatch):
    source = textwrap.dedent(
        """\
        import acmesdk

        def ask(prompt: str):
            r = acmesdk.Completion.create(prompt=prompt)
            return r["choices"][0]["text"]
        """
    )
    site = _site(
        path="mod.py",
        line=4,
        expr="acmesdk.Completion.create",
        symbol="acmesdk.Completion.create",
        change="Completion.create removed",
        return_shape={"attributes": ["choices", "choices[0].message.content"]},
    )
    pack = _pack(
        site,
        source,
        function_start_line=3,
        function_end_line=5,
        release_diff={
            "return_shape": {"attributes": ["choices", "choices[0].message.content"]}
        },
    )
    bad = textwrap.dedent(
        """\
        import acmesdk

        def ask(prompt: str):
            r = acmesdk.Client().completions.create(prompt=prompt)
            return r.choices[0].text
        """
    )
    monkeypatch.setenv(ENV_APPLY_MODE, "legacy")
    with pytest.raises(PatchError, match=r"choices\[0\]\.message\.content"):
        _reject_incomplete_return_shape(pack, bad, (3, 5))
    monkeypatch.setenv(ENV_APPLY_MODE, "loop")
    _reject_incomplete_return_shape(pack, bad, (3, 5))


def test_missing_await_legacy_rejects_loop_skips(monkeypatch):
    site = _site(
        expr="acmesdk.emit",
        symbol="acmesdk.emit",
        change="acmesdk.emit removed",
        candidates=(
            {
                "symbol": "acmesdk.Pulse.aemit",
                "signature": "async def aemit",
                "async": True,
            },
        ),
    )
    pack = _pack(
        site,
        "",
        candidates=[
            {
                "symbol": "acmesdk.Pulse.aemit",
                "signature": "async def aemit",
                "async": True,
            }
        ],
    )
    patched = textwrap.dedent(
        """\
        import acmesdk

        async def hit(name, value):
            return acmesdk.Pulse().aemit(name, value=value)
        """
    )
    span = (4, 4)
    monkeypatch.setenv(ENV_APPLY_MODE, "legacy")
    with pytest.raises(PatchError, match="missing await"):
        _reject_missing_await(pack, patched, span)
    monkeypatch.setenv(ENV_APPLY_MODE, "loop")
    _reject_missing_await(pack, patched, span)


def test_drop_fresh_literal_kwargs_legacy_rewrites_loop_skips(monkeypatch):
    source = textwrap.dedent(
        """\
        def first(size):
            result = Client().gizmos.build(dimensions=size, layout="plain")
            return result.choices[0].message.content
        """
    )
    site = _site(
        path="mod.py",
        line=2,
        expr="Client().gizmos.build",
        symbol="acmesdk.gizmos.build",
    )
    pack = _pack(
        site,
        source,
        function_name="first",
        function_start_line=1,
        function_end_line=3,
        release_diff={"return_shape": {"attributes": ["choices"]}, "call_kwargs": []},
    )
    monkeypatch.setenv(ENV_APPLY_MODE, "legacy")
    legacy = _drop_fresh_literal_kwargs(pack, source, (1, 3))
    assert "layout=" not in legacy
    monkeypatch.setenv(ENV_APPLY_MODE, "loop")
    looped = _drop_fresh_literal_kwargs(pack, source, (1, 3))
    assert looped == source
    assert 'layout="plain"' in looped


def test_constant_values_skipped_in_loop(monkeypatch, tmp_path):
    site = _site(
        expr="acmesdk.HUMAN",
        symbol="acmesdk.HUMAN",
        kind="removed",
        change="acmesdk.HUMAN removed",
    )
    config = ApplyConfig(
        root=tmp_path,
        settings=TokenFactorySettings.from_env(api_key="test"),
        recheck_impact=True,
    )
    monkeypatch.setenv(ENV_APPLY_MODE, "loop")
    assert _constant_values(config, site) == {}


def test_unknown_sdk_imports_still_runs_in_loop(monkeypatch):
    site = _site()
    pack = _pack(site, "")
    pack.sdk_allowlist = ["acmesdk", "acmesdk.Client"]
    pack.sdk_inventory = ["acmesdk.Client"]
    patched = "from acmesdk import FakeClient\n"
    monkeypatch.setenv(ENV_APPLY_MODE, "loop")
    with pytest.raises(PatchError, match="unknown names"):
        _reject_unknown_sdk_imports(pack, patched)
