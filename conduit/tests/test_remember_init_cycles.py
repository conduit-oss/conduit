"""Constructor-arg memory must not RecursionError on cyclic receivers.

Uses only an invented ``acmesdk`` package. No third-party SDKs.
``_remember_one_init`` resolves each constructor argument with a fresh
stack; a cycle through that argument used to re-enter forever.
"""

from __future__ import annotations

import ast
import sys
import textwrap
from pathlib import Path

import pytest

from conduit.outside_in.graph import (
    _ModuleIndex,
    _Resolver,
    _python_files,
    _scan_module,
    analyze_python,
)
from conduit.outside_in.specs import ServiceSpec


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _acmesdk(root: Path) -> Path:
    """Tiny library whose ``Client.__init__`` takes ``hook=None``."""
    lib = root / "lib"
    _write(
        lib / "acmesdk" / "__init__.py",
        """
        class Helper:
            pass

        class Client:
            def __init__(self, hook=None):
                self.hook = hook

            def send(self, value):
                return value
        """,
    )
    return lib


def _spec() -> ServiceSpec:
    return ServiceSpec(
        service_id="acmesdk",
        package="acmesdk",
        modules=("acmesdk",),
        kind="api",
    )


def _analyze(app: Path, lib: Path):
    sys.path.insert(0, str(lib))
    previous = sys.getrecursionlimit()
    sys.setrecursionlimit(200)
    try:
        return analyze_python(app, (_spec(),))
    finally:
        sys.setrecursionlimit(previous)
        if str(lib) in sys.path:
            sys.path.remove(str(lib))


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            """
            import acmesdk
            from functools import partial

            a = acmesdk.Client(hook="b.x")
            b = partial(a, 1)
            """,
            id="dotted-string-partial",
        ),
        pytest.param(
            """
            import acmesdk
            from functools import partial

            target = "b.x"
            a = acmesdk.Client(hook=target)
            b = partial(a, 1)
            """,
            id="name-bound-dotted-partial",
        ),
        pytest.param(
            """
            import acmesdk
            from functools import partial

            a = acmesdk.Client(hook=b)
            b = partial(a, 1)
            """,
            id="name-partial",
        ),
        pytest.param(
            """
            import acmesdk

            a = acmesdk.Client(hook="b.x")
            b = getattr(a, "hook")
            """,
            id="dotted-string-getattr",
        ),
    ],
)
def test_cyclic_constructor_arg_memory_terminates(tmp_path: Path, source: str) -> None:
    """A ↔ B cycles through a constructor arg finish without RecursionError."""
    lib = _acmesdk(tmp_path)
    app = tmp_path / "app"
    _write(app / "use.py", source)
    mapped = _analyze(app, lib)
    assert mapped is not None


def test_plain_class_constructor_arg_is_still_remembered(tmp_path: Path) -> None:
    """``Client(hook=SomeOtherClass)`` still records the constructor arg type."""
    lib = _acmesdk(tmp_path)
    app = tmp_path / "app"
    _write(
        app / "use.py",
        """
        import acmesdk

        client = acmesdk.Client(hook=acmesdk.Helper)
        """,
    )
    sys.path.insert(0, str(lib))
    resolver = None
    try:
        rels = _python_files(app)
        units = {
            rel: _scan_module(rel, ast.parse((app / rel).read_text(encoding="utf-8")))
            for rel in rels
        }
        index = _ModuleIndex(list(units))
        resolver = _Resolver(units, index, root=app)
        unit = units["use.py"]
        assigned = unit.assigns[("<module>", "client")]
        resolved = resolver._resolve_expr(assigned, unit, "<module>", set())
        remembered = dict(resolver._library()._ctor_args)
    finally:
        if str(lib) in sys.path:
            sys.path.remove(str(lib))
        if resolver is not None:
            resolver.close()

    assert resolved.kind == "instance_external"
    assert resolved.target == "acmesdk.Client"
    assert remembered.get(("acmesdk.Client", "hook")) == "acmesdk.Helper"
