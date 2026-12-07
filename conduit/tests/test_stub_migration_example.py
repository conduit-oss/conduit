from __future__ import annotations

import ast
import json
import shutil
import textwrap
from pathlib import Path

from test_apply import _EXERCISE, _settings

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, _new_usage_example, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import ContextPack, ImpactSite, SiteStatus
from conduit.apply.prompts import propose_messages
from conduit.apply.signatures import (
    format_usage_example_block,
    usage_example_token_estimate,
)
from conduit.impact.api import _MAX_STUB_TEXT, diff_wheels, stub_body_text
from conduit.impact.run import collect_impacts
from conduit.outside_in.analyze import analyze_repo


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def _stub_trees(tmp_path: Path) -> tuple[Path, Path]:
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmekit" / "__init__.py",
        """
        def make_index(name, size):
            return {"name": name, "size": size}
        """,
    )
    (new / "acmekit").mkdir(parents=True, exist_ok=True)
    (new / "acmekit" / "__init__.py").write_text(
        "from .hub import Hub, Plan\n"
        "\n"
        "def make_index(*args, **kwargs):\n"
        '    example = """from acmekit import Hub, Plan\n'
        "hub = Hub(key='K')\n"
        "hub.make_index(name='n', size=3, plan=Plan(tier='basic'))\n"
        '"""\n'
        '    raise AttributeError("make_index moved onto Hub. Example:" + example)\n',
        encoding="utf-8",
    )
    _write(
        new / "acmekit" / "hub.py",
        """
        class Plan:
            def __init__(self, tier):
                self.tier = tier

        class Hub:
            def __init__(self, key):
                self.key = key

            def make_index(self, name, size, plan):
                return {"name": name, "size": size, "plan": plan.tier}
        """,
    )
    return old, new


def _fixtures(tmp_path: Path, old: Path, new: Path) -> Path:
    fixtures = tmp_path / "fixtures"
    wheels = fixtures / "wheels"
    wheels.mkdir(parents=True)
    shutil.copytree(old / "acmekit", wheels / "acmekit-1.0.0" / "acmekit")
    shutil.copytree(new / "acmekit", wheels / "acmekit-2.0.0" / "acmekit")
    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    "acmekit": {
                        "from": "1.0.0",
                        "to": "2.0.0",
                        "wheels": {
                            "1.0.0": "wheels/acmekit-1.0.0",
                            "2.0.0": "wheels/acmekit-2.0.0",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return fixtures


def _consumer(tmp_path: Path) -> Path:
    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmekit

            def run():
                return acmekit.make_index(name="idx", size=3)
            """
        ),
        encoding="utf-8",
    )
    (repo / "requirements.txt").write_text("acmekit==1.0.0\n", encoding="utf-8")
    return repo


def _good_edit() -> str:
    return json.dumps(
        {
            "function_source": (
                "def run():\n"
                "    hub = Hub(key='K')\n"
                "    return hub.make_index(name='idx', size=3, plan=Plan(tier='basic'))\n"
            ),
            "new_imports": ["from acmekit import Hub, Plan"],
        }
    )


def _bad_edit() -> str:
    return json.dumps(
        {
            "function_source": (
                "def run():\n"
                "    hub = Hub(key='K')\n"
                "    return hub.make_index(name='idx', size=3, plan={})\n"
            ),
            "new_imports": ["from acmekit import Hub"],
        }
    )


def _payload(*, stub_text: str = "", symbol: str = "acmekit.make_index") -> dict:
    item = {
        "dependency": "acmekit",
        "from_version": "1.0.0",
        "to_version": "2.0.0",
        "change": "make_index removed",
        "confidence": "high",
        "source": "wheel",
        "kind": "removed",
        "symbol": symbol,
        "old": symbol,
        "new": "",
        "candidates": [
            {"symbol": "acmekit.Hub.make_index", "signature": "make_index(self, name, size, plan)"},
            {"symbol": "acmekit.Hub", "signature": "Hub(key)"},
            {"symbol": "acmekit.Plan", "signature": "Plan(tier)"},
        ],
        "sites": [
            {
                "path": "mod.py",
                "line": 4,
                "expr": "acmekit.make_index",
                "confidence": "high",
                "via_wrapper": False,
            }
        ],
    }
    if stub_text:
        item["stub_text"] = stub_text
    return {
        "dependency": "acmekit",
        "impacts": [item],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }


def _example_stub_text() -> str:
    return (
        "from acmekit import Hub, Plan\n"
        "hub = Hub(key='K')\n"
        "hub.make_index(name='n', size=3, plan=Plan(tier='basic'))\n"
        "make_index moved onto Hub. Example:"
    )


def _fixed(status: SiteStatus) -> bool:
    return status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
        SiteStatus.FIXED_NEEDS_REVIEW,
    }


def test_impact_row_carries_stub_example(tmp_path: Path):
    old, new = _stub_trees(tmp_path)
    fixtures = _fixtures(tmp_path, old, new)
    repo = _consumer(tmp_path)
    service_map = analyze_repo(repo, service="acmekit")
    impacts, _diffed, _notes = collect_impacts(
        repo,
        service_map,
        fixtures=fixtures,
        dep="acmekit",
        from_version="1.0.0",
        to_version="2.0.0",
        allow_network=False,
    )
    removed = [
        item for item in impacts if item.kind == "removed" and item.symbol.endswith(".make_index")
    ]
    assert removed, impacts
    row = removed[0]
    assert "Plan(tier='basic')" in row.stub_text
    payload = row.to_dict()
    assert "stub_text" in payload
    assert "Plan(tier='basic')" in payload["stub_text"]


def test_propose_prompt_includes_stub_example_once_across_retries(tmp_path: Path):
    stub = _example_stub_text()
    root = _consumer(tmp_path)
    block = format_usage_example_block({"acmekit.make_index": stub})
    assert "Plan(tier='basic')" in block
    usage_tokens = usage_example_token_estimate(block)
    assert usage_tokens >= 1

    propose_n = {"n": 0}

    def respond(turns, model=None):
        user = next(turn.content for turn in turns if turn.role == "user")
        assert "target_sdk_usage_example:" in user
        assert user.count("target_sdk_usage_example:") == 1
        assert "Plan(tier='basic')" in user
        propose_n["n"] += 1
        if propose_n["n"] == 1:
            return _bad_edit()
        return _good_edit()

    client = FakeModelClient(responses=[respond, respond, "uses Plan"])
    report = apply_sites(
        sites_from_payload(_payload(stub_text=stub)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3, max_tokens_per_site=8000),
            write=True,
            test_cmd=_EXERCISE,
            client=client,
            site_cleared=lambda _root, _site, text: "Plan(" in text and "plan={}" not in text,
        ),
    )
    propose_users = [
        turn.content
        for call in client.calls
        for turn in call["turns"]
        if turn.role == "user" and "Context pack" in turn.content
    ]
    assert len(propose_users) >= 2
    for user in propose_users:
        assert user.count("target_sdk_usage_example:") == 1
        assert "Plan(tier='basic')" in user
    assert _fixed(report.results[0].status)

    first_chars = sum(len(m.content) for m in client.calls[0]["turns"])
    second_chars = sum(len(m.content) for m in client.calls[1]["turns"])
    first_prompt = max(1, first_chars // 4)
    second_prompt = max(1, second_chars // 4)
    once = first_prompt + max(1, second_prompt - usage_tokens)
    double = first_prompt + second_prompt
    assert once < double
    assert once <= 8000


def test_end_to_end_fix_uses_stub_example(tmp_path: Path):
    old, new = _stub_trees(tmp_path)
    fixtures = _fixtures(tmp_path, old, new)
    root = _consumer(tmp_path)
    service_map = analyze_repo(root, service="acmekit")
    impacts, _diffed, _notes = collect_impacts(
        root,
        service_map,
        fixtures=fixtures,
        dep="acmekit",
        from_version="1.0.0",
        to_version="2.0.0",
        allow_network=False,
    )
    payload = {
        "dependency": "acmekit",
        "impacts": [item.to_dict() for item in impacts],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    assert any("Plan(tier='basic')" in (item.get("stub_text") or "") for item in payload["impacts"])

    def respond(turns, model=None):
        user = next(turn.content for turn in turns if turn.role == "user")
        if "Plan(tier='basic')" in user:
            return _good_edit()
        return _bad_edit()

    client = FakeModelClient(responses=[respond, "uses Hub.make_index with Plan"])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            test_cmd=_EXERCISE,
            client=client,
            fixtures=fixtures,
            site_cleared=lambda _root, _site, text: "Plan(" in text,
        ),
    )
    result = report.results[0]
    assert _fixed(result.status)
    patched = (root / "mod.py").read_text(encoding="utf-8")
    assert "Plan(" in patched


def test_no_block_without_stub_example_or_plain_removal(tmp_path: Path):
    root = _consumer(tmp_path)
    client = FakeModelClient(responses=[_bad_edit(), "why"])
    apply_sites(
        sites_from_payload(_payload(stub_text="")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            test_cmd=_EXERCISE,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    propose_users = [
        turn.content
        for call in client.calls
        for turn in call["turns"]
        if turn.role == "user" and "Context pack" in turn.content
    ]
    assert propose_users
    assert "target_sdk_usage_example:" not in propose_users[0]

    old = tmp_path / "plain-old"
    new = tmp_path / "plain-new"
    _write(old / "acmekit" / "__init__.py", "def make_index(name, size):\n    return name\n")
    _write(new / "acmekit" / "__init__.py", "def other():\n    return 1\n")
    diff = diff_wheels(old, new)
    assert getattr(diff, "stub_text", {}) == {}

    pack = ContextPack(
        site=ImpactSite(
            path="mod.py",
            line=4,
            expr="acmekit.make_index",
            dependency="acmekit",
            from_version="1.0.0",
            to_version="2.0.0",
            change="make_index removed",
            confidence="high",
            source="wheel",
            kind="removed",
            symbol="acmekit.make_index",
            stub_text="",
        ),
        file_path="mod.py",
        imports="",
        function_name="run",
        function_source="def run():\n    return acmekit.make_index(name='idx', size=3)\n",
        function_start_line=1,
        function_end_line=2,
        full_source="import acmekit\n\ndef run():\n    return acmekit.make_index(name='idx', size=3)\n",
        release_diff={},
        new_signature="",
        new_docstring="",
    )
    config = ApplyConfig(root=root, settings=_settings())
    assert _new_usage_example(config, pack.site, pack) == ""
    turns = propose_messages(pack)
    assert "target_sdk_usage_example" not in turns[1][1]


def test_stub_text_is_capped(tmp_path: Path):
    old = tmp_path / "cap-old"
    new = tmp_path / "cap-new"
    bloated = "x" * (_MAX_STUB_TEXT + 400)
    _write(old / "acmekit" / "__init__.py", "def make_index(name):\n    return name\n")
    _write(
        new / "acmekit" / "__init__.py",
        f'''
        def make_index(*args, **kwargs):
            example = """{bloated}"""
            raise AttributeError("gone " + example)
        ''',
    )
    diff = diff_wheels(old, new)
    texts = getattr(diff, "stub_text", {}) or {}
    assert texts
    value = next(iter(texts.values()))
    assert len(value) <= _MAX_STUB_TEXT
    assert value.endswith("…")
    tree = ast.parse((new / "acmekit" / "__init__.py").read_text(encoding="utf-8"))
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef))
    assert len(stub_body_text(fn)) <= _MAX_STUB_TEXT


def test_stub_without_example_strings_produces_no_block(tmp_path: Path):
    old = tmp_path / "bare-old"
    new = tmp_path / "bare-new"
    _write(old / "acmekit" / "__init__.py", "def make_index(name):\n    return name\n")
    _write(
        new / "acmekit" / "__init__.py",
        """
        def make_index(*args, **kwargs):
            raise AttributeError(str(args))
        """,
    )
    diff = diff_wheels(old, new)
    texts = getattr(diff, "stub_text", {}) or {}
    assert texts == {}
    root = _consumer(tmp_path)
    client = FakeModelClient(responses=[_bad_edit(), "why"])
    apply_sites(
        sites_from_payload(_payload(stub_text="")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            test_cmd=_EXERCISE,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    user = next(
        turn.content
        for call in client.calls
        for turn in call["turns"]
        if turn.role == "user" and "Context pack" in turn.content
    )
    assert "target_sdk_usage_example:" not in user
