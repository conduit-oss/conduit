from __future__ import annotations

import ast
from pathlib import Path

from conduit.ast_names import is_record_class, simple_name


def test_simple_name_and_record_class_not_duplicated_in_apply_or_graph():
    src = Path(__file__).resolve().parents[1] / "src" / "conduit"
    for rel in ("apply/context.py", "outside_in/graph.py"):
        text = (src / rel).read_text(encoding="utf-8")
        assert "def _simple_name" not in text, rel
    graph = (src / "outside_in/graph.py").read_text(encoding="utf-8")
    assert graph.count("def is_record_class") == 0
    context = (src / "apply/context.py").read_text(encoding="utf-8")
    assert context.count("def is_record_class") == 0
    assert context.count("def _is_record_class") == 0


def test_simple_name_unwraps_call_chain():
    tree = ast.parse("m.f()")
    call = tree.body[0].value
    assert simple_name(call) == "f"


def test_is_record_class_dataclass():
    tree = ast.parse("@dataclass\nclass Row:\n    x: int\n")
    node = tree.body[0]
    assert isinstance(node, ast.ClassDef)
    assert is_record_class(node)