"""New-SDK usage examples in the propose prompt (docstring Examples/Usage).

Uses only a made-up ``acmesdk`` package under a tmp dir. No real-world SDKs.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from test_apply import _EXERCISE, _settings

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, _new_usage_example, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import ContextPack, ImpactSite
from conduit.apply.prompts import propose_messages
from conduit.apply.signatures import (
    format_usage_example_block,
    usage_example_token_estimate,
    usage_examples_for,
)


def _acmesdk_wheel(tmp_path: Path) -> Path:
    """Fake new-SDK tree with an Examples: section on Client.send."""
    root = tmp_path / "wheel"
    pkg = root / "acmesdk"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .client import Client\n", encoding="utf-8")
    (pkg / "client.py").write_text(
        textwrap.dedent(
            '''\
            class Client:
                def send(self, value: int, *, mode: str = "fast") -> str:
                    """Deliver ``value`` to the service.

                    Parameters:
                        value: payload
                        mode: delivery mode

                    Examples:
                        >>> client = Client()
                        >>> client.send(42, mode="safe")
                        'ok'

                    Notes:
                        Prefer mode="safe" in production.
                    """
                    return "ok"

                def gone(self) -> None:
                    """No example section here."""
                    return None
            '''
        ),
        encoding="utf-8",
    )
    return root


def _long_example_wheel(tmp_path: Path) -> Path:
    """SDK whose Examples: section exceeds the prompt cap."""
    root = tmp_path / "long-wheel"
    pkg = root / "acmesdk"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .client import Client\n", encoding="utf-8")
    bloated = "\n".join(f"            >>> client.send({i})" for i in range(200))
    (pkg / "client.py").write_text(
        "class Client:\n"
        "    def send(self, value: int) -> str:\n"
        '        """Send.\n'
        "\n"
        "        Examples:\n"
        f"{bloated}\n"
        '        """\n'
        '        return "ok"\n',
        encoding="utf-8",
    )
    return root


def _fixtures(tmp_path: Path, wheel: Path) -> Path:
    """index.json pointing acmesdk==2.0.0 at ``wheel`` (a source tree)."""
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    # Store a relative path under fixtures so _artifact can resolve it.
    target = fixtures / "new"
    target.mkdir()
    # Copy package into fixtures/new/acmesdk
    import shutil

    shutil.copytree(wheel / "acmesdk", target / "acmesdk")
    (fixtures / "index.json").write_text(
        json.dumps({"packages": {"acmesdk": {"wheels": {"2.0.0": "new"}}}}),
        encoding="utf-8",
    )
    return fixtures


def _pack(*, usage: str = "", inventory: list[str] | None = None) -> ContextPack:
    return ContextPack(
        site=ImpactSite(
            path="mod.py",
            line=2,
            expr="client.old_send",
            dependency="acmesdk",
            from_version="1.0.0",
            to_version="2.0.0",
            change="old_send -> send",
            confidence="high",
            source="wheel",
            kind="renamed",
            symbol="acmesdk.Client.send",
        ),
        file_path="mod.py",
        imports="",
        function_name="broken",
        function_source="def broken(client):\n    return client.old_send(1)\n",
        function_start_line=1,
        function_end_line=2,
        full_source="def broken(client):\n    return client.old_send(1)\n",
        release_diff={},
        new_signature="",
        new_docstring="",
        sdk_inventory=list(inventory or []),
        new_usage_example=usage,
    )


def _payload() -> dict:
    return {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0.0",
                "to_version": "2.0.0",
                "change": "old_send renamed to send",
                "confidence": "high",
                "source": "wheel",
                "kind": "renamed",
                "symbol": "acmesdk.Client.send",
                "old": "old_send",
                "new": "send",
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 2,
                        "expr": "client.old_send",
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }


def test_extracts_examples_section_from_new_sdk(tmp_path: Path):
    wheel = _acmesdk_wheel(tmp_path)
    found = usage_examples_for(wheel, ["acmesdk.Client.send", "acmesdk.Client.gone"])
    assert list(found) == ["acmesdk.Client.send"]
    text = found["acmesdk.Client.send"]
    assert "client.send(42, mode=\"safe\")" in text
    assert "Parameters:" not in text
    assert "Notes:" not in text
    assert "Prefer mode" not in text


def test_usage_example_omitted_when_no_examples_section(tmp_path: Path):
    wheel = _acmesdk_wheel(tmp_path)
    assert usage_examples_for(wheel, ["acmesdk.Client.gone"]) == {}
    assert format_usage_example_block({}) == ""


def test_usage_example_is_capped(tmp_path: Path):
    wheel = _long_example_wheel(tmp_path)
    found = usage_examples_for(wheel, ["acmesdk.Client.send"])
    assert "acmesdk.Client.send" in found
    assert len(found["acmesdk.Client.send"]) <= 800
    assert found["acmesdk.Client.send"].endswith("…")


def test_propose_prompt_includes_usage_example_outside_json(tmp_path: Path):
    wheel = _acmesdk_wheel(tmp_path)
    examples = usage_examples_for(wheel, ["acmesdk.Client.send"])
    block = format_usage_example_block(examples)
    assert block.startswith("target_sdk_usage_example:")
    turns = propose_messages(_pack(usage=block))
    system, user = turns[0][1], turns[1][1]
    assert "target_sdk_usage_example" in system
    assert block in user
    # Outside the pretty-printed JSON object (same pattern as inventory).
    assert '"target_sdk_usage_example"' not in user
    assert "client.send(42, mode=\"safe\")" in user
    assert usage_example_token_estimate(block) >= 1


def test_propose_prompt_omits_empty_usage_example():
    turns = propose_messages(_pack(usage=""))
    user = turns[1][1]
    assert "target_sdk_usage_example" not in user


def test_apply_wires_usage_example_into_first_propose(tmp_path: Path):
    wheel = _acmesdk_wheel(tmp_path)
    fixtures = _fixtures(tmp_path, wheel)
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        "def broken(client):\n    return client.old_send(1)\n",
        encoding="utf-8",
    )
    good = json.dumps(
        {
            "function_source": "def broken(client):\n    return client.send(1, mode=\"safe\")\n",
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[good, "uses send with mode"])
    report = apply_sites(
        sites_from_payload(_payload()),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            test_cmd=_EXERCISE,
            client=client,
            fixtures=fixtures,
        ),
    )
    assert client.calls, (report.results[0].status, report.results[0].error)
    propose_users = [
        turn.content
        for call in client.calls
        for turn in call["turns"]
        if turn.role == "user" and "Context pack" in turn.content
    ]
    assert propose_users
    assert "target_sdk_usage_example:" in propose_users[0]
    assert "client.send(42, mode=\"safe\")" in propose_users[0]
    # Appears once in the first propose user message (compact block, not JSON field).
    assert propose_users[0].count("target_sdk_usage_example:") == 1


def test_new_usage_example_helper_reads_fixtures(tmp_path: Path):
    wheel = _acmesdk_wheel(tmp_path)
    fixtures = _fixtures(tmp_path, wheel)
    pack = _pack()
    config = ApplyConfig(root=tmp_path / "app", settings=_settings(), fixtures=fixtures)
    (config.root).mkdir(exist_ok=True)
    block = _new_usage_example(config, pack.site, pack)
    assert "target_sdk_usage_example:" in block
    assert "mode=\"safe\"" in block
