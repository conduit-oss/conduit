from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.context import build_context_pack
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply.prompts import propose_messages
from conduit.apply.report import format_report
from conduit.apply.splice import PatchError, parse_model_edit


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


def _impact(
    *,
    path: str = "mod.py",
    line: int,
    expr: str = "acmekit.old_call",
    dependency: str = "acmekit",
    kind: str = "removed",
    old: str = "old_call",
    new: str = "",
) -> dict:
    return {
        "dependency": dependency,
        "impacts": [
            {
                "dependency": dependency,
                "from_version": "1.0",
                "to_version": "2.0",
                "change": f"{expr} changed in {dependency}",
                "confidence": "high",
                "source": "wheel",
                "kind": kind,
                "symbol": expr,
                "old": old,
                "new": new,
                "sites": [
                    {
                        "path": path,
                        "line": line,
                        "expr": expr,
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                ],
            }
        ],
        "deprecations": [],
        "diffed": [dependency],
        "notes": [],
    }


def _write_mod(tmp_path: Path, source: str) -> Path:
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
    return root


def test_r1_prompt_offers_needs_human_reply(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmekit

        def broken(client):
            return acmekit.old_call(1)
        """,
    )
    pack = build_context_pack(root, sites_from_payload(_impact(line=4))[0])
    system, user = (text for _role, text in propose_messages(pack))
    assert '"needs_human"' in system
    assert "last resort" in system
    assert '"needs_review"' in system
    assert "best-effort" in system
    assert "needs_human" in user
    assert "needs_review" in user
    assert system.index("needs_review") < system.index("last resort")


def test_r1_parser_and_apply_accept_needs_human_json(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmekit

        def broken(client):
            return acmekit.old_call(1)
        """,
    )
    original = (root / "mod.py").read_text(encoding="utf-8")
    reason = "no replacement for acmekit.old_call; Client().new_call needs width"
    reply = json.dumps({"needs_human": reason})
    try:
        parse_model_edit(reply)
        raise AssertionError("needs_human reply must signal needs-human, not return an edit")
    except PatchError as exc:
        raise AssertionError(
            f"needs_human reply must not be a parse error, got PatchError: {exc}"
        ) from exc
    except Exception as exc:
        assert reason in str(exc)

    client = FakeModelClient(responses=[reply])
    report = apply_sites(
        sites_from_payload(_impact(line=4)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN
    assert reason in (result.error or result.why)
    assert (root / "mod.py").read_text(encoding="utf-8") == original
    assert not result.diff


def test_r2_function_raise_stub_rejected_keeps_original(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmekit

        def get_context(client):
            invoice = acmekit.old_call(client)
            items = invoice.get("lines") or []
            total = sum(item.get("amount", 0) for item in items)
            label = invoice.get("customer") or "unknown"
            return {"total": total, "label": label, "count": len(items)}
        """,
    )
    original = (root / "mod.py").read_text(encoding="utf-8")
    stub = json.dumps(
        {
            "function_source": (
                "def get_context(client):\n"
                '    raise NotImplementedError("Human intervention required: '
                'no replacement for acmekit.old_call")\n'
            ),
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[stub, "would accept stub on base"])
    report = apply_sites(
        sites_from_payload(_impact(line=4)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN
    assert "Human intervention" in (result.error or result.why)
    assert (root / "mod.py").read_text(encoding="utf-8") == original
    assert "NotImplementedError" not in (root / "mod.py").read_text(encoding="utf-8")


def test_r2_module_level_raise_rejected(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmesdk

        acmesdk.old_call = _wrap
        """,
    )
    original = (root / "mod.py").read_text(encoding="utf-8")
    stub = json.dumps(
        {
            "function_source": (
                'raise NotImplementedError("Human intervention required: '
                'no compatible acmesdk replacement")\n'
            ),
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[stub, "would accept stub on base"])
    report = apply_sites(
        sites_from_payload(
            _impact(line=3, expr="acmesdk.old_call", dependency="acmesdk")
        ),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN
    assert (root / "mod.py").read_text(encoding="utf-8") == original
    assert "NotImplementedError" not in (root / "mod.py").read_text(encoding="utf-8")


def test_r2_padded_raise_stub_with_assignment_rejected(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmekit

        def get_context(client):
            invoice = acmekit.old_call(client)
            items = invoice.get("lines") or []
            total = sum(item.get("amount", 0) for item in items)
            label = invoice.get("customer") or "unknown"
            return {"total": total, "label": label, "count": len(items)}
        """,
    )
    original = (root / "mod.py").read_text(encoding="utf-8")
    stub = json.dumps(
        {
            "function_source": (
                "def get_context(client):\n"
                "    x = None\n"
                '    raise NotImplementedError("Human intervention required: '
                'no replacement for acmekit.old_call")\n'
            ),
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[stub, "would accept padded stub on base"])
    report = apply_sites(
        sites_from_payload(_impact(line=4)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN
    assert "Human intervention" in (result.error or result.why)
    assert (root / "mod.py").read_text(encoding="utf-8") == original


def test_r2_padded_raise_stub_with_logging_rejected(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmekit
        import logging

        def broken(client):
            return acmekit.old_call(1)
        """,
    )
    original = (root / "mod.py").read_text(encoding="utf-8")
    stub = json.dumps(
        {
            "function_source": (
                "def broken(client):\n"
                '    logging.warning("cannot migrate acmekit.old_call")\n'
                '    raise RuntimeError("Manual migration required: no replacement")\n'
            ),
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[stub, "would accept padded stub on base"])
    report = apply_sites(
        sites_from_payload(_impact(line=5)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN
    assert "Manual migration" in (result.error or result.why) or "no replacement" in (
        result.error or result.why
    )
    assert (root / "mod.py").read_text(encoding="utf-8") == original


def test_r3_statement_shrink_rejected(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmekit

        def boot():
            client = acmekit.Client()
            title = "demo"
            width = 320
            frame = client.frame
            drawn = frame.draw(title=title, width=width)
            return drawn
        """,
    )
    original = (root / "mod.py").read_text(encoding="utf-8")
    shrunk = json.dumps(
        {
            "function_source": "def boot():\n    return acmekit.Client().frame.draw()\n",
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[shrunk, "would accept shrink on base"])
    report = apply_sites(
        sites_from_payload(_impact(line=8, expr="frame.draw")),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN
    assert "drops most" in (result.error or result.why).lower()
    assert (root / "mod.py").read_text(encoding="utf-8") == original


def test_r4_legitimate_raise_in_except_still_accepted(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmesdk

        def safe(fn):
            try:
                return fn()
            except acmesdk.OldError:
                raise acmesdk.OldError("failed")
        """,
    )
    good = json.dumps(
        {
            "function_source": (
                "def safe(fn):\n"
                "    try:\n"
                "        return fn()\n"
                "    except acmesdk.NewError:\n"
                '        raise acmesdk.NewError("failed")\n'
            ),
            "new_imports": [],
        }
    )

    def cleared(_root: Path, site, patched: str) -> bool:
        return "acmesdk.OldError" not in patched and "acmesdk.NewError" in patched

    client = FakeModelClient(responses=[good, "renamed exception"])
    report = apply_sites(
        sites_from_payload(
            _impact(
                line=6,
                expr="acmesdk.OldError",
                dependency="acmesdk",
                kind="renamed",
                old="OldError",
                new="NewError",
            )
        ),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=cleared,
        ),
    )
    result = report.results[0]
    assert result.status in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
    }, (result.status, result.error, result.why)
    text = (root / "mod.py").read_text(encoding="utf-8")
    assert "acmesdk.NewError" in text
    assert "acmesdk.OldError" not in text


def test_prompt_and_parse_needs_review_lands_fixed_needs_review(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmekit

        def draw(panel, size):
            return panel.render(size=size)
        """,
    )
    payload = _impact(
        line=4,
        expr="panel.render",
        kind="param_renamed",
        old="size",
        new="width",
    )
    pack = build_context_pack(root, sites_from_payload(payload)[0])
    system = propose_messages(pack)[0][1]
    assert "needs_review" in system
    assert "needs review" in system
    assert "last resort" in system

    reason = "mapped size='lg' to width=320 from the nearest candidate signature"
    reply = json.dumps(
        {
            "function_source": (
                "def draw(panel, size):\n"
                "    return panel.render(width=320)\n"
            ),
            "new_imports": [],
            "needs_review": reason,
        }
    )
    edit = parse_model_edit(reply)
    assert edit.needs_review == reason
    assert "width=320" in edit.function_source

    def cleared(_root: Path, site, patched: str) -> bool:
        return "width=320" in patched and "size=" not in patched

    client = FakeModelClient(responses=[reply, "best-effort width mapping"])
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=cleared,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.FIXED_NEEDS_REVIEW, (result.status, result.error, result.why)
    assert reason in (result.why or result.error)
    text = (root / "mod.py").read_text(encoding="utf-8")
    assert "width=320" in text
    assert result.status != SiteStatus.NEEDS_HUMAN


def test_r5_report_shows_needs_human_not_fixed(tmp_path: Path):
    root = _write_mod(
        tmp_path,
        """
        import acmekit

        def broken(client):
            return acmekit.old_call(1)
        """,
    )
    stub = json.dumps(
        {
            "function_source": (
                "def broken(client):\n"
                '    raise NotImplementedError("Human review required: missing width")\n'
            ),
            "new_imports": [],
        }
    )
    client = FakeModelClient(responses=[stub, "would mark fixed on base"])
    report = apply_sites(
        sites_from_payload(_impact(line=4)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=1),
            write=True,
            client=client,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN
    assert result.status.value == "needs-human"
    assert result.status not in {
        SiteStatus.FIXED_VERIFIED,
        SiteStatus.FIXED_UNVERIFIED,
        SiteStatus.FIXED_NOT_COVERED,
        SiteStatus.FIXED_NEEDS_REVIEW,
    }
    text = format_report(report)
    assert "needs-human" in text
    assert "fixed (unverified" not in text
    assert "fixed (verified)" not in text
