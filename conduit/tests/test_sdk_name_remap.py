"""Leaf-name remaps for the apply import gate (exact first, fuzzy labelled).

Uses only a made-up ``acmesdk`` package under tmp_path. No real-world SDKs.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from conduit.apply.inventory import (
    FUZZY_FALLBACK_LABEL,
    IMPORTS_FAILURE,
    MAX_REMAP,
    REMAP_LINE_PREFIX,
    build_allowlist,
    collect_function_removed_names,
    format_remap_line,
    import_feedback,
    remap_rejected_names,
)
from conduit.apply.models import ContextPack, ImpactSite
from conduit.apply.prompts import propose_messages


def _acmesdk_new(tmp_path: Path, *, ambiguous: bool = False, extras: int = 0) -> Path:
    """Installed *new* acmesdk: RateLimited/TimedOut live at the package root.

    Old layout (not installed here) had ``acmesdk.errors.RateLimited`` etc.
    """
    root = tmp_path / "site-packages"
    pkg = root / "acmesdk"
    pkg.mkdir(parents=True)
    init_lines = [
        "from .exceptions import RateLimited, TimedOut",
        "",
        "__all__ = ['RateLimited', 'TimedOut', 'Client']",
        "",
        "class Client:",
        "    pass",
        "",
    ]
    if ambiguous:
        init_lines = [
            "from .exceptions import RateLimited, TimedOut",
            "from .other import RateLimited as _OtherRateLimited  # re-export sibling",
            "",
            "__all__ = ['RateLimited', 'TimedOut', 'Client']",
            "",
            "class Client:",
            "    pass",
            "",
        ]
    (pkg / "__init__.py").write_text("\n".join(init_lines) + "\n", encoding="utf-8")
    (pkg / "exceptions.py").write_text(
        textwrap.dedent(
            """\
            class RateLimited(Exception):
                pass

            class TimedOut(Exception):
                pass

            class NearbyLimit(Exception):
                pass
            """
        ),
        encoding="utf-8",
    )
    if ambiguous:
        (pkg / "other.py").write_text(
            "class RateLimited(Exception):\n    pass\n",
            encoding="utf-8",
        )
    if extras:
        # Extra public leaves so a remap cap can bind.
        (pkg / "moved.py").write_text(
            "\n".join(f"class Moved{i}(Exception):\n    pass\n" for i in range(extras))
            + "\n",
            encoding="utf-8",
        )
    return root


def test_exact_leaf_remap_for_moved_error_class(tmp_path: Path):
    site = _acmesdk_new(tmp_path)
    allowlist = build_allowlist("acmesdk", search_path=[site])
    assert "acmesdk.RateLimited" in allowlist or "acmesdk.exceptions.RateLimited" in allowlist
    remaps = remap_rejected_names(
        ["acmesdk.errors.RateLimited"],
        allowlist,
        dependency="acmesdk",
    )
    assert len(remaps) == 1
    item = remaps[0]
    assert item.old == "acmesdk.errors.RateLimited"
    assert item.exact is True
    assert "acmesdk.RateLimited" in item.new or "acmesdk.exceptions.RateLimited" in item.new
    assert FUZZY_FALLBACK_LABEL not in item.format_pair()


def test_moved_module_maps_each_used_leaf(tmp_path: Path):
    site = _acmesdk_new(tmp_path)
    allowlist = build_allowlist("acmesdk", search_path=[site])
    source = textwrap.dedent(
        """\
        from acmesdk.errors import RateLimited, TimedOut

        def handle():
            raise RateLimited()
        """
    )
    remaps = remap_rejected_names(
        ["acmesdk.errors"],
        allowlist,
        source=source,
        dependency="acmesdk",
    )
    by_old = {item.old: item for item in remaps}
    assert "acmesdk.errors.RateLimited" in by_old
    assert "acmesdk.errors.TimedOut" in by_old
    assert by_old["acmesdk.errors.RateLimited"].exact
    assert by_old["acmesdk.errors.TimedOut"].exact
    assert any(path.endswith("RateLimited") for path in by_old["acmesdk.errors.RateLimited"].new)
    assert any(path.endswith("TimedOut") for path in by_old["acmesdk.errors.TimedOut"].new)


def test_disappeared_name_fuzzy_fallback_labelled(tmp_path: Path):
    site = _acmesdk_new(tmp_path)
    allowlist = build_allowlist("acmesdk", search_path=[site])
    # Leaf spelling is close to RateLimited but not exact — must be labelled fuzzy.
    remaps = remap_rejected_names(
        ["acmesdk.errors.RateLimitted"],
        allowlist,
        dependency="acmesdk",
    )
    assert len(remaps) == 1
    item = remaps[0]
    assert item.exact is False
    assert FUZZY_FALLBACK_LABEL in item.format_pair()
    assert any(path.endswith("RateLimited") for path in item.new)


def test_ambiguous_leaf_lists_both_sorted(tmp_path: Path):
    site = _acmesdk_new(tmp_path, ambiguous=True)
    allowlist = build_allowlist("acmesdk", search_path=[site])
    remaps = remap_rejected_names(
        ["acmesdk.errors.RateLimited"],
        allowlist,
        dependency="acmesdk",
    )
    assert len(remaps) == 1
    item = remaps[0]
    assert item.exact is True
    assert len(item.new) >= 2
    assert list(item.new) == sorted(item.new)
    assert "acmesdk.RateLimited" in item.new
    assert "acmesdk.other.RateLimited" in item.new


def test_remap_cap_respected(tmp_path: Path):
    site = _acmesdk_new(tmp_path, extras=MAX_REMAP + 5)
    allowlist = build_allowlist("acmesdk", search_path=[site])
    rejected = [f"acmesdk.old.Moved{i}" for i in range(MAX_REMAP + 5)]
    remaps = remap_rejected_names(rejected, allowlist, dependency="acmesdk", limit=MAX_REMAP)
    assert len(remaps) == MAX_REMAP
    line = format_remap_line(remaps)
    assert line.startswith(REMAP_LINE_PREFIX)
    assert line.count("->") == MAX_REMAP


def test_propose_prompt_has_mapping_once_and_gate_feedback_exact(tmp_path: Path):
    site = _acmesdk_new(tmp_path)
    allowlist = build_allowlist("acmesdk", search_path=[site])
    imports = "from acmesdk.errors import RateLimited\n"
    function_source = (
        "def broken(client):\n"
        "    raise RateLimited('slow')\n"
    )
    removed = collect_function_removed_names(
        dependency="acmesdk",
        allowlist=allowlist,
        imports=imports,
        function_source=function_source,
        related=["acmesdk.errors.RateLimited"],
    )
    assert "acmesdk.errors.RateLimited" in removed
    remaps = remap_rejected_names(
        removed, allowlist, source=imports + function_source, dependency="acmesdk"
    )
    moves = [item.format_pair() for item in remaps]
    assert moves
    assert any("acmesdk.errors.RateLimited ->" in pair for pair in moves)
    assert all(FUZZY_FALLBACK_LABEL not in pair for pair in moves)

    pack = ContextPack(
        site=ImpactSite(
            path="mod.py",
            line=2,
            expr="RateLimited",
            dependency="acmesdk",
            from_version="1.0",
            to_version="2.0",
            change="acmesdk.errors.RateLimited moved to acmesdk.RateLimited",
            confidence="high",
            source="wheel",
            kind="removed",
            symbol="acmesdk.errors.RateLimited",
        ),
        file_path="mod.py",
        imports=imports,
        function_name="broken",
        function_source=function_source,
        function_start_line=1,
        function_end_line=2,
        full_source=imports + function_source,
        release_diff={},
        new_signature="",
        new_docstring="",
        sdk_inventory=["acmesdk.RateLimited", "acmesdk.Client"],
        sdk_allowlist=allowlist,
        sdk_name_moves=moves,
    )
    turns = propose_messages(pack)
    user = turns[1][1]
    assert user.count(REMAP_LINE_PREFIX) == 1
    assert "acmesdk.errors.RateLimited ->" in user
    # Compact line stays outside the indent=2 JSON blob.
    assert '"sdk_name_moves"' not in user

    bad_source = (
        imports
        + "def broken(client):\n"
        + "    from acmesdk.errors import RateLimited\n"
        + "    raise RateLimited('slow')\n"
    )
    feedback = import_feedback(
        ["acmesdk.errors.RateLimited"],
        pack.sdk_inventory,
        dependency="acmesdk",
        allowlist=allowlist,
        source=bad_source,
    )
    assert IMPORTS_FAILURE in feedback
    assert "acmesdk.errors.RateLimited ->" in feedback
    assert FUZZY_FALLBACK_LABEL not in feedback
    # Exact new location appears (root re-export and/or exceptions module).
    assert "acmesdk.RateLimited" in feedback or "acmesdk.exceptions.RateLimited" in feedback
