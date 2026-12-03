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
    assert hit is not None, "expected at least one removed symbol with token-sharing adds"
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
        (pkg / "__init__.py").write_text("from .client import Client\n", encoding="utf-8")
    (old_root / "acme" / "client.py").write_text(
        "class Client:\n"
        "    def fetch(self, id, timeout=None):\n"
        "        return id\n",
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
    assert cands[0]["symbol"].endswith("Client().retrieve"), [row["symbol"] for row in cands]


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
    _write(old_root, "acmekit/__init__.py", "from .chat import Chat\nfrom . import errors\n")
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
    assert all("_client" not in name and "_exceptions" not in name for name in symbols), symbols
    assert not any(
        name.startswith("acmekit.types.") and name.rsplit(".", 1)[-1]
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
        (pkg / "__init__.py").write_text("from .client import Client\n", encoding="utf-8")
    (old_root / "acmekit" / "client.py").write_text(
        "class Client:\n"
        "    def foo(self, id, timeout=None):\n"
        "        return id\n",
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
    kwargs = dict(
        added_params=diff.added_params,
        old_params=diff.before_params.get(removed),
        call_kwargs=("model", "messages"),
    )
    first = [row["symbol"] for row in pick_candidates(removed, diff.added_signatures, **kwargs)]
    second = [row["symbol"] for row in pick_candidates(removed, diff.added_signatures, **kwargs)]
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
        name.endswith("Completions.create") and "Client(" not in name for name in symbols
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
    from conduit.apply.engine import ApplyConfig, apply_sites
    from conduit.apply.impact_input import sites_from_payload
    from conduit.apply.models import SiteStatus
    from conduit.apply.config import TokenFactorySettings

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
                "python3 -c \"import mod; "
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
