"""Fix G: a correct lead rewrite must not be rejected for unfixed sibling sites.

Made-up acmesdk only. 1.0 has ``errors.RateLimitError``, ``errors.TimeoutError``,
and module setting ``acmesdk.base_url``. 2.0 moves to ``exceptions.RateLimitError``,
``APITimeoutError``, and ``Client(base_url=...)`` (no module setting).

``remaining_breaks`` used to treat every same-expression hit in the file as a
break of the site under rewrite. A correct per-function lead was rejected while
later sites of the same symbol (or a co-located different symbol) were still
unfixed — including mutual blocking where each site failed only for the other's
lines. The lead's own lines must still fail when the removed name remains.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from types import SimpleNamespace

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import ImpactSite, SiteStatus
from conduit.apply.verify import remaining_breaks
from conduit.impact.model import Impact, SiteHit

from test_apply import _EXERCISE, _settings

_FIXED = {
    SiteStatus.FIXED_VERIFIED,
    SiteStatus.FIXED_UNVERIFIED,
    SiteStatus.FIXED_NOT_COVERED,
    SiteStatus.FIXED_NEEDS_REVIEW,
}


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


_GUARD_SOURCE = """\
import acmesdk

def handle_rate(fn):
    try:
        return fn()
    except acmesdk.errors.RateLimitError:
        return None

def handle_timeout(fn):
    try:
        return fn()
    except acmesdk.errors.TimeoutError:
        return None

def set_endpoint(url):
    acmesdk.base_url = url
    return url

def bootstrap(url, fn):
    acmesdk.base_url = url
    try:
        return fn()
    except acmesdk.errors.RateLimitError:
        return None
"""


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "app"
    _write(root / "guard.py", _GUARD_SOURCE)
    return root


def _payload() -> dict:
    return {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "errors.RateLimitError removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.errors.RateLimitError",
                "sites": [
                    {
                        "path": "guard.py",
                        "line": 6,
                        "expr": "acmesdk.errors.RateLimitError",
                        "confidence": "high",
                    },
                    {
                        "path": "guard.py",
                        "line": 23,
                        "expr": "acmesdk.errors.RateLimitError",
                        "confidence": "high",
                    },
                ],
            },
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "errors.TimeoutError removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.errors.TimeoutError",
                "sites": [
                    {
                        "path": "guard.py",
                        "line": 12,
                        "expr": "acmesdk.errors.TimeoutError",
                        "confidence": "high",
                    },
                ],
            },
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "module setting base_url removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.base_url",
                "sites": [
                    {
                        "path": "guard.py",
                        "line": 16,
                        "expr": "acmesdk.base_url",
                        "confidence": "high",
                    },
                    {
                        "path": "guard.py",
                        "line": 20,
                        "expr": "acmesdk.base_url",
                        "confidence": "high",
                    },
                ],
            },
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }


_SPECS = (
    (
        "acmesdk.errors.RateLimitError",
        "acmesdk.errors.RateLimitError",
        "errors.RateLimitError removed",
    ),
    (
        "acmesdk.errors.TimeoutError",
        "acmesdk.errors.TimeoutError",
        "errors.TimeoutError removed",
    ),
    ("acmesdk.base_url", "acmesdk.base_url", "module setting base_url removed"),
)


def _scan_impacts(root: Path, site: ImpactSite) -> list[Impact]:
    """Impact stand-in: every still-present old qualified name is its own hit."""
    lines = (root / site.path).read_text(encoding="utf-8").splitlines()
    by_symbol: dict[str, list[SiteHit]] = {}
    changes: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        for needle, symbol, change in _SPECS:
            if needle not in line:
                continue
            by_symbol.setdefault(symbol, []).append(
                SiteHit(path=site.path, line=number, expr=needle, confidence="high")
            )
            changes[symbol] = change
    return [
        Impact(
            dependency="acmesdk",
            from_version="1.0",
            to_version="2.0",
            change=changes[symbol],
            confidence="high",
            source="wheel",
            sites=tuple(hits),
            kind="removed",
            symbol=symbol,
        )
        for symbol, hits in by_symbol.items()
    ]


class _NullCtx:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def _patch_recheck(monkeypatch) -> None:
    """Drive remaining_breaks through controlled hits without real wheels.

    Patches collect_impacts / service map so the real ``_breaks_listed`` filter
    runs (same-or-inside vs span-scoped).
    """
    from conduit.apply import verify as verify_mod
    import conduit.outside_in.bridge as bridge_mod
    import conduit.outside_in.library_types as types_mod

    def collect_impacts(root, service_map, **kwargs):
        site = collect_impacts.site
        return _scan_impacts(root, site), ["acmesdk"], []

    collect_impacts.site = None  # type: ignore[attr-defined]
    real_breaks_listed = verify_mod._breaks_listed

    def breaks_listed(root, site, *, span, fixtures, allow_network, original=""):
        collect_impacts.site = site  # type: ignore[attr-defined]
        return real_breaks_listed(
            root, site, span=span, fixtures=fixtures, allow_network=allow_network, original=original
        )

    monkeypatch.setattr(verify_mod, "_breaks_listed", breaks_listed)
    monkeypatch.setattr("conduit.impact.run.collect_impacts", collect_impacts)
    monkeypatch.setattr(bridge_mod, "build_service_map", lambda *a, **k: (SimpleNamespace(chains=[]), None))
    monkeypatch.setattr(types_mod, "types_from", lambda *_a, **_k: _NullCtx())
    monkeypatch.setattr(types_mod, "installed_version", lambda *_a, **_k: "")
    monkeypatch.setattr(verify_mod, "_unknown_keyword_breaks", lambda *a, **k: [])
    monkeypatch.setattr(verify_mod, "_type_breaks", lambda *a, **k: [])


def _fn(source: str, imports: list[str] | None = None) -> str:
    return json.dumps({"function_source": source, "new_imports": imports or []})


def test_remaining_breaks_ignores_sibling_same_symbol_outside_span(tmp_path: Path, monkeypatch):
    """Lead span clear ⇒ no breaks, even when another function still uses the symbol."""
    root = _repo(tmp_path)
    _patch_recheck(monkeypatch)
    site = ImpactSite(
        path="guard.py",
        line=6,
        expr="acmesdk.errors.RateLimitError",
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        change="errors.RateLimitError removed",
        confidence="high",
        source="wheel",
        kind="removed",
        symbol="acmesdk.errors.RateLimitError",
    )
    patched = textwrap.dedent(
        """\
        import acmesdk

        def handle_rate(fn):
            try:
                return fn()
            except acmesdk.exceptions.RateLimitError:
                return None

        def handle_timeout(fn):
            try:
                return fn()
            except acmesdk.errors.TimeoutError:
                return None

        def set_endpoint(url):
            acmesdk.base_url = url
            return url

        def bootstrap(url, fn):
            acmesdk.base_url = url
            try:
                return fn()
            except acmesdk.errors.RateLimitError:
                return None
        """
    )
    # handle_rate occupies lines 3–7 in the patched file.
    found = remaining_breaks(
        root, site, patched, span=(3, 7), fixtures=tmp_path / "fixtures", original=_GUARD_SOURCE
    )
    assert found == [], found


def test_remaining_breaks_still_fails_lead_own_lines(tmp_path: Path, monkeypatch):
    """Span scoping is not a free pass: the lead's own removed name still fails."""
    root = _repo(tmp_path)
    _patch_recheck(monkeypatch)
    site = ImpactSite(
        path="guard.py",
        line=6,
        expr="acmesdk.errors.RateLimitError",
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        change="errors.RateLimitError removed",
        confidence="high",
        source="wheel",
        kind="removed",
        symbol="acmesdk.errors.RateLimitError",
    )
    found = remaining_breaks(
        root,
        site,
        _GUARD_SOURCE,
        span=(3, 7),
        fixtures=tmp_path / "fixtures",
        original=_GUARD_SOURCE,
    )
    assert found, "expected the lead's own RateLimitError lines to remain"
    assert any("RateLimitError" in text for text, _ in found), found
    # Must cite a line inside the lead span, not only a sibling later in the file.
    assert any(
        span_line <= 7
        for text, _ in found
        for span_line in [int(text.split(":", 1)[1].split(" ", 1)[0])]
    ), found


def test_lead_hunk_kept_while_sibling_sites_tracked(tmp_path: Path, monkeypatch):
    """Fake model fixes only each lead site; first hunk stays; others stay tracked."""
    root = _repo(tmp_path)
    _patch_recheck(monkeypatch)
    sites = sites_from_payload(_payload())
    rate_reply = _fn(
        "def handle_rate(fn):\n"
        "    try:\n"
        "        return fn()\n"
        "    except acmesdk.exceptions.RateLimitError:\n"
        "        return None\n",
    )
    timeout_reply = _fn(
        "def handle_timeout(fn):\n"
        "    try:\n"
        "        return fn()\n"
        "    except acmesdk.exceptions.APITimeoutError:\n"
        "        return None\n",
    )
    endpoint_reply = _fn(
        "def set_endpoint(url):\n"
        "    return acmesdk.Client(base_url=url)\n",
    )
    bootstrap_rate = _fn(
        "def bootstrap(url, fn):\n"
        "    acmesdk.base_url = url\n"
        "    try:\n"
        "        return fn()\n"
        "    except acmesdk.exceptions.RateLimitError:\n"
        "        return None\n",
    )
    bootstrap_base = _fn(
        "def bootstrap(url, fn):\n"
        "    client = acmesdk.Client(base_url=url)\n"
        "    try:\n"
        "        return fn()\n"
        "    except acmesdk.exceptions.RateLimitError:\n"
        "        return None\n",
    )
    client = FakeModelClient(
        responses=[
            rate_reply,
            "moved RateLimitError for handle_rate",
            timeout_reply,
            "TimeoutError -> APITimeoutError",
            endpoint_reply,
            "base_url via Client",
            bootstrap_rate,
            "RateLimitError in bootstrap",
            bootstrap_base,
            "base_url in bootstrap",
            bootstrap_base,
            bootstrap_base,
            bootstrap_base,
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3),
            write=True,
            test_cmd=_EXERCISE,
            client=client,
            recheck_impact=True,
            fixtures=tmp_path / "fixtures",
        ),
    )
    assert len(report.results) >= 2, report.results
    handle_rate = next(r for r in report.results if r.site.line == 6)
    assert handle_rate.status in _FIXED, (handle_rate.status, handle_rate.error, handle_rate.why)
    assert handle_rate.status != SiteStatus.NEEDS_HUMAN
    text = (root / "guard.py").read_text(encoding="utf-8")
    assert "def handle_rate" in text
    assert "acmesdk.exceptions.RateLimitError" in text
    # First good hunk must not have been reverted away.
    assert "except acmesdk.exceptions.RateLimitError" in text
    later = [r for r in report.results if r.site.line != 6]
    assert later
    assert all(
        r.status in _FIXED
        or r.status == SiteStatus.NEEDS_HUMAN
        or r.status == SiteStatus.SKIPPED
        for r in later
    ), [(r.site.line, r.status, r.error) for r in later]


def test_colocated_sites_do_not_deadlock(tmp_path: Path, monkeypatch):
    """Two symbols in one function: each correct hunk kept, or both needs-human with reasons."""
    root = tmp_path / "app"
    source = textwrap.dedent(
        """\
        import acmesdk

        def bootstrap(url, fn):
            acmesdk.base_url = url
            try:
                return fn()
            except acmesdk.errors.RateLimitError:
                return None
        """
    )
    _write(root / "guard.py", source)
    _patch_recheck(monkeypatch)
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "errors.RateLimitError removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.errors.RateLimitError",
                "sites": [
                    {
                        "path": "guard.py",
                        "line": 7,
                        "expr": "acmesdk.errors.RateLimitError",
                        "confidence": "high",
                    },
                ],
            },
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "module setting base_url removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.base_url",
                "sites": [
                    {
                        "path": "guard.py",
                        "line": 4,
                        "expr": "acmesdk.base_url",
                        "confidence": "high",
                    },
                ],
            },
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }
    only_rate = _fn(
        "def bootstrap(url, fn):\n"
        "    acmesdk.base_url = url\n"
        "    try:\n"
        "        return fn()\n"
        "    except acmesdk.exceptions.RateLimitError:\n"
        "        return None\n",
    )
    only_base = _fn(
        "def bootstrap(url, fn):\n"
        "    client = acmesdk.Client(base_url=url)\n"
        "    try:\n"
        "        return fn()\n"
        "    except acmesdk.exceptions.RateLimitError:\n"
        "        return None\n",
    )
    client = FakeModelClient(
        responses=[
            only_rate,
            "fixed RateLimitError only",
            only_base,
            "fixed base_url only",
            only_base,
            only_base,
            only_base,
        ]
    )
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3),
            write=True,
            test_cmd=_EXERCISE,
            client=client,
            recheck_impact=True,
            fixtures=tmp_path / "fixtures",
        ),
    )
    assert len(report.results) == 2, report.results
    statuses = {r.site.symbol: r.status for r in report.results}
    fixed = [s for s in statuses.values() if s in _FIXED]
    human = [r for r in report.results if r.status == SiteStatus.NEEDS_HUMAN]
    if len(fixed) == 2:
        text = (root / "guard.py").read_text(encoding="utf-8")
        assert "Client(base_url=" in text
        assert "acmesdk.errors.RateLimitError" not in text
    else:
        # Both explicitly needs-human with a distinct reason — never a silent deadlock.
        assert len(human) == 2, (statuses, {r.site.symbol: r.error for r in report.results})
        assert all((r.error or r.why) for r in human)
        assert human[0].site.symbol != human[1].site.symbol
