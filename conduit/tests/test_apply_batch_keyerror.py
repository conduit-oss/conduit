from __future__ import annotations

import json
import textwrap
from pathlib import Path

from test_apply import _EXERCISE, _settings

from conduit.apply import engine as engine_mod
from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus


def _edit(name: str, body: str) -> str:
    return json.dumps(
        {
            "function_source": f"def {name}(client):\n    return {body}\n",
            "new_imports": [],
        }
    )


def _sites() -> list:
    return sites_from_payload(
        {
            "dependency": "acmesdk",
            "impacts": [
                {
                    "dependency": "acmesdk",
                    "from_version": "1.0",
                    "to_version": "2.0",
                    "change": "parameter old_call renamed to new_call on Client",
                    "confidence": "high",
                    "source": "wheel",
                    "kind": "param_renamed",
                    "symbol": "Client.method",
                    "old": "old_call",
                    "new": "new_call",
                    "new_docstring": "Replacement keyword.",
                    "sites": [
                        {
                            "path": "alpha.py",
                            "line": 2,
                            "expr": "client.old_call",
                            "confidence": "high",
                            "via_wrapper": False,
                        },
                        {
                            "path": "beta.py",
                            "line": 2,
                            "expr": "client.old_call",
                            "confidence": "high",
                            "via_wrapper": False,
                        },
                    ],
                }
            ],
            "deprecations": [],
            "diffed": ["acmesdk"],
            "notes": [],
        }
    )


def test_batch_retry_survives_rebuild_dropping_a_blamed_peer(
    tmp_path: Path, monkeypatch
):
    root = tmp_path / "app"
    root.mkdir()
    (root / "alpha.py").write_text(
        textwrap.dedent(
            """\
            def left(client):
                return client.old_call(1)
            """
        ),
        encoding="utf-8",
    )
    (root / "beta.py").write_text(
        textwrap.dedent(
            """\
            def right(client):
                return client.old_call(2)
            """
        ),
        encoding="utf-8",
    )
    script = tmp_path / "check.py"
    script.write_text(
        textwrap.dedent(
            """\
            import pathlib, sys
            failed = False
            for path in ("alpha.py", "beta.py"):
                lines = pathlib.Path(path).read_text().splitlines()
                bad = [n for n, line in enumerate(lines, 1) if "bad_call" in line]
                if bad:
                    print(f'  File "{path}", line {bad[0]}, in body')
                    print("AttributeError: 'Client' object has no attribute 'bad_call'")
                    failed = True
            sys.exit(1 if failed else 0)
            """
        ),
        encoding="utf-8",
    )
    client = FakeModelClient(
        responses=[
            _edit("left", "client.bad_call(1)"),
            "why",
            _edit("right", "client.bad_call(2)"),
            "why",
            _edit("left", "client.bad_call(3)"),
            "why",
            _edit("right", "client.bad_call(4)"),
            "why",
        ]
    )
    real_rebuild = engine_mod._rebuild

    def dropping_rebuild(scratch, originals, accepted, texts, path):
        leftover = list(accepted)
        if leftover:
            accepted.pop(leftover[0], None)
        return real_rebuild(scratch, originals, accepted, texts, path)

    monkeypatch.setattr(engine_mod, "_rebuild", dropping_rebuild)
    report = apply_sites(
        _sites(),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=3),
            write=True,
            test_cmd=f"python3 {script} && {_EXERCISE}",
            client=client,
            site_cleared=lambda *_args: True,
        ),
    )
    assert len(report.results) == 2
    assert {item.site.path for item in report.results} == {"alpha.py", "beta.py"}
    assert all(isinstance(item.status, SiteStatus) for item in report.results)
