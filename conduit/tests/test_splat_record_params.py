"""Splat of a local NamedTuple / dataclass / TypedDict into a callee.

When ``client.generate(..., **GenerateParams()._asdict())`` (or asdict /
``__dict__`` / ``dict(p)`` / ``p._asdict()``) feeds fields the 2.0 callee
dropped, impact sites the field declaration lines — not only another call that
happened to pass the same keywords. Made-up ``acmesdk`` fixtures only.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from conduit.impact.api import diff_wheels
from conduit.impact.intersect import intersect
from conduit.outside_in.analyze import analyze_repo


def _write(root: Path, rel: str, source: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")


def _wheels(tmp_path: Path):
    _write(
        tmp_path,
        "old/acmesdk/__init__.py",
        """
        class Client:
            def generate(self, *, prompt, prompt_vars=None, logit_bias=None, temperature=0.0):
                return prompt
        """,
    )
    _write(
        tmp_path,
        "new/acmesdk/__init__.py",
        """
        class Client:
            def generate(self, *, prompt, temperature=0.0):
                return prompt
        """,
    )
    return diff_wheels(tmp_path / "old", tmp_path / "new")


def _impacts(changes, repo: Path):
    return intersect(
        list(changes),
        analyze_repo(repo, service="acmesdk").chains,
        dependency="acmesdk",
        from_version="1.0",
        to_version="2.0",
        return_classes=getattr(changes, "return_classes", None),
        surviving=getattr(changes, "surviving", None),
        methods=getattr(changes, "methods", None),
    )


def _sites_for(impacts, name: str) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for item in impacts:
        if item.kind != "param_removed" or (item.old or "").lower() != name.lower():
            continue
        for site in item.sites:
            if site.via_wrapper:
                continue
            found.append((site.path, site.line, site.expr))
    return found


def _field_line(repo: Path, rel: str, field: str) -> int:
    lines = (repo / rel).read_text(encoding="utf-8").splitlines()
    for index, text in enumerate(lines, start=1):
        if text.lstrip().startswith(f"{field}:"):
            return index
    raise AssertionError(f"{field} not declared in {rel}")


def test_namedtuple_asdict_splat_sites_removed_fields(tmp_path: Path):
    changes = _wheels(tmp_path)
    repo = tmp_path / "repo"
    _write(
        repo,
        "app.py",
        """
        from typing import NamedTuple
        import acmesdk

        class GenerateParams(NamedTuple):
            prompt_vars: object = {}
            logit_bias: dict = {}
            temperature: float = 0.0

        def run(client: acmesdk.Client, prompt: str) -> str:
            return client.generate(prompt=prompt, **GenerateParams()._asdict())
        """,
    )
    impacts = _impacts(changes, repo)
    prompt_vars = _sites_for(impacts, "prompt_vars")
    logit_bias = _sites_for(impacts, "logit_bias")
    temperature = _sites_for(impacts, "temperature")
    assert prompt_vars, impacts
    assert logit_bias, impacts
    assert not temperature, temperature
    assert any(
        path == "app.py" and line == _field_line(repo, "app.py", "prompt_vars")
        for path, line, _expr in prompt_vars
    ), prompt_vars
    assert any(
        path == "app.py" and line == _field_line(repo, "app.py", "logit_bias")
        for path, line, _expr in logit_bias
    ), logit_bias


def test_local_variable_record_splat_variants(tmp_path: Path):
    changes = _wheels(tmp_path)
    repo = tmp_path / "repo"
    _write(
        repo,
        "variants.py",
        """
        from dataclasses import dataclass, asdict
        from typing import NamedTuple, TypedDict
        import acmesdk

        class NamedParams(NamedTuple):
            prompt_vars: object = {}
            logit_bias: dict = {}
            temperature: float = 0.0

        @dataclass
        class DataParams:
            prompt_vars: object = None
            logit_bias: dict = None
            temperature: float = 0.0

        class TypedParams(TypedDict):
            prompt_vars: object
            logit_bias: dict
            temperature: float

        def via_asdict(client: acmesdk.Client, prompt: str) -> str:
            p = NamedParams()
            return client.generate(prompt=prompt, **p._asdict())

        def via_dataclasses(client: acmesdk.Client, prompt: str) -> str:
            p = DataParams()
            return client.generate(prompt=prompt, **asdict(p))

        def via_dict_attr(client: acmesdk.Client, prompt: str) -> str:
            p = DataParams()
            return client.generate(prompt=prompt, **p.__dict__)

        def via_dict_call(client: acmesdk.Client, prompt: str) -> str:
            p = NamedParams()
            return client.generate(prompt=prompt, **dict(p))

        def via_typed(client: acmesdk.Client, prompt: str) -> str:
            p = TypedParams(prompt_vars={}, logit_bias={}, temperature=0.0)
            return client.generate(prompt=prompt, **dict(p))
        """,
    )
    impacts = _impacts(changes, repo)
    for field in ("prompt_vars", "logit_bias"):
        sites = _sites_for(impacts, field)
        assert sites, (field, impacts)
        assert any(
            path == "variants.py" and line == _field_line(repo, "variants.py", field)
            for path, line, _expr in sites
        ), (field, sites)
    assert not _sites_for(impacts, "temperature")


def test_record_without_splat_to_callee_is_untouched(tmp_path: Path):
    changes = _wheels(tmp_path)
    repo = tmp_path / "repo"
    _write(
        repo,
        "idle.py",
        """
        from typing import NamedTuple
        import acmesdk

        class GenerateParams(NamedTuple):
            prompt_vars: object = {}
            logit_bias: dict = {}
            temperature: float = 0.0

        def unused() -> GenerateParams:
            return GenerateParams()

        def run(client: acmesdk.Client, prompt: str) -> str:
            return client.generate(prompt=prompt, temperature=0.1)
        """,
    )
    impacts = _impacts(changes, repo)
    assert not _sites_for(impacts, "prompt_vars")
    assert not _sites_for(impacts, "logit_bias")
    # Surviving keyword on the call is not a removal site.
    assert not _sites_for(impacts, "temperature")


def test_direct_removed_kwargs_still_flag_the_call(tmp_path: Path):
    changes = _wheels(tmp_path)
    repo = tmp_path / "repo"
    _write(
        repo,
        "direct.py",
        """
        import acmesdk

        def run(client: acmesdk.Client, prompt: str) -> str:
            return client.generate(prompt=prompt, prompt_vars={}, logit_bias={})
        """,
    )
    impacts = _impacts(changes, repo)
    prompt_vars = _sites_for(impacts, "prompt_vars")
    logit_bias = _sites_for(impacts, "logit_bias")
    assert prompt_vars and logit_bias
    assert all(path == "direct.py" and "generate" in expr for path, _line, expr in prompt_vars)
    assert all(path == "direct.py" and "generate" in expr for path, _line, expr in logit_bias)
    # Direct keywords keep the call line (no separate field origin).
    assert all("→" not in expr for _path, _line, expr in prompt_vars + logit_bias)
