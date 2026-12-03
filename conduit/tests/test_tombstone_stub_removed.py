"""Raise-only module-level stubs count as removed (not param_removed).

Made-up acmekit / acmesdk fixtures only. No real third-party packages.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.impact.api import diff_wheels
from conduit.impact.candidates import pick_candidates
from conduit.impact.run import collect_impacts
from conduit.outside_in.analyze import analyze_repo


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def _tombstone_trees(tmp_path: Path) -> tuple[Path, Path]:
    """acmekit 1.0 real API → 2.0 raise-only stubs + Hub client class."""
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmekit" / "__init__.py",
        """
        def connect(token, *, region="us"):
            return {"token": token, "region": region}

        def list_streams():
            return []

        class Stream:
            def __init__(self, name):
                self.name = name
        """,
    )
    _write(
        new / "acmekit" / "__init__.py",
        """
        from .deprecations import *
        from .hub import Hub
        """,
    )
    _write(
        new / "acmekit" / "deprecations.py",
        """
        def connect(*args, **kwargs):
            raise AttributeError(
                "connect is no longer a top-level attribute of acmekit. "
                "Please create an instance of the Hub class instead. "
                "Example: hub = Hub(token=...); hub.list_streams()"
            )

        def list_streams(*args, **kwargs):
            raise AttributeError(
                "list_streams moved: create a Hub and call hub.list_streams()"
            )
        """,
    )
    _write(
        new / "acmekit" / "hub.py",
        """
        class Hub:
            def __init__(self, token, *, region="us"):
                self.token = token
                self.region = region

            def list_streams(self):
                return []

            def Stream(self, name):
                return type("Stream", (), {"name": name})()
        """,
    )
    return old, new


def test_tombstone_stub_is_removed_with_hub_candidates(tmp_path: Path):
    old, new = _tombstone_trees(tmp_path)
    diff = diff_wheels(old, new)

    connect_hits = [item for item in diff if item.symbol.endswith(".connect")]
    assert connect_hits
    assert all(item.kind == "removed" for item in connect_hits)
    assert not any(
        item.kind == "param_removed" and item.symbol.endswith(".connect") for item in diff
    )
    assert any("Hub class" in item.detail or "Hub" in item.detail for item in connect_hits)

    list_hits = [item for item in diff if item.symbol.endswith(".list_streams")]
    assert list_hits
    assert all(item.kind == "removed" for item in list_hits)
    assert not any(
        item.kind == "param_removed" and item.symbol.endswith(".list_streams") for item in diff
    )

    hints = getattr(diff, "stub_hints", {}) or {}
    connect_key = next(item.symbol for item in connect_hits)
    assert any(name.endswith(".Hub") or name.rsplit(".", 1)[-1] == "Hub" for name in hints.get(connect_key, ()))

    cands = pick_candidates(
        connect_key,
        diff.added_signatures,
        added_params=diff.added_params,
        old_params=diff.before_params.get(connect_key),
        hint_names=hints.get(connect_key) or (),
    )
    assert cands
    symbols = [row["symbol"] for row in cands]
    assert any("Hub" in name for name in symbols), symbols
    assert any("list_streams" in name for name in symbols), symbols


def test_tombstone_stub_message_without_surface_name_still_removed(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmekit" / "__init__.py",
        """
        def connect(token, *, region="us"):
            return token
        """,
    )
    _write(
        new / "acmekit" / "__init__.py",
        """
        def connect(*args, **kwargs):
            raise AttributeError("connect was removed from this release")

        class Unrelated:
            pass
        """,
    )
    diff = diff_wheels(old, new)
    hits = [item for item in diff if item.symbol.endswith(".connect")]
    assert hits
    assert all(item.kind == "removed" for item in hits)
    assert not any(item.kind == "param_removed" and ".connect" in item.symbol for item in diff)
    hints = getattr(diff, "stub_hints", {}) or {}
    assert hints.get(hits[0].symbol, ()) == ()
    cands = pick_candidates(
        hits[0].symbol,
        diff.added_signatures,
        hint_names=hints.get(hits[0].symbol) or (),
    )
    assert not any("Hub" in row["symbol"] for row in cands)


def test_conditional_raise_is_not_tombstone(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmekit" / "__init__.py",
        """
        def connect(token, *, region="us"):
            return token
        """,
    )
    _write(
        new / "acmekit" / "__init__.py",
        """
        def connect(token, *, region="us", enabled=True):
            if not enabled:
                raise RuntimeError("disabled")
            return {"token": token, "region": region}
        """,
    )
    diff = diff_wheels(old, new)
    assert not any(
        item.kind == "removed" and item.symbol.endswith(".connect") for item in diff
    )


def test_abstractmethod_and_not_implemented_not_tombstone(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmesdk" / "__init__.py",
        """
        class Base:
            def hook(self, value):
                return value

        def ready(flag):
            return flag
        """,
    )
    _write(
        new / "acmesdk" / "__init__.py",
        """
        from abc import ABC, abstractmethod

        class Base(ABC):
            @abstractmethod
            def hook(self, value):
                raise NotImplementedError("subclass must implement")

            def other(self, value):
                raise NotImplementedError("placeholder")

        def ready(*args, **kwargs):
            raise NotImplementedError("subclass must implement")
        """,
    )
    diff = diff_wheels(old, new)
    assert not any(item.kind == "removed" and item.symbol.endswith(".hook") for item in diff)
    assert not any(item.kind == "removed" and item.symbol.endswith(".ready") for item in diff)
    assert not any(item.kind == "removed" and item.symbol.endswith(".other") for item in diff)


def test_tombstone_impacts_carry_hub_candidates(tmp_path: Path):
    """End-to-end: impact JSON for the fixture repo lists Hub candidates."""
    old, new = _tombstone_trees(tmp_path)
    fixtures = tmp_path / "fixtures"
    wheels = fixtures / "wheels"
    wheels.mkdir(parents=True)
    # Materialize as directories referenced from index (diff_wheels accepts trees).
    import shutil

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
    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "app.py").write_text(
        textwrap.dedent(
            """
            import acmekit

            def run():
                acmekit.connect("t", region="eu")
                names = acmekit.list_streams()
                s = acmekit.Stream("a")
                return names, s
            """
        ).lstrip(),
        encoding="utf-8",
    )
    (repo / "requirements.txt").write_text("acmekit==1.0.0\n", encoding="utf-8")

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
    removed = [item for item in impacts if item.kind == "removed"]
    assert removed, impacts
    connect = [item for item in removed if item.symbol.endswith(".connect")]
    assert connect, impacts
    assert any(
        "Hub" in str(cand.get("symbol", "")) for item in connect for cand in item.candidates
    ), connect
    assert any("list_streams" in item.change or "Hub" in item.change for item in connect)


def test_param_removed_still_reported_for_real_signature_change(tmp_path: Path):
    """Existing param_removed behavior is unchanged when the body still works."""
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmekit" / "__init__.py",
        """
        def fetch(id, timeout=None, legacy=False):
            return id
        """,
    )
    _write(
        new / "acmekit" / "__init__.py",
        """
        def fetch(id, timeout=None):
            return id
        """,
    )
    diff = diff_wheels(old, new)
    assert any(
        item.kind == "param_removed" and item.old == "legacy" and item.symbol.endswith(".fetch")
        for item in diff
    )
    assert not any(item.kind == "removed" and item.symbol.endswith(".fetch") for item in diff)
