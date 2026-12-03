"""Mechanical delete of splat-attributed record field declarations.

When Fix F sites a NamedTuple / dataclass / TypedDict field that only fed a
removed callee keyword via ``**record._asdict()`` (and kin), apply deletes the
declaration with no model call. Made-up ``acmesdk`` fixtures only.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from conduit.apply.config import TokenFactorySettings
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


class _RaiseModel:
    """Stand-in client: any chat call fails the test."""

    def chat(self, **_kwargs):
        raise AssertionError("model must not be called for mechanical field deletes")


def _write(root: Path, rel: str, source: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")


def _payload(sites: list[dict], *, old: str, symbol: str = "acmesdk.Client.generate") -> dict:
    return {
        "dependency": "acmesdk",
        "impacts": [
            {
                "dependency": "acmesdk",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": f"parameter {old} removed from Client.generate",
                "confidence": "high",
                "source": "wheel",
                "kind": "param_removed",
                "symbol": symbol,
                "old": old,
                "new": "",
                "sites": sites,
            }
        ],
        "deprecations": [],
        "diffed": ["acmesdk"],
        "notes": [],
    }


def _field_site(path: str, line: int, record: str, field: str, call_line: int = 12) -> dict:
    return {
        "path": path,
        "line": line,
        "expr": f"{record}.{field} → {path}:{call_line} client.generate",
        "confidence": "high",
        "via_wrapper": False,
    }


def _class_field_line(source: str, class_name: str, field: str) -> int:
    import ast

    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    if stmt.target.id == field:
                        return stmt.lineno
    raise AssertionError(f"{class_name}.{field} missing")


def _cleared_for_site(_root: Path, site, patched: str) -> bool:
    """True when this site's record field declaration is gone from ``patched``."""
    import ast

    field = site.old_signature or (site.expr.split("→", 1)[0].strip().rsplit(".", 1)[-1])
    record = site.expr.split("→", 1)[0].strip().rsplit(".", 1)[0]
    try:
        tree = ast.parse(patched)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name != record:
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                if stmt.target.id == field:
                    return False
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id == field
            ):
                return False
    return True


NAMEDTUPLE_SRC = """\
from typing import NamedTuple, Optional
import acmesdk

class GenerateParams(NamedTuple):
    \"\"\"Parameters.\"\"\"
    prompt_vars: object = {}
    model: Optional[str] = \"x\"
    logit_bias: dict[int, float] = {}

def run(client: acmesdk.Client, prompt: str):
    return client.generate(prompt=prompt, **GenerateParams()._asdict())
"""


def test_namedtuple_removed_fields_deleted_without_model(tmp_path: Path):
    root = tmp_path / "app"
    _write(root, "app.py", NAMEDTUPLE_SRC)
    source = (root / "app.py").read_text(encoding="utf-8")
    sites = []
    for field in ("prompt_vars", "logit_bias"):
        sites.extend(
            sites_from_payload(
                _payload(
                    [_field_site("app.py", _class_field_line(source, "GenerateParams", field), "GenerateParams", field)],
                    old=field,
                )
            )
        )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(),
            write=True,
            client=_RaiseModel(),  # type: ignore[arg-type]
            site_cleared=_cleared_for_site,
        ),
    )
    assert all(item.status == SiteStatus.FIXED_UNVERIFIED for item in report.results), [
        (item.status, item.error) for item in report.results
    ]
    text = (root / "app.py").read_text(encoding="utf-8")
    assert "prompt_vars" not in text
    assert "logit_bias" not in text
    assert "model: Optional[str] = \"x\"" in text or "model: Optional[str] = 'x'" in text
    assert '"""Parameters."""' in text


def test_dataclass_and_typeddict_variants(tmp_path: Path):
    root = tmp_path / "app"
    _write(
        root,
        "variants.py",
        """
        from dataclasses import dataclass, asdict
        from typing import TypedDict
        import acmesdk

        @dataclass
        class DataParams:
            prompt_vars: object = None
            model: str = "x"
            logit_bias: dict = None

        class TypedParams(TypedDict):
            prompt_vars: object
            model: str
            logit_bias: dict

        def via_data(client: acmesdk.Client, prompt: str) -> str:
            return client.generate(prompt=prompt, **asdict(DataParams()))

        def via_typed(client: acmesdk.Client, prompt: str) -> str:
            p = TypedParams(model="x")
            return client.generate(prompt=prompt, **dict(p))
        """,
    )
    source = (root / "variants.py").read_text(encoding="utf-8")
    sites = []
    for record, field in (
        ("DataParams", "prompt_vars"),
        ("DataParams", "logit_bias"),
        ("TypedParams", "prompt_vars"),
        ("TypedParams", "logit_bias"),
    ):
        line = _class_field_line(source, record, field)
        sites.extend(
            sites_from_payload(
                _payload([_field_site("variants.py", line, record, field, call_line=20)], old=field)
            )
        )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(),
            write=True,
            client=_RaiseModel(),  # type: ignore[arg-type]
            site_cleared=_cleared_for_site,
        ),
    )
    assert all(item.status == SiteStatus.FIXED_UNVERIFIED for item in report.results), [
        (item.status, item.error) for item in report.results
    ]
    text = (root / "variants.py").read_text(encoding="utf-8")
    assert "prompt_vars" not in text
    assert "logit_bias" not in text
    assert "model" in text


def test_field_read_elsewhere_is_needs_human(tmp_path: Path):
    root = tmp_path / "app"
    _write(
        root,
        "app.py",
        """
        from typing import NamedTuple
        import acmesdk

        class GenerateParams(NamedTuple):
            prompt_vars: object = {}
            model: str = "x"

        def peek(params: GenerateParams):
            return params.prompt_vars

        def build():
            return GenerateParams(prompt_vars={"a": 1}, model="x")

        def run(client: acmesdk.Client, prompt: str):
            return client.generate(prompt=prompt, **GenerateParams()._asdict())
        """,
    )
    source = (root / "app.py").read_text(encoding="utf-8")
    line = _class_field_line(source, "GenerateParams", "prompt_vars")
    sites = sites_from_payload(
        _payload([_field_site("app.py", line, "GenerateParams", "prompt_vars", call_line=16)], old="prompt_vars")
    )
    report = apply_sites(
        sites,
        ApplyConfig(
            root=root,
            settings=_settings(),
            write=True,
            client=_RaiseModel(),  # type: ignore[arg-type]
            site_cleared=lambda *_a, **_k: True,
        ),
    )
    (result,) = report.results
    assert result.status == SiteStatus.NEEDS_HUMAN, (result.status, result.error)
    assert "params.prompt_vars" in (result.error or "") or "prompt_vars" in (result.error or "")
    assert "app.py:" in (result.error or "")
    # Must list both the attribute read and the constructor keyword use.
    err = result.error or ""
    assert "peek" in err or "params.prompt_vars" in err
    assert "GenerateParams(prompt_vars=" in err or "prompt_vars=" in err
    # Field must still be present — no silent delete.
    assert "prompt_vars: object = {}" in (root / "app.py").read_text(encoding="utf-8")


def test_empty_class_keeps_pass_or_docstring(tmp_path: Path):
    root = tmp_path / "app"
    _write(
        root,
        "only_doc.py",
        """
        from typing import NamedTuple
        import acmesdk

        class GenerateParams(NamedTuple):
            \"\"\"Parameters.\"\"\"
            prompt_vars: object = {}

        def run(client: acmesdk.Client, prompt: str):
            return client.generate(prompt=prompt, **GenerateParams()._asdict())
        """,
    )
    _write(
        root,
        "only_field.py",
        """
        from typing import NamedTuple
        import acmesdk

        class GenerateParams(NamedTuple):
            prompt_vars: object = {}

        def run(client: acmesdk.Client, prompt: str):
            return client.generate(prompt=prompt, **GenerateParams()._asdict())
        """,
    )
    for rel, expect_doc, expect_pass in (
        ("only_doc.py", True, False),
        ("only_field.py", False, True),
    ):
        source = (root / rel).read_text(encoding="utf-8")
        line = _class_field_line(source, "GenerateParams", "prompt_vars")
        sites = sites_from_payload(
            _payload([_field_site(rel, line, "GenerateParams", "prompt_vars", call_line=9)], old="prompt_vars")
        )
        report = apply_sites(
            sites,
            ApplyConfig(
                root=root,
                settings=_settings(),
                write=True,
                client=_RaiseModel(),  # type: ignore[arg-type]
                site_cleared=_cleared_for_site,
            ),
        )
        assert report.results[0].status == SiteStatus.FIXED_UNVERIFIED, (
            rel,
            report.results[0].status,
            report.results[0].error,
        )
        text = (root / rel).read_text(encoding="utf-8")
        assert "prompt_vars" not in text
        if expect_doc:
            assert '"""Parameters."""' in text
            assert "pass" not in text.split("class GenerateParams")[1].split("def run")[0]
        if expect_pass:
            assert "pass" in text


def test_multiline_default_and_trailing_comment_deleted(tmp_path: Path):
    from conduit.apply.dropped import delete_record_field

    source = textwrap.dedent(
        """\
        from typing import NamedTuple

        class GenerateParams(NamedTuple):
            prompt_vars: object = {
                "a": 1,
            }  # gone in 2.0
            model: str = "x"
        """
    )
    patched, span = delete_record_field(source, 4, "prompt_vars")
    assert "prompt_vars" not in patched
    assert "gone in 2.0" not in patched
    assert 'model: str = "x"' in patched
    assert span[0] >= 1
