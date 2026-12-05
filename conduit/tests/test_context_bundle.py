from __future__ import annotations

import textwrap
from pathlib import Path

from conduit.apply.context_bundle import (
    BundleChange,
    BundleSite,
    NarrowingSlice,
    ProjectContext,
    build_context_bundle,
    introspect_signatures,
)
from conduit.outside_in.model import Affected, BlastReport, Break, Chain


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


def _acmesdk_pair(tmp_path: Path) -> tuple[Path, Path]:
    old_root = tmp_path / "old-site-packages"
    new_root = tmp_path / "new-site-packages"
    old_pkg = old_root / "acmesdk"
    new_pkg = new_root / "acmesdk"
    _write(
        old_pkg / "__init__.py",
        """\
        from .client import Client

        __all__ = ["Client"]
        """,
    )
    _write(
        old_pkg / "client.py",
        """\
        class Client:
            def complete(self, prompt: str) -> dict:
                return {"text": prompt}
        """,
    )
    _write(
        new_pkg / "__init__.py",
        """\
        from .client import Client

        __all__ = ["Client"]
        """,
    )
    _write(
        new_pkg / "client.py",
        """\
        class Client:
            def generate(self, prompt: str, *, max_tokens: int = 16) -> str:
                return prompt
        """,
    )
    return old_root, new_root


def _project_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(
        root / "app.py",
        """\
        from acmesdk import Client


        def run_job(client: Client, prompt: str) -> str:
            result = client.complete(prompt)
            text = result["text"]
            return text.upper()


        def unused_helper(client: Client) -> None:
            other = client.complete("x")
            print(other)
        """,
    )
    _write(
        root / "helpers.py",
        """\
        from acmesdk import Client


        def distant_call(client: Client) -> dict:
            payload = client.complete("side")
            return payload
        """,
    )
    _write(
        root / "tests" / "test_app.py",
        """\
        def test_placeholder() -> None:
            assert True
        """,
    )
    return root


def _packet() -> dict:
    return {
        "packet_id": "acmesdk-1.0-2.0",
        "package": "acmesdk",
        "ecosystem": "pypi",
        "from_version": "1.0",
        "to_version": "2.0",
        "notes": "Rename Client.complete to Client.generate; response is plain text.",
        "examples": [
            "result = client.complete(prompt)\ntext = result['text']",
            "text = client.generate(prompt)",
        ],
        "rules": [
            {
                "type": "AST_CALL_REWRITE",
                "old_callee": "acmesdk.Client.complete",
                "new_callee": "acmesdk.Client.generate",
                "reason": "complete became generate and returns str",
            }
        ],
        "ignore": {"paths": ["tests/test_app.py", "vendor/oracle.py"]},
    }


def test_build_context_bundle_assembles_sites_guide_and_signatures(
    tmp_path: Path,
) -> None:
    old_root, new_root = _acmesdk_pair(tmp_path)
    root = _project_repo(tmp_path)
    slice_ = NarrowingSlice(
        sites=(
            BundleSite(
                path="app.py",
                line=5,
                expr="client.complete",
                symbol="acmesdk.Client.complete",
                edited=True,
            ),
            BundleSite(
                path="helpers.py",
                line=5,
                expr="client.complete",
                symbol="acmesdk.Client.complete",
                edited=False,
            ),
        ),
        change=BundleChange(
            kind="method_renamed",
            old="acmesdk.Client.complete",
            new="acmesdk.Client.generate",
            detail="complete -> generate",
        ),
    )
    project = ProjectContext(
        root=root,
        test_command="pytest -q",
        old_search_path=(old_root,),
        new_search_path=(new_root,),
        token_limit=50_000,
    )
    bundle = build_context_bundle(_packet(), slice_, project)
    assert bundle.change.kind == "method_renamed"
    assert bundle.change.old.endswith("complete")
    assert bundle.change.new.endswith("generate")
    assert "Rename Client.complete" in bundle.guide.text
    assert bundle.guide.examples
    assert bundle.test_command == "pytest -q"
    assert "tests/test_app.py" in bundle.protected_paths
    assert "vendor/oracle.py" in bundle.protected_paths
    assert len(bundle.sites) == 2
    edited = bundle.sites[0]
    assert edited.edited is True
    assert edited.function_name == "run_job"
    assert "client.complete" in edited.function_source
    assert "from acmesdk import Client" in edited.imports
    assert any(item["name"] == "result" for item in edited.downstream)
    assert any(item["kind"] == "subscript" for item in edited.downstream)
    old = bundle.old_signatures["acmesdk.Client.complete"]
    new = bundle.new_signatures["acmesdk.Client.generate"]
    assert "prompt" in old.signature
    assert old.return_type in {"dict", "dict[str, str]", "Dict"}
    assert "max_tokens" in new.signature or "prompt" in new.signature
    assert new.return_type in {"str", "builtins.str"}
    assert bundle.approx_tokens > 0


def test_degrade_keeps_edited_sites_full(tmp_path: Path) -> None:
    old_root, new_root = _acmesdk_pair(tmp_path)
    root = _project_repo(tmp_path)
    lines = [
        "from acmesdk import Client",
        "",
        "",
        "def distant_call(client: Client) -> dict:",
        '    payload = client.complete("side")',
    ]
    lines.extend(f"    value_{index} = {index}" for index in range(80))
    lines.append("    return payload")
    lines.append("")
    (root / "helpers.py").write_text("\n".join(lines), encoding="utf-8")
    slice_ = NarrowingSlice(
        sites=(
            BundleSite(
                path="app.py",
                line=5,
                expr="client.complete",
                symbol="acmesdk.Client.complete",
                edited=True,
            ),
            BundleSite(
                path="helpers.py",
                line=5,
                expr="client.complete",
                symbol="acmesdk.Client.complete",
                edited=False,
            ),
        ),
    )
    project = ProjectContext(
        root=root,
        test_command="pytest -q",
        old_search_path=(old_root,),
        new_search_path=(new_root,),
        token_limit=200,
    )
    bundle = build_context_bundle(_packet(), slice_, project)
    edited = next(site for site in bundle.sites if site.path == "app.py")
    distant = next(site for site in bundle.sites if site.path == "helpers.py")
    assert "result = client.complete" in edited.function_source
    assert distant.function_source == ""
    assert distant.function_signature.startswith("def distant_call")
    assert distant.downstream == ()
    assert bundle.approx_tokens <= 200 or all(
        site.edited or not site.function_source for site in bundle.sites
    )


def test_introspect_signatures_from_search_path(tmp_path: Path) -> None:
    old_root, new_root = _acmesdk_pair(tmp_path)
    old = introspect_signatures(
        ["acmesdk.Client.complete"],
        search_path=(old_root,),
        package="acmesdk",
    )
    new = introspect_signatures(
        ["acmesdk.Client.generate"],
        search_path=(new_root,),
        package="acmesdk",
    )
    assert "complete" in old["acmesdk.Client.complete"].signature
    assert old["acmesdk.Client.complete"].return_type
    assert "generate" in new["acmesdk.Client.generate"].signature
    assert new["acmesdk.Client.generate"].return_type == "str"


def test_blast_report_slice_and_path_project(tmp_path: Path) -> None:
    old_root, new_root = _acmesdk_pair(tmp_path)
    root = _project_repo(tmp_path)
    chain = Chain(
        service="worker",
        package="acmesdk",
        call_rel="app.py",
        call_lineno=5,
        call_symbol="Client.complete",
        call_expr="client.complete",
        hops=(),
        sdk_method="acmesdk.Client.complete",
        kind="sdk_call",
        params=("prompt",),
        site_keywords=(),
        response_fields=("text",),
        confidence="high",
        via_wrapper=False,
    )
    blast = BlastReport(
        packet_id="acmesdk-1.0-2.0",
        package="acmesdk",
        from_version="1.0",
        to_version="2.0",
        affected=(
            Affected(
                chain=chain,
                breaks=(
                    Break(
                        kind="method_renamed",
                        rule_type="AST_CALL_REWRITE",
                        old="acmesdk.Client.complete",
                        new="acmesdk.Client.generate",
                        detail="renamed",
                        confidence="high",
                    ),
                ),
            ),
        ),
    )
    project = {
        "root": root,
        "test_command": "pytest tests",
        "old_search_path": [old_root],
        "new_search_path": [new_root],
        "token_limit": 20_000,
    }
    bundle = build_context_bundle(_packet(), blast, project)
    assert bundle.change.kind == "method_renamed"
    assert bundle.sites[0].path == "app.py"
    assert bundle.sites[0].edited is True
    assert bundle.sites[0].function_name == "run_job"
    assert bundle.test_command == "pytest tests"


def test_packet_change_when_slice_omits_change(tmp_path: Path) -> None:
    root = _project_repo(tmp_path)
    old_root, new_root = _acmesdk_pair(tmp_path)
    slice_ = {
        "sites": [
            {
                "path": "app.py",
                "line": 5,
                "expr": "client.complete",
                "symbol": "acmesdk.Client.complete",
                "edited": True,
            }
        ]
    }
    bundle = build_context_bundle(
        _packet(),
        slice_,
        ProjectContext(
            root=root,
            old_search_path=(old_root,),
            new_search_path=(new_root,),
            token_limit=20_000,
        ),
    )
    assert bundle.change.old == "acmesdk.Client.complete"
    assert bundle.change.new == "acmesdk.Client.generate"
