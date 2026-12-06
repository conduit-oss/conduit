"""F3: KeyError in _apply_batch when _rebuild drops a still-blamed site."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply.splice import ModelEdit
from test_apply import _settings

_REBUILD_DROP = "could not re-apply rewrite after another site in this file changed"


def _edit(name: str, body: str) -> str:
    return json.dumps({"function_source": f"def {name}(client):\n    return {body}\n", "new_imports": []})


def _acmesdk_sites(*specs: tuple[str, int, str]) -> list:
    payload = {
        "dependency": "acmesdk",
        "impacts": [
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
                        "path": path,
                        "line": line,
                        "expr": expr,
                        "confidence": "high",
                        "via_wrapper": False,
                    }
                    for path, line, expr in specs
                ],
            }
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }
    return sites_from_payload(payload)


def _two_fn_repo(tmp_path: Path) -> tuple[Path, list]:
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            def broken(client):
                return client.old_call(1)

            def second(client):
                return client.old_call(2)
            """
        ),
        encoding="utf-8",
    )
    sites = _acmesdk_sites(("mod.py", 2, "client.old_call"), ("mod.py", 5, "client.old_call"))
    return root, sites


def _file_blame_fail(tmp_path: Path) -> Path:
    script = tmp_path / "check.py"
    script.write_text(
        "print('  File \"mod.py\", line 99, in elsewhere')\n"
        "print('AssertionError: acmekit suite boom')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    return script


def _poison_sibling_on_first_rebuild(monkeypatch) -> None:
    import conduit.apply.engine as engine

    real = engine._rebuild
    state = {"n": 0}

    def flaky(scratch, originals, accepted, texts, path):
        result = real(scratch, originals, accepted, texts, path)
        state["n"] += 1
        if state["n"] == 1 and accepted:
            victim = next(iter(accepted))
            accepted.pop(victim)
            if isinstance(result, list):
                result = list(result) + [victim]
            else:
                result = [victim]
        return result

    monkeypatch.setattr(engine, "_rebuild", flaky)


def test_apply_batch_does_not_crash_when_blamed_key_already_dropped(tmp_path: Path, monkeypatch):
    root, sites = _two_fn_repo(tmp_path)
    script = _file_blame_fail(tmp_path)
    _poison_sibling_on_first_rebuild(monkeypatch)
    client = FakeModelClient(
        responses=[
            _edit("broken", "client.new_call(1)"),
            "why",
            _edit("second", "client.new_call(2)"),
            "why",
            _edit("broken", "client.bad_call(1)"),
            "why",
            _edit("second", "client.bad_call(2)"),
            "why",
            _edit("broken", "client.bad_call(3)"),
            "why",
            _edit("second", "client.bad_call(4)"),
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


def test_apply_batch_keeps_other_accepted_edits_when_blamed_key_missing(tmp_path: Path, monkeypatch):
    import conduit.apply.engine as engine

    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(
        textwrap.dedent(
            """\
            def broken(client):
                return client.old_call(1)

            def second(client):
                return client.old_call(2)
            """
        ),
        encoding="utf-8",
    )
    (root / "ok.py").write_text(
        "def fine(client):\n    return client.old_call(3)\n",
        encoding="utf-8",
    )
    sites = _acmesdk_sites(
        ("mod.py", 2, "client.old_call"),
        ("mod.py", 5, "client.old_call"),
        ("ok.py", 2, "client.old_call"),
    )
    script = tmp_path / "check.py"
    script.write_text(
        "import pathlib, sys\n"
        "mod = pathlib.Path('mod.py').read_text()\n"
        "ok = pathlib.Path('ok.py').read_text()\n"
        "if 'new_call' in mod:\n"
        "    print('  File \"mod.py\", line 99, in elsewhere')\n"
        "    print('AssertionError: acmekit mod boom')\n"
        "    raise SystemExit(1)\n"
        "if 'old_call' in ok:\n"
        "    print('ok.py still broken')\n"
        "    raise SystemExit(1)\n",
        encoding="utf-8",
    )
    real = engine._rebuild
    state = {"n": 0}

    def flaky(scratch, originals, accepted, texts, path):
        result = real(scratch, originals, accepted, texts, path)
        state["n"] += 1
        if state["n"] == 1 and path == "mod.py":
            dropped = list(result) if isinstance(result, list) else []
            for key, sink in list(accepted.items()):
                if sink["site"].path == "mod.py":
                    accepted.pop(key, None)
                    if key not in dropped:
                        dropped.append(key)
            return dropped
        return result

    monkeypatch.setattr(engine, "_rebuild", flaky)
    client = FakeModelClient(
        responses=[
            _edit("broken", "client.new_call(1)"),
            "why",
            _edit("second", "client.new_call(2)"),
            "why",
            _edit("fine", "client.new_call(3)"),
            "why",
            _edit("broken", "client.bad_call(1)"),
            "why",
            _edit("second", "client.bad_call(2)"),
            "why",
            _edit("broken", "client.bad_call(3)"),
            "why",
            _edit("second", "client.bad_call(4)"),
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
    from conduit.apply.engine import ApplyReport, _rebuild
    from conduit.apply.models import SiteResult

    root = tmp_path / "app"
    root.mkdir()
    original = textwrap.dedent(
        """\
        def broken(client):
            return client.old_call(1)

        def second(client):
            return client.old_call(2)
        """
    )
    (root / "mod.py").write_text(original, encoding="utf-8")
    first, second = _acmesdk_sites(("mod.py", 2, "client.old_call"), ("mod.py", 5, "client.old_call"))
    accepted = {
        id(first): {
            "site": first,
            "edit": ModelEdit(
                function_source="def broken(client):\n    return client.new_call(1)\n",
                new_imports=[],
            ),
            "block": "def broken(client):\n    return client.new_call(1)\n",
        },
        id(second): {
            "site": second,
            "edit": ModelEdit(
                function_source="def not_the_acmesdk_site(client):\n    return client.new_call(2)\n",
                new_imports=[],
            ),
            "block": "def second(client):\n    return client.new_call(2)\n",
        },
    }
    texts = {
        id(first): "return client.old_call(1)",
        id(second): "return client.old_call(2)",
    }
    originals = {"mod.py": original}
    report = ApplyReport()
    report.results = [
        SiteResult(site=first, status=SiteStatus.FIXED_UNVERIFIED, why="ok"),
        SiteResult(site=second, status=SiteStatus.FIXED_UNVERIFIED, why="ok"),
    ]
    slots = {id(first): 0, id(second): 1}
    note = getattr(__import__("conduit.apply.engine", fromlist=["_rebuild_and_note"]), "_rebuild_and_note", None)
    if note is not None:
        dropped = note(root, originals, accepted, texts, "mod.py", report, slots)
    else:
        dropped = _rebuild(root, originals, accepted, texts, "mod.py")
    assert id(second) not in accepted
    assert id(first) in accepted
    assert "new_call(1)" in (root / "mod.py").read_text(encoding="utf-8")
    assert dropped == [id(second)] or report.results[1].status == SiteStatus.NEEDS_HUMAN
    assert report.results[1].status == SiteStatus.NEEDS_HUMAN
    assert _REBUILD_DROP in ((report.results[1].error or "") + (report.results[1].why or ""))
    assert report.results[0].status == SiteStatus.FIXED_UNVERIFIED
