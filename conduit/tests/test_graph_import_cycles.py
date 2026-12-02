"""Cyclic and deep import graphs must not RecursionError during impact mapping.

Uses only invented ``acmekit`` modules. No third-party repos.
"""

from __future__ import annotations

import ast
import sys
import textwrap
from pathlib import Path

from conduit.outside_in.graph import (
    _ModuleIndex,
    _Resolver,
    _analyze_units,
    _cloud_factory_roots,
    _python_files,
    _scan_module,
)
from conduit.outside_in.specs import ServiceSpec

_DEPTH = 3000


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _spec() -> ServiceSpec:
    return ServiceSpec(
        service_id="acmekit",
        package="acmekit",
        modules=("acmekit",),
        kind="api",
    )


def test_cyclic_and_deep_acmekit_import_graph_terminates(tmp_path: Path) -> None:
    """Cycle + ~3000-deep import chain: no RecursionError, bindings and sites kept."""
    app = tmp_path / "app"

    # Mutual imports between two project modules; one site calls acmekit.
    _write(
        app / "cycle_a.py",
        """
        from cycle_b import helper

        def start():
            return helper()
        """,
    )
    _write(
        app / "cycle_b.py",
        """
        from cycle_a import start
        from acmekit import Client

        def helper():
            return Client().send(1)
        """,
    )

    # Deep re-export chain ending in an acmekit call.
    leaf = _DEPTH - 1
    _write(
        app / f"m{leaf}.py",
        """
        from acmekit import Client

        def ping():
            return Client().send(2)
        """,
    )
    for index in range(leaf - 1, -1, -1):
        _write(
            app / f"m{index}.py",
            f"""
            from m{index + 1} import ping

            def run():
                return ping()
            """,
        )

    specs = (_spec(),)
    previous = sys.getrecursionlimit()
    sys.setrecursionlimit(500)
    resolver = None
    try:
        rels = _python_files(app)
        units = {
            rel: _scan_module(rel, ast.parse((app / rel).read_text(encoding="utf-8")))
            for rel in rels
        }
        index = _ModuleIndex(list(units))
        resolver = _Resolver(units, index, root=app)
        cloud_roots = _cloud_factory_roots(specs)
        resolver.cloud_roots = cloud_roots

        ping = resolver._bindings_for("m0.py").get("ping")
        helper = resolver._bindings_for("cycle_a.py").get("helper")
        mapped = _analyze_units(app, specs, units, resolver, cloud_roots)
    finally:
        sys.setrecursionlimit(previous)
        if resolver is not None:
            resolver.close()

    assert ping is not None
    assert ping.kind == "symbol"
    assert ping.target == f"m{leaf}.py"
    assert ping.qualname == "ping"
    assert helper is not None
    assert helper.target == "cycle_b.py"
    assert helper.qualname == "helper"

    direct = {
        (chain.call_rel, chain.sdk_method)
        for chain in mapped.chains
        if not chain.via_wrapper
    }
    assert any(rel == "cycle_b.py" and method.endswith("send") for rel, method in direct)
    assert any(rel == f"m{leaf}.py" and method.endswith("send") for rel, method in direct)
