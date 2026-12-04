"""Apply recheck must not re-diff wheels or copy the whole tree every attempt.

Made-up ``acmekit`` fixtures only: a 6-file consumer with 14 call sites of one
removed callable, a fake model that returns correct rewrites, and counters on
``diff_wheels``, ``collect_impacts``, and ``copytree``.
"""

from __future__ import annotations

import json
import logging
import shutil
import textwrap
import time
import zipfile
from pathlib import Path

import pytest

from conduit.apply.client import FakeModelClient
from conduit.apply.config import ENV_APPLY_BUDGET_SECONDS, TokenFactorySettings
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply.verify import remaining_breaks
from conduit.impact import api as impact_api
from conduit.impact import run as impact_run
from conduit.outside_in import analyze as analyze_mod
from conduit.outside_in import bridge as bridge_mod


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _write_wheel(path: Path, version: str, files: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"acmekit-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: acmekit\nVersion: {version}\n",
        )
        archive.writestr(
            f"acmekit-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: conduit-fixtures\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"acmekit-{version}.dist-info/top_level.txt", "acmekit\n")
        for name, body in files.items():
            archive.writestr(name, textwrap.dedent(body).lstrip())


def _acmekit_fixtures(tmp_path: Path) -> Path:
    fixtures = tmp_path / "acmekit-fixtures"
    wheels = fixtures / "wheels"
    _write_wheel(
        wheels / "acmekit-1.0.0-py3-none-any.whl",
        "1.0.0",
        {
            "acmekit/__init__.py": """
            class Client:
                def complete(self, prompt: str) -> str:
                    return prompt
            """,
        },
    )
    _write_wheel(
        wheels / "acmekit-2.0.0-py3-none-any.whl",
        "2.0.0",
        {
            "acmekit/__init__.py": """
            class Client:
                def generate(self, prompt: str) -> str:
                    return prompt
            """,
        },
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


# Six modules, fourteen ``Client().complete`` call sites.
_SITE_SPECS: list[tuple[str, int, str]] = [
    ("a.py", 4, "Client().complete"),
    ("a.py", 8, "Client().complete"),
    ("b.py", 4, "Client().complete"),
    ("b.py", 8, "Client().complete"),
    ("c.py", 4, "Client().complete"),
    ("c.py", 8, "Client().complete"),
    ("d.py", 4, "Client().complete"),
    ("d.py", 8, "Client().complete"),
    ("e.py", 4, "Client().complete"),
    ("e.py", 8, "Client().complete"),
    ("f.py", 4, "Client().complete"),
    ("f.py", 8, "Client().complete"),
    ("f.py", 12, "Client().complete"),
    ("f.py", 16, "Client().complete"),
]


def _module_source(lines: list[int]) -> str:
    """Place each ``Client().complete`` call on the exact site line."""
    last = max(lines)
    rows = [""] * last
    rows[0] = "from acmekit import Client"
    for line in lines:
        rows[line - 2] = f"def use_{line}(prompt):"
        rows[line - 1] = "    return Client().complete(prompt)"
    return "\n".join(rows) + "\n"


def _fourteen_site_repo(tmp_path: Path) -> Path:
    root = tmp_path / "acmekit-app"
    by_file: dict[str, list[int]] = {}
    for path, line, _expr in _SITE_SPECS:
        by_file.setdefault(path, []).append(line)
    for path, lines in by_file.items():
        _write(root / path, _module_source(lines))
    _write(root / "requirements.txt", "acmekit==1.0.0\n")
    return root


def _impact_payload() -> dict:
    return {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0.0",
                "to_version": "2.0.0",
                "change": "Client.complete removed; use Client.generate",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.Client.complete",
                "old": "complete",
                "new": "generate",
                "sites": [
                    {
                        "path": path,
                        "line": line,
                        "expr": expr,
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                    for path, line, expr in _SITE_SPECS
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }


def _rewrite_for(line: int) -> str:
    return json.dumps(
        {
            "function_source": f"def use_{line}(prompt):\n    return Client().generate(prompt)\n",
            "new_imports": [],
        }
    )


def _fake_client() -> FakeModelClient:
    responses: list[object] = []
    for _path, line, _expr in _SITE_SPECS:
        responses.append(_rewrite_for(line))
        responses.append("use generate")
    return FakeModelClient(responses=responses)


def test_diff_wheels_runs_once_across_fourteen_site_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixtures = _acmekit_fixtures(tmp_path)
    root = _fourteen_site_repo(tmp_path)
    real_diff = impact_api.diff_wheels
    calls: list[tuple[Path, Path]] = []

    def counting_diff(old: Path, new: Path):
        calls.append((old, new))
        return real_diff(old, new)

    monkeypatch.setattr(impact_api, "diff_wheels", counting_diff)
    monkeypatch.setattr(impact_run, "diff_wheels", counting_diff)

    report = apply_sites(
        sites_from_payload(_impact_payload()),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=_fake_client(),
            recheck_impact=True,
            fixtures=fixtures,
            allow_network=False,
        ),
    )
    assert len(calls) == 1, f"diff_wheels called {len(calls)} times: {calls}"
    assert report.results
    assert all(item.status != SiteStatus.NEEDS_HUMAN for item in report.results), [
        (item.site.path, item.site.line, item.status, item.error) for item in report.results
    ]


def test_recheck_does_not_copytree_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixtures = _acmekit_fixtures(tmp_path)
    root = _fourteen_site_repo(tmp_path)
    root_resolved = root.resolve()
    real_copytree = shutil.copytree
    recheck_repo_copies: list[Path] = []

    def tracking_copytree(src, dst, *args, **kwargs):
        source = Path(src).resolve()
        dest = str(dst)
        if "conduit-apply-recheck-" in dest and (
            source == root_resolved or root_resolved in source.parents or source in root_resolved.parents
        ):
            recheck_repo_copies.append(source)
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", tracking_copytree)

    apply_sites(
        sites_from_payload(_impact_payload()),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=_fake_client(),
            recheck_impact=True,
            fixtures=fixtures,
            allow_network=False,
        ),
    )
    assert recheck_repo_copies == [], f"recheck copytree saw repo roots: {recheck_repo_copies}"


def test_chain_scan_visits_only_patched_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixtures = _acmekit_fixtures(tmp_path)
    root = _fourteen_site_repo(tmp_path)
    scanned: list[frozenset[str]] = []
    real_repo = analyze_mod.analyze_repo

    def tracking_repo(repo_root, **kwargs):
        service_map = real_repo(repo_root, **kwargs)
        scanned.append(
            frozenset(chain.call_rel.replace("\\", "/") for chain in service_map.chains)
        )
        return service_map

    monkeypatch.setattr(analyze_mod, "analyze_repo", tracking_repo)
    monkeypatch.setattr(bridge_mod, "analyze_repo", tracking_repo)

    site = sites_from_payload(_impact_payload())[0]
    patched = (root / "a.py").read_text(encoding="utf-8").replace(".complete(", ".generate(")
    remaining_breaks(root, site, patched, span=(3, 5), fixtures=fixtures, allow_network=False)
    assert scanned, "expected at least one service-map build"
    for files in scanned:
        assert files <= {"a.py"}, files


def test_scoped_recheck_matches_full_tree_on_existing_fixtures(tmp_path: Path):
    """Existing response-shape recheck fixtures: scoped findings == full-tree findings."""
    from test_response_shape_recheck import (
        _COMPLETE_FIXED,
        _COMPLETE_ORIGINAL,
        _COMPLETE_WRONG,
        _LIST_FIXED,
        _LIST_ORIGINAL,
        _LIST_WRONG,
        _QUERY_CHANGE,
        _QUERY_FIXED,
        _QUERY_ORIGINAL,
        _QUERY_WRONG,
        _complete_fixtures,
        _list_fixtures,
        _query_fixtures,
        _repo,
        _site,
    )

    from test_response_shape_recheck import _COMPLETE_CHANGE, _LIST_CHANGE

    cases = [
        (
            _query_fixtures(tmp_path / "q"),
            _repo(tmp_path / "q", "query-app", _QUERY_ORIGINAL),
            _site(
                line=5,
                expr="rows[0]",
                change=_QUERY_CHANGE,
                symbol="acmekit.Query.fetch",
                old="list",
            ),
            [_QUERY_ORIGINAL, _QUERY_FIXED, _QUERY_WRONG],
            (3, 5),
        ),
        (
            _complete_fixtures(tmp_path / "c"),
            _repo(tmp_path / "c", "complete-app", _COMPLETE_ORIGINAL),
            _site(
                line=5,
                expr='r[0]["text"]',
                change=_COMPLETE_CHANGE,
                symbol="acmekit.Client.complete",
                old="list",
            ),
            [_COMPLETE_ORIGINAL, _COMPLETE_FIXED, _COMPLETE_WRONG],
            (3, 5),
        ),
        (
            _list_fixtures(tmp_path / "l"),
            _repo(tmp_path / "l", "list-app", _LIST_ORIGINAL),
            _site(
                line=5,
                expr='page["data"]',
                change=_LIST_CHANGE,
                symbol="acmekit.Client.list",
                old="dict",
            ),
            [_LIST_ORIGINAL, _LIST_FIXED, _LIST_WRONG],
            (3, 6),
        ),
    ]
    for fixtures, root, site, bodies, span in cases:
        for body in bodies:
            scoped = remaining_breaks(
                root,
                site,
                body,
                span=span,
                fixtures=fixtures,
                allow_network=False,
                file_scoped=True,
            )
            full = remaining_breaks(
                root,
                site,
                body,
                span=span,
                fixtures=fixtures,
                allow_network=False,
                file_scoped=False,
            )
            assert scoped == full, (site.expr, body.splitlines()[-1], scoped, full)


def test_tiny_budget_writes_partial_apply_and_skips_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixtures = _acmekit_fixtures(tmp_path)
    root = _fourteen_site_repo(tmp_path)
    clock = {"now": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setenv(ENV_APPLY_BUDGET_SECONDS, "0.01")

    def why_and_exhaust(_turns, **_kwargs):
        # First site finished; next site sees the budget already spent.
        clock["now"] = 1.0
        return "use generate"

    _path0, line0, _expr0 = _SITE_SPECS[0]
    client = FakeModelClient(
        responses=[
            _rewrite_for(line0),
            why_and_exhaust,
            # Remaining responses unused once the budget stops new sites.
            *(_rewrite_for(line) for _path, line, _expr in _SITE_SPECS[1:]),
        ]
    )
    report = apply_sites(
        sites_from_payload(_impact_payload()),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            recheck_impact=True,
            fixtures=fixtures,
            allow_network=False,
        ),
    )
    payload = report.to_dict()
    skipped = [
        item
        for item in report.results
        if item.status == SiteStatus.SKIPPED and item.why == "skipped: apply budget exhausted"
    ]
    assert skipped, payload
    assert report.timed_out or skipped
    assert "results" in payload
    assert payload["tokens_used"] >= 0


def test_recheck_emits_debug_timing_lines(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    fixtures = _acmekit_fixtures(tmp_path)
    root = _fourteen_site_repo(tmp_path)
    site = sites_from_payload(_impact_payload())[0]
    patched = (root / "a.py").read_text(encoding="utf-8").replace(".complete(", ".generate(")
    with caplog.at_level(logging.DEBUG, logger="conduit.apply.verify"):
        remaining_breaks(
            root, site, patched, span=(3, 5), fixtures=fixtures, allow_network=False
        )
    messages = [record.getMessage() for record in caplog.records]
    assert any(msg.startswith("recheck copy:") for msg in messages), messages
    assert any(msg.startswith("recheck service map:") for msg in messages), messages
    assert any(msg.startswith("recheck collect_impacts:") for msg in messages), messages
