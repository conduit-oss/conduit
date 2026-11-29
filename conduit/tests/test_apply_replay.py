"""Replay harness for the apply propose step (acmekit fixtures only)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.models import ContextPack, SiteResult, SiteStatus
from conduit.apply.prompts import propose_messages
from conduit.apply.replay import (
    dry_run,
    estimate_tokens,
    live_run,
    load_packs,
    main,
    reject_unknown_sdk_imports,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "apply-replay"
ACMEKIT = FIXTURES / "acmekit_rename.json"


def _settings(**kwargs: object) -> TokenFactorySettings:
    return TokenFactorySettings(
        base_url="https://example.test/v1/",
        api_key="test-key-not-real",
        model="test-large",
        model_small="test-small",
        max_tokens_per_site=8000,
        max_attempts=3,
        **kwargs,  # type: ignore[arg-type]
    )


def _edit(source: str, *, imports: list[str] | None = None) -> str:
    return json.dumps({"function_source": source, "new_imports": imports or []})


def test_from_replay_round_trip_matches_fixture():
    data = json.loads(ACMEKIT.read_text(encoding="utf-8"))
    pack = ContextPack.from_replay(data)
    assert pack.site.dependency == "acmekit"
    assert pack.site.line == 5
    assert "complete" in pack.function_source
    assert pack.sdk_allowlist
    assert pack.sdk_inventory
    rebuilt = ContextPack.from_replay(pack.replay_dict())
    assert rebuilt.function_source == pack.function_source
    assert rebuilt.full_source == pack.full_source
    assert rebuilt.sdk_allowlist == pack.sdk_allowlist


def test_dry_messages_byte_identical_to_propose_messages():
    pack = ContextPack.from_replay(json.loads(ACMEKIT.read_text(encoding="utf-8")))
    expected = propose_messages(pack)
    result = dry_run(pack)
    assert result.messages == expected
    assert result.tokens == estimate_tokens(expected)
    # Feedback path must also match.
    with_fb = propose_messages(pack, feedback="imports: unknown names from acmekit")
    assert dry_run(pack, feedback="imports: unknown names from acmekit").messages == with_fb


def test_site_result_to_dict_includes_replay_block():
    pack = ContextPack.from_replay(json.loads(ACMEKIT.read_text(encoding="utf-8")))
    result = SiteResult(
        site=pack.site,
        status=SiteStatus.NEEDS_HUMAN,
        context=pack,
        error="imports: unknown names",
    )
    payload = result.to_dict()
    assert "replay" in payload
    assert payload["replay"]["function_source"] == pack.function_source
    assert payload["replay"]["sdk_allowlist"] == pack.sdk_allowlist
    reloaded = ContextPack.from_replay(payload)
    assert propose_messages(reloaded) == propose_messages(pack)


def test_load_packs_from_apply_json(tmp_path: Path):
    pack = ContextPack.from_replay(json.loads(ACMEKIT.read_text(encoding="utf-8")))
    apply_json = {
        "results": [
            SiteResult(site=pack.site, status=SiteStatus.DRY_RUN, context=pack).to_dict()
        ],
        "tokens_used": 0,
    }
    path = tmp_path / "apply.json"
    path.write_text(json.dumps(apply_json), encoding="utf-8")
    loaded = load_packs(path)
    assert len(loaded) == 1
    assert loaded[0][1].function_source == pack.function_source


def test_load_packs_directory():
    packs = load_packs(FIXTURES)
    assert packs
    assert any(pack.site.dependency == "acmekit" for _label, pack in packs)


def test_live_bad_import_then_good_fix(tmp_path: Path):
    pack = ContextPack.from_replay(json.loads(ACMEKIT.read_text(encoding="utf-8")))
    bad = _edit(
        "def run(prompt: str) -> str:\n    return FakeClient().generate(prompt)\n",
        imports=["from acmekit import FakeClient"],
    )
    good = _edit(
        "def run(prompt: str) -> str:\n    return Client().generate(prompt)\n",
        imports=[],
    )
    client = FakeModelClient(responses=[bad, good])
    result = live_run(
        pack,
        client,
        settings=_settings(),
        max_attempts=3,
    )
    assert result.gate_passed
    assert result.attempts == 2
    assert len(result.attempt_records) == 2
    first, second = result.attempt_records
    assert first.gate_passed is False
    assert "FakeClient" in first.gate_feedback
    assert "imports:" in first.gate_feedback
    assert second.gate_passed is True
    assert "generate" in second.function_diff
    # Second propose must have received gate feedback from the first failure.
    assert "FakeClient" in client.calls[1]["turns"][-1].content


def test_reject_unknown_sdk_imports_helper():
    pack = ContextPack.from_replay(json.loads(ACMEKIT.read_text(encoding="utf-8")))
    with pytest.raises(Exception) as excinfo:
        reject_unknown_sdk_imports(
            pack,
            "from acmekit import FakeClient\n\ndef run(p):\n    return FakeClient().generate(p)\n",
        )
    assert "FakeClient" in str(excinfo.value)


def test_cli_dry_exit_zero(capsys):
    code = main(["--dry", str(ACMEKIT)])
    captured = capsys.readouterr()
    assert code == 0
    assert "===== system =====" in captured.out
    assert "token_estimate:" in captured.out
    assert "test-key" not in captured.out
    assert "NEBIUS" not in captured.out or "NEBIUS_API_KEY" not in captured.out


def test_cli_live_with_stub(monkeypatch, capsys):
    good = _edit(
        "def run(prompt: str) -> str:\n    return Client().generate(prompt)\n"
    )
    fake = FakeModelClient(responses=[good])

    class _StubSettings(TokenFactorySettings):
        @classmethod
        def from_env(cls, **kwargs):  # type: ignore[override]
            return _settings()

    monkeypatch.setattr("conduit.apply.replay.TokenFactorySettings", _StubSettings)
    monkeypatch.setattr(
        "conduit.apply.replay._build_client", lambda _settings: fake
    )
    code = main(["--live", str(ACMEKIT), "--attempts", "2"])
    captured = capsys.readouterr()
    assert code == 0
    assert "gate=pass" in captured.out
    assert "summary" in captured.out
    assert "app.py:5" in captured.out
    assert "test-key" not in captured.out


def test_minimal_site_fixture_without_nested_site(tmp_path: Path):
    path = tmp_path / "bare.json"
    path.write_text(
        json.dumps(
            {
                "file_path": "mod.py",
                "full_source": "from acmesdk import Api\n\ndef f():\n    return Api().old()\n",
                "imports": "from acmesdk import Api",
                "function_name": "f",
                "function_source": "def f():\n    return Api().old()\n",
                "function_start_line": 3,
                "function_end_line": 4,
                "flagged_line": 4,
                "flagged_expr": "Api().old()",
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "Api.old removed",
                "release_diff": {"kind": "removed"},
                "new_signature": "",
                "new_docstring": "",
                "candidates": [],
                "sdk_inventory": ["acmesdk.Api", "acmesdk.Api.new"],
                "sdk_allowlist": ["acmesdk", "acmesdk.Api", "acmesdk.Api.new"],
            }
        ),
        encoding="utf-8",
    )
    packs = load_packs(path)
    assert len(packs) == 1
    assert packs[0][1].site.dependency == "acmesdk"
    messages = propose_messages(packs[0][1])
    assert messages[0][0] == "system"
