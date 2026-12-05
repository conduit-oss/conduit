from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

from test_apply import _edit, _impact_payload, _settings

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply.testmap import LineHitMap
from conduit.apply.testrun import (
    Baseline,
    TestRun,
    failure_signature,
    judge,
    record_baseline,
    traceback_touches,
)

PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider checks"


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _sites(*specs: tuple[str, int, str]):
    payload = _impact_payload(path=specs[0][0], line=specs[0][1])
    payload["impacts"][0]["dependency"] = "acmesdk"
    payload["impacts"][0]["sites"] = [
        {
            "path": path,
            "line": line,
            "expr": expr,
            "confidence": "high",
            "via_wrapper": False,
        }
        for path, line, expr in specs
    ]
    return sites_from_payload(payload)


def test_failure_signature_strips_addresses_paths_and_lines():
    detail = (
        "Traceback (most recent call last):\n"
        '  File "/tmp/scratch/app/worker.py", line 12, in run\n'
        "    return client.create('x')\n"
        "AttributeError: 'Completion' object has no attribute 'create' at 0x7f00aabb"
    )
    assert failure_signature(detail) == (
        "AttributeError: 'Completion' object has no attribute 'create' at <ADDR>"
    )
    assert traceback_touches(detail, {"worker.py"})


def test_changed_signature_counts_as_new_failure():
    base = Baseline(
        command="cmd",
        exit_code=1,
        source="junit",
        outcomes={"checks/test_it.py::test_run": "failed"},
        signatures={
            "checks/test_it.py::test_run": "AttributeError: 'Completion' object has no attribute 'x'"
        },
    )
    run = TestRun(
        exit_code=1,
        output="fail",
        outcomes={"checks/test_it.py::test_run": "failed"},
        details={
            "checks/test_it.py::test_run": "AttributeError: 'Client' object has no attribute 'create'"
        },
        source="junit",
    )
    verdict = judge(run, base)
    assert not verdict.passed
    assert verdict.new == ["checks/test_it.py::test_run"]
    assert verdict.preexisting == []


def test_identical_signature_stays_preexisting():
    sig = "AttributeError: 'Completion' object has no attribute 'create'"
    base = Baseline(
        command="cmd",
        exit_code=1,
        source="junit",
        outcomes={"checks/test_it.py::test_run": "failed"},
        signatures={"checks/test_it.py::test_run": sig},
    )
    run = TestRun(
        exit_code=1,
        output="fail",
        outcomes={"checks/test_it.py::test_run": "failed"},
        details={"checks/test_it.py::test_run": sig},
        source="junit",
    )
    verdict = judge(run, base)
    assert verdict.passed
    assert verdict.new == []
    assert verdict.preexisting == ["checks/test_it.py::test_run"]


def test_traceback_through_rewritten_file_counts_as_new():
    sig = "AssertionError: boom"
    base = Baseline(
        command="cmd",
        exit_code=1,
        source="junit",
        outcomes={"checks/test_it.py::test_run": "failed"},
        signatures={"checks/test_it.py::test_run": sig},
    )
    detail = (
        "Traceback (most recent call last):\n"
        '  File "worker.py", line 4, in run\n'
        "    assert False\n"
        "AssertionError: boom"
    )
    run = TestRun(
        exit_code=1,
        output="fail",
        outcomes={"checks/test_it.py::test_run": "failed"},
        details={"checks/test_it.py::test_run": detail},
        source="junit",
    )
    verdict = judge(run, base, rewritten={"worker.py"})
    assert not verdict.passed
    assert verdict.new == ["checks/test_it.py::test_run"]


def _acmekit_signature_repo(tmp_path: Path) -> Path:
    root = tmp_path / "acmekit-app"
    _write(
        root / "acmesdk.py",
        """\
        class Completion:
            pass

        class Client:
            pass
        """,
    )
    _write(
        root / "worker.py",
        """\
        def run(values):
            client = values["client"]
            return client.create("prompt")
        """,
    )
    _write(
        root / "checks" / "test_worker.py",
        """\
        import acmesdk
        import worker

        def test_run():
            worker.run({"client": acmesdk.Completion()})
        """,
    )
    return root


def test_changed_baseline_signature_is_retried_then_needs_human(tmp_path: Path):
    root = _acmekit_signature_repo(tmp_path)
    baseline = record_baseline(PYTEST, root)
    assert any("test_run" in item for item in baseline.failing)
    assert any("Completion" in sig for sig in baseline.signatures.values())
    rewrite = json.dumps(
        {
            "function_source": (
                "def run(values):\n"
                "    import acmesdk\n"
                "    client = acmesdk.Client()\n"
                '    return client.create("prompt")\n'
            ),
            "new_imports": [],
        }
    )
    client = FakeModelClient(
        responses=[
            rewrite,
            "why",
            rewrite,
            "why",
        ]
    )
    report = apply_sites(
        _sites(("worker.py", 3, "client.create")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            test_cmd=PYTEST,
            client=client,
            site_cleared=lambda *_a: True,
            baseline=baseline,
        ),
    )
    (result,) = report.results
    assert result.status == SiteStatus.NEEDS_HUMAN, (
        result.status,
        result.error,
        result.why,
    )
    assert "reverted" in (result.error or "")
    feedbacks = [
        turn.content
        for call in client.calls
        for turn in call.get("turns", [])
        if turn.role == "user" and "Test output:" in turn.content
    ]
    assert feedbacks, [call.get("turns") for call in client.calls]
    feedback = feedbacks[0]
    assert "create" in feedback
    assert "test_run" in feedback
    assert "AttributeError" in feedback


def test_identical_baseline_signature_is_still_ignored(tmp_path: Path):
    root = _acmekit_signature_repo(tmp_path)
    _write(
        root / "other.py",
        """\
        def fine(client):
            return client.old_call(1)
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
        root / "checks" / "test_other.py",
        """\
        import other
        from support import Client

        def test_other():
            assert other.fine(Client()) == 1
        """,
    )
    baseline = record_baseline(PYTEST, root)
    assert any("test_run" in item for item in baseline.failing)
    client = FakeModelClient(responses=[_edit("fine", "client.new_call(1)"), "why"])
    report = apply_sites(
        _sites(("other.py", 2, "client.old_call")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            test_cmd=PYTEST,
            client=client,
            site_cleared=lambda *_a: True,
            baseline=baseline,
        ),
    )
    (result,) = report.results
    assert result.status == SiteStatus.FIXED_VERIFIED, (
        result.status,
        result.error,
        result.why,
    )
    assert any("test_run" in item for item in (report.preexisting or []))
    assert not any("test_run" in item for item in (report.new_failures or []))
    assert "new_call(1)" in (root / "other.py").read_text(encoding="utf-8")


def test_site_not_verified_when_covering_test_not_collected(tmp_path: Path):
    root = tmp_path / "acmekit-app"
    _write(
        root / "work.py",
        """\
        def fine(client):
            return client.old_call(1)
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
        root / "checks" / "conftest.py",
        """\
        from pathlib import Path

        def pytest_ignore_collect(collection_path, config):
            if "test_cover" in str(collection_path):
                text = Path("work.py").read_text(encoding="utf-8")
                if "new_call" in text:
                    return True
            return None
        """,
    )
    _write(
        root / "checks" / "test_cover.py",
        """\
        import work
        from support import Client

        def test_cover():
            assert work.fine(Client()) == 1
        """,
    )
    _write(
        root / "checks" / "test_other.py",
        """\
        import work
        from support import Client

        def test_other():
            assert work.fine(Client()) == 1
        """,
    )
    baseline = record_baseline(PYTEST, root, collect_line_hits=True)
    assert baseline.usable and not baseline.failing
    baseline.line_hits = LineHitMap(
        lines={"work.py": {2: {"checks/test_cover.py::test_cover"}}},
        collected=True,
    )
    baseline.outcomes = {
        key: value
        for key, value in baseline.outcomes.items()
        if "test_cover" not in key
    }
    client = FakeModelClient(responses=[_edit("fine", "client.new_call(1)"), "why"])
    report = apply_sites(
        _sites(("work.py", 2, "client.old_call")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            test_cmd=PYTEST,
            client=client,
            site_cleared=lambda *_a: True,
            baseline=baseline,
            targeted_tests=False,
        ),
    )
    (result,) = report.results
    assert result.status == SiteStatus.FIXED_NOT_COVERED, (
        result.status,
        result.error,
        result.why,
    )
    assert "covering test" in (result.why or "")
    assert "new_call(1)" in (root / "work.py").read_text(encoding="utf-8")
