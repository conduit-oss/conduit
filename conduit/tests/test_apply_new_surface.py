from __future__ import annotations

import json
import textwrap
import zipfile
from pathlib import Path

from test_apply import _settings

from conduit.apply.client import FakeModelClient
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.inventory import IMPORTS_FAILURE
from conduit.apply.models import SiteStatus
from conduit.apply.surface import SURFACE_FAILURE, surface_findings


def _write_pkg(root: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")


def _whl(fixtures: Path, name: str, ver: str, src: Path) -> str:
    rel = f"wheels/{name}-{ver}-py3-none-any.whl"
    path = fixtures / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for file in src.rglob("*.py"):
            zf.write(file, str(file.relative_to(src)))
        zf.writestr(
            f"{name}-{ver}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n",
        )
        zf.writestr(
            f"{name}-{ver}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{name}-{ver}.dist-info/top_level.txt", f"{name}\n")
    return rel


def _acmesdk_fixtures(tmp_path: Path) -> Path:
    fixtures = tmp_path / "fixtures"
    old = tmp_path / "acmesdk-old"
    new = tmp_path / "acmesdk-new"
    _write_pkg(
        old,
        {
            "acmesdk/__init__.py": """\
                from acmesdk.client import Client
                from acmesdk.errors import ServiceUnavailableError

                __all__ = ["Client", "ServiceUnavailableError"]
                """,
            "acmesdk/client.py": """\
                class Completions:
                    def create(self, *, prompt: str, max_tokens_to_sample: int = 1):
                        return prompt

                class Client:
                    completions = Completions()
                """,
            "acmesdk/errors.py": """\
                class ServiceUnavailableError(Exception):
                    pass
                """,
            "acmesdk/networks.py": """\
                class Dsn:
                    pass
                """,
        },
    )
    _write_pkg(
        new,
        {
            "acmesdk/__init__.py": """\
                from acmesdk.client import Client

                __all__ = ["Client"]
                """,
            "acmesdk/client.py": """\
                class Messages:
                    def create(self, *, model: str, max_tokens: int = 1):
                        return model

                class Client:
                    messages: Messages
                """,
        },
    )
    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    "acmesdk": {
                        "from": "1.0",
                        "to": "2.0",
                        "wheels": {
                            "1.0": _whl(fixtures, "acmesdk", "1.0", old),
                            "2.0": _whl(fixtures, "acmesdk", "2.0", new),
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return fixtures


def _repo(tmp_path: Path, source: str) -> Path:
    root = tmp_path / "app"
    root.mkdir()
    (root / "mod.py").write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
    return root


def _payload(
    *,
    line: int = 3,
    expr: str = "client.completions.create",
    symbol: str = "acmesdk.Client.completions.create",
) -> dict:
    return {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "completions.create replaced by messages.create",
                "confidence": "high",
                "source": "wheel",
                "kind": "renamed",
                "symbol": symbol,
                "old": "completions.create",
                "new": "messages.create",
                "sites": [
                    {
                        "path": "mod.py",
                        "line": line,
                        "expr": expr,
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


def _edit(source: str, imports: list[str] | None = None) -> str:
    return json.dumps({"function_source": source, "new_imports": imports or []})


def test_removed_import_rejected_then_needs_human(tmp_path: Path):
    fixtures = _acmesdk_fixtures(tmp_path)
    root = _repo(
        tmp_path,
        """\
        def broken(client):
            return client.completions.create(prompt="hi")
        """,
    )
    bad = _edit(
        "def broken(client):\n"
        "    try:\n"
        '        return client.messages.create(model="hi")\n'
        "    except ServiceUnavailableError:\n"
        "        return None\n",
        imports=["from acmesdk import ServiceUnavailableError"],
    )
    client = FakeModelClient(responses=[bad, bad, bad])
    report = apply_sites(
        sites_from_payload(_payload(line=2)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            client=client,
            fixtures=fixtures,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN, (result.status, result.error)
    error = result.error or ""
    assert "ServiceUnavailableError" in error
    assert IMPORTS_FAILURE in error or SURFACE_FAILURE in error
    propose_users = [
        turn.content
        for call in client.calls
        for turn in call["turns"]
        if turn.role == "user" and "Previous attempt failed" in turn.content
    ]
    assert propose_users
    assert "ServiceUnavailableError" in propose_users[0]


def test_unknown_kwarg_on_v2_call_rejected(tmp_path: Path):
    fixtures = _acmesdk_fixtures(tmp_path)
    root = _repo(
        tmp_path,
        """\
        def broken(client):
            return client.completions.create(prompt="hi", max_tokens_to_sample=2)
        """,
    )
    bad = _edit(
        "def broken(client):\n"
        '    return client.messages.create(model="hi", max_tokens_to_sample=2)\n'
    )
    findings = surface_findings(
        (root / "mod.py").read_text(encoding="utf-8"),
        "def broken(client):\n"
        '    return client.messages.create(model="hi", max_tokens_to_sample=2)\n',
        (1, 2),
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        fixtures=fixtures,
        symbol="acmesdk.Client.messages.create",
    )
    assert findings, findings
    assert any("max_tokens_to_sample" in item for item in findings), findings
    client = FakeModelClient(responses=[bad, bad])
    report = apply_sites(
        sites_from_payload(
            _payload(
                line=2,
                expr="client.completions.create",
                symbol="acmesdk.Client.messages.create",
            )
        ),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            client=client,
            fixtures=fixtures,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN, (result.status, result.error)
    assert "max_tokens_to_sample" in (result.error or "")


def test_unbound_dotted_sdk_name_rejected(tmp_path: Path):
    fixtures = _acmesdk_fixtures(tmp_path)
    root = _repo(
        tmp_path,
        """\
        def broken(client):
            return client.completions.create(prompt="hi")
        """,
    )
    bad = _edit("def broken(client):\n    return acmesdk.networks.Dsn\n")
    findings = surface_findings(
        (root / "mod.py").read_text(encoding="utf-8"),
        "def broken(client):\n    return acmesdk.networks.Dsn\n",
        (1, 2),
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        fixtures=fixtures,
        symbol="acmesdk.Client.messages.create",
    )
    assert findings, findings
    assert any("unbound" in item and "acmesdk" in item for item in findings), findings
    client = FakeModelClient(responses=[bad, bad])
    report = apply_sites(
        sites_from_payload(_payload(line=2)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            client=client,
            fixtures=fixtures,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN, (result.status, result.error)
    assert "unbound" in (result.error or "")
    assert "acmesdk" in (result.error or "")


def test_correct_rewrite_still_passes(tmp_path: Path):
    fixtures = _acmesdk_fixtures(tmp_path)
    root = _repo(
        tmp_path,
        """\
        def broken(client):
            return client.completions.create(prompt="hi", max_tokens_to_sample=2)
        """,
    )
    good = _edit(
        "def broken(client):\n"
        '    return client.messages.create(model="hi", max_tokens=2)\n'
    )
    client = FakeModelClient(responses=[good, "switched to messages.create"])
    report = apply_sites(
        sites_from_payload(
            _payload(
                line=2,
                symbol="acmesdk.Client.messages.create",
            )
        ),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            client=client,
            fixtures=fixtures,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.FIXED_UNVERIFIED, (
        result.status,
        result.error,
        result.why,
    )
    text = (root / "mod.py").read_text(encoding="utf-8")
    assert "messages.create" in text
    assert "completions.create" not in text


def test_recheck_impact_rejects_unbound_sdk_name(tmp_path: Path):
    fixtures = _acmesdk_fixtures(tmp_path)
    root = _repo(
        tmp_path,
        """\
        def broken(client):
            return client.completions.create(prompt="hi")
        """,
    )
    bad = _edit("def broken(client):\n    return acmesdk.Client()\n")
    client = FakeModelClient(responses=[bad, bad])
    report = apply_sites(
        sites_from_payload(_payload(line=2)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            client=client,
            fixtures=fixtures,
            recheck_impact=True,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN, (result.status, result.error)
    assert "unbound" in (result.error or "")
    assert "acmesdk" in (result.error or "")


def test_recheck_impact_rejects_absent_import(tmp_path: Path):
    fixtures = _acmesdk_fixtures(tmp_path)
    root = _repo(
        tmp_path,
        """\
        def broken(client):
            return client.completions.create(prompt="hi")
        """,
    )
    bad = _edit(
        "def broken(client):\n    return Card()\n",
        imports=["from acmesdk import Card"],
    )
    client = FakeModelClient(responses=[bad, bad])
    report = apply_sites(
        sites_from_payload(_payload(line=2)),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            client=client,
            fixtures=fixtures,
            recheck_impact=True,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.NEEDS_HUMAN, (result.status, result.error)
    assert "Card" in (result.error or "")
    assert SURFACE_FAILURE in (result.error or "") or IMPORTS_FAILURE in (
        result.error or ""
    )


def test_recheck_impact_correct_rewrite_still_passes(tmp_path: Path):
    fixtures = _acmesdk_fixtures(tmp_path)
    root = _repo(
        tmp_path,
        """\
        def broken(client):
            return client.completions.create(prompt="hi", max_tokens_to_sample=2)
        """,
    )
    good = _edit(
        "def broken(client):\n"
        '    return client.messages.create(model="hi", max_tokens=2)\n'
    )
    client = FakeModelClient(responses=[good, "switched to messages.create"])
    report = apply_sites(
        sites_from_payload(
            _payload(
                line=2,
                symbol="acmesdk.Client.messages.create",
            )
        ),
        ApplyConfig(
            root=root,
            settings=_settings(max_attempts=2),
            write=True,
            client=client,
            fixtures=fixtures,
            recheck_impact=True,
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    result = report.results[0]
    assert result.status == SiteStatus.FIXED_UNVERIFIED, (
        result.status,
        result.error,
        result.why,
    )
    text = (root / "mod.py").read_text(encoding="utf-8")
    assert "messages.create" in text
    assert "completions.create" not in text
