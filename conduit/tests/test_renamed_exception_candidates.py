"""Renamed exception classes under a moved errors→exceptions module.

Made-up acmesdk / acmekit fixtures only. No real third-party packages.

When ``Timeout`` becomes ``APITimeoutError`` (and similar leaf renames), impact
must list the destination instead of ``no replacement``, and apply must reject
rewrites that widen the handler to bare ``Exception``.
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


def _acmesdk_trees(tmp_path: Path) -> tuple[Path, Path]:
    old = tmp_path / "acmesdk_old"
    new = tmp_path / "acmesdk_new"
    _write(old / "acmesdk" / "__init__.py", "")
    _write(
        old / "acmesdk" / "errors.py",
        """
        class APIError(Exception):
            pass

        class Timeout(APIError):
            pass

        class RateLimitError(APIError):
            pass

        class Fatal(APIError):
            pass
        """,
    )
    _write(new / "acmesdk" / "__init__.py", "")
    _write(
        new / "acmesdk" / "exceptions.py",
        """
        class APIError(Exception):
            pass

        class APITimeoutError(APIError):
            pass

        class RateLimitError(APIError):
            pass
        """,
    )
    return old, new


def _acmekit_trees(tmp_path: Path) -> tuple[Path, Path]:
    old = tmp_path / "acmekit_old"
    new = tmp_path / "acmekit_new"
    _write(old / "acmekit" / "__init__.py", "")
    _write(
        old / "acmekit" / "errors.py",
        """
        class RenderTimeout(Exception):
            pass
        """,
    )
    _write(new / "acmekit" / "__init__.py", "")
    _write(
        new / "acmekit" / "exceptions.py",
        """
        class RenderTimeoutError(Exception):
            pass
        """,
    )
    return old, new


def _ambiguous_timeout_trees(tmp_path: Path) -> tuple[Path, Path]:
    old = tmp_path / "amb_old"
    new = tmp_path / "amb_new"
    _write(old / "acmesdk" / "__init__.py", "")
    _write(
        old / "acmesdk" / "errors.py",
        """
        class Timeout(Exception):
            pass
        """,
    )
    _write(new / "acmesdk" / "__init__.py", "")
    _write(
        new / "acmesdk" / "exceptions.py",
        """
        class TimeoutA(Exception):
            pass

        class TimeoutB(Exception):
            pass
        """,
    )
    return old, new


def _by_symbol(diff) -> dict[str, object]:
    return {item.symbol: item for item in diff}


def test_acmesdk_renamed_timeout_and_rate_limit(tmp_path: Path):
    """Timeout→APITimeoutError and RateLimitError→exceptions.RateLimitError."""
    old, new = _acmesdk_trees(tmp_path)
    diff = diff_wheels(old, new)
    found = _by_symbol(diff)

    timeout = found["acmesdk.errors.Timeout"]
    assert timeout.kind == "removed"
    assert timeout.new == "acmesdk.exceptions.APITimeoutError"
    assert "no replacement" not in (timeout.detail or "").lower()
    assert "moved to" in (timeout.detail or "").lower()

    rate = found["acmesdk.errors.RateLimitError"]
    assert rate.new == "acmesdk.exceptions.RateLimitError"
    assert "no replacement" not in (rate.detail or "").lower()

    fatal = found["acmesdk.errors.Fatal"]
    assert not (fatal.new or "").strip()
    assert "no replacement" in (fatal.detail or "").lower()


def test_acmekit_render_timeout_renamed(tmp_path: Path):
    """RenderTimeout→RenderTimeoutError across errors→exceptions."""
    old, new = _acmekit_trees(tmp_path)
    diff = diff_wheels(old, new)
    found = _by_symbol(diff)
    item = found["acmekit.errors.RenderTimeout"]
    assert item.new == "acmekit.exceptions.RenderTimeoutError"
    assert "no replacement" not in (item.detail or "").lower()


def test_ambiguous_timeout_tokens_stay_no_replacement(tmp_path: Path):
    """Two new classes both containing Timeout tokens → no unique candidate."""
    old, new = _ambiguous_timeout_trees(tmp_path)
    diff = diff_wheels(old, new)
    found = _by_symbol(diff)
    item = found["acmesdk.errors.Timeout"]
    assert not (item.new or "").strip()
    assert "no replacement" in (item.detail or "").lower()


def _guard_repo(tmp_path: Path) -> Path:
    root = tmp_path / "app"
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


def _timeout_impact_payload(*, with_candidate: bool = True) -> dict:
    impact = {
        "dependency": "acmesdk",
        "from_version": "1.0",
        "to_version": "2.0",
        "change": "errors.Timeout moved to acmesdk.exceptions.APITimeoutError",
        "confidence": "high",
        "source": "wheel",
        "kind": "removed",
        "symbol": "acmesdk.errors.Timeout",
        "old": "acmesdk.errors.Timeout",
        "new": "acmesdk.exceptions.APITimeoutError" if with_candidate else "",
        "candidates": (
            [{"symbol": "acmesdk.exceptions.APITimeoutError", "signature": "APITimeoutError"}]
            if with_candidate
            else []
        ),
        "sites": [
            {"path": "pkg/guard.py", "line": 1, "expr": "Timeout", "confidence": "high"},
            {"path": "pkg/guard.py", "line": 6, "expr": "Timeout", "confidence": "high"},
        ],
    }
    if not with_candidate:
        impact["change"] = (
            "errors.Timeout removed; no replacement in the new wheel "
            "(use the stdlib or remove the call)"
        )
        impact["new"] = ""
        impact["candidates"] = []
    return {
        "dependency": "acmesdk",
        "impacts": [impact],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }


def test_apply_rejects_except_exception_when_candidate_listed(tmp_path: Path):
    """Bare Exception rewrite is rejected with feedback naming APITimeoutError."""
    root = _guard_repo(tmp_path)
    sites = sites_from_payload(_timeout_impact_payload(with_candidate=True))
    # Only the except-line site for Timeout.
    sites = [site for site in sites if site.line == 6]
    bad = json.dumps(
        {
            "function_source": (
                "def safe(fn):\n"
                "    try:\n"
                "        return fn()\n"
                "    except Exception:\n"
                "        return None\n"
            ),
            "new_imports": [],
        }
    )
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
    assert report.results[0].status == SiteStatus.NEEDS_HUMAN
    err = (report.results[0].error or "") + (report.results[0].why or "")
    assert "APITimeoutError" in err
    assert "Exception" in err
    text = (root / "pkg" / "guard.py").read_text(encoding="utf-8")
    assert "from acmesdk.errors import Timeout" in text


def test_apply_accepts_renamed_exception_rewrite(tmp_path: Path):
    """Fake model importing APITimeoutError / RateLimitError is accepted."""
    root = _guard_repo(tmp_path)
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "errors.Timeout moved to acmesdk.exceptions.APITimeoutError",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.errors.Timeout",
                "old": "acmesdk.errors.Timeout",
                "new": "acmesdk.exceptions.APITimeoutError",
                "candidates": [
                    {
                        "symbol": "acmesdk.exceptions.APITimeoutError",
                        "signature": "APITimeoutError",
                    }
                ],
                "sites": [
                    {"path": "pkg/guard.py", "line": 1, "expr": "Timeout", "confidence": "high"},
                    {"path": "pkg/guard.py", "line": 6, "expr": "Timeout", "confidence": "high"},
                ],
            },
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "errors.RateLimitError moved to acmesdk.exceptions.RateLimitError",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.errors.RateLimitError",
                "old": "acmesdk.errors.RateLimitError",
                "new": "acmesdk.exceptions.RateLimitError",
                "candidates": [
                    {
                        "symbol": "acmesdk.exceptions.RateLimitError",
                        "signature": "RateLimitError",
                    }
                ],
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
    sites = sites_from_payload(payload)
    reply = json.dumps(
        {
            "function_source": (
                "def safe(fn):\n"
                "    try:\n"
                "        return fn()\n"
                "    except (APITimeoutError, RateLimitError):\n"
                "        return None\n"
            ),
            "new_imports": [
                "from acmesdk.exceptions import APITimeoutError, RateLimitError"
            ],
        }
    )

    def cleared(_root: Path, site, patched: str) -> bool:
        if "Timeout" in site.symbol and "RateLimit" not in site.symbol:
            return (
                "APITimeoutError" in patched
                and "from acmesdk.errors import" not in patched
            )
        return "RateLimitError" in patched and "acmesdk.exceptions" in patched

    client = FakeModelClient(
        responses=[
            reply,
            "use APITimeoutError",
            reply,
            "use RateLimitError",
        ]
    )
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
    assert "acmesdk.errors" not in text
    assert "from acmesdk.exceptions import APITimeoutError, RateLimitError" in text
    assert "except (APITimeoutError, RateLimitError)" in text


def test_apply_allows_except_exception_when_no_candidate(tmp_path: Path):
    """Without a listed replacement, widening to Exception is unchanged."""
    root = tmp_path / "app"
    _write(
        root / "pkg" / "guard.py",
        """
        from acmesdk.errors import Fatal

        def safe(fn):
            try:
                return fn()
            except Fatal:
                return None
        """,
    )
    payload = _timeout_impact_payload(with_candidate=False)
    payload["impacts"][0]["symbol"] = "acmesdk.errors.Fatal"
    payload["impacts"][0]["old"] = "acmesdk.errors.Fatal"
    payload["impacts"][0]["sites"] = [
        {"path": "pkg/guard.py", "line": 1, "expr": "Fatal", "confidence": "high"},
        {"path": "pkg/guard.py", "line": 6, "expr": "Fatal", "confidence": "high"},
    ]
    sites = [site for site in sites_from_payload(payload) if site.line == 6]
    reply = json.dumps(
        {
            "function_source": (
                "def safe(fn):\n"
                "    try:\n"
                "        return fn()\n"
                "    except Exception:\n"
                "        return None\n"
            ),
            "new_imports": [],
        }
    )
    def cleared(_root: Path, site, patched: str) -> bool:
        return "except Exception" in patched and "except Fatal" not in patched

    client = FakeModelClient(responses=[reply, "use Exception"])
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
    assert report.results[0].status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (report.results[0].status, report.results[0].error)
