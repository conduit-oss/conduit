"""Apply time limit keeps partial work and still emits a report.

Made-up ``acmesdk`` / ``acmekit`` fixtures only. A fake slow model step forces
the wall-clock budget; accepted rewrites stay on disk as not verified.
"""

from __future__ import annotations

import sys
import textwrap
import time
from pathlib import Path

import pytest

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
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


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "acmekit-app"
    _write(root / "work.py", "def fine(client):\n    return client.old_call(1)\n")
    _write(root / "other.py", "def other(client):\n    return client.old_call(2)\n")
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
        root / "checks" / "test_fine.py",
        """\
        import work
        import other
        from support import Client

        def test_fine():
            assert work.fine(Client()) == 1

        def test_other():
            assert other.other(Client()) == 2
        """,
    )
    return root


def test_timeout_keeps_partial_rewrite_and_reports_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = _repo(tmp_path)
    clock = {"now": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])

    def why_and_exhaust(_turns, **_kwargs):
        # First site finished; next site sees the budget already spent.
        clock["now"] = 50.0
        return "why"

    client = FakeModelClient(
        responses=[
            _edit("fine", "client.new_call(1)"),
            why_and_exhaust,
            _edit("other", "client.new_call(2)"),
            "why",
        ]
    )
    report = apply_sites(
        _sites(("work.py", 2, "client.old_call"), ("other.py", 2, "client.old_call")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            test_cmd=PYTEST,
            client=client,
            site_cleared=lambda *_a: True,
            time_limit_seconds=10.0,
            targeted_tests=False,
        ),
    )
    payload = report.to_dict()
    assert payload["status"] == "timeout"
    assert payload.get("timed_out") is True
    assert report.timed_out
    # First rewrite stayed on disk and is reported as not verified.
    assert "new_call(1)" in (root / "work.py").read_text(encoding="utf-8")
    assert "old_call(2)" in (root / "other.py").read_text(encoding="utf-8")
    by_path = {item.site.path: item for item in report.results}
    assert by_path["work.py"].status == SiteStatus.FIXED_NOT_COVERED
    assert "apply budget exhausted" in (by_path["work.py"].why or "")
    assert by_path["other.py"].status == SiteStatus.SKIPPED
    assert by_path["other.py"].why == "skipped: apply budget exhausted"
    assert len(report.results) == 2
