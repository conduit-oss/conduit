from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest
from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.context_bundle import (
    BundleChange,
    BundleGuide,
    BundleSite,
    ContextBundle,
    ProjectContext,
    SignatureInfo,
    build_context_bundle,
)
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.loop import run_apply_loop
from conduit.apply.mode import apply_mode
from conduit.apply.models import ImpactSite, SiteStatus
from conduit.apply.testrun import Baseline


def _settings() -> TokenFactorySettings:
    return TokenFactorySettings(
        base_url="https://example.test/v1/",
        api_key="test-key",
        model="fake-large",
        model_small="fake-small",
        max_tokens_per_site=4000,
    )


def _site(**kwargs) -> ImpactSite:
    base = {
        "path": "app.py",
        "line": 2,
        "expr": "client.old_call",
        "dependency": "acmesdk",
        "from_version": "1.0",
        "to_version": "2.0",
        "change": "acmesdk.Client.old_call renamed to new_call",
        "confidence": "high",
        "source": "wheel",
        "kind": "param_renamed",
        "symbol": "Client.old_call",
        "old_signature": "old_call(self, x)",
        "new_signature": "new_call(self, x)",
    }
    base.update(kwargs)
    return ImpactSite(**base)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text(
        textwrap.dedent(
            """\
            def run(client):
                return client.old_call(1)
            """
        ),
        encoding="utf-8",
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text(
        textwrap.dedent(
            """\
            import app

            class Client:
                def old_call(self, x):
                    return ("old", x)

                def new_call(self, x):
                    return ("new", x)

            def test_run():
                assert app.run(Client())[0] == "new"
            """
        ),
        encoding="utf-8",
    )
    return root


def _fixed_app() -> str:
    return "def run(client):\n    return client.new_call(1)\n"


def _plan() -> str:
    return json.dumps(
        {"plan": "rename old_call to new_call in app.run", "justify_paths": []}
    )


def _files_edit(content: str, path: str = "app.py") -> str:
    return json.dumps({"files": {path: content}})


def _bundle(
    *,
    site: ImpactSite | None = None,
    guide: str = "",
    test_command: str = "",
    protected_paths: tuple[str, ...] = ("tests/test_app.py",),
    approx_tokens: int = 10,
    change: BundleChange | None = None,
    old_signatures: dict[str, SignatureInfo] | None = None,
    new_signatures: dict[str, SignatureInfo] | None = None,
    sdk_inventory: tuple[str, ...] = (),
    new_usage_example: str = "",
) -> ContextBundle:
    impact = site or _site()
    return ContextBundle(
        change=change
        or BundleChange(
            kind=impact.kind or "param_renamed",
            old=impact.old_signature or impact.symbol,
            new=impact.new_signature or "",
            detail=impact.change,
        ),
        guide=BundleGuide(text=guide),
        sites=(
            BundleSite(
                path=impact.path,
                line=impact.line,
                expr=impact.expr,
                symbol=impact.symbol,
                edited=True,
            ),
        ),
        old_signatures=old_signatures
        if old_signatures is not None
        else (
            {impact.symbol: SignatureInfo(signature=impact.old_signature)}
            if impact.symbol and impact.old_signature
            else {}
        ),
        new_signatures=new_signatures
        if new_signatures is not None
        else (
            {impact.symbol: SignatureInfo(signature=impact.new_signature)}
            if impact.symbol and impact.new_signature
            else {}
        ),
        test_command=test_command,
        protected_paths=protected_paths,
        approx_tokens=approx_tokens,
        sdk_inventory=sdk_inventory,
        new_usage_example=new_usage_example,
    )


def test_apply_mode_defaults_loop(monkeypatch):
    monkeypatch.delenv("CONDUIT_APPLY_MODE", raising=False)
    assert apply_mode() == "loop"
    monkeypatch.setenv("CONDUIT_APPLY_MODE", "loop")
    assert apply_mode() == "loop"
    monkeypatch.setenv("CONDUIT_APPLY_MODE", "LOOP")
    assert apply_mode() == "loop"
    monkeypatch.setenv("CONDUIT_APPLY_MODE", "legacy")
    assert apply_mode() == "legacy"
    monkeypatch.setenv("CONDUIT_APPLY_MODE", "other")
    assert apply_mode() == "loop"


def test_context_bundle_real_fields(tmp_path: Path):
    root = _repo(tmp_path)
    bundle = build_context_bundle(
        {
            "package": "acmesdk",
            "from_version": "1.0",
            "to_version": "2.0",
            "notes": "use new_call",
            "ignore": {"paths": ["tests/test_app.py"]},
            "rules": [
                {
                    "type": "AST_CALL_REWRITE",
                    "old_callee": "acmesdk.Client.old_call",
                    "new_callee": "acmesdk.Client.new_call",
                }
            ],
        },
        {
            "sites": [
                {
                    "path": "app.py",
                    "line": 2,
                    "expr": "client.old_call",
                    "symbol": "Client.old_call",
                    "edited": True,
                }
            ]
        },
        ProjectContext(root=root, test_command="pytest -q"),
    )
    assert isinstance(bundle, ContextBundle)
    assert bundle.change.kind == "method_renamed"
    assert bundle.change.old.endswith("old_call")
    assert bundle.guide.text == "use new_call"
    assert bundle.sites[0].path == "app.py"
    assert bundle.test_command == "pytest -q"
    assert "tests/test_app.py" in bundle.protected_paths
    assert bundle.approx_tokens >= 1


def test_loop_fixes_with_fake_client_and_tests(tmp_path: Path):
    root = _repo(tmp_path)
    site = _site()
    client = FakeModelClient(
        responses=[
            _plan(),
            _files_edit(_fixed_app()),
        ]
    )
    bundle = _bundle(
        site=site,
        guide="rename old_call to new_call",
        test_command="python3 -m pytest -q",
        approx_tokens=100,
    )
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        impact_sites=[site],
        write=True,
    )
    assert len(report.results) == 1
    assert report.results[0].status == SiteStatus.FIXED_VERIFIED
    assert "new_call" in (root / "app.py").read_text(encoding="utf-8")
    assert "old_call" not in (root / "app.py").read_text(encoding="utf-8")


def test_loop_without_test_cmd_does_not_claim_verified(tmp_path: Path):
    root = _repo(tmp_path)
    site = _site()
    client = FakeModelClient(responses=[_plan(), _files_edit(_fixed_app())])
    bundle = _bundle(site=site, old_signatures={}, new_signatures={})
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        impact_sites=[site],
        write=False,
    )
    assert report.results[0].status == SiteStatus.FIXED_UNVERIFIED
    assert "without running tests" in report.results[0].why


def test_loop_rejects_test_file_edits(tmp_path: Path):
    root = _repo(tmp_path)
    site = _site()
    bad = _files_edit("def test_run():\n    assert False\n", path="tests/test_app.py")
    client = FakeModelClient(
        responses=[
            _plan(),
            bad,
            _plan(),
            bad,
        ]
    )
    bundle = _bundle(site=site, old_signatures={}, new_signatures={})
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        max_iterations=2,
        impact_sites=[site],
    )
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN
    assert (
        "test" in report.results[0].error.lower()
        or "same failure" in report.results[0].error
    )


def test_loop_escalates_missing_api_after_edit_checked(tmp_path: Path):
    root = _repo(tmp_path)
    site = _site()
    give_up = json.dumps(
        {
            "needs_human": True,
            "kind": "missing_api",
            "reason": "acmesdk has no replacement for old_call",
        }
    )
    wrong = _files_edit("def run(client):\n    return client.old_call(1)\n")
    client = FakeModelClient(
        responses=[
            _plan(),
            wrong,
            give_up,
        ]
    )
    bundle = _bundle(
        site=site,
        test_command="python3 -m pytest -q",
        old_signatures={},
        new_signatures={},
        protected_paths=(),
    )
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        max_iterations=4,
        impact_sites=[site],
        baseline=Baseline(
            command="python3 -m pytest -q",
            exit_code=0,
            source="junit",
            outcomes={"tests/test_app.py::test_run": "passed"},
        ),
    )
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN
    assert (
        "replacement" in report.results[0].error.lower()
        or "acmesdk" in report.results[0].error
    )


def test_loop_escalates_repeated_check_failure(tmp_path: Path):
    root = _repo(tmp_path)
    site = _site()
    broken = _files_edit("def run(client)\n    return client.new_call(1)\n")
    client = FakeModelClient(
        responses=[
            _plan(),
            broken,
            _plan(),
            broken,
        ]
    )
    bundle = _bundle(site=site, old_signatures={}, new_signatures={})
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        max_iterations=4,
        impact_sites=[site],
    )
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN
    assert (
        "same failure repeated" in report.results[0].error
        or "compile" in report.results[0].error
    )


def test_loop_mode_is_default_through_apply_sites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("CONDUIT_APPLY_MODE", raising=False)
    root = _repo(tmp_path)
    site = _site()
    client = FakeModelClient(responses=[_plan(), _files_edit(_fixed_app())])
    report = apply_sites(
        [site],
        ApplyConfig(
            root=root,
            settings=_settings(),
            client=client,
            test_cmd="python3 -m pytest -q",
            write=True,
        ),
    )
    assert apply_mode() == "loop"
    assert report.results[0].status == SiteStatus.FIXED_VERIFIED
    assert "new_call" in (root / "app.py").read_text(encoding="utf-8")


def test_legacy_mode_unchanged_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CONDUIT_APPLY_MODE", "legacy")
    root = _repo(tmp_path)
    site = _site()
    edit = json.dumps(
        {
            "function_source": "def run(client):\n    return client.new_call(1)\n",
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[edit, "renamed call"])
    report = apply_sites(
        [site],
        ApplyConfig(
            root=root,
            settings=_settings(),
            client=client,
            write=True,
        ),
    )
    assert apply_mode() == "legacy"
    assert report.results[0].status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
        SiteStatus.FIXED_NEEDS_REVIEW,
        SiteStatus.NEEDS_HUMAN,
    }
    assert "new_call" in (root / "app.py").read_text(encoding="utf-8")


def test_loop_observe_feedback_includes_scope(tmp_path: Path):
    root = _repo(tmp_path)
    site = _site()
    wrong = _files_edit("def run(client):\n    return client.old_call(1)\n")
    fixed = _files_edit(_fixed_app())
    scopes: list[str] = []

    def on_think(turns, model=None):
        text = turns[-1].content if turns else ""
        marker = "test_scope:"
        if marker in text:
            after = text.split(marker, 1)[1]
            scopes.append(
                after.split("\\n", 1)[0].split("\n", 1)[0].strip().strip('",')
            )
        return _plan()

    def on_act(turns, model=None):
        text = turns[-1].content if turns else ""
        if "test_scope:" in text:
            return fixed
        return wrong

    client = FakeModelClient(
        responses=[
            on_think,
            on_act,
            on_think,
            on_act,
        ]
    )
    bundle = _bundle(
        site=site,
        test_command="python3 -m pytest -q",
        old_signatures={},
        new_signatures={},
    )
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        max_iterations=3,
        impact_sites=[site],
        write=True,
        baseline=Baseline(
            command="python3 -m pytest -q",
            exit_code=0,
            source="junit",
            outcomes={"tests/test_app.py::test_run": "passed"},
        ),
    )
    assert report.results[0].status == SiteStatus.FIXED_VERIFIED
    assert scopes
    assert any(item.startswith(("full", "targeted")) for item in scopes)


def _panel_rename_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    old_root = tmp_path / "old-site-packages"
    new_root = tmp_path / "new-site-packages"
    old_pkg = old_root / "acmesdk"
    new_pkg = new_root / "acmesdk"
    old_pkg.mkdir(parents=True)
    new_pkg.mkdir(parents=True)
    (old_pkg / "__init__.py").write_text(
        textwrap.dedent(
            """\
            class Panel:
                def render(self) -> str:
                    return "panel"
            """
        ),
        encoding="utf-8",
    )
    (new_pkg / "__init__.py").write_text(
        textwrap.dedent(
            '''\
            class Card:
                """Surface content in a card.

                Examples:
                    >>> card = Card()
                    >>> card.render()
                    'card'
                """

                def render(self) -> str:
                    return "card"

            __all__ = ["Card"]
            '''
        ),
        encoding="utf-8",
    )
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text(
        textwrap.dedent(
            """\
            from acmesdk import Panel

            def run():
                return Panel().render()
            """
        ),
        encoding="utf-8",
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text(
        textwrap.dedent(
            """\
            import app

            def test_run():
                assert app.run() == "card"
            """
        ),
        encoding="utf-8",
    )
    return root, old_root, new_root


def test_loop_prompt_includes_new_export_and_usage_example(tmp_path: Path):
    root, old_root, new_root = _panel_rename_fixture(tmp_path)
    site = _site(
        path="app.py",
        line=4,
        expr="Panel",
        dependency="acmesdk",
        change="acmesdk.Panel renamed to acmesdk.Card",
        kind="renamed",
        symbol="acmesdk.Panel",
        old_signature="Panel",
        new_signature="Card",
    )
    prompts: list[str] = []

    def capture(turns, model=None):
        prompts.append("\n".join(turn.content for turn in turns))
        return json.dumps(
            {
                "needs_human": True,
                "kind": "missing_api",
                "reason": "Panel removed with no replacement API",
            }
        )

    client = FakeModelClient(responses=[capture] * 8)
    bundle = build_context_bundle(
        {
            "package": "acmesdk",
            "from_version": "1.0",
            "to_version": "2.0",
            "notes": "Panel became Card",
            "rules": [
                {
                    "type": "AST_CALL_REWRITE",
                    "old_callee": "acmesdk.Panel",
                    "new_callee": "acmesdk.Card",
                }
            ],
        },
        {
            "sites": [
                {
                    "path": "app.py",
                    "line": 4,
                    "expr": "Panel",
                    "symbol": "acmesdk.Panel",
                    "edited": True,
                }
            ]
        },
        ProjectContext(
            root=root,
            test_command="python3 -m pytest -q",
            old_search_path=(old_root,),
            new_search_path=(new_root,),
        ),
    )
    assert "acmesdk.Card" in bundle.sdk_inventory or "Card" in " ".join(
        bundle.sdk_inventory
    )
    assert "target_sdk_usage_example" in bundle.new_usage_example
    assert "Card()" in bundle.new_usage_example
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        max_iterations=2,
        impact_sites=[site],
    )
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN
    joined = "\n".join(prompts)
    assert "Card" in joined
    assert "target_sdk_usage_example" in joined or "card.render()" in joined


def test_loop_ignores_first_step_give_up_then_fixes(tmp_path: Path):
    root = _repo(tmp_path)
    site = _site()
    give_up = json.dumps(
        {
            "needs_human": True,
            "kind": "missing_api",
            "reason": "Panel removed with no replacement API",
        }
    )
    client = FakeModelClient(
        responses=[
            give_up,
            _plan(),
            _files_edit(_fixed_app()),
        ]
    )
    bundle = _bundle(
        site=site,
        guide="rename old_call to new_call",
        test_command="python3 -m pytest -q",
        approx_tokens=100,
        sdk_inventory=("acmesdk.Client.new_call",),
    )
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        max_iterations=4,
        impact_sites=[site],
        write=True,
    )
    assert report.results[0].status == SiteStatus.FIXED_VERIFIED
    assert "new_call" in (root / "app.py").read_text(encoding="utf-8")
    assert any(
        "exports are listed" in call["turns"][-1].content
        for call in client.calls
        if call["turns"]
    )


def test_loop_always_give_up_reaches_cap(tmp_path: Path):
    root = _repo(tmp_path)
    site = _site()
    give_up = json.dumps(
        {
            "needs_human": True,
            "kind": "missing_api",
            "reason": "acmesdk.Panel removed with no replacement API",
        }
    )
    client = FakeModelClient(responses=[give_up] * 10)
    bundle = _bundle(
        site=site,
        old_signatures={},
        new_signatures={},
        protected_paths=(),
        sdk_inventory=("acmesdk.Card",),
    )
    report = run_apply_loop(
        bundle,
        root=root,
        client=client,
        settings=_settings(),
        max_iterations=3,
        impact_sites=[site],
    )
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN
    assert report.results[0].attempts == 3
    assert "max iterations" in (report.results[0].error or "").lower() or (
        report.results[0].error or ""
    )
