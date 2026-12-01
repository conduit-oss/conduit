"""Test command that never starts must not revert rewrites.

Made-up packages only (``acmesdk`` / ``acmekit`` style). Exit 126/127 and spawn
``FileNotFoundError`` keep edits as fixed-not-covered with ``suite_blocked``;
a normal exit 1 failure still reverts.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply.testrun import (
    Baseline,
    command_could_not_run,
    command_could_not_run_note,
    record_baseline,
    run_tests,
)
from test_apply import _edit, _impact_payload, _settings

MISSING = "acmesdk-pytest-runner-not-installed"
PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider checks"


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _sites(*specs: tuple[str, int, str]) -> list:
    payload = _impact_payload(path=specs[0][0], line=specs[0][1])
    payload["impacts"][0]["dependency"] = "acmesdk"
    payload["impacts"][0]["sites"] = [
        {"path": path, "line": line, "expr": expr, "confidence": "high", "via_wrapper": False}
        for path, line, expr in specs
    ]
    return sites_from_payload(payload)


def _client(root: Path) -> None:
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


def _app(tmp_path: Path) -> Path:
    root = tmp_path / "acmekit-app"
    _write(root / "work.py", "def fine(client):\n    return client.old_call(1)\n")
    _client(root)
    _write(
        root / "checks" / "test_fine.py",
        """\
        import work
        from support import Client

        def test_fine():
            assert work.fine(Client()) == 1
        """,
    )
    return root


def test_command_could_not_run_detects_spawn_exits_only():
    assert command_could_not_run(exit_code=127)
    assert command_could_not_run(exit_code=126)
    assert not command_could_not_run(exit_code=1, output="/bin/sh: 1: python: not found")
    assert not command_could_not_run(exit_code=0)
    assert command_could_not_run(error=FileNotFoundError("acmesdk-runner"))
    note = command_could_not_run_note("/bin/sh: 1: python: not found\nmore")
    assert note == "test command could not run: /bin/sh: 1: python: not found"


def test_run_tests_maps_spawn_file_not_found(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    def boom(*_a, **_k):
        raise FileNotFoundError(2, "No such file or directory", "acmesdk-runner")

    monkeypatch.setattr("conduit.apply.testrun.subprocess.run", boom)
    run = run_tests("acmesdk-runner -m pytest", tmp_path)
    assert run.exit_code == 127
    assert command_could_not_run(exit_code=run.exit_code, output=run.output)
    assert "acmesdk-runner" in run.output


def test_exit_127_keeps_rewrite_with_suite_blocked_note(tmp_path: Path):
    root = _app(tmp_path)
    client = FakeModelClient(responses=[_edit("fine", "client.new_call(1)"), "why"])
    report = apply_sites(
        _sites(("work.py", 2, "client.old_call")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            test_cmd=f"{MISSING} -m pytest checks",
            client=client,
            site_cleared=lambda *_a: True,
        ),
    )
    (result,) = report.results
    assert "new_call(1)" in (root / "work.py").read_text(encoding="utf-8")
    assert result.status == SiteStatus.FIXED_NOT_COVERED, (result.status, result.error, result.why)
    assert "reverted" not in (result.error or "")
    assert report.suite_blocked.startswith("test command could not run:")
    assert "suite_blocked" in report.to_dict()
    assert report.suite_blocked in (result.why or "")
    assert report.retest_runs == 0


def test_spawn_file_not_found_keeps_rewrite(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _app(tmp_path)
    real = subprocess.run

    def fake(cmd, *args, **kwargs):
        if isinstance(cmd, str) and "acmesdk-spawn" in cmd:
            raise FileNotFoundError(2, "No such file or directory", "acmesdk-spawn")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr("conduit.apply.engine.subprocess.run", fake)
    monkeypatch.setattr("conduit.apply.testrun.subprocess.run", fake)
    client = FakeModelClient(responses=[_edit("fine", "client.new_call(1)"), "why"])
    report = apply_sites(
        _sites(("work.py", 2, "client.old_call")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            test_cmd="acmesdk-spawn -m pytest checks",
            client=client,
            site_cleared=lambda *_a: True,
        ),
    )
    (result,) = report.results
    assert "new_call(1)" in (root / "work.py").read_text(encoding="utf-8")
    assert result.status == SiteStatus.FIXED_NOT_COVERED
    assert "reverted" not in (result.error or "")
    assert report.suite_blocked.startswith("test command could not run:")
    assert report.retest_runs == 0


def test_exit_1_still_reverts_bad_rewrite(tmp_path: Path):
    root = _app(tmp_path)
    client = FakeModelClient(
        responses=[
            _edit("fine", "client.new_call(0)"),
            "why",
            _edit("fine", "client.new_call(0)"),
            _edit("fine", "client.new_call(0)"),
        ]
    )
    report = apply_sites(
        _sites(("work.py", 2, "client.old_call")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            test_cmd=PYTEST,
            client=client,
            site_cleared=lambda *_a: True,
        ),
    )
    (result,) = report.results
    assert result.status == SiteStatus.NEEDS_HUMAN
    assert "reverted" in (result.error or "")
    assert "old_call(1)" in (root / "work.py").read_text(encoding="utf-8")
    assert not report.suite_blocked


def test_unrunnable_baseline_flagged_once_no_per_site_reverts(tmp_path: Path):
    root = _app(tmp_path)
    _write(root / "other.py", "def second(client):\n    return client.old_call(2)\n")
    baseline = Baseline(
        command=f"{MISSING} -m pytest checks",
        exit_code=127,
        source="exit-code",
        outcomes={},
    )
    assert baseline.command_unrunnable
    client = FakeModelClient(
        responses=[
            _edit("fine", "client.new_call(1)"),
            "why",
            _edit("second", "client.new_call(2)"),
            "why",
        ]
    )
    report = apply_sites(
        _sites(("work.py", 2, "client.old_call"), ("other.py", 2, "client.old_call")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            test_cmd=f"{MISSING} -m pytest checks",
            client=client,
            site_cleared=lambda *_a: True,
            baseline=baseline,
        ),
    )
    assert len(report.results) == 2
    assert all(item.status == SiteStatus.FIXED_NOT_COVERED for item in report.results)
    assert all("reverted" not in (item.error or "") for item in report.results)
    assert "new_call(1)" in (root / "work.py").read_text(encoding="utf-8")
    assert "new_call(2)" in (root / "other.py").read_text(encoding="utf-8")
    assert report.suite_blocked.startswith("test command could not run:")
    assert report.retest_runs == 0
    # Live recording of the same missing command also yields exit 127.
    recorded = record_baseline(f"{MISSING} -m pytest checks", root)
    assert recorded.command_unrunnable and recorded.exit_code == 127
