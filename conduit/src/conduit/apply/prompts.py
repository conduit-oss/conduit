"""Prompt text for propose / summarize steps.

No hard-coded fix recipes — the model sees only this site's evidence.
"""

from __future__ import annotations

import json

from conduit.apply.context import is_import_span
from conduit.apply.inventory import format_inventory_line
from conduit.apply.models import ContextPack


def propose_messages(pack: ContextPack, *, feedback: str = "") -> list[tuple[str, str]]:
    system = (
        "You fix one broken call site in a Python function.\n"
        "Rules:\n"
        "- Rewrite ONLY the flagged function body (same function name).\n"
        "- You may list new import lines if required; do not edit other functions.\n"
        "- Use only the release-diff evidence, new signature/docstring, and candidates "
        "provided (candidates are newer-wheel public symbols that share name tokens).\n"
        "- When target_sdk_inventory is present, prefer those modules/classes/functions/"
        "constants for the target SDK; do not invent import paths or names.\n"
        "- Respond with a JSON object only:\n"
        '  {"function_source": "<full def ...>", "new_imports": ["import ...", ...]}\n'
        "- Make a best-effort rewrite from the evidence: rename parameters the release-diff\n"
        "  names, choose the closest candidate method, and map argument values that fit the\n"
        "  new types. Do not invent API names, import paths, or symbols absent from the\n"
        "  evidence, candidates, or inventory.\n"
        "- When a mapping is uncertain but a candidate can still express the call (for\n"
        "  example a sensible value for a renamed or retyped argument), still rewrite and\n"
        '  include "needs_review": "<one-sentence uncertainty>" so the site is marked\n'
        "  fixed, needs review.\n"
        "- Use needs_human only as a last resort when no candidate can express the call\n"
        "  at all (no usable replacement symbol). Respond with only:\n"
        '  {"needs_human": "<one-sentence reason>"}\n'
        "- Do not replace the body with raise NotImplementedError or any other raise stub;\n"
        "  rewrite (with needs_review if uncertain), or needs_human only as a last resort.\n"
        "- function_source must be the complete function definition (def/async def),\n"
        "  not a unified diff and not the whole file.\n"
        "- If function_name is empty, the flagged line is a module-level statement:\n"
        "  function_source is that statement; return only its rewritten statement(s).\n"
        "- If feedback says a value has the wrong type or lacks an attribute in the new\n"
        "  release, build or read a value of the expected type inside this function from\n"
        "  its own inputs (helpers outside this function keep their current types).\n"
        "- When a candidate has \"async\": true (or its signature starts with \"async \"),\n"
        "  it is a coroutine function: call it with await inside an async def. Do not\n"
        "  return the bare coroutine. A sync def caller must not insert await.\n"
        "- When rewriting an assignment or alias of a removed callable, an instance-path\n"
        "  candidate (Owner().attr.method) cannot be assigned to as a class attribute.\n"
        "  Create one module-level instance (e.g. _client = Owner(...)) and patch or\n"
        "  alias through it (_client.attr.method = ...). Never leave the removed name\n"
        "  in place; if that rewrite is not possible, the site needs a human.\n"
        "- When a removed module-level function is replaced by a client class (candidates\n"
        "  like Class(...) / Class(...).method from a raise-stub hint), construct one\n"
        "  instance in the enclosing scope and reuse it for related calls in that scope.\n"
        "- Keep the caller's argument values when they still fit. You may supply a\n"
        "  reasonable value for a renamed or retyped argument when the evidence supports\n"
        "  the mapping; mark that uncertainty with needs_review. Never invent API names.\n"
        "- Do not invent enum-style class attributes (Type.NAME / Type.name) on a type the\n"
        "  caller did not use. Prefer omitting a new optional parameter over guessing a\n"
        "  member that is not a public class attribute of the target SDK.\n"
        "- When release-diff / candidates name a replacement for a removed exception class,\n"
        "  catch that type (import it); do not widen the handler to bare Exception or\n"
        "  BaseException, and do not drop the name without using the replacement.\n"
        )
    shape = pack.release_diff.get("return_shape") if isinstance(pack.release_diff, dict) else None
    if isinstance(shape, dict) and shape.get("attributes"):
        fields = ", ".join(str(item) for item in shape.get("attributes") or [] if item)
        system += (
            f"- return_shape: the value returned by the replacement has attributes {fields};\n"
            "  rewrite every use of the result inside this function accordingly (index or\n"
            "  read those attributes, e.g. rows.items[0] instead of rows[0]). Do not change\n"
            "  call arguments unless the release-diff says a parameter was renamed or removed.\n"
        )
    elif pack.site.kind == "response_shape":
        system += (
            "- The call's return value changed from a container to a typed object. Use the\n"
            "  attributes named in the release-diff / return_shape note when indexing the\n"
            "  result. Do not change call arguments unless a parameter was renamed or removed.\n"
        )
    if is_import_span(pack.full_source, pack.function_start_line, pack.function_end_line):
        system += (
            "- This site is an import statement: function_source must contain ONLY the\n"
            "  rewritten import statement(s) for this span. Do not rewrite calls, functions,\n"
            "  or other lines of the file in function_source; those have their own sites.\n"
        )
    user = {
        "file": pack.file_path,
        "flagged_line": pack.site.line,
        "flagged_expr": pack.site.expr,
        "function_name": pack.function_name,
        "function_start_line": pack.function_start_line,
        "function_end_line": pack.function_end_line,
        "imports": pack.imports,
        "function_source": pack.function_source,
        "release_diff": pack.release_diff,
        "new_signature": pack.new_signature,
        "new_docstring": pack.new_docstring,
        "candidates": pack.candidates,
        "call_kwargs": pack.release_diff.get("call_kwargs") or [],
    }
    if pack.connected:
        system += (
            "- connected_rewrites lists values that other, already rewritten sites now pass\n"
            "  into this function, with their new-release type and fields: read those, not the\n"
            "  old type's attributes.\n"
        )
        user["connected_rewrites"] = pack.connected
    if pack.decorators:
        system += (
            "- function_source starts at the def line. The decorators in decorators_kept stay\n"
            "  on the def as they are: do not write them in function_source.\n"
        )
        user["decorators_kept"] = ["@" + text for text in pack.decorators]
    if pack.removed_name_uses:
        system += (
            "- removed_name_uses lists every line of this file that still uses a name this\n"
            "  change removes. now_receives / returns_now give the new-release type that reaches\n"
            "  it, with the import for it, when known. Update every such use together with this\n"
            "  site: inside function_source for lines in this function, and for any other listed\n"
            '  line add {"line": N, "new": "<the full new line>"} to "line_edits" in your JSON.\n'
            "  Use only types given here or read from the new release's code.\n"
        )
        user["removed_name_uses"] = pack.removed_name_uses
    if pack.producer_rewrites:
        system += (
            "- producer_rewrites is the finished new code of the sites this one depends on\n"
            "  (callers, or imports it uses): build on that code as it now is.\n"
        )
        user["producer_rewrites"] = pack.producer_rewrites
    if pack.dict_key_hints:
        system += (
            "- repo_dict_keys names the keys a function in this repo reads from a dict\n"
            "  this rewrite passes it (required and optional), and calls that already\n"
            "  pass a valid argument. Pass those keys.\n"
        )
        user["repo_dict_keys"] = pack.dict_key_hints
    inventory_line = format_inventory_line(pack.sdk_inventory)
    if inventory_line:
        system += (
            "- target_sdk_inventory lists real public names near this call site from the\n"
            "  installed target SDK. Prefer them for imports; invented names fail the\n"
            "  imports check.\n"
        )
    helpers = same_file_helpers(pack)
    if helpers:
        # Read-only: shows how this function's inputs are shaped.
        user["helpers_called_read_only"] = helpers
    body = (
        "Context pack (JSON):\n"
        f"{json.dumps(user, indent=2)}\n\n"
    )
    # Compact one-liner outside the indented JSON so inventory does not balloon tokens.
    if inventory_line:
        body += inventory_line + "\n\n"
    body += (
        "Return JSON with function_source and new_imports that fixes the flagged call site "
        '(add "needs_review" when the mapping is uncertain). '
        'Use {"needs_human": "<reason>"} only as a last resort when no candidate can express the call.'
    )
    if feedback:
        body += f"\n\nPrevious attempt failed:\n{feedback}\nRetry with a corrected rewrite."
    return [("system", system), ("user", body)]


def same_file_helpers(pack: ContextPack, *, limit: int = 3, max_lines: int = 40) -> list[str]:
    """Sources of functions in the same file that the flagged function calls."""
    import ast

    try:
        tree = ast.parse(pack.full_source)
    except (SyntaxError, ValueError):
        return []
    called: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and pack.function_start_line <= node.lineno <= pack.function_end_line
        ):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name and name != pack.function_name and name not in called:
                called.append(name)
    lines = pack.full_source.splitlines()
    out: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in called
            and not (pack.function_start_line <= node.lineno <= pack.function_end_line)
            and (node.end_lineno or node.lineno) - node.lineno < max_lines
        ):
            start = min([node.lineno, *[deco.lineno for deco in node.decorator_list]])
            out.append("\n".join(lines[start - 1 : node.end_lineno]))
            if len(out) >= limit:
                break
    return out


def summarize_messages(pack: ContextPack, diff: str) -> list[tuple[str, str]]:
    system = "Reply with one short sentence explaining why this change fixes the call site."
    user = (
        f"Change: {pack.site.change}\n"
        f"Expr: {pack.site.expr}\n"
        f"Diff:\n{diff}\n"
    )
    return [("system", system), ("user", user)]
