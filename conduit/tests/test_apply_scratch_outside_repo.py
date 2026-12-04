"""Apply scratch trees must never be created inside the consumer repo.

Made-up ``acmekit`` fixtures only. Forces the dangerous case where the process
temp dir sits under the repo (``TMPDIR`` / ``gettempdir``), which used to make
``copytree`` nest ``conduit-apply-recheck-*/tree/conduit-apply-recheck-*``.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import textwrap
import zipfile
from pathlib import Path

import pytest

from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply.verify import remaining_breaks


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


def _write_wheel(path: Path, version: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("acmekit/__init__.py", body)
        zf.writestr(
            f"acmekit-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: acmekit\nVersion: {version}\n",
        )
        zf.writestr(
            f"acmekit-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"acmekit-{version}.dist-info/top_level.txt", "acmekit\n")


def _widget_fixtures(tmp_path: Path) -> Path:
    """From/to acmekit wheels: Widget.render removed; Client().canvas.render added."""
    fixtures = tmp_path / "acmekit-fixtures"
    wheels = fixtures / "wheels"
    _write_wheel(
        wheels / "acmekit-1.0.0-py3-none-any.whl",
        "1.0.0",
        textwrap.dedent(
            """\
            class Widget:
                @classmethod
                def render(cls, *, text):
                    return text
            """
        ),
    )
    _write_wheel(
        wheels / "acmekit-2.0.0-py3-none-any.whl",
        "2.0.0",
        textwrap.dedent(
            """\
            class Canvas:
                def render(self, *, text):
                    return text

            class Client:
                def __init__(self):
                    self.canvas = Canvas()
            """
        ),
    )
    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    "acmekit": {
                        "from": "1.0.0",
                        "to": "2.0.0",
                        "wheels": {
                            "1.0.0": "wheels/acmekit-1.0.0-py3-none-any.whl",
                            "2.0.0": "wheels/acmekit-2.0.0-py3-none-any.whl",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return fixtures


def _consumer_repo(tmp_path: Path) -> Path:
    root = tmp_path / "acmekit-app"
    pkg = root / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "run.py").write_text(
        textwrap.dedent(
            """\
            from acmekit import Widget

            def show(text):
                return Widget.render(text=text)
            """
        ),
        encoding="utf-8",
    )
    (root / "requirements.txt").write_text("acmekit==1.0.0\n", encoding="utf-8")
    return root


def _widget_payload() -> dict:
    return {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0.0",
                "to_version": "2.0.0",
                "change": "acmekit.Widget.render removed; use Client().canvas.render",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.Widget.render",
                "old": "Widget.render(cls, *, text)",
                "new": "Client.canvas.render(self, *, text)",
                "candidates": [
                    {"symbol": "acmekit.Client.canvas.render", "score": 0.9},
                ],
                "sites": [
                    {
                        "path": "pkg/run.py",
                        "line": 4,
                        "expr": "Widget.render",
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


def _good_rewrite() -> str:
    return json.dumps(
        {
            "function_source": "def show(text):\n    return Client().canvas.render(text=text)\n",
            "new_imports": ["from acmekit import Client"],
        }
    )


def _nested_under(root: Path) -> list[Path]:
    """Paths that look like a recheck scratch nested inside itself under ``root``."""
    found: list[Path] = []
    for outer in root.glob("conduit-apply-recheck-*"):
        if not outer.is_dir():
            continue
        tree = outer / "tree"
        if tree.is_dir():
            found.extend(tree.glob("conduit-apply-recheck-*"))
    return found


def _scratch_dirs_under(root: Path) -> list[Path]:
    names = ("conduit-apply-recheck-*", "conduit-apply-batch-*", "conduit-apply-*")
    found: list[Path] = []
    for pattern in names:
        found.extend(p for p in root.glob(pattern) if p.is_dir())
    return found


def _force_tmpdir_inside_repo(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMPDIR", str(root))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(root))


def test_scratch_temp_parent_escapes_repo_when_tmpdir_inside(tmp_path: Path, monkeypatch):
    from conduit.apply.scratch import scratch_temp_parent

    root = _consumer_repo(tmp_path)
    _force_tmpdir_inside_repo(root, monkeypatch)
    parent = scratch_temp_parent(root)
    assert not parent.resolve().is_relative_to(root.resolve())
    assert parent.resolve() != root.resolve()


def test_recheck_with_tmpdir_inside_repo_does_not_nest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Forced TMPDIR=repo: remaining_breaks must not nest, and must clean up."""
    root = _consumer_repo(tmp_path)
    fixtures = _widget_fixtures(tmp_path)
    _force_tmpdir_inside_repo(root, monkeypatch)

    site = sites_from_payload(_widget_payload())[0]
    patched = textwrap.dedent(
        """\
        from acmekit import Client

        def show(text):
            return Client().canvas.render(text=text)
        """
    )
    seen_parents: list[Path] = []
    real_td = tempfile.TemporaryDirectory

    class TrackingTD(real_td):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            seen_parents.append(Path(self.name).resolve().parent)

        def __enter__(self):
            path = super().__enter__()
            assert not _nested_under(root), f"nested during recheck under {root}"
            return path

    monkeypatch.setattr(tempfile, "TemporaryDirectory", TrackingTD)

    remaining_breaks(root, site, patched, fixtures=fixtures, allow_network=False)

    assert not _nested_under(root), f"nested after recheck: {_nested_under(root)}"
    assert not _scratch_dirs_under(root), f"scratch left in repo: {_scratch_dirs_under(root)}"
    assert seen_parents
    for parent in seen_parents:
        assert not parent.is_relative_to(root.resolve()), parent


def test_apply_with_tmpdir_inside_repo_writes_diff_and_cleans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """One-site apply under TMPDIR=repo: real rewrite diff, no scratch left, no nesting."""
    import conduit.apply.verify as verify_mod

    root = _consumer_repo(tmp_path)
    fixtures = _widget_fixtures(tmp_path)
    _force_tmpdir_inside_repo(root, monkeypatch)

    # Keep recheck cheap: file-scoped staging on the consumer tree (no copytree).
    def fake_listed(scratch, site, *, span, fixtures, allow_network, original=""):
        assert scratch.resolve() == root.resolve(), scratch
        assert not _nested_under(root)
        text = (scratch / site.path).read_text(encoding="utf-8")
        return [] if "Client().canvas.render" in text else [("still Widget.render", "")]

    monkeypatch.setattr(verify_mod, "_breaks_listed", fake_listed)

    before = (root / "pkg" / "run.py").read_text(encoding="utf-8")
    client = FakeModelClient(responses=[_good_rewrite(), "Use Client().canvas.render"])
    report = apply_sites(
        sites_from_payload(_widget_payload()),
        ApplyConfig(
            root=root,
            settings=_settings(),
            write=True,
            client=client,
            recheck_impact=True,
            fixtures=fixtures,
        ),
    )
    (result,) = report.results
    assert result.status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (result.status, result.error)
    after = (root / "pkg" / "run.py").read_text(encoding="utf-8")
    assert after != before
    assert "Widget.render" not in after
    assert "Client().canvas.render" in after
    assert result.diff and result.diff.strip()
    assert "Widget.render" in result.diff or "canvas.render" in result.diff
    assert not _nested_under(root)
    assert not _scratch_dirs_under(root)


def test_recheck_cleanup_when_breaks_listed_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Overlay temp dirs must be removed even when the recheck body raises."""
    import conduit.apply.verify as verify_mod

    root = _consumer_repo(tmp_path)
    _force_tmpdir_inside_repo(root, monkeypatch)
    site = sites_from_payload(_widget_payload())[0]
    before = (root / site.path).read_text(encoding="utf-8")
    held: list[Path] = []
    real_td = tempfile.TemporaryDirectory

    class TrackingTD(real_td):
        def __enter__(self):
            path = Path(super().__enter__())
            held.append(path.resolve())
            return str(path)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", TrackingTD)

    def boom(scratch, site, *, span, fixtures, allow_network, original=""):
        raise RuntimeError("recheck exploded")

    monkeypatch.setattr(verify_mod, "_breaks_listed", boom)
    with pytest.raises(RuntimeError, match="recheck exploded"):
        remaining_breaks(
            root,
            site,
            "from acmekit import Client\n\ndef show(text):\n    return Client().canvas.render(text=text)\n",
        )
    assert held
    for path in held:
        assert not path.exists(), f"scratch survived error: {path}"
    assert (root / site.path).read_text(encoding="utf-8") == before
    assert not _scratch_dirs_under(root)
    assert not _nested_under(root)


def test_apply_with_system_temp_still_diffs_and_cleans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Clean system temp: still produces a rewrite diff and leaves no scratch in the repo."""
    import conduit.apply.verify as verify_mod

    root = _consumer_repo(tmp_path)
    fixtures = _widget_fixtures(tmp_path)
    # Leave TMPDIR alone (system temp). Confirm gettempdir is outside the repo.
    assert not Path(tempfile.gettempdir()).resolve().is_relative_to(root.resolve())

    monkeypatch.setattr(
        verify_mod,
        "_breaks_listed",
        lambda scratch, site, *, span, fixtures, allow_network, original="": [],
    )
    client = FakeModelClient(responses=[_good_rewrite(), "Use Client().canvas.render"])
    report = apply_sites(
        sites_from_payload(_widget_payload()),
        ApplyConfig(
            root=root,
            settings=_settings(),
            write=True,
            client=client,
            recheck_impact=True,
            fixtures=fixtures,
        ),
    )
    (result,) = report.results
    assert result.status in {
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (result.status, result.error)
    text = (root / "pkg" / "run.py").read_text(encoding="utf-8")
    assert "Client().canvas.render" in text
    assert "Widget.render" not in text
    assert result.diff and result.diff.strip()
    assert not _scratch_dirs_under(root)
    assert not _nested_under(root)


def test_copytree_ignores_leftover_apply_scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """File-scoped recheck must not copytree the repo (leftover scratch stays put)."""
    import conduit.apply.verify as verify_mod
    from conduit.apply.scratch import _SCRATCH_IGNORE

    root = _consumer_repo(tmp_path)
    leftover = root / "conduit-apply-recheck-stale" / "tree" / "pkg"
    leftover.mkdir(parents=True)
    (leftover / "run.py").write_text("# stale nested copy\n", encoding="utf-8")
    # Also plant a nested name that would recurse if copied.
    nested = root / "conduit-apply-recheck-stale" / "tree" / "conduit-apply-recheck-stale"
    nested.mkdir(parents=True)

    assert "conduit-apply-recheck-*" in _SCRATCH_IGNORE
    assert "conduit-apply-batch-*" in _SCRATCH_IGNORE
    assert "conduit-apply-*" in _SCRATCH_IGNORE

    seen: list[Path] = []
    real_copytree = shutil.copytree
    copy_calls: list[Path] = []

    def tracking_copytree(src, dst, *args, **kwargs):
        copy_calls.append(Path(src).resolve())
        return real_copytree(src, dst, *args, **kwargs)

    def capture(scratch, site, *, span, fixtures, allow_network, original=""):
        seen.append(scratch)
        assert scratch.resolve() == root.resolve()
        return []

    monkeypatch.setattr(shutil, "copytree", tracking_copytree)
    monkeypatch.setattr(verify_mod, "_breaks_listed", capture)
    site = sites_from_payload(_widget_payload())[0]
    remaining_breaks(
        root,
        site,
        (root / "pkg" / "run.py").read_text(encoding="utf-8"),
    )
    assert seen
    assert root.resolve() not in copy_calls
    assert (root / "conduit-apply-recheck-stale").exists()
