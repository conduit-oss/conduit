"""Nested return_shape paths apply only to sites that consume the call result.

Made-up ``acmesdk`` fixtures only. Alias lines, bare pass-through returns, and
monkeypatch assignments must accept rewrites without nested paths; a consuming
site that stops at ``choices[0].text`` is still rejected with the nested path
named in feedback.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.context import (
    build_context_pack,
    enclosing_function,
    module_statement,
    span_consumes_call_result,
)
from conduit.apply.engine import ApplyConfig, _reject_incomplete_return_shape, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import ContextPack, ImpactSite, SiteStatus
from conduit.apply.splice import PatchError


NESTED = ["choices", "choices[0].message.content"]


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


def _shape_payload(*, path: str, line: int, expr: str = "acmesdk.Completion.create") -> dict:
    return {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "Completion.create removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.Completion.create",
                "old": "Completion.create(*, prompt)",
                "new": "Client().completions.create(*, prompt)",
                "return_shape": {
                    "old_kind": "dict",
                    "new_kind": "object",
                    "attributes": list(NESTED),
                },
                "candidates": [
                    {
                        "symbol": "acmesdk.Client().completions.create",
                        "signature": "acmesdk.Client().completions.create(*, prompt)",
                        "return_shape": {
                            "old_kind": "dict",
                            "new_kind": "object",
                            "attributes": list(NESTED),
                        },
                    }
                ],
                "sites": [
                    {"path": path, "line": line, "expr": expr, "confidence": "high"},
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }


def _pack_for(source: str, *, line: int) -> ContextPack:
    site = ImpactSite(
        path="mod.py",
        line=line,
        expr="acmesdk.Completion.create",
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        change="Completion.create removed",
        confidence="high",
        source="wheel",
        kind="removed",
        symbol="acmesdk.Completion.create",
        old_signature="Completion.create(*, prompt)",
        new_signature="Client().completions.create(*, prompt)",
        return_shape={
            "old_kind": "dict",
            "new_kind": "object",
            "attributes": list(NESTED),
        },
    )
    root_source = textwrap.dedent(source).lstrip("\n")
    span = enclosing_function(root_source, line) or module_statement(root_source, line)
    assert span is not None
    function_name, function_source, start, end = span
    return ContextPack(
        site=site,
        file_path="mod.py",
        imports="import acmesdk",
        function_name=function_name,
        function_source=function_source,
        function_start_line=start,
        function_end_line=end,
        full_source=root_source,
        release_diff={
            "return_shape": {
                "old_kind": "dict",
                "new_kind": "object",
                "attributes": list(NESTED),
            },
            "kind": "removed",
        },
        new_signature=site.new_signature,
        new_docstring="",
    )


def test_alias_line_does_not_consume():
    source = "import acmesdk\n\n_orig = acmesdk.Completion.create\n"
    assert not span_consumes_call_result(source, 3, 3)


def test_pass_through_return_does_not_consume():
    source = textwrap.dedent(
        """\
        import acmesdk

        def _wrap(**kwargs):
            kwargs.setdefault("prompt", "")
            return _orig(**kwargs)
        """
    )
    assert not span_consumes_call_result(source, 3, 5)


def test_monkeypatch_assignment_does_not_consume():
    source = "import acmesdk\n\nacmesdk.Completion.create = _wrap\n"
    assert not span_consumes_call_result(source, 3, 3)


def test_consuming_index_does_consume():
    source = textwrap.dedent(
        """\
        import acmesdk

        def ask(prompt: str):
            r = acmesdk.Completion.create(prompt=prompt)
            return r["choices"][0]["text"]
        """
    )
    assert span_consumes_call_result(source, 3, 5)


def test_non_consuming_rewrites_accepted_without_nested_paths():
    """Alias, pass-through, and monkeypatch sites must not raise on missing nested paths."""
    cases = [
        (
            "import acmesdk\n\n_orig = acmesdk.Completion.create\n",
            3,
            "_client = acmesdk.Client()\n_orig = _client.completions.create\n",
        ),
        (
            textwrap.dedent(
                """\
                import acmesdk

                def _wrap(**kwargs):
                    kwargs.setdefault("prompt", "")
                    return _orig(**kwargs)
                """
            ),
            3,
            textwrap.dedent(
                """\
                def _wrap(**kwargs):
                    kwargs.setdefault("prompt", "")
                    return _orig(**kwargs)
                """
            ),
        ),
        (
            "import acmesdk\n\nacmesdk.Completion.create = _wrap\n",
            3,
            "_client.completions.create = _wrap\n",
        ),
    ]
    for source, line, patched_block in cases:
        pack = _pack_for(source, line=line)
        lines = textwrap.dedent(source).lstrip("\n").splitlines()
        block_lines = textwrap.dedent(patched_block).strip("\n").splitlines()
        start, end = pack.function_start_line, pack.function_end_line
        rebuilt = lines[: start - 1] + block_lines + lines[end:]
        patched_text = "\n".join(rebuilt) + "\n"
        new_span = (start, start + len(block_lines) - 1)
        _reject_incomplete_return_shape(pack, patched_text, new_span)


def test_consuming_incomplete_rewrite_rejected_with_nested_path():
    source = textwrap.dedent(
        """\
        import acmesdk

        def ask(prompt: str):
            r = acmesdk.Completion.create(prompt=prompt)
            return r["choices"][0]["text"]
        """
    )
    pack = _pack_for(source, line=4)
    bad = textwrap.dedent(
        """\
        import acmesdk

        def ask(prompt: str):
            r = acmesdk.Client().completions.create(prompt=prompt)
            return r.choices[0].text
        """
    )
    with pytest.raises(PatchError, match=r"choices\[0\]\.message\.content") as exc:
        _reject_incomplete_return_shape(pack, bad, (3, 5))
    assert "choices[0].message.content" in str(exc.value)


def test_context_strips_nested_paths_for_non_consuming_sites(tmp_path: Path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmesdk

            _orig = acmesdk.Completion.create
            """
        ),
        encoding="utf-8",
    )
    sites = sites_from_payload(_shape_payload(path="mod.py", line=3))
    pack = build_context_pack(root, sites[0])
    attrs = (pack.release_diff.get("return_shape") or {}).get("attributes") or []
    assert "choices[0].message.content" not in attrs
    assert all("[" not in str(item) for item in attrs)
    cand = (pack.candidates[0].get("return_shape") or {}).get("attributes") or []
    assert "choices[0].message.content" not in cand


def test_context_keeps_nested_paths_for_consuming_sites(tmp_path: Path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmesdk

            def ask(prompt: str):
                r = acmesdk.Completion.create(prompt=prompt)
                return r["choices"][0]["text"]
            """
        ),
        encoding="utf-8",
    )
    sites = sites_from_payload(_shape_payload(path="mod.py", line=4))
    pack = build_context_pack(root, sites[0])
    attrs = (pack.release_diff.get("return_shape") or {}).get("attributes") or []
    assert "choices[0].message.content" in attrs


def test_acmesdk_wrapper_sites_fix_without_needs_human(tmp_path: Path, monkeypatch):
    import conduit.apply.engine as engine

    monkeypatch.setattr(engine, "remaining_breaks", lambda *a, **k: [])
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmesdk

            _orig = acmesdk.Completion.create

            def _wrap(**kwargs):
                kwargs.setdefault("prompt", "")
                return _orig(**kwargs)

            acmesdk.Completion.create = _wrap

            def ask(prompt: str):
                return acmesdk.Completion.create(prompt=prompt)
            """
        ),
        encoding="utf-8",
    )
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "Completion.create removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.Completion.create",
                "old": "Completion.create(*, prompt)",
                "new": "Client().completions.create(*, prompt)",
                "return_shape": {
                    "old_kind": "dict",
                    "new_kind": "object",
                    "attributes": list(NESTED),
                },
                "candidates": [
                    {
                        "symbol": "acmesdk.Client().completions.create",
                        "signature": "acmesdk.Client().completions.create(*, prompt)",
                        "return_shape": {
                            "old_kind": "dict",
                            "new_kind": "object",
                            "attributes": list(NESTED),
                        },
                    }
                ],
                "sites": [
                    {"path": "mod.py", "line": 3, "expr": "acmesdk.Completion.create", "confidence": "high"},
                    {"path": "mod.py", "line": 7, "expr": "_orig", "confidence": "high"},
                    {"path": "mod.py", "line": 9, "expr": "acmesdk.Completion.create", "confidence": "high"},
                    {"path": "mod.py", "line": 12, "expr": "acmesdk.Completion.create", "confidence": "high"},
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }
    sites = sites_from_payload(payload)
    replies = [
        json.dumps(
            {
                "function_source": "_client = acmesdk.Client()\n_orig = _client.completions.create\n",
                "new_imports": [],
            }
        ),
        "alias",
        json.dumps(
            {
                "function_source": (
                    "def _wrap(**kwargs):\n"
                    '    kwargs.setdefault("prompt", "")\n'
                    "    return _orig(**kwargs)\n"
                ),
                "new_imports": [],
            }
        ),
        "passthrough",
        json.dumps(
            {
                "function_source": "_client.completions.create = _wrap\n",
                "new_imports": [],
            }
        ),
        "monkeypatch",
        json.dumps(
            {
                "function_source": (
                    "def ask(prompt: str):\n"
                    "    return _client.completions.create(prompt=prompt)\n"
                ),
                "new_imports": [],
            }
        ),
        "ask",
    ]
    client = FakeModelClient(responses=replies)
    report = apply_sites(
        sites,
        ApplyConfig(root=root, settings=_settings(), write=True, client=client, recheck_impact=True),
    )
    assert report.results, report
    for result in report.results:
        assert result.status in {
            SiteStatus.FIXED_UNVERIFIED,
            SiteStatus.FIXED_VERIFIED,
            SiteStatus.FIXED_NOT_COVERED,
        }, (result.status, result.error, result.site.line)
    text = (root / "mod.py").read_text(encoding="utf-8")
    assert "return _orig(**kwargs)" in text
    assert ".choices[0].message.content" not in text
