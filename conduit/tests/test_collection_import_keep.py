"""Collection ImportError must not revert a good rewrite (brief F).

Made-up ``acmesdk`` only. A correct import remap stays when the suite fails
to collect because ``conftest`` imports an optional test extra that is not
installed. An ``AssertionError`` / ``FAILED`` line still reverts. Command-
never-started (``suite_blocked``) behaviour is unchanged.
"""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import (
    ApplyConfig,
    _import_failure_only,
    _rewrite_introduced_missing,
    apply_sites,
)
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from test_apply import _settings

PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider checks"
MISSING = "acmesdk-pytest-runner-not-installed"


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _timeout_sites(path: str = "pkg/guard.py", line: int = 6):
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "errors.Timeout removed; use exceptions.APITimeoutError",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.errors.Timeout",
                "sites": [
                    {
                        "path": path,
                        "line": line,
                        "expr": "Timeout",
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
    return sites_from_payload(payload)


def _timeout_rewrite() -> str:
    return json.dumps(
        {
            "function_source": (
                "def safe(fn):\n"
                "    try:\n"
                "        return fn()\n"
                "    except APITimeoutError:\n"
                "        return None\n"
            ),
            "new_imports": ["from acmesdk.exceptions import APITimeoutError"],
        }
    )


def _acmesdk_app(tmp_path: Path) -> Path:
    root = tmp_path / "acmesdk-app"
    _write(
        root / "pkg" / "guard.py",
        """\
        from acmesdk.errors import Timeout

        def safe(fn):
            try:
                return fn()
            except Timeout:
                return None
        """,
    )
    _write(root / "pkg" / "__init__.py", "")
    _write(root / "acmesdk" / "__init__.py", "")
    _write(
        root / "acmesdk" / "exceptions.py",
        """\
        class APITimeoutError(Exception):
            pass
        """,
    )
    _write(
        root / "acmesdk" / "errors.py",
        """\
        class Timeout(Exception):
            pass
        """,
    )
    return root


def test_import_failure_only_rejects_assertion_and_failed_lines():
    collecting = (
        "ImportError while loading conftest '/tmp/checks/conftest.py'.\n"
        "E   ModuleNotFoundError: No module named 'missing_test_extra'\n"
    )
    assert _import_failure_only(collecting)
    assert not _import_failure_only(collecting + "\nAssertionError: boom\n")
    assert not _import_failure_only("FAILED checks/test_fine.py::test_fine - assert 0 == 1\n")
    assert not _import_failure_only("NameError: name 'x' is not defined\n")


def test_rewrite_introduced_missing_detects_new_imports_only():
    output = "ModuleNotFoundError: No module named 'missing_pkg_from_rewrite'\n"
    sink = {
        "site": type("S", (), {"path": "work.py"})(),
        "edit": type("E", (), {"new_imports": ("import missing_pkg_from_rewrite",)})(),
        "block": "def fine(client):\n    return client.new_call(1)\n",
    }
    assert _rewrite_introduced_missing(output, {1: sink}, {"work.py": "def fine(client):\n    return client.old_call(1)\n"})
    other = (
        "ImportError while loading conftest.\n"
        "ModuleNotFoundError: No module named 'missing_test_extra'\n"
    )
    assert not _rewrite_introduced_missing(other, {1: sink}, {"work.py": "def fine(client):\n    return client.old_call(1)\n"})


def test_collection_importerror_keeps_good_acmesdk_rewrite(tmp_path: Path):
    """conftest imports a missing optional extra: keep the Timeout remap."""
    root = _acmesdk_app(tmp_path)
    _write(root / "checks" / "conftest.py", "import missing_test_extra\n")
    _write(
        root / "checks" / "test_safe.py",
        """\
        from pkg.guard import safe

        def test_safe():
            assert safe(lambda: 1) == 1
        """,
    )
    client = FakeModelClient(responses=[_timeout_rewrite(), "moved Timeout to APITimeoutError"])
    report = apply_sites(
        _timeout_sites(),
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
    text = (root / "pkg" / "guard.py").read_text(encoding="utf-8")
    assert "from acmesdk.exceptions import APITimeoutError" in text
    assert "from acmesdk.errors import Timeout" not in text
    assert result.status != SiteStatus.NEEDS_HUMAN, (result.status, result.error, result.why)
    assert "reverted" not in (result.error or "")
    # Collection could not run tests: fixed but not verified is fine.
    assert result.status in {
        SiteStatus.FIXED_NOT_COVERED,
        SiteStatus.FIXED_UNVERIFIED,
    }, (result.status, result.error, result.why)
    # Do not spend model retries on an unrelated collection ImportError.
    assert len(client.calls) <= 2, len(client.calls)


def test_rewrite_that_imports_a_missing_module_still_reverts(tmp_path: Path):
    """A rewrite that adds a missing module must still be retried or reverted."""
    root = tmp_path / "acmesdk-app"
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
        # Import the app module at collection so a bad rewrite import surfaces.
        import work  # noqa: F401
        """,
    )
    _write(
        root / "checks" / "test_fine.py",
        """\
        import work
        from support import Client

        def test_fine():
            assert work.fine(Client()) == 1
        """,
    )
    bad = json.dumps(
        {
            "function_source": "def fine(client):\n    return client.new_call(1)\n",
            "new_imports": ["import missing_pkg_from_rewrite"],
        }
    )
    client = FakeModelClient(responses=[bad, "why", bad, bad])
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "old_call renamed to new_call",
                "confidence": "high",
                "source": "wheel",
                "kind": "param_renamed",
                "symbol": "Client.old_call",
                "old": "old_call",
                "new": "new_call",
                "sites": [
                    {
                        "path": "work.py",
                        "line": 2,
                        "expr": "client.old_call",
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
    report = apply_sites(
        sites_from_payload(payload),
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
    assert result.status == SiteStatus.NEEDS_HUMAN, (result.status, result.error, result.why)
    assert "reverted" in (result.error or "")
    assert "old_call(1)" in (root / "work.py").read_text(encoding="utf-8")


def test_assertion_failure_still_reverts_bad_rewrite(tmp_path: Path):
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
        root / "checks" / "test_fine.py",
        """\
        import work
        from support import Client

        def test_fine():
            assert work.fine(Client()) == 1
        """,
    )
    bad = json.dumps(
        {
            "function_source": "def fine(client):\n    return client.new_call(0)\n",
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[bad, "why", bad, bad])
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "old_call renamed to new_call",
                "confidence": "high",
                "source": "wheel",
                "kind": "param_renamed",
                "symbol": "Client.old_call",
                "old": "old_call",
                "new": "new_call",
                "sites": [
                    {
                        "path": "work.py",
                        "line": 2,
                        "expr": "client.old_call",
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
    report = apply_sites(
        sites_from_payload(payload),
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


def test_suite_blocked_command_never_started_still_keeps_rewrite(tmp_path: Path):
    root = tmp_path / "acmekit-app"
    _write(root / "work.py", "def fine(client):\n    return client.old_call(1)\n")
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
        from support import Client

        def test_fine():
            assert work.fine(Client()) == 1
        """,
    )
    good = json.dumps(
        {
            "function_source": "def fine(client):\n    return client.new_call(1)\n",
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[good, "why"])
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "old_call renamed to new_call",
                "confidence": "high",
                "source": "wheel",
                "kind": "param_renamed",
                "symbol": "Client.old_call",
                "old": "old_call",
                "new": "new_call",
                "sites": [
                    {
                        "path": "work.py",
                        "line": 2,
                        "expr": "client.old_call",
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
    report = apply_sites(
        sites_from_payload(payload),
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
    assert result.status == SiteStatus.FIXED_NOT_COVERED
    assert "reverted" not in (result.error or "")
    assert report.suite_blocked.startswith("test command could not run:")
