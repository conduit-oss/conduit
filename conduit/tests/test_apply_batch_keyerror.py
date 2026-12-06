from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from test_apply import _settings

_REBUILD_DROP = "could not re-apply rewrite after another site in this file changed"


def _import_edit() -> str:
    return json.dumps(
        {
            "function_source": "from acmesdk.types import New",
            "new_imports": [],
            "line_edits": [{"line": 4, "new": "def use_v2(client, x: New):"}],
        }
    )


def _call_edit() -> str:
    return json.dumps(
        {
            "function_source": "def use_v2(client, x: New):\n    return client.new_call(x)\n",
            "new_imports": [],
        }
    )


def _fine_edit() -> str:
    return json.dumps(
        {
            "function_source": "def fine(client):\n    return client.new_call(3)\n",
            "new_imports": [],
        }
    )


def _overlapping_rename_repo(tmp_path: Path) -> tuple[Path, list]:
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            from __future__ import annotations
            from acmesdk.types import Old

            def use(client, x: Old):
                return client.old_call(x)
            """
        ),
        encoding="utf-8",
    )
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "Old removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.types.Old",
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 2,
                        "expr": "import Old",
                        "confidence": "high",
                    }
                ],
            },
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "Client.old_call renamed to new_call",
                "confidence": "high",
                "source": "wheel",
                "kind": "param_renamed",
                "symbol": "acmesdk.Client.old_call",
                "old": "old_call",
                "new": "new_call",
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 5,
                        "expr": "client.old_call",
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                ],
            },
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }
    return root, sites_from_payload(payload)


def _file_blame_fail(tmp_path: Path) -> Path:
    script = tmp_path / "check.py"
    script.write_text(
        "print('  File \"mod.py\", line 99, in elsewhere')\n"
        "print('AssertionError: acmekit suite boom')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    return script


def test_apply_batch_does_not_crash_when_blamed_key_already_dropped(tmp_path: Path):
    root, sites = _overlapping_rename_repo(tmp_path)
    script = _file_blame_fail(tmp_path)
    client = FakeModelClient(
        responses=[
            _import_edit(),
            "why",
            _call_edit(),
            "why",
            _import_edit(),
            "why",
            _call_edit(),
            "why",
            _import_edit(),
            "why",
            _call_edit(),
            "why",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3),
            write=True,
            test_cmd=f"python3 {script}",
            client=client,
            site_cleared=lambda *_a: True,
        ),
    )
    assert len(report.results) == 2
    assert all(item.status == SiteStatus.NEEDS_HUMAN for item in report.results)


def test_apply_batch_keeps_other_accepted_edits_when_blamed_key_missing(tmp_path: Path):
    root, sites = _overlapping_rename_repo(tmp_path)
    (root / "ok.py").write_text(
        "def fine(client):\n    return client.old_call(3)\n",
        encoding="utf-8",
    )
    payload = {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "Old removed",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmesdk.types.Old",
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 2,
                        "expr": "import Old",
                        "confidence": "high",
                    }
                ],
            },
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "Client.old_call renamed to new_call",
                "confidence": "high",
                "source": "wheel",
                "kind": "param_renamed",
                "symbol": "acmesdk.Client.old_call",
                "old": "old_call",
                "new": "new_call",
                "sites": [
                    {
                        "path": "mod.py",
                        "line": 5,
                        "expr": "client.old_call",
                        "confidence": "high",
                        "via_wrapper": False,
                    },
                    {
                        "path": "ok.py",
                        "line": 2,
                        "expr": "client.old_call",
                        "confidence": "high",
                        "via_wrapper": False,
                    },
                ],
            },
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }
    sites = sites_from_payload(payload)
    script = tmp_path / "check.py"
    script.write_text(
        "import pathlib\n"
        "mod = pathlib.Path('mod.py').read_text()\n"
        "ok = pathlib.Path('ok.py').read_text()\n"
        "if 'New' in mod or 'use_v2' in mod or 'new_call' in mod:\n"
        "    print('  File \"mod.py\", line 99, in elsewhere')\n"
        "    print('AssertionError: acmekit mod boom')\n"
        "    raise SystemExit(1)\n"
        "if 'old_call' in ok:\n"
        "    print('ok.py still broken')\n"
        "    raise SystemExit(1)\n",
        encoding="utf-8",
    )
    client = FakeModelClient(
        responses=[
            _import_edit(),
            "why",
            _call_edit(),
            "why",
            _fine_edit(),
            "why",
            _import_edit(),
            "why",
            _call_edit(),
            "why",
            _import_edit(),
            "why",
            _call_edit(),
            "why",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3),
            write=True,
            test_cmd=f"python3 {script}",
            client=client,
            site_cleared=lambda *_a: True,
        ),
    )
    assert "new_call(3)" in (root / "ok.py").read_text(encoding="utf-8")
    by_path = {item.site.path: item for item in report.results}
    assert by_path["ok.py"].status != SiteStatus.NEEDS_HUMAN


def test_rebuild_records_sites_it_cannot_resplice(tmp_path: Path):
    root, sites = _overlapping_rename_repo(tmp_path)
    script = _file_blame_fail(tmp_path)
    client = FakeModelClient(
        responses=[
            _import_edit(),
            "why",
            _call_edit(),
            "why",
            _import_edit(),
            "why",
            _call_edit(),
            "why",
            _import_edit(),
            "why",
            _call_edit(),
            "why",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3),
            write=True,
            test_cmd=f"python3 {script}",
            client=client,
            site_cleared=lambda *_a: True,
        ),
    )
    call = next(item for item in report.results if item.site.expr == "client.old_call")
    assert call.status == SiteStatus.NEEDS_HUMAN
    assert _REBUILD_DROP in ((call.error or "") + (call.why or ""))
