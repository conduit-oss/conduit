from __future__ import annotations

import json
from pathlib import Path

from conduit.apply.context import build_context_pack
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.prompts import propose_messages
from conduit.apply.signatures import signatures_for
from conduit.impact.api import diff_wheels, load_api
from conduit.impact.candidates import (
    MAX_SIGNATURE_CHARS,
    format_symbol_signature,
    pick_candidates,
)


def _write_pkg(root: Path, name: str, body: str) -> Path:
    pkg = root / name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(body, encoding="utf-8")
    return pkg


def _acmekit_draw_to_studio(tmp_path: Path) -> tuple[Path, Path]:
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmekit",
        "def draw(*, title, width=320):\n"
        "    return (title, width)\n",
    )
    _write_pkg(
        new_root,
        "acmekit",
        "class Frame:\n"
        "    def draw(self, *, title, width: int = 320):\n"
        "        return (title, width)\n"
        "\n"
        "class Studio:\n"
        "    def __init__(self, key):\n"
        "        self.frame = Frame()\n",
    )
    return old_root, new_root


def _acmekit_emit_to_pulse(tmp_path: Path) -> tuple[Path, Path]:
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmekit",
        "def emit(event, *, labels=None):\n"
        "    return (event, labels)\n",
    )
    _write_pkg(
        new_root,
        "acmekit",
        "class Pulse:\n"
        "    def emit(self, event, *, labels=None):\n"
        "        return (event, labels)\n",
    )
    return old_root, new_root


def test_r1_optional_params_render_with_defaults(tmp_path: Path):
    old_root, new_root = _acmekit_draw_to_studio(tmp_path)
    diff = diff_wheels(old_root, new_root)
    hit = next(
        (name, sig)
        for name, sig in diff.added_signatures.items()
        if name.endswith("frame.draw") or name.endswith("Frame.draw")
    )
    _name, sig = hit
    assert "width" in sig
    assert "=320" in sig.replace(" ", "") or "= 320" in sig
    pulse_old, pulse_new = _acmekit_emit_to_pulse(tmp_path / "pulse")
    pulse_diff = diff_wheels(pulse_old, pulse_new)
    pulse_sig = next(
        sig for name, sig in pulse_diff.added_signatures.items() if name.endswith("emit")
    )
    assert "labels" in pulse_sig
    assert "=None" in pulse_sig.replace(" ", "") or "= None" in pulse_sig


def test_r2_required_params_have_no_default(tmp_path: Path):
    old_root, new_root = _acmekit_draw_to_studio(tmp_path)
    diff = diff_wheels(old_root, new_root)
    sig = next(
        sig
        for name, sig in diff.added_signatures.items()
        if "frame.draw" in name or name.endswith("Frame.draw")
    )
    assert "title" in sig and "width" in sig
    after_title = sig.split("title", 1)[1]
    before_next = after_title.split(",", 1)[0] if "," in after_title else after_title.split(")", 1)[0]
    assert "=" not in before_next
    width_bit = sig.split("width", 1)[1].split(",", 1)[0].split(")", 1)[0]
    assert "=" in width_bit


def test_r3_varargs_and_positional_keyword_markers(tmp_path: Path):
    root = tmp_path / "pkg"
    _write_pkg(
        root,
        "acmesdk",
        "def build(a, /, b, *args, c, d=1, **kwargs):\n"
        "    return (a, b, args, c, d, kwargs)\n"
        "\n"
        "def shape(x, /, y, *, z, w=None):\n"
        "    return (x, y, z, w)\n",
    )
    api = load_api(root, include_private=True)
    build = format_symbol_signature(api["acmesdk.build"])
    assert "/" in build
    assert "*args" in build
    assert "**kwargs" in build
    assert "d=1" in build.replace(" ", "") or "d = 1" in build
    shape = format_symbol_signature(api["acmesdk.shape"])
    assert "/" in shape
    assert "*," in shape.replace(" ", "") or ", *" in shape
    assert "w=None" in shape.replace(" ", "") or "w = None" in shape


def test_r4_long_signature_not_silently_mid_parameter(tmp_path: Path):
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(old_root, "acmekit", "def sketch():\n    return 1\n")
    _write_pkg(
        new_root,
        "acmekit",
        "def paint(\n"
        "    name: str,\n"
        "    size: int = 10,\n"
        "    color: str = 'red',\n"
        "    opacity: float = 1.0,\n"
        "    scale: float = 1.0,\n"
        "    labels: list[str] | None = None,\n"
        "    meta: dict[str, str] | None = None,\n"
        "    debug: bool = False,\n"
        "):\n"
        "    return name\n",
    )
    diff = diff_wheels(old_root, new_root)
    sig = diff.added_signatures["acmekit.paint"]
    assert len(sig) <= MAX_SIGNATURE_CHARS
    assert "name" in sig and "size" in sig and "debug" in sig
    assert "=10" in sig.replace(" ", "") or "= 10" in sig
    assert "..." not in sig
    long_name = "acmekit." + ("Very" * 40) + "Client().paint"
    long_sig = (
        f"{long_name}(name: str, size: int = 10, color: str = 'red', "
        "opacity: float = 1.0, scale: float = 1.0, labels: list[str] | None = None, "
        "meta: dict[str, str] | None = None, debug: bool = False, "
        "extra1: int = 1, extra2: int = 2, extra3: int = 3, "
        "extra4: int = 4, extra5: int = 5, extra6: int = 6)"
    )
    assert len(long_sig) > MAX_SIGNATURE_CHARS
    cands = pick_candidates(
        "acmekit.paint",
        {long_name: long_sig},
        added_params={long_name: ("name", "size", "color")},
        old_params=("name",),
    )
    assert cands
    shown = str(cands[0]["signature"])
    assert "..." in shown
    assert shown.endswith(")")
    assert len(shown) <= MAX_SIGNATURE_CHARS
    assert not shown[: shown.rfind("...")].rstrip().endswith("=")


def test_r4_paren_defaults_truncate_at_param_boundary(tmp_path: Path):
    from conduit.impact.candidates import _params_from_signature, truncate_signature

    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(old_root, "acmesdk", "def dial(host):\n    return host\n")
    _write_pkg(
        new_root,
        "acmesdk",
        "class Foo:\n"
        "    pass\n"
        "\n"
        "def connect(\n"
        "    host: str,\n"
        "    timeout: tuple[int, int] = (5, 30),\n"
        "    factory=Foo(),\n"
        "    note: str = 'end)',\n"
        "    extra0: int = 0,\n"
        "    extra1: int = 1,\n"
        "    extra2: int = 2,\n"
        "    extra3: int = 3,\n"
        "    extra4: int = 4,\n"
        "    extra5: int = 5,\n"
        "    extra6: int = 6,\n"
        "    extra7: int = 7,\n"
        "    extra8: int = 8,\n"
        "    extra9: int = 9,\n"
        "    extra10: int = 10,\n"
        "    extra11: int = 11,\n"
        "    extra12: int = 12,\n"
        "    extra13: int = 13,\n"
        "    extra14: int = 14,\n"
        "    extra15: int = 15,\n"
        "):\n"
        "    return host\n",
    )
    diff = diff_wheels(old_root, new_root)
    full = diff.added_signatures["acmesdk.connect"]
    assert "timeout" in full
    assert "(5, 30)" in full or "(5,30)" in full.replace(" ", "")
    assert "Foo()" in full
    assert "end)" in full
    names = _params_from_signature(full)
    assert "timeout" in names and "factory" in names and "note" in names
    assert "host" in names
    assert ")" not in names
    long_name = "acmesdk." + ("Service" * 25) + "().connect"
    long_sig = (
        f"{long_name}(host: str, timeout: tuple[int, int]=(5, 30), factory=Foo(), "
        "note: str='end)', "
        + ", ".join(f"field_{i}: list[str]=['x({i})']" for i in range(30))
        + ")"
    )
    assert len(long_sig) > MAX_SIGNATURE_CHARS
    truncated = truncate_signature(long_sig)
    assert len(truncated) <= MAX_SIGNATURE_CHARS
    assert "..." in truncated
    assert truncated.endswith(")")
    assert "(5, 30)" in truncated or "timeout" in truncated
    cands = pick_candidates(
        "acmesdk.connect",
        {long_name: long_sig},
        added_params={long_name: ("host", "timeout", "factory", "note")},
        old_params=("host",),
    )
    assert cands
    shown = str(cands[0]["signature"])
    assert len(shown) <= MAX_SIGNATURE_CHARS
    assert "..." in shown
    parsed = _params_from_signature(long_sig)
    assert "timeout" in parsed and "factory" in parsed and "note" in parsed
    assert "host" in parsed
    assert ")" not in parsed


def test_r5_apply_prompt_new_and_candidate_signatures_match(tmp_path: Path):
    old_root, new_root = _acmekit_draw_to_studio(tmp_path)
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmekit.draw",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmekit.draw"),
        call_kwargs=("title", "width"),
    )
    assert cands
    draw = next(
        row
        for row in cands
        if str(row["symbol"]).endswith("frame.draw") or str(row["symbol"]).endswith("Frame.draw")
    )
    symbol = str(draw["symbol"])
    expected_sig = diff.added_signatures[symbol]
    from conduit.impact.candidates import truncate_signature as _trunc

    assert draw["signature"] == expected_sig or draw["signature"] == _trunc(expected_sig)
    assert "=320" in str(draw["signature"]).replace(" ", "") or "= 320" in str(draw["signature"])
    app = tmp_path / "app"
    app.mkdir()
    (app / "boot.py").write_text(
        "import acmekit\n\ndef boot(title):\n    return acmekit.draw(title=title)\n",
        encoding="utf-8",
    )
    payload = {
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "acmekit.draw removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.draw",
                "old": "acmekit.draw",
                "new": symbol,
                "candidates": [dict(row) for row in cands],
                "sites": [
                    {
                        "path": "boot.py",
                        "line": 3,
                        "expr": "acmekit.draw",
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                ],
            }
        ]
    }
    sites = sites_from_payload(payload)
    pack = build_context_pack(app, sites[0])
    assert pack.new_signature == symbol
    assert pack.release_diff["new"] == symbol
    prompt_cand = next(
        row
        for row in pack.candidates
        if str(row["symbol"]) == symbol
    )
    assert prompt_cand["signature"] == draw["signature"]
    assert prompt_cand["signature"] == diff.added_signatures[pack.new_signature] or (
        prompt_cand["signature"] == _trunc(diff.added_signatures[pack.new_signature])
    )
    messages = propose_messages(pack)
    user = messages[1][1]
    body = user.split("Context pack (JSON):\n", 1)[1].split("\n\n", 1)[0]
    data = json.loads(body)
    assert data["new_signature"] == symbol
    shown = next(row for row in data["candidates"] if str(row["symbol"]) == symbol)
    assert shown["signature"] == draw["signature"]
    assert "=320" in str(shown["signature"]).replace(" ", "") or "= 320" in str(shown["signature"])
    release_cands = data["release_diff"]["candidates"]
    assert any(
        str(row.get("symbol")) == symbol and str(row.get("signature")) == str(shown["signature"])
        for row in release_cands
    )
    from_wheel = signatures_for(new_root, ["acmekit.Frame.draw"])
    assert from_wheel
    wheel_text = next(iter(from_wheel.values()))
    assert "=320" in wheel_text.replace(" ", "") or "= 320" in wheel_text
    assert "width" in wheel_text and "title" in wheel_text


def test_r6_candidate_ranking_unchanged(tmp_path: Path):
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmesdk",
        "class Completion:\n"
        "    @classmethod\n"
        "    def create(cls, *, prompt: str, temperature: float = 0.0):\n"
        "        return prompt\n",
    )
    _write_pkg(
        new_root,
        "acmesdk",
        "class Completions:\n"
        "    def create(self, *, messages: list[dict[str, str]], temperature: float = 0.0):\n"
        "        return messages\n"
        "\n"
        "class Client:\n"
        "    def __init__(self) -> None:\n"
        "        self.completions = Completions()\n"
        "\n"
        "def helper(x: int):\n"
        "    return x\n"
        "\n"
        "class Unrelated:\n"
        "    def create(self, *, other: str):\n"
        "        return other\n",
    )
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmesdk.Completion.create",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmesdk.Completion.create"),
        call_kwargs=("prompt", "temperature"),
    )
    expected_symbols = [
        "acmesdk.Client().completions.create",
        "acmesdk.Unrelated().create",
        "acmesdk.Completions",
    ]
    assert [row["symbol"] for row in cands] == expected_symbols
    top = cands[0]
    assert "temperature" in str(top["signature"])
    assert "=0.0" in str(top["signature"]).replace(" ", "") or "= 0.0" in str(top["signature"])
    assert "messages" in str(top["signature"])
