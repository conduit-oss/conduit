from __future__ import annotations

import ast


def simple_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return simple_name(node.func)
    return ""


def is_record_class(node: ast.ClassDef) -> bool:
    for base in node.bases:
        if simple_name(base) in {"NamedTuple", "TypedDict"}:
            return True
    for decorator in node.decorator_list:
        if simple_name(decorator) == "dataclass":
            return True
    return False