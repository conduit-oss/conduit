"""Removed re-exported module constants (``from ._m import X as X``) must be reported.

``_module_values`` historically only saw assignments in the defining module body, so
a public re-export such as ``acmesdk.HUMAN`` never entered ``old_values`` — only the
private path ``acmesdk._constants.HUMAN`` did. Consumers read ``acmesdk.HUMAN``, so
impact found no sites.

Made-up acmesdk fixtures only. No real third-party packages.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.impact.api import diff_wheels
from conduit.impact.run import collect_impacts
from conduit.outside_in.analyze import analyze_repo

from test_apply import _settings


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def _acmesdk_constant_trees(tmp_path: Path) -> tuple[Path, Path]:
    """acmesdk 1.0 re-exports HUMAN/ASSISTANT/LIMIT; 2.0 keeps only LIMIT."""
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmesdk" / "_constants.py",
        """
        HUMAN = "\\n\\nHuman:"
        ASSISTANT = "\\n\\nAssistant:"
        LIMIT = 10
        """,
    )
    _write(
        old / "acmesdk" / "__init__.py",
        """
        from ._constants import HUMAN as HUMAN, ASSISTANT as ASSISTANT, LIMIT as LIMIT

        __all__ = ["HUMAN", "ASSISTANT", "LIMIT", "Client"]

        class Client:
            def complete(self, *, prompt, max_tokens_to_sample):
                return prompt
        """,
    )
    _write(
        new / "acmesdk" / "_constants.py",
        """
        LIMIT = 10
        """,
    )
    _write(
        new / "acmesdk" / "__init__.py",
        """
        from ._constants import LIMIT as LIMIT

        __all__ = ["LIMIT", "Client"]

        class Client:
            def complete(self, *, prompt, max_tokens):
                return prompt
        """,
    )
    return old, new


def _fixtures(tmp_path: Path, old: Path, new: Path) -> Path:
    fixtures = tmp_path / "fixtures"
    wheels = fixtures / "wheels"
    wheels.mkdir(parents=True)
    import shutil

    shutil.copytree(old / "acmesdk", wheels / "acmesdk-1.0" / "acmesdk")
    shutil.copytree(new / "acmesdk", wheels / "acmesdk-2.0" / "acmesdk")
    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    "acmesdk": {
                        "from": "1.0",
                        "to": "2.0",
                        "wheels": {
                            "1.0": "wheels/acmesdk-1.0",
                            "2.0": "wheels/acmesdk-2.0",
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
    repo.mkdir(parents=True, exist_ok=True)
    _write(
        repo / "app.py",
        """
        import acmesdk
        from acmesdk import HUMAN

        STOP = [acmesdk.HUMAN]
        values = {}
        values["asst"] = acmesdk.ASSISTANT
        acmesdk.Client().complete(prompt="p", max_tokens_to_sample=5)
        _ = acmesdk.LIMIT
        """,
    )
    (repo / "requirements.txt").write_text("acmesdk==1.0\n", encoding="utf-8")
    return repo


def test_diff_wheels_reports_removed_reexported_constants(tmp_path: Path):
    """Today's gap: public re-exports never land in old_values, so HUMAN/ASSISTANT miss."""
    old, new = _acmesdk_constant_trees(tmp_path)
    diff = diff_wheels(old, new)
    removed = {item.symbol: item for item in diff if item.kind == "removed"}

    assert "acmesdk.HUMAN" in removed, (
        "expected acmesdk.HUMAN in removed; _module_values drops import-X-as-X "
        f"re-exports. got={sorted(removed)}"
    )
    assert "acmesdk.ASSISTANT" in removed, sorted(removed)
    assert removed["acmesdk.HUMAN"].confidence == "high"
    assert removed["acmesdk.ASSISTANT"].confidence == "high"
    assert "no replacement" in (removed["acmesdk.HUMAN"].detail or "").lower()
    assert "acmesdk.LIMIT" not in removed
    assert not any(item.symbol == "acmesdk.LIMIT" for item in diff)


def test_moved_constant_is_not_removed(tmp_path: Path):
    """Same leaf under another public module → moved, not a bare removal."""
    old = tmp_path / "moved_old"
    new = tmp_path / "moved_new"
    _write(old / "acmesdk" / "_constants.py", 'HUMAN = "\\n\\nHuman:"\n')
    _write(
        old / "acmesdk" / "__init__.py",
        """
        from ._constants import HUMAN as HUMAN
        __all__ = ["HUMAN"]
        """,
    )
    _write(new / "acmesdk" / "prompts.py", 'HUMAN = "\\n\\nHuman:"\n')
    _write(
        new / "acmesdk" / "__init__.py",
        """
        __all__ = []
        """,
    )
    diff = diff_wheels(old, new)
    human = [item for item in diff if item.symbol == "acmesdk.HUMAN"]
    assert human, [(item.kind, item.symbol) for item in diff]
    assert all(item.kind == "moved" for item in human), human
    assert all(item.new == "acmesdk.prompts.HUMAN" for item in human), human
    assert not any(
        item.kind == "removed" and item.symbol == "acmesdk.HUMAN" for item in diff
    )


def test_collect_impacts_sites_constant_reads_and_import(tmp_path: Path):
    old, new = _acmesdk_constant_trees(tmp_path)
    fixtures = _fixtures(tmp_path, old, new)
    repo = _consumer(tmp_path)

    service_map = analyze_repo(repo, service="acmesdk")
    impacts, diffed, _notes = collect_impacts(
        repo,
        service_map,
        fixtures=fixtures,
        dep="acmesdk",
        from_version="1.0",
        to_version="2.0",
        allow_network=False,
    )
    assert "acmesdk" in [name.lower() for name in diffed]

    by_symbol = {
        item.symbol: item
        for item in impacts
        if item.kind == "removed" and item.symbol in {"acmesdk.HUMAN", "acmesdk.ASSISTANT", "acmesdk.LIMIT"}
    }
    assert set(by_symbol) == {"acmesdk.HUMAN", "acmesdk.ASSISTANT"}, impacts
    assert "acmesdk.LIMIT" not in by_symbol

    human_sites = {(s.path, s.line, s.expr) for s in by_symbol["acmesdk.HUMAN"].sites}
    asst_sites = {(s.path, s.line, s.expr) for s in by_symbol["acmesdk.ASSISTANT"].sites}
    assert any(line == 4 and "HUMAN" in expr for _path, line, expr in human_sites), human_sites
    assert any("import" in expr.lower() and "HUMAN" in expr for _p, _l, expr in human_sites), human_sites
    assert any(line == 6 and "ASSISTANT" in expr for _path, line, expr in asst_sites), asst_sites
    assert "no replacement" in (by_symbol["acmesdk.HUMAN"].change or "").lower()


def test_apply_accepts_delete_or_literal_rejects_leftover_human(tmp_path: Path):
    """Fake model may drop HUMAN from STOP or inline the old literal; keeping it fails."""
    old, new = _acmesdk_constant_trees(tmp_path)
    fixtures = _fixtures(tmp_path, old, new)
    repo = _consumer(tmp_path)

    service_map = analyze_repo(repo, service="acmesdk")
    impacts, _diffed, _notes = collect_impacts(
        repo,
        service_map,
        fixtures=fixtures,
        dep="acmesdk",
        from_version="1.0",
        to_version="2.0",
        allow_network=False,
    )
    human = next(item for item in impacts if item.symbol == "acmesdk.HUMAN")
    stop_site = next(s for s in human.sites if s.line == 4)
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                **human.to_dict(),
                "sites": [stop_site.to_dict()],
            }
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }

    delete_edit = json.dumps({"function_source": "STOP = []\n", "new_imports": []})
    literal_edit = json.dumps(
        {"function_source": 'STOP = ["\\n\\nHuman:"]\n', "new_imports": []}
    )
    keep_edit = json.dumps(
        {"function_source": "STOP = [acmesdk.HUMAN]\n", "new_imports": []}
    )

    # Accept: delete the constant from STOP.
    client = FakeModelClient(responses=[delete_edit, "why"])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=repo,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
            fixtures=fixtures,
        ),
    )
    assert report.results[0].status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_UNVERIFIED,
    }, (report.results[0].status, report.results[0].error)
    assert "acmesdk.HUMAN" not in (repo / "app.py").read_text(encoding="utf-8")

    # Reset consumer and accept a documented literal replacement.
    repo2 = _consumer(tmp_path / "literal")
    client = FakeModelClient(responses=[literal_edit, "why"])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=repo2,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
            fixtures=fixtures,
        ),
    )
    assert report.results[0].status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_UNVERIFIED,
    }, (report.results[0].status, report.results[0].error)

    # Reject: rewrite still names acmesdk.HUMAN (_reject_leftover_removed_symbol).
    repo3 = _consumer(tmp_path / "keep")
    client = FakeModelClient(responses=[keep_edit, keep_edit, keep_edit])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=repo3,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
            fixtures=fixtures,
        ),
    )
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN, (
        report.results[0].status,
        report.results[0].error,
    )
    err = (report.results[0].error or "") + (report.results[0].why or "")
    assert "acmesdk.HUMAN" in err or "removed name" in err.lower()
