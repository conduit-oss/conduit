"""Round-5 Fix M: public re-export paths for renamed exceptions.

Made-up acmesdk fixtures only. No real third-party packages.

When exceptions move into a private ``_exceptions`` module and are re-exported
from the package root, impact must name the public alias, the dropped-exception
guard must accept dotted ``acmesdk.Name`` uses, and apply must reject private
module imports when a public re-export exists.
"""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import (
    ApplyConfig,
    _reject_dropped_exception_candidate,
    apply_sites,
)
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.inventory import IMPORTS_FAILURE, build_allowlist
from conduit.apply.models import ContextPack, ImpactSite, SiteStatus
from conduit.impact.api import diff_wheels


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def _settings():
    from conduit.apply.config import TokenFactorySettings

    return TokenFactorySettings(
        api_key="test",
        base_url="https://example.invalid",
        model="test-model",
        model_small="test-model-small",
    )


def _acmesdk_private_exceptions_trees(tmp_path: Path) -> tuple[Path, Path]:
    """1.0 errors.py → 2.0 ``_exceptions`` + package re-exports."""
    old = tmp_path / "acmesdk_old"
    new = tmp_path / "acmesdk_new"
    _write(old / "acmesdk" / "__init__.py", "")
    _write(
        old / "acmesdk" / "errors.py",
        """
        class Timeout(Exception):
            pass

        class RateLimitError(Exception):
            pass

        class APIError(Exception):
            pass
        """,
    )
    _write(
        new / "acmesdk" / "__init__.py",
        """
        from ._exceptions import APIError, RateLimitError, APITimeoutError
        """,
    )
    _write(
        new / "acmesdk" / "_exceptions.py",
        """
        class APIError(Exception):
            pass

        class RateLimitError(Exception):
            pass

        class APITimeoutError(Exception):
            pass
        """,
    )
    return old, new


def _by_symbol(diff) -> dict[str, object]:
    return {item.symbol: item for item in diff}


def test_impact_prefers_public_reexport_over_private_module(tmp_path: Path):
    """Timeout→acmesdk.APITimeoutError, never acmesdk._exceptions.*."""
    old, new = _acmesdk_private_exceptions_trees(tmp_path)
    found = _by_symbol(diff_wheels(old, new))

    timeout = found["acmesdk.errors.Timeout"]
    assert timeout.new == "acmesdk.APITimeoutError"
    assert "_exceptions" not in (timeout.new or "")
    assert "_exceptions" not in (timeout.detail or "")
    assert "APITimeoutError" in (timeout.detail or "")

    rate = found["acmesdk.errors.RateLimitError"]
    assert rate.new == "acmesdk.RateLimitError"
    assert "_exceptions" not in (rate.new or "")

    api_err = found["acmesdk.errors.APIError"]
    assert api_err.new == "acmesdk.APIError"
    assert "_exceptions" not in (api_err.new or "")


def _timeout_pack(*, candidate: str = "acmesdk.APITimeoutError") -> ContextPack:
    site = ImpactSite(
        path="pkg/guard.py",
        line=6,
        expr="acmesdk.errors.Timeout",
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        change=f"errors.Timeout moved to {candidate}",
        confidence="high",
        source="wheel",
        kind="removed",
        symbol="acmesdk.errors.Timeout",
        old_signature="acmesdk.errors.Timeout",
        new_signature=candidate,
        candidates=({"symbol": candidate, "signature": candidate.rsplit(".", 1)[-1]},),
    )
    return ContextPack(
        site=site,
        file_path="pkg/guard.py",
        imports="import acmesdk\n",
        function_name="safe",
        function_source="",
        function_start_line=1,
        function_end_line=10,
        full_source="",
        release_diff={},
        new_signature=candidate,
        new_docstring="",
        candidates=[{"symbol": candidate, "signature": candidate.rsplit(".", 1)[-1]}],
    )


def test_guard_accepts_dotted_attribute_replacement():
    """except acmesdk.APITimeoutError counts as using the replacement."""
    pack = _timeout_pack()
    patched = textwrap.dedent(
        """
        import acmesdk

        def safe(fn):
            try:
                return fn()
            except (acmesdk.APITimeoutError, acmesdk.RateLimitError):
                return None
        """
    ).lstrip()
    _reject_dropped_exception_candidate(pack, patched)


def test_guard_still_rejects_bare_exception():
    """Widening to Exception still fails when a candidate is listed."""
    from conduit.apply.engine import PatchError

    pack = _timeout_pack()
    patched = textwrap.dedent(
        """
        def safe(fn):
            try:
                return fn()
            except Exception:
                return None
        """
    ).lstrip()
    try:
        _reject_dropped_exception_candidate(pack, patched)
    except PatchError as exc:
        err = str(exc)
        assert "Exception" in err
        assert "APITimeoutError" in err
    else:
        raise AssertionError("expected PatchError for bare Exception rewrite")


def test_guard_still_rejects_dropped_name():
    """Dropping the exception without the replacement still fails."""
    from conduit.apply.engine import PatchError

    pack = _timeout_pack()
    patched = textwrap.dedent(
        """
        def safe(fn):
            try:
                return fn()
            except ValueError:
                return None
        """
    ).lstrip()
    try:
        _reject_dropped_exception_candidate(pack, patched)
    except PatchError as exc:
        err = str(exc)
        assert "dropped" in err.lower()
        assert "APITimeoutError" in err
    else:
        raise AssertionError("expected PatchError for dropped exception")


def _consumer_a_repo(tmp_path: Path) -> Path:
    root = tmp_path / "app_a"
    _write(
        root / "pkg" / "guard.py",
        """
        import acmesdk

        def safe(fn):
            try:
                return fn()
            except (acmesdk.errors.Timeout, acmesdk.errors.RateLimitError):
                return None
        """,
    )
    return root


def _consumer_b_repo(tmp_path: Path) -> Path:
    root = tmp_path / "app_b"
    _write(
        root / "pkg" / "guard.py",
        """
        from acmesdk.errors import Timeout, RateLimitError

        def safe(fn):
            try:
                return fn()
            except (Timeout, RateLimitError):
                return None
        """,
    )
    return root


def _dual_timeout_payload(*, new_timeout: str, new_rate: str) -> dict:
    return {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": f"errors.Timeout moved to {new_timeout}",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.errors.Timeout",
                "old": "acmesdk.errors.Timeout",
                "new": new_timeout,
                "candidates": [],
                "sites": [
                    {"path": "pkg/guard.py", "line": 1, "expr": "Timeout", "confidence": "high"},
                    {"path": "pkg/guard.py", "line": 6, "expr": "Timeout", "confidence": "high"},
                ],
            },
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": f"errors.RateLimitError moved to {new_rate}",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.errors.RateLimitError",
                "old": "acmesdk.errors.RateLimitError",
                "new": new_rate,
                "candidates": [],
                "sites": [
                    {
                        "path": "pkg/guard.py",
                        "line": 1,
                        "expr": "RateLimitError",
                        "confidence": "high",
                    },
                    {
                        "path": "pkg/guard.py",
                        "line": 6,
                        "expr": "RateLimitError",
                        "confidence": "high",
                    },
                ],
            },
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }


def _install_acmesdk_v2(tmp_path: Path) -> Path:
    """Installable site-packages tree for allowlist / import gate."""
    site = tmp_path / "site-packages"
    _write(
        site / "acmesdk" / "__init__.py",
        """
        from ._exceptions import APIError, RateLimitError, APITimeoutError
        """,
    )
    _write(
        site / "acmesdk" / "_exceptions.py",
        """
        class APIError(Exception):
            pass

        class RateLimitError(Exception):
            pass

        class APITimeoutError(Exception):
            pass
        """,
    )
    return site


def test_apply_accepts_consumer_a_dotted_public_rewrite(tmp_path: Path):
    """Consumer A: except (acmesdk.APITimeoutError, acmesdk.RateLimitError) on attempt 1."""
    root = _consumer_a_repo(tmp_path)
    site_pkgs = _install_acmesdk_v2(tmp_path)
    payload = _dual_timeout_payload(
        new_timeout="acmesdk.APITimeoutError",
        new_rate="acmesdk.RateLimitError",
    )
    # Only the except-line sites (line 6).
    sites = [site for site in sites_from_payload(payload) if site.line == 6]
    reply = json.dumps(
        {
            "function_source": (
                "def safe(fn):\n"
                "    try:\n"
                "        return fn()\n"
                "    except (acmesdk.APITimeoutError, acmesdk.RateLimitError):\n"
                "        return None\n"
            ),
            "new_imports": [],
        }
    )

    def cleared(_root: Path, site, patched: str) -> bool:
        return "acmesdk.APITimeoutError" in patched and "acmesdk.errors" not in patched

    sys.path.insert(0, str(site_pkgs))
    try:
        client = FakeModelClient(responses=[reply, "use public names", reply, "use RateLimitError"])
        report = apply_sites(
            sites,
            ApplyConfig(
                root=root,
                settings=_settings(),
                write=True,
                client=client,
                site_cleared=cleared,
            ),
        )
    finally:
        sys.path.remove(str(site_pkgs))

    assert report.results[0].status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (report.results[0].status, report.results[0].error, report.results[0].why)
    # First site should clear on the first propose (no guard rejection → retry).
    assert len(client.calls) <= 4
    text = (root / "pkg" / "guard.py").read_text(encoding="utf-8")
    assert "acmesdk.APITimeoutError" in text
    assert "acmesdk.errors" not in text
    assert "_exceptions" not in text


def test_apply_accepts_consumer_b_public_import(tmp_path: Path):
    """Consumer B: from acmesdk import APITimeoutError, RateLimitError is accepted."""
    root = _consumer_b_repo(tmp_path)
    site_pkgs = _install_acmesdk_v2(tmp_path)
    payload = _dual_timeout_payload(
        new_timeout="acmesdk.APITimeoutError",
        new_rate="acmesdk.RateLimitError",
    )
    sites = [site for site in sites_from_payload(payload) if site.line == 6]
    reply = json.dumps(
        {
            "function_source": (
                "def safe(fn):\n"
                "    try:\n"
                "        return fn()\n"
                "    except (APITimeoutError, RateLimitError):\n"
                "        return None\n"
            ),
            "new_imports": ["from acmesdk import APITimeoutError, RateLimitError"],
        }
    )

    def cleared(_root: Path, site, patched: str) -> bool:
        return (
            "APITimeoutError" in patched
            and "from acmesdk import" in patched
            and "_exceptions" not in patched
            and "acmesdk.errors" not in patched
        )

    sys.path.insert(0, str(site_pkgs))
    try:
        allowlist = build_allowlist("acmesdk", search_path=[site_pkgs])
        assert "acmesdk.APITimeoutError" in allowlist
        client = FakeModelClient(responses=[reply, "ok", reply, "ok"])
        report = apply_sites(
            sites,
            ApplyConfig(
                root=root,
                settings=_settings(),
                write=True,
                client=client,
                site_cleared=cleared,
            ),
        )
    finally:
        sys.path.remove(str(site_pkgs))

    assert any(
        result.status
        in {
            SiteStatus.FIXED_VERIFIED,
            SiteStatus.FIXED_UNVERIFIED,
            SiteStatus.FIXED_NOT_COVERED,
        }
        for result in report.results
    ), [(r.status, r.error, r.why) for r in report.results]
    text = (root / "pkg" / "guard.py").read_text(encoding="utf-8")
    assert "from acmesdk import APITimeoutError, RateLimitError" in text
    assert "_exceptions" not in text


def test_apply_rejects_private_exceptions_import(tmp_path: Path):
    """from acmesdk._exceptions import ... is rejected; feedback says use acmesdk.Name."""
    root = _consumer_b_repo(tmp_path)
    site_pkgs = _install_acmesdk_v2(tmp_path)
    payload = _dual_timeout_payload(
        new_timeout="acmesdk.APITimeoutError",
        new_rate="acmesdk.RateLimitError",
    )
    sites = [site for site in sites_from_payload(payload) if site.line == 6]
    sites = [sites[0]]  # Timeout only
    bad = json.dumps(
        {
            "function_source": (
                "def safe(fn):\n"
                "    try:\n"
                "        return fn()\n"
                "    except (APITimeoutError, RateLimitError):\n"
                "        return None\n"
            ),
            "new_imports": [
                "from acmesdk._exceptions import APITimeoutError, RateLimitError"
            ],
        }
    )

    sys.path.insert(0, str(site_pkgs))
    try:
        client = FakeModelClient(responses=[bad, bad, bad])
        report = apply_sites(
            sites,
            ApplyConfig(
                root=root,
                settings=_settings(),
                write=True,
                client=client,
                site_cleared=lambda *_a, **_k: True,
            ),
        )
    finally:
        sys.path.remove(str(site_pkgs))

    assert report.results[0].status == SiteStatus.NEEDS_HUMAN
    err = (report.results[0].error or "") + (report.results[0].why or "")
    assert IMPORTS_FAILURE in err or "use acmesdk.APITimeoutError" in err
    assert "use acmesdk.APITimeoutError" in err
    assert "_exceptions" in err
    text = (root / "pkg" / "guard.py").read_text(encoding="utf-8")
    assert "from acmesdk.errors import Timeout" in text
