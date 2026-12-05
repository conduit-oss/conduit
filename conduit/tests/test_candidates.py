"""Replacement candidates from recorded wheel diffs (no vendor tables)."""

from __future__ import annotations

from pathlib import Path

import pytest

from conduit.impact.api import diff_wheels
from conduit.impact.candidates import (
    MAX_CANDIDATES,
    needs_replacement_candidates,
    pick_candidates,
    symbol_tokens,
)

REPO = Path(__file__).resolve().parents[2]
WHEELS = REPO / "conduit" / "fixtures" / "impact" / "wheels"
# Kept outside impact/wheels so evidence classifier vendor/API scans stay stable.
APPLY_WHEELS = REPO / "conduit" / "fixtures" / "apply" / "wheels"
OLD = WHEELS / "SQLAlchemy-1.4.52-cp310-cp310-macosx_11_0_x86_64.whl"
NEW = WHEELS / "sqlalchemy-2.1.4-py3-none-any.whl"
OAI_OLD = APPLY_WHEELS / "openai-0.28.1-py3-none-any.whl"
OAI_NEW = APPLY_WHEELS / "openai-1.51.0-py3-none-any.whl"


def test_pick_candidates_shares_tokens_and_caps():
    added = {
        "lib.chat.completions.Completions.create": "lib.chat.completions.Completions.create(self, *, messages)",
        "lib.unrelated.helper": "lib.unrelated.helper()",
        "lib.chat.Completions.create": "lib.chat.Completions.create(self)",
        "lib.embeddings.create": "lib.embeddings.create(self, input)",
    }
    # Pad with noise that shares nothing.
    for i in range(20):
        added[f"lib.noise.fn{i}"] = f"lib.noise.fn{i}()"
    cands = pick_candidates("lib.ChatCompletion.create", added)
    assert 1 <= len(cands) <= MAX_CANDIDATES
    symbols = [row["symbol"] for row in cands]
    assert any("create" in name and "chat" in name.lower() for name in symbols)
    assert all("noise" not in row["symbol"] for row in cands)
    assert all("signature" in row and row["signature"] for row in cands)
    # Stronger token overlap ranks first.
    assert "chat" in symbols[0].lower() and "create" in symbols[0]


def test_needs_replacement_candidates_only_when_new_missing():
    assert needs_replacement_candidates(kind="removed", new="")
    assert needs_replacement_candidates(kind="renamed", new="")
    assert not needs_replacement_candidates(kind="removed", new="replacement")
    assert not needs_replacement_candidates(kind="param_renamed", new="")
    assert not needs_replacement_candidates(kind="response_shape", new="model")


@pytest.mark.timeout(180)
def test_candidates_from_recorded_sqlalchemy_wheels():
    assert OLD.is_file() and NEW.is_file()
    diff = diff_wheels(OLD, NEW)
    assert getattr(diff, "added_signatures", None)
    removed = [item for item in diff if item.kind == "removed" and item.symbol]
    assert removed
    # Prefer a removal whose tokens overlap an added symbol (exercise the scorer).
    hit = None
    for item in removed:
        cands = pick_candidates(item.symbol, diff.added_signatures)
        if cands:
            hit = (item, cands)
            break
    assert hit is not None, (
        "expected at least one removed symbol with token-sharing adds"
    )
    item, cands = hit
    assert len(cands) <= MAX_CANDIDATES
    want = symbol_tokens(item.symbol)
    for row in cands:
        assert row["symbol"] in diff.added_signatures
        assert want & symbol_tokens(row["symbol"])
        assert row["signature"]


@pytest.mark.timeout(180)
def test_openai_chat_completions_create_in_top_candidates():
    """Recorded openai 0.28.1 -> 1.51.0: Completions.create beats TypedDict noise."""
    assert OAI_OLD.is_file() and OAI_NEW.is_file()
    diff = diff_wheels(OAI_OLD, OAI_NEW)
    assert any(
        "completions.create" in name.lower() and "chat" in name.lower()
        for name in diff.added_signatures
    ), sorted(n for n in diff.added_signatures if "completion" in n.lower())[:20]
    cands = pick_candidates(
        "openai.ChatCompletion.create",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("openai.ChatCompletion.create"),
        call_kwargs=("model", "messages"),
    )
    assert cands
    top = [row["symbol"] for row in cands[:3]]
    assert any(
        "completions.create" in name.lower() and "chat" in name.lower() for name in top
    ), top


def test_param_overlap_ranks_rename_over_token_noise(tmp_path: Path):
    """fetch(id, timeout) -> retrieve(id, timeout) wins over fetch_config noise."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    for root in (old_root, new_root):
        pkg = root / "acme"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text(
            "from .client import Client\n", encoding="utf-8"
        )
    (old_root / "acme" / "client.py").write_text(
        "class Client:\n    def fetch(self, id, timeout=None):\n        return id\n",
        encoding="utf-8",
    )
    (new_root / "acme" / "client.py").write_text(
        "class Client:\n"
        "    def retrieve(self, id, timeout=None):\n"
        "        return id\n"
        "    def fetch_config(self):\n"
        "        return {}\n"
        "\n"
        "class FetchConfig:\n"
        "    pass\n",
        encoding="utf-8",
    )
    diff = diff_wheels(old_root, new_root)
    removed = "acme.client.Client.fetch"
    assert removed not in {item.symbol for item in diff if item.kind == "added"}
    assert any(name.endswith("Client().retrieve") for name in diff.added_signatures)
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed) or ("id", "timeout"),
        call_kwargs=("id", "timeout"),
    )
    assert cands
    assert cands[0]["symbol"].endswith("Client().retrieve"), [
        row["symbol"] for row in cands
    ]


def test_plural_fold_and_leaf_prefer_callable_params():
    added = {
        "lib.types.chat.completion_create_params.CompletionCreateParamsBase": (
            "lib.types.chat.completion_create_params.CompletionCreateParamsBase()"
        ),
        "lib.resources.chat.completions.Completions.create": (
            "lib.resources.chat.completions.Completions.create(*, messages, model)"
        ),
    }
    added_params = {
        "lib.types.chat.completion_create_params.CompletionCreateParamsBase": (),
        "lib.resources.chat.completions.Completions.create": ("messages", "model"),
    }
    cands = pick_candidates(
        "lib.ChatCompletion.create",
        added,
        added_params=added_params,
        call_kwargs=("messages", "model"),
    )
    assert cands[0]["symbol"].endswith("Completions.create")


def _write_pkg(root: Path, name: str, body: str) -> Path:
    pkg = root / name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(body, encoding="utf-8")
    return pkg


def _write(root: Path, rel: str, body: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _acmekit_chat_migration(tmp_path: Path) -> tuple[Path, Path]:
    """1.0 Chat.create/acreate + errors → 2.0 Client/AsyncClient + public RateLimit."""
    old_root = tmp_path / "acmekit-old"
    new_root = tmp_path / "acmekit-new"
    _write(
        old_root,
        "acmekit/__init__.py",
        "from .chat import Chat\nfrom . import errors\n",
    )
    _write(
        old_root,
        "acmekit/chat.py",
        "class Chat:\n"
        "    @classmethod\n"
        "    def create(cls, *, model, messages):\n"
        "        return {'ok': True}\n"
        "    @classmethod\n"
        "    async def acreate(cls, *, model, messages):\n"
        "        return {'ok': True}\n",
    )
    _write(
        old_root,
        "acmekit/errors.py",
        "class RateLimit(Exception):\n"
        "    pass\n"
        "\n"
        "class Unavailable(Exception):\n"
        "    pass\n",
    )
    _write(
        new_root,
        "acmekit/__init__.py",
        "from ._client import Client, AsyncClient\n"
        "from ._exceptions import RateLimit, APIError\n"
        "__all__ = ['Client', 'AsyncClient', 'RateLimit', 'APIError']\n",
    )
    _write(
        new_root,
        "acmekit/_exceptions.py",
        "class RateLimit(Exception):\n"
        "    pass\n"
        "\n"
        "class APIError(Exception):\n"
        "    pass\n",
    )
    _write(new_root, "acmekit/resources/__init__.py", "")
    _write(
        new_root,
        "acmekit/resources/chat/__init__.py",
        "from .completions import Completions, AsyncCompletions, BetaCompletions\n"
        "\n"
        "class Chat:\n"
        "    def __init__(self):\n"
        "        self.completions = Completions()\n"
        "\n"
        "class AsyncChat:\n"
        "    def __init__(self):\n"
        "        self.completions = AsyncCompletions()\n"
        "\n"
        "class BetaChat:\n"
        "    def __init__(self):\n"
        "        self.completions = BetaCompletions()\n",
    )
    _write(
        new_root,
        "acmekit/resources/chat/completions.py",
        "class Completions:\n"
        "    def create(self, *, model, messages):\n"
        "        return {'ok': True}\n"
        "\n"
        "class AsyncCompletions:\n"
        "    async def create(self, *, model, messages):\n"
        "        return {'ok': True}\n"
        "\n"
        "class BetaCompletions:\n"
        "    def create(self, *, model, messages):\n"
        "        return {'ok': True}\n",
    )
    _write(
        new_root,
        "acmekit/resources/embeddings.py",
        "class Embeddings:\n"
        "    def create(self, *, input):\n"
        "        return {'data': []}\n",
    )
    _write(
        new_root,
        "acmekit/resources/beta.py",
        "from .chat import BetaChat\n"
        "\n"
        "class Beta:\n"
        "    def __init__(self):\n"
        "        self.chat = BetaChat()\n",
    )
    _write(
        new_root,
        "acmekit/_client.py",
        "from .resources.chat import Chat, AsyncChat\n"
        "from .resources.embeddings import Embeddings\n"
        "from .resources.beta import Beta\n"
        "\n"
        "class Client:\n"
        "    def __init__(self):\n"
        "        self.chat = Chat()\n"
        "        self.beta = Beta()\n"
        "        self.embeddings = Embeddings()\n"
        "\n"
        "class AsyncClient:\n"
        "    def __init__(self):\n"
        "        self.chat = AsyncChat()\n",
    )
    _write(new_root, "acmekit/types/__init__.py", "")
    _write(
        new_root,
        "acmekit/types/chat.py",
        "class Completion:\n"
        "    @classmethod\n"
        "    def construct(cls, **kwargs):\n"
        "        return cls()\n"
        "    def to_json(self):\n"
        "        return '{}'\n"
        "    def to_dict(self):\n"
        "        return {}\n"
        "    def model_dump(self):\n"
        "        return {}\n"
        "    def copy(self):\n"
        "        return self\n"
        "\n"
        "class CompletionAudio:\n"
        "    def to_json(self):\n"
        "        return '{}'\n",
    )
    return old_root, new_root


def test_acmekit_create_ranks_public_client_over_noise(tmp_path: Path):
    """Chat.create → Client().chat.completions.create, not types helpers / beta / _client."""
    old_root, new_root = _acmekit_chat_migration(tmp_path)
    diff = diff_wheels(old_root, new_root)
    removed = "acmekit.Chat.create"
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed),
        call_kwargs=("model", "messages"),
    )
    assert cands
    symbols = [row["symbol"] for row in cands]
    assert symbols[0] == "acmekit.Client().chat.completions.create", symbols
    assert all(
        "_client" not in name and "_exceptions" not in name for name in symbols
    ), symbols
    assert not any(
        name.startswith("acmekit.types.")
        and name.rsplit(".", 1)[-1]
        in {"construct", "to_json", "to_dict", "model_dump", "copy"}
        for name in symbols[:3]
    ), symbols
    assert "beta" not in symbols[0]


def test_acmekit_acreate_ranks_async_client_first(tmp_path: Path):
    old_root, new_root = _acmekit_chat_migration(tmp_path)
    diff = diff_wheels(old_root, new_root)
    removed = "acmekit.Chat.acreate"
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed),
        call_kwargs=("model", "messages"),
    )
    assert cands
    assert cands[0]["symbol"] == "acmekit.AsyncClient().chat.completions.create", [
        row["symbol"] for row in cands
    ]


def test_acmekit_ratelimit_prefers_public_reexport(tmp_path: Path):
    old_root, new_root = _acmekit_chat_migration(tmp_path)
    diff = diff_wheels(old_root, new_root)
    removed = "acmekit.errors.RateLimit"
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed),
    )
    assert cands
    symbols = [row["symbol"] for row in cands]
    assert symbols[0] == "acmekit.RateLimit", symbols
    assert all("_exceptions" not in name for name in symbols), symbols


def test_acmekit_foo_bar_rename_still_ranks_by_params(tmp_path: Path):
    """Unrelated foo→bar rename keeps param-overlap ranking (not broken by new boosts)."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    for root in (old_root, new_root):
        pkg = root / "acmekit"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text(
            "from .client import Client\n", encoding="utf-8"
        )
    (old_root / "acmekit" / "client.py").write_text(
        "class Client:\n    def foo(self, id, timeout=None):\n        return id\n",
        encoding="utf-8",
    )
    (new_root / "acmekit" / "client.py").write_text(
        "class Client:\n"
        "    def bar(self, id, timeout=None):\n"
        "        return id\n"
        "    def foo_config(self):\n"
        "        return {}\n"
        "\n"
        "class FooConfig:\n"
        "    pass\n",
        encoding="utf-8",
    )
    diff = diff_wheels(old_root, new_root)
    removed = "acmekit.client.Client.foo"
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed) or ("id", "timeout"),
        call_kwargs=("id", "timeout"),
    )
    assert cands
    assert cands[0]["symbol"].endswith("Client().bar"), [row["symbol"] for row in cands]


def test_acmekit_candidate_order_is_deterministic(tmp_path: Path):
    old_root, new_root = _acmekit_chat_migration(tmp_path)
    diff = diff_wheels(old_root, new_root)
    removed = "acmekit.Chat.create"
    kwargs = {
        "added_params": diff.added_params,
        "old_params": diff.before_params.get(removed),
        "call_kwargs": ("model", "messages"),
    }
    first = [
        row["symbol"]
        for row in pick_candidates(removed, diff.added_signatures, **kwargs)
    ]
    second = [
        row["symbol"]
        for row in pick_candidates(removed, diff.added_signatures, **kwargs)
    ]
    assert first == second
    assert first, "expected at least one candidate"


def test_instance_method_candidate_uses_holder_path(tmp_path: Path):
    """Completion.create -> Client().completions.create, not Completions.create."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmesdk",
        "class Completion:\n"
        "    @classmethod\n"
        "    def create(cls, *, prompt: str, temperature: float = 0.0):\n"
        "        return {'text': prompt}\n",
    )
    _write_pkg(
        new_root,
        "acmesdk",
        "class Completions:\n"
        "    def create(self, *, messages, temperature: float = 0.0):\n"
        "        return {'text': messages[0]['content']}\n"
        "\n"
        "class Client:\n"
        "    def __init__(self) -> None:\n"
        "        self.completions = Completions()\n",
    )
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmesdk.Completion.create",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmesdk.Completion.create"),
        call_kwargs=("prompt", "temperature"),
    )
    assert cands
    symbols = [row["symbol"] for row in cands]
    assert any(
        "Client(" in name and "completions.create" in name for name in symbols
    ), symbols
    assert not any(
        name.endswith("Completions.create") and "Client(" not in name
        for name in symbols
    ), symbols
    hit = next(row for row in cands if "Client(" in row["symbol"])
    assert "messages" in hit["signature"]


def test_instance_method_candidate_studio_frame_draw(tmp_path: Path):
    """Panel.draw classmethod -> Studio(api_key).frame.draw with renamed kwarg."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmekit",
        "class Panel:\n"
        "    @classmethod\n"
        "    def draw(cls, *, size: int):\n"
        "        return size\n",
    )
    _write_pkg(
        new_root,
        "acmekit",
        "class Frame:\n"
        "    def draw(self, *, width: int):\n"
        "        return width\n"
        "\n"
        "class Studio:\n"
        "    def __init__(self, api_key):\n"
        "        self.frame = Frame()\n",
    )
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmekit.Panel.draw",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmekit.Panel.draw"),
        call_kwargs=("size",),
    )
    assert cands
    symbols = [row["symbol"] for row in cands]
    assert any(
        "Studio(api_key)" in name and "frame.draw" in name for name in symbols
    ), symbols


def test_classmethod_candidate_stays_class_level(tmp_path: Path):
    """A real classmethod replacement is still shown as Class.method."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmesdk",
        "class Helper:\n"
        "    @classmethod\n"
        "    def build(cls, *, name: str):\n"
        "        return name\n",
    )
    _write_pkg(
        new_root,
        "acmesdk",
        "class Factory:\n"
        "    @classmethod\n"
        "    def build(cls, *, name: str):\n"
        "        return name\n"
        "\n"
        "class Client:\n"
        "    def __init__(self) -> None:\n"
        "        self.factory = Factory()\n",
    )
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmesdk.Helper.build",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=("name",),
        call_kwargs=("name",),
    )
    assert cands
    symbols = [row["symbol"] for row in cands]
    assert any(name.endswith("Factory.build") for name in symbols), symbols
    assert not any("Factory().build" in name for name in symbols), symbols


def test_apply_follows_instance_candidate_path(tmp_path: Path, monkeypatch):
    """Fake model uses the first candidate; rewrite constructs Client and passes 2.0."""
    import json
    import sys
    import textwrap

    from conduit.apply.client import FakeModelClient
    from conduit.apply.config import TokenFactorySettings
    from conduit.apply.engine import ApplyConfig, apply_sites
    from conduit.apply.impact_input import sites_from_payload
    from conduit.apply.models import SiteStatus

    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmesdk",
        "class Completion:\n"
        "    @classmethod\n"
        "    def create(cls, *, prompt: str, temperature: float = 0.0):\n"
        "        return {'text': prompt}\n",
    )
    new_body = (
        "class Completions:\n"
        "    def create(self, *, messages, temperature: float = 0.0):\n"
        "        return {'text': messages[0]['content']}\n"
        "\n"
        "class Client:\n"
        "    def __init__(self) -> None:\n"
        "        self.completions = Completions()\n"
    )
    _write_pkg(new_root, "acmesdk", new_body)
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmesdk.Completion.create",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmesdk.Completion.create"),
        call_kwargs=("prompt",),
    )
    assert cands
    assert "Client(" in cands[0]["symbol"]

    root = tmp_path / "app"
    root.mkdir()
    # Ship 2.0 beside the app so apply's scratch copy can import it.
    _write_pkg(root, "acmesdk", new_body)
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmesdk

            def broken():
                return acmesdk.Completion.create(prompt="hi")
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(root)

    rewrite = json.dumps(
        {
            "function_source": (
                "def broken():\n"
                "    return acmesdk.Client().completions.create("
                "messages=[{'content': 'hi'}])\n"
            ),
            "new_imports": [],
        }
    )
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "acmesdk.Completion.create removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.Completion.create",
                "old": "acmesdk.Completion.create",
                "new": "",
                "candidates": cands,
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 4,
                        "expr": "acmesdk.Completion.create",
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
    client = FakeModelClient(responses=[rewrite, "instance path"])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=TokenFactorySettings.from_env(
                api_key="test-key-not-for-logging", max_attempts=1
            ),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
            test_cmd=(
                'python3 -c "import mod; '
                "assert mod.broken() == {'text': 'hi'}; "
                "assert 'Client(' in open('mod.py').read()\""
            ),
        ),
    )
    assert report.results[0].status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_NEEDS_REVIEW,
    }, (report.results[0].status, report.results[0].error, report.results[0].why)
    text = (root / "mod.py").read_text(encoding="utf-8")
    assert "Client(" in text
    assert "Completions.create" not in text.replace("completions.create", "")
    # Behavior check in-process against the 2.0 package shipped in the app root.
    sys.path.insert(0, str(root))
    try:
        import importlib

        for name in ("mod", "acmesdk"):
            sys.modules.pop(name, None)
        mod = importlib.import_module("mod")
        assert mod.broken() == {"text": "hi"}
    finally:
        for name in ("mod", "acmesdk"):
            sys.modules.pop(name, None)
        if str(root) in sys.path:
            sys.path.remove(str(root))


def _wheel_pair(
    tmp_path: Path, name: str, old_body: str, new_body: str
) -> tuple[Path, Path, Path]:
    """Build old/new unpacked trees and a fixtures dir with wheels + index.json."""
    import json
    import zipfile

    old_root = tmp_path / f"{name}-old"
    new_root = tmp_path / f"{name}-new"
    _write_pkg(old_root, name, old_body)
    _write_pkg(new_root, name, new_body)
    fixtures = tmp_path / f"{name}-fixtures"
    wheels = fixtures / "wheels"
    wheels.mkdir(parents=True)

    def _whl(src: Path, ver: str) -> str:
        rel = f"wheels/{name}-{ver}-py3-none-any.whl"
        path = fixtures / rel
        with zipfile.ZipFile(path, "w") as zf:
            for file in src.rglob("*.py"):
                zf.write(file, str(file.relative_to(src)))
            zf.writestr(
                f"{name}-{ver}.dist-info/METADATA",
                f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n",
            )
            zf.writestr(
                f"{name}-{ver}.dist-info/WHEEL",
                "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            )
            zf.writestr(f"{name}-{ver}.dist-info/top_level.txt", f"{name}\n")
        return rel

    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    name: {
                        "from": "1.0.0",
                        "to": "2.0.0",
                        "wheels": {
                            "1.0.0": _whl(old_root, "1.0.0"),
                            "2.0.0": _whl(new_root, "2.0.0"),
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return old_root, new_root, fixtures


def test_async_instance_candidate_marks_coroutine(tmp_path: Path):
    """acmekit.emit -> Pulse().aemit carries async in the signature and JSON flag."""
    old_root, new_root, _fixtures = _wheel_pair(
        tmp_path,
        "acmekit",
        "def emit(event, *, value):\n    return (event, value)\n",
        (
            "class Pulse:\n"
            "    def emit(self, event, *, value):\n"
            "        return (event, value)\n"
            "    async def aemit(self, event, *, value):\n"
            "        return (event, value)\n"
        ),
    )
    diff = diff_wheels(old_root, new_root)
    assert any(name.endswith("Pulse().aemit") for name in diff.added_signatures), list(
        diff.added_signatures
    )
    aemit_sig = next(
        sig for name, sig in diff.added_signatures.items() if name.endswith("aemit")
    )
    assert aemit_sig.lstrip().startswith("async "), aemit_sig
    emit_sig = next(
        sig
        for name, sig in diff.added_signatures.items()
        if name.endswith("Pulse().emit")
    )
    assert not emit_sig.lstrip().startswith("async "), emit_sig
    cands = pick_candidates(
        "acmekit.emit",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmekit.emit"),
        call_kwargs=("value",),
    )
    assert cands
    async_rows = [row for row in cands if str(row["symbol"]).endswith("aemit")]
    assert async_rows, cands
    assert async_rows[0]["async"] is True
    assert str(async_rows[0]["signature"]).lstrip().startswith("async ")
    sync_rows = [row for row in cands if str(row["symbol"]).endswith("Pulse().emit")]
    if sync_rows:
        assert sync_rows[0]["async"] is False


def test_apply_awaits_async_candidate_and_retries_without(tmp_path: Path):
    """Missing await on aemit is retried; a correct await rewrite is accepted."""
    import json
    import textwrap

    from conduit.apply.client import FakeModelClient
    from conduit.apply.config import TokenFactorySettings
    from conduit.apply.engine import ApplyConfig, apply_sites
    from conduit.apply.impact_input import sites_from_payload
    from conduit.apply.models import SiteStatus

    old_root, new_root, _fixtures = _wheel_pair(
        tmp_path,
        "acmekit",
        "def emit(event, *, value):\n    return (event, value)\n",
        (
            "class Pulse:\n"
            "    def emit(self, event, *, value):\n"
            "        return (event, value)\n"
            "    async def aemit(self, event, *, value):\n"
            "        return (event, value)\n"
        ),
    )
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmekit.emit",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmekit.emit"),
        call_kwargs=("value",),
    )
    assert any(row.get("async") for row in cands), cands

    root = tmp_path / "app"
    root.mkdir()
    _write_pkg(
        root,
        "acmekit",
        (new_root / "acmekit" / "__init__.py").read_text(encoding="utf-8"),
    )
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmekit

            async def hit(name, value):
                return acmekit.emit(name, value=value)
            """
        ),
        encoding="utf-8",
    )

    missing = json.dumps(
        {
            "function_source": (
                "async def hit(name, value):\n"
                "    return acmekit.Pulse().aemit(name, value=value)\n"
            ),
            "new_imports": [],
        }
    )
    fixed = json.dumps(
        {
            "function_source": (
                "async def hit(name, value):\n"
                "    return await acmekit.Pulse().aemit(name, value=value)\n"
            ),
            "new_imports": [],
        }
    )
    payload = {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0.0",
                "to_version": "2.0.0",
                "change": "acmekit.emit removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.emit",
                "old": "acmekit.emit",
                "new": "",
                "candidates": cands,
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 4,
                        "expr": "acmekit.emit",
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    client = FakeModelClient(responses=[missing, fixed, "await aemit"])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=TokenFactorySettings.from_env(
                api_key="test-key-not-for-logging", max_attempts=3
            ),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    assert report.results[0].status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NEEDS_REVIEW,
    }, (report.results[0].status, report.results[0].error)
    assert report.results[0].attempts >= 2
    text = (root / "mod.py").read_text(encoding="utf-8")
    assert "await acmekit.Pulse().aemit" in text
    # First propose lacked await; feedback named it.
    assert any("missing await" in str(call) for call in client.calls)


def test_apply_sync_caller_skips_await_requirement(tmp_path: Path):
    """A sync def calling an async candidate is not required to insert await."""
    import json
    import textwrap

    from conduit.apply.client import FakeModelClient
    from conduit.apply.config import TokenFactorySettings
    from conduit.apply.engine import ApplyConfig, apply_sites
    from conduit.apply.impact_input import sites_from_payload
    from conduit.apply.models import SiteStatus

    old_root, new_root, _fixtures = _wheel_pair(
        tmp_path,
        "acmekit",
        "def emit(event, *, value):\n    return (event, value)\n",
        (
            "class Pulse:\n"
            "    async def aemit(self, event, *, value):\n"
            "        return (event, value)\n"
        ),
    )
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmekit.emit",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=("event", "value"),
        call_kwargs=("value",),
    )
    assert any(row.get("async") for row in cands)

    root = tmp_path / "app"
    root.mkdir()
    _write_pkg(
        root,
        "acmekit",
        (new_root / "acmekit" / "__init__.py").read_text(encoding="utf-8"),
    )
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmekit

            def hit(name, value):
                return acmekit.emit(name, value=value)
            """
        ),
        encoding="utf-8",
    )
    rewrite = json.dumps(
        {
            "function_source": (
                "def hit(name, value):\n"
                "    return acmekit.Pulse().aemit(name, value=value)\n"
            ),
            "new_imports": [],
        }
    )
    payload = {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0.0",
                "to_version": "2.0.0",
                "change": "acmekit.emit removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.emit",
                "old": "acmekit.emit",
                "new": "",
                "candidates": cands,
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 4,
                        "expr": "acmekit.emit",
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    client = FakeModelClient(responses=[rewrite, "sync caller"])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=TokenFactorySettings.from_env(
                api_key="test-key-not-for-logging", max_attempts=1
            ),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    assert report.results[0].status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NEEDS_REVIEW,
    }, (report.results[0].status, report.results[0].error)
    assert "await" not in (root / "mod.py").read_text(encoding="utf-8")


def test_monkeypatch_assignment_leftover_not_accepted(tmp_path: Path):
    """A rewrite that leaves acmekit.Widget.render as an assignment target fails."""
    import json
    import textwrap

    from conduit.apply.client import FakeModelClient
    from conduit.apply.config import TokenFactorySettings
    from conduit.apply.context import build_context_pack
    from conduit.apply.engine import ApplyConfig, apply_sites
    from conduit.apply.impact_input import sites_from_payload
    from conduit.apply.models import SiteStatus
    from conduit.apply.prompts import propose_messages

    old_body = (
        "class Widget:\n"
        "    @classmethod\n"
        "    def render(cls, *, text):\n"
        "        return text\n"
    )
    new_body = (
        "class Widgets:\n"
        "    def render(self, *, messages):\n"
        "        return messages\n"
        "\n"
        "class Client:\n"
        "    def __init__(self):\n"
        "        self.widgets = Widgets()\n"
    )
    old_root, new_root, fixtures = _wheel_pair(tmp_path, "acmekit", old_body, new_body)
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmekit.Widget.render",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmekit.Widget.render"),
        call_kwargs=("text",),
    )
    assert cands
    assert any("Client(" in str(row["symbol"]) for row in cands)

    # Keep acmekit out of the app tree so outside-in treats it as an external SDK.
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmekit

            _orig = acmekit.Client().widgets.render

            def _wrap(**kwargs):
                kwargs.setdefault("text", "")
                return _orig(**kwargs)

            acmekit.Widget.render = _wrap

            def show(text):
                return acmekit.Client().widgets.render(messages=[{"text": text}])
            """
        ),
        encoding="utf-8",
    )
    (root / "requirements.txt").write_text("acmekit==1.0.0\n", encoding="utf-8")

    assign_site = sites_from_payload(
        {
            "dependency": "acmekit",
            "impacts": [
                {
                    "dependency": "acmekit",
                    "from_version": "1.0.0",
                    "to_version": "2.0.0",
                    "change": "acmekit.Widget.render removed",
                    "confidence": "high",
                    "source": "wheel",
                    "kind": "removed",
                    "symbol": "acmekit.Widget.render",
                    "old": "acmekit.Widget.render",
                    "new": "",
                    "candidates": cands,
                    "sites": [
                        {
                            "path": "mod.py",
                            "line": 9,
                            "expr": "acmekit.Widget.render",
                            "confidence": "high",
                            "via_wrapper": False,
                        }
                    ],
                }
            ],
            "deprecations": [],
            "diffed": ["acmekit"],
            "notes": [],
        }
    )[0]
    pack = build_context_pack(root, assign_site)
    system = propose_messages(pack)[0][1]
    assert "module-level instance" in system
    assert "Never leave the removed name" in system

    # Other sites already rewritten; fake model leaves the assignment target.
    bad = json.dumps(
        {
            "function_source": "acmekit.Widget.render = _wrap",
            "new_imports": [],
        }
    )
    payload = {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0.0",
                "to_version": "2.0.0",
                "change": "acmekit.Widget.render removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.Widget.render",
                "old": "acmekit.Widget.render",
                "new": "",
                "candidates": cands,
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 9,
                        "expr": "acmekit.Widget.render",
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    client = FakeModelClient(responses=[bad, bad, bad])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=TokenFactorySettings.from_env(
                api_key="test-key-not-for-logging", max_attempts=2
            ),
            write=False,
            client=client,
            recheck_impact=True,
            fixtures=fixtures,
            allow_network=False,
        ),
    )
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN, (
        report.results[0].status,
        report.results[0].error,
        report.results[0].why,
    )
    err = report.results[0].error or ""
    assert "Widget.render" in err or "removed name" in err or "still breaks" in err


def test_monkeypatch_via_module_level_instance_clears_impact(tmp_path: Path):
    """Patching through one module-level Client instance is accepted; impact is clean."""
    import json
    import textwrap

    from conduit.apply.client import FakeModelClient
    from conduit.apply.config import TokenFactorySettings
    from conduit.apply.engine import ApplyConfig, apply_sites
    from conduit.apply.impact_input import sites_from_payload
    from conduit.apply.models import SiteStatus
    from conduit.impact.run import collect_impacts
    from conduit.outside_in.analyze import analyze_repo

    old_body = (
        "class Widget:\n"
        "    @classmethod\n"
        "    def render(cls, *, text):\n"
        "        return text\n"
    )
    new_body = (
        "class Widgets:\n"
        "    def render(self, *, messages):\n"
        "        return messages\n"
        "\n"
        "class Client:\n"
        "    def __init__(self):\n"
        "        self.widgets = Widgets()\n"
    )
    old_root, new_root, fixtures = _wheel_pair(tmp_path, "acmekit", old_body, new_body)
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmekit.Widget.render",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get("acmekit.Widget.render"),
        call_kwargs=("text",),
    )

    # Do not ship acmekit sources inside the app: local packages are not external.
    root = tmp_path / "app"
    root.mkdir()
    (root / "requirements.txt").write_text("acmekit==1.0.0\n", encoding="utf-8")

    # Reproduce: impact still flags the leftover assignment on a partial rewrite.
    partial = textwrap.dedent(
        """\
        import acmekit

        _orig = acmekit.Client().widgets.render

        def _wrap(**kwargs):
            kwargs.setdefault("text", "")
            return _orig(**kwargs)

        acmekit.Widget.render = _wrap

        def show(text):
            return acmekit.Client().widgets.render(messages=[{"text": text}])
        """
    )
    (root / "mod.py").write_text(partial, encoding="utf-8")
    sm = analyze_repo(root, service="acmekit")
    impacts, _diffed, _notes = collect_impacts(
        root,
        sm,
        fixtures=fixtures,
        dep="acmekit",
        from_version="1.0.0",
        to_version="2.0.0",
        allow_network=False,
    )
    leftover = [
        (item.symbol, site.line, site.expr)
        for item in impacts
        for site in item.sites
        if "Widget.render" in (site.expr or "")
    ]
    assert leftover, "partial rewrite must still flag the assignment target"

    # Other sites migrated; only the assignment target still names the removed symbol.
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmekit

            _client = acmekit.Client()
            _orig = _client.widgets.render

            def _wrap(**kwargs):
                kwargs.setdefault("text", "")
                return _orig(**kwargs)

            acmekit.Widget.render = _wrap

            def show(text):
                return _client.widgets.render(messages=[{"text": text}])
            """
        ),
        encoding="utf-8",
    )
    only_assign = json.dumps(
        {
            "function_source": "_client.widgets.render = _wrap",
            "new_imports": [],
        }
    )
    payload = {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0.0",
                "to_version": "2.0.0",
                "change": "acmekit.Widget.render removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.Widget.render",
                "old": "acmekit.Widget.render",
                "new": "",
                "candidates": cands,
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 10,
                        "expr": "acmekit.Widget.render",
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    client = FakeModelClient(responses=[only_assign, "patch via instance"])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=TokenFactorySettings.from_env(
                api_key="test-key-not-for-logging", max_attempts=2
            ),
            write=True,
            client=client,
            recheck_impact=True,
            fixtures=fixtures,
            allow_network=False,
        ),
    )
    assert report.results[0].status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NEEDS_REVIEW,
    }, (report.results[0].status, report.results[0].error, report.results[0].why)
    final = (root / "mod.py").read_text(encoding="utf-8")
    assert "Widget.render" not in final
    assert "_client.widgets.render = _wrap" in final

    sm = analyze_repo(root, service="acmekit")
    impacts, _diffed, _notes = collect_impacts(
        root,
        sm,
        fixtures=fixtures,
        dep="acmekit",
        from_version="1.0.0",
        to_version="2.0.0",
        allow_network=False,
    )
    assert not any("Widget" in (item.symbol or "") for item in impacts), [
        (item.symbol, [(s.line, s.expr) for s in item.sites]) for item in impacts
    ]


def _acmekit_invoice_upcoming_migration(tmp_path: Path) -> tuple[Path, Path]:
    """1.0 Invoice.upcoming → 2.0 Invoice.create_preview plus events noise."""
    old_root = tmp_path / "acmekit-invoice-old"
    new_root = tmp_path / "acmekit-invoice-new"
    _write(old_root, "acmekit/__init__.py", "from .invoice import Invoice\n")
    _write(
        old_root,
        "acmekit/invoice.py",
        "class Invoice:\n"
        "    @classmethod\n"
        "    def upcoming(cls, *, customer, subscription=None):\n"
        "        return {}\n"
        "    @classmethod\n"
        "    def list(cls, *, customer=None, status=None):\n"
        "        return []\n"
        "    @classmethod\n"
        "    def retrieve(cls, id):\n"
        "        return {}\n",
    )
    _write(
        new_root,
        "acmekit/__init__.py",
        "from .invoice import Invoice\n"
        "from . import events\n"
        "from .other import Other\n",
    )
    _write(
        new_root,
        "acmekit/invoice.py",
        "class Invoice:\n"
        "    @classmethod\n"
        "    def create_preview(cls, *, customer, subscription=None):\n"
        "        return {}\n"
        "    @classmethod\n"
        "    def list(cls, *, customer=None, status=None):\n"
        "        return []\n"
        "    @classmethod\n"
        "    def retrieve(cls, id):\n"
        "        return {}\n",
    )
    _write(
        new_root,
        "acmekit/events.py",
        "class InvoiceNoticeEvent:\n"
        "    def update(self):\n"
        "        return self\n"
        "    def to_dict(self):\n"
        "        return {}\n",
    )
    # Leaf-matched outsider that outranks create_preview without same-owner boost.
    _write(
        new_root,
        "acmekit/other.py",
        "class Other:\n"
        "    @classmethod\n"
        "    def upcoming(cls, *, customer, subscription=None):\n"
        "        return {}\n",
    )
    return old_root, new_root


def test_acmekit_invoice_upcoming_ranks_same_owner_create_preview_first(tmp_path: Path):
    """Removed Invoice.upcoming prefers Invoice.create_preview over events / Other."""
    old_root, new_root = _acmekit_invoice_upcoming_migration(tmp_path)
    diff = diff_wheels(old_root, new_root)
    removed = "acmekit.Invoice.upcoming"
    assert any(item.kind == "removed" and item.symbol == removed for item in diff)
    assert "acmekit.Invoice.create_preview" in diff.added_signatures
    assert any(
        "InvoiceNoticeEvent" in name and name.endswith("update")
        for name in diff.added_signatures
    )
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed),
        call_kwargs=("customer",),
    )
    assert cands
    symbols = [row["symbol"] for row in cands]
    assert symbols[0] == "acmekit.Invoice.create_preview", symbols
    # Event / webhook-style paths must not outrank the same-owner replacement.
    assert not symbols[0].startswith("acmekit.events."), symbols


def test_acmekit_removed_class_method_ranking_unchanged(tmp_path: Path):
    """When the whole owner class is gone, ranking falls back to leaf/params."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmekit",
        "class Legacy:\n"
        "    @classmethod\n"
        "    def fetch(cls, *, id, timeout=None):\n"
        "        return id\n",
    )
    _write_pkg(
        new_root,
        "acmekit",
        "class Client:\n"
        "    def retrieve(self, *, id, timeout=None):\n"
        "        return id\n"
        "\n"
        "class FetchConfig:\n"
        "    pass\n",
    )
    diff = diff_wheels(old_root, new_root)
    removed = "acmekit.Legacy.fetch"
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed) or ("id", "timeout"),
        call_kwargs=("id", "timeout"),
    )
    assert cands
    assert cands[0]["symbol"].endswith("Client().retrieve"), [
        row["symbol"] for row in cands
    ]


def test_acmekit_rename_without_same_owner_falls_back(tmp_path: Path):
    """Class rename with no surviving owner keeps param/leaf ranking."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_pkg(
        old_root,
        "acmesdk",
        "class Helper:\n"
        "    @classmethod\n"
        "    def build(cls, *, name: str):\n"
        "        return name\n",
    )
    _write_pkg(
        new_root,
        "acmesdk",
        "class Factory:\n"
        "    @classmethod\n"
        "    def build(cls, *, name: str):\n"
        "        return name\n"
        "\n"
        "class BuildConfig:\n"
        "    def setup(self):\n"
        "        return {}\n",
    )
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmesdk.Helper.build",
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=("name",),
        call_kwargs=("name",),
    )
    assert cands
    symbols = [row["symbol"] for row in cands]
    assert symbols[0].endswith("Factory.build"), symbols
    assert not any("Factory().build" in name for name in symbols), symbols


def _acmesdk_completion_warn_trees(tmp_path: Path) -> tuple[Path, Path]:
    """v1.5 Completion.create warns to use Client.messages.create; v2 ships it."""
    old_root = tmp_path / "acmesdk-v15"
    new_root = tmp_path / "acmesdk-v2"
    _write(
        old_root,
        "acmesdk/__init__.py",
        "import warnings\n"
        "\n"
        "class Completion:\n"
        "    @classmethod\n"
        "    def create(cls, *, prompt, max_tokens_to_sample=100):\n"
        "        warnings.warn(\n"
        "            'Completion.create is deprecated; use Client.messages.create',\n"
        "            DeprecationWarning,\n"
        "            stacklevel=2,\n"
        "        )\n"
        "        return {'text': prompt}\n",
    )
    _write(
        new_root,
        "acmesdk/__init__.py",
        "class Messages:\n"
        "    def create(self, *, messages, max_tokens=100):\n"
        "        return {'text': messages[0]['content']}\n"
        "\n"
        "class Client:\n"
        "    def __init__(self, timeout=None, qs=None):\n"
        "        self.messages = Messages()\n"
        "        self.timeout = timeout\n"
        "        self.qs = qs\n"
        "\n"
        "    def ping(self):\n"
        "        return True\n"
        "\n"
        "class foundry:\n"
        "    class BaseClient:\n"
        "        def create(self):\n"
        "            return None\n",
    )
    return old_root, new_root


def test_acmesdk_warn_hint_ranks_messages_create(tmp_path: Path):
    """v1.5 warn 'use Client.messages.create' → top candidate is that path."""
    old_root, new_root = _acmesdk_completion_warn_trees(tmp_path)
    diff = diff_wheels(old_root, new_root)
    removed = "acmesdk.Completion.create"
    hints = getattr(diff, "stub_hints", {}) or {}
    assert hints.get(removed), hints
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed),
        call_kwargs=("prompt", "max_tokens_to_sample"),
        hint_names=hints.get(removed) or (),
    )
    assert cands
    assert cands[0]["symbol"] == "acmesdk.Client().messages.create", [
        row["symbol"] for row in cands
    ]
    assert not any(row["symbol"].endswith("ping") for row in cands), [
        row["symbol"] for row in cands
    ]


def test_no_hint_no_overlap_yields_empty_candidates(tmp_path: Path):
    """Same-owner noise alone must not invent a replacement list."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write(
        old_root,
        "acmesdk/__init__.py",
        "class Client:\n"
        "    def completion(self, *, prompt, max_tokens_to_sample=100):\n"
        "        return {'text': prompt}\n",
    )
    _write(
        new_root,
        "acmesdk/__init__.py",
        "class Client:\n"
        "    def __init__(self, timeout=None, qs=None):\n"
        "        self.timeout = timeout\n"
        "        self.qs = qs\n"
        "\n"
        "    def ping(self):\n"
        "        return True\n"
        "\n"
        "class foundry:\n"
        "    class BaseClient:\n"
        "        pass\n",
    )
    diff = diff_wheels(old_root, new_root)
    removed = "acmesdk.Client.completion"
    cands = pick_candidates(
        removed,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed),
        call_kwargs=("prompt", "max_tokens_to_sample"),
        hint_names=(),
    )
    assert cands == []


def test_apply_rejects_invented_call_when_candidates_empty(tmp_path: Path):
    """Fake model invents an SDK call; apply rejects it → needs-human."""
    import json
    import textwrap

    from conduit.apply.client import FakeModelClient
    from conduit.apply.config import TokenFactorySettings
    from conduit.apply.context import build_context_pack
    from conduit.apply.engine import ApplyConfig, apply_sites
    from conduit.apply.impact_input import sites_from_payload
    from conduit.apply.models import SiteStatus
    from conduit.apply.prompts import propose_messages

    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmesdk

            def broken():
                return acmesdk.Client().completion(prompt=\"hi\", max_tokens_to_sample=3)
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
                "change": "acmesdk.Client.completion removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.Client.completion",
                "old": "acmesdk.Client.completion",
                "new": "",
                "candidates": [],
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 4,
                        "expr": "acmesdk.Client().completion",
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
    sites = sites_from_payload(payload)
    pack = build_context_pack(root, sites[0])
    system = propose_messages(pack)[0][1]
    assert "no known replacement" in system.lower()

    invented = json.dumps(
        {
            "function_source": (
                "def broken():\n"
                '    return acmesdk.Client().widgets.magic(prompt="hi")\n'
            ),
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[invented, invented, invented])
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=TokenFactorySettings.from_env(
                api_key="test-key-not-for-logging", max_attempts=2
            ),
            write=False,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN, (
        report.results[0].status,
        report.results[0].error,
    )
    err = (report.results[0].error or "").lower()
    assert "invent" in err or "no known replacement" in err or "widgets" in err, err


def test_removed_class_keeps_top_level_export_fallback(tmp_path: Path):
    """Removed acmesdk.Request with no hint still lists Session / Transport."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write(
        old_root,
        "acmesdk/__init__.py",
        "class Request:\n"
        "    def send(self):\n"
        "        return 1\n"
        "\n"
        "class Panel:\n"
        "    def draw(self):\n"
        "        return 1\n",
    )
    _write(
        new_root,
        "acmesdk/__init__.py",
        "class Session:\n"
        "    def send(self):\n"
        "        return 1\n"
        "\n"
        "class Transport:\n"
        "    def connect(self):\n"
        "        return 1\n",
    )
    diff = diff_wheels(old_root, new_root)
    cands = pick_candidates(
        "acmesdk.Request",
        diff.added_signatures,
        added_params=diff.added_params,
        hint_names=(),
    )
    symbols = [row["symbol"] for row in cands]
    assert "acmesdk.Session" in symbols, symbols
    assert "acmesdk.Transport" in symbols, symbols


def test_sibling_boost_does_not_rank_model_fields_over_async_client(tmp_path: Path):
    """Sibling renames under Client must not bury AsyncClient under model_* attrs."""
    import textwrap

    from conduit.apply.context import build_context_pack
    from conduit.apply.engine import _reject_ungrounded_sdk_names
    from conduit.apply.impact_input import sites_from_payload

    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write(
        old_root,
        "acmesdk/__init__.py",
        "class Completion:\n"
        "    @classmethod\n"
        "    def create(cls, prompt):\n"
        "        return prompt\n"
        "\n"
        "class Helper:\n"
        "    def run(self):\n"
        "        return 1\n",
    )
    _write(
        new_root,
        "acmesdk/__init__.py",
        "class Base:\n"
        "    model_fields_set = frozenset()\n"
        "    model_computed_fields = {}\n"
        "    model_config = {}\n"
        "    model_extra = None\n"
        "    model_fields = {}\n"
        "    def model_dump(self):\n"
        "        return {}\n"
        "    def model_validate(self, data):\n"
        "        return data\n"
        "\n"
        "class Client(Base):\n"
        "    def __init__(self):\n"
        "        pass\n"
        "    def messages(self):\n"
        "        return self\n"
        "    def create(self, prompt):\n"
        "        return prompt\n"
        "\n"
        "class AsyncClient(Base):\n"
        "    def __init__(self):\n"
        "        pass\n"
        "    async def create(self, prompt):\n"
        "        return prompt\n",
    )
    diff = diff_wheels(old_root, new_root)
    siblings = ("acmesdk.Client", "acmesdk.Client().messages")
    cands = pick_candidates(
        "acmesdk.Completion",
        diff.added_signatures,
        added_params=diff.added_params,
        sibling_destinations=siblings,
        hint_names=(),
    )
    symbols = [row["symbol"] for row in cands]
    assert "acmesdk.AsyncClient" in symbols, symbols
    model_idxs = [
        i for i, name in enumerate(symbols) if "model_" in name.split(".")[-1]
    ]
    async_idx = symbols.index("acmesdk.AsyncClient")
    assert all(i > async_idx for i in model_idxs), symbols

    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            import acmesdk

            def broken():
                return acmesdk.Completion.create(prompt=\"hi\")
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
                "change": "acmesdk.Completion removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.Completion",
                "old": "acmesdk.Completion",
                "new": "",
                "candidates": cands,
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 4,
                        "expr": "acmesdk.Completion.create",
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
    sites = sites_from_payload(payload)
    pack = build_context_pack(root, sites[0])
    pack.sdk_allowlist = [
        "acmesdk",
        "acmesdk.Client",
        "acmesdk.AsyncClient",
        "acmesdk.Base",
    ]
    rewritten = textwrap.dedent(
        """\
        import acmesdk

        def broken():
            return acmesdk.AsyncClient()
        """
    )
    _reject_ungrounded_sdk_names(pack, rewritten, (4, 4))
