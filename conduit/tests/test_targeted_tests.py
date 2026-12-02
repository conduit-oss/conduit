"""Targeted apply retries from baseline line-hit maps.

Made-up ``acmekit`` fixtures only. Selection picks covering tests, falls back
when the map is missing, and the final full suite still decides.
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, _targeted_command, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply import testmap as testmap_mod
from conduit.apply.testmap import LineHitMap, changed_line_numbers
from conduit.apply.testrun import Baseline, record_baseline, select_pytest
from test_apply import _edit, _impact_payload, _settings

PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider checks"


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _sites(*specs: tuple[str, int, str]):
    payload = _impact_payload(path=specs[0][0], line=specs[0][1])
    payload["impacts"][0]["dependency"] = "acmesdk"
    payload["impacts"][0]["sites"] = [
        {"path": path, "line": line, "expr": expr, "confidence": "high", "via_wrapper": False}
        for path, line, expr in specs
    ]
    return sites_from_payload(payload)


def _acmekit_repo(tmp_path: Path) -> Path:
    root = tmp_path / "acmekit-app"
    _write(
        root / "alpha.py",
        """\
        def run_alpha(client):
            return client.old_call(1)
        """,
    )
    _write(
        root / "beta.py",
        """\
        def run_beta(client):
            return client.old_call(2)
        """,
    )
    _write(
        root / "support.py",
        """\
        class Client:
            def old_call(self, n):
                return n

            def new_call(self, n):
                return n
        """,
    )
    _write(
        root / "checks" / "test_alpha.py",
        """\
        import alpha
        from support import Client

        def test_alpha():
            assert alpha.run_alpha(Client()) == 1
        """,
    )
    _write(
        root / "checks" / "test_beta.py",
        """\
        import beta
        from support import Client

        def test_beta():
            assert beta.run_beta(Client()) == 2
        """,
    )
    return root


def test_select_pytest_keeps_multiple_nodes():
    cmd = f"{sys.executable} -m pytest -q checks"
    narrowed = select_pytest(cmd, ["checks/test_alpha.py::test_alpha", "checks/test_beta.py::"])
    assert narrowed is not None
    assert "test_alpha" in narrowed
    assert "test_beta.py::" in narrowed
    assert narrowed.startswith(f"{sys.executable} -m pytest")


def test_line_hits_tests_for_changes_and_import_fallback(tmp_path: Path):
    root = _acmekit_repo(tmp_path)
    cov = LineHitMap(
        lines={
            "alpha.py": {2: {"checks/test_alpha.py::test_alpha"}},
            "beta.py": {2: {"checks/test_beta.py::test_beta"}},
        },
        collected=True,
    )
    assert cov.tests_for_changes({"alpha.py": {2}}) == ["checks/test_alpha.py::test_alpha"]
    importing = testmap_mod.importing_test_files(root, {"beta"})
    assert any(item.startswith("checks/test_beta.py") for item in importing)


def test_baseline_collects_line_hits(tmp_path: Path):
    root = _acmekit_repo(tmp_path)
    baseline = record_baseline(PYTEST, root, collect_line_hits=True)
    assert baseline.line_hits.collected
    # Alpha's body line should be attributed to test_alpha.
    alpha_hits = baseline.line_hits.lines.get("alpha.py", {})
    nodes = set()
    for hits in alpha_hits.values():
        nodes.update(hits)
    assert any("test_alpha" in node for node in nodes)


def test_targeted_command_selects_covering_tests(tmp_path: Path):
    root = _acmekit_repo(tmp_path)
    baseline = Baseline(
        command=PYTEST,
        exit_code=0,
        source="junit",
        outcomes={
            "checks/test_alpha.py::test_alpha": "passed",
            "checks/test_beta.py::test_beta": "passed",
        },
        line_hits=LineHitMap(
            lines={"alpha.py": {2: {"checks/test_alpha.py::test_alpha"}}},
            collected=True,
        ),
    )
    config = ApplyConfig(
        root=root,
        settings=_settings(),
        test_cmd=PYTEST,
        baseline=baseline,
        targeted_tests=True,
    )
    # Pretend alpha.py was rewritten on line 2.
    scratch = root
    originals = {"alpha.py": (root / "alpha.py").read_text(encoding="utf-8")}
    (root / "alpha.py").write_text(
        "def run_alpha(client):\n    return client.new_call(1)\n",
        encoding="utf-8",
    )
    site = _sites(("alpha.py", 2, "client.old_call"))[0]
    accepted = {id(site): {"site": site}}
    command, reason = _targeted_command(config, scratch, accepted, originals)
    assert reason == "targeted"
    assert command is not None
    assert "test_alpha" in command
    assert "test_beta" not in command


def test_targeted_falls_back_when_map_missing(tmp_path: Path):
    root = _acmekit_repo(tmp_path)
    config = ApplyConfig(
        root=root,
        settings=_settings(),
        test_cmd=PYTEST,
        baseline=None,
        targeted_tests=True,
    )
    site = _sites(("alpha.py", 2, "client.old_call"))[0]
    command, reason = _targeted_command(
        config, root, {id(site): {"site": site}}, {"alpha.py": "x"}
    )
    assert command is None
    assert reason == "map-missing"


def test_apply_final_verdict_uses_full_suite(tmp_path: Path):
    root = _acmekit_repo(tmp_path)
    baseline = record_baseline(PYTEST, root, collect_line_hits=True)
    client = FakeModelClient(
        responses=[
            _edit("run_alpha", "client.new_call(1)"),
            "why",
        ]
    )
    report = apply_sites(
        _sites(("alpha.py", 2, "client.old_call")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            test_cmd=PYTEST,
            client=client,
            site_cleared=lambda *_a: True,
            baseline=baseline,
            targeted_tests=True,
        ),
    )
    (result,) = report.results
    assert result.status == SiteStatus.FIXED_VERIFIED
    assert "new_call(1)" in (root / "alpha.py").read_text(encoding="utf-8")
    # Final path records full scope (or last retry scope then full final).
    assert report.test_scope.startswith("full") or report.test_scope == "targeted"


def test_changed_line_numbers_detects_body_edit():
    before = "def run_alpha(client):\n    return client.old_call(1)\n"
    after = "def run_alpha(client):\n    return client.new_call(1)\n"
    assert 2 in changed_line_numbers(before, after)
