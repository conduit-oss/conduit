"""Rewrites must not leave a duplicated module-level import.

Made-up ``acmekit`` fixtures only. A site that rewrites ``import acmekit.errors``
to ``import acmekit`` plus another site whose rewrite also emits ``import acmekit``
must end with exactly one ``import acmekit``. Original duplicates, nested imports,
and distinct ``from`` aliases stay untouched; unrelated import order is preserved.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.apply.client import FakeModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.engine import ApplyConfig, apply_sites
from conduit.apply.impact_input import sites_from_payload
from conduit.apply.models import SiteStatus
from conduit.apply.splice import dedupe_added_imports


def _settings(**kwargs) -> TokenFactorySettings:
    return TokenFactorySettings.from_env(api_key="test-key-not-for-logging", **kwargs)


def test_dedupe_helper_drops_rewrite_introduced_duplicate():
    original = textwrap.dedent(
        """\
        import json
        import acmekit.errors
        from typing import Any
        import os
        """
    )
    patched = textwrap.dedent(
        """\
        import json
        import acmekit
        from typing import Any
        import os
        import acmekit
        """
    )
    # Span is the rewritten import site (line 2); the duplicate at line 5 is dropped.
    out, span = dedupe_added_imports(original, patched, (2, 2))
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    assert lines.count("import acmekit") == 1
    assert lines == [
        "import json",
        "import acmekit",
        "from typing import Any",
        "import os",
    ]
    assert span == (2, 2)


def test_dedupe_keeps_original_duplicate():
    original = textwrap.dedent(
        """\
        import os
        import json
        import os
        """
    )
    patched = textwrap.dedent(
        """\
        import os
        import json
        import os
        import acmekit
        """
    )
    out, _span = dedupe_added_imports(original, patched, (4, 4))
    assert [line.strip() for line in out.splitlines() if line.strip()] == [
        "import os",
        "import json",
        "import os",
        "import acmekit",
    ]


def test_dedupe_ignores_function_body_import():
    original = textwrap.dedent(
        """\
        import acmekit

        def load():
            import acmekit
            return acmekit.Client()
        """
    )
    patched = original
    out, span = dedupe_added_imports(original, patched, (3, 5))
    assert out == patched
    assert span == (3, 5)


def test_dedupe_from_import_alias_not_duplicate():
    original = "from a import b\n"
    patched = textwrap.dedent(
        """\
        from a import b
        from a import b as c
        """
    )
    out, _span = dedupe_added_imports(original, patched, (2, 2))
    assert "from a import b\n" in out
    assert "from a import b as c\n" in out


def test_dedupe_preserves_unrelated_import_order():
    original = textwrap.dedent(
        """\
        import json
        import acmekit.errors
        from typing import Any
        import os
        """
    )
    patched = textwrap.dedent(
        """\
        import json
        import acmekit
        from typing import Any
        import os
        import acmekit
        """
    )
    out, _span = dedupe_added_imports(original, patched, (5, 5))
    assert [line.rstrip() for line in out.splitlines() if line.strip()] == [
        "import json",
        "import acmekit",
        "from typing import Any",
        "import os",
    ]


def test_apply_sites_dedupes_acmekit_import(tmp_path: Path, monkeypatch):
    import conduit.apply.engine as engine

    monkeypatch.setattr(engine, "remaining_breaks", lambda *a, **k: [])
    root = tmp_path / "app"
    root.mkdir()
    (root / "llm.py").write_text(
        textwrap.dedent(
            """\
            import json
            import acmekit.errors
            from typing import Any
            import os

            def boom() -> Any:
                raise acmekit.errors.Boom()

            def client():
                return acmekit.Client()
            """
        ),
        encoding="utf-8",
    )
    # Boom (uppercase) is applied first and adds ``import acmekit``; the import
    # site then rewrites ``import acmekit.errors`` → ``import acmekit``, which
    # would duplicate without dedupe.
    payload = {
        "dependency": "acmekit",
        "impacts": [
            {
                "dependency": "acmekit",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "acmekit.errors.Boom moved to acmekit.Boom",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.errors.Boom",
                "sites": [
                    {
                        "path": "llm.py",
                        "line": 7,
                        "expr": "acmekit.errors.Boom",
                        "confidence": "high",
                    },
                ],
            },
            {
                "dependency": "acmekit",
                "from_version": "1.0",
                "to_version": "2.0",
                "change": "acmekit.errors module removed; import acmekit",
                "confidence": "high",
                "source": "wheel",
                "kind": "removed",
                "symbol": "acmekit.errors",
                "sites": [
                    {
                        "path": "llm.py",
                        "line": 2,
                        "expr": "acmekit.errors",
                        "confidence": "high",
                    },
                ],
            },
        ],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    sites = sites_from_payload(payload)
    boom_edit = json.dumps(
        {
            "function_source": "def boom() -> Any:\n    raise acmekit.Boom()\n",
            "new_imports": ["import acmekit"],
        }
    )
    import_edit = json.dumps({"function_source": "import acmekit\n", "new_imports": []})
    client = FakeModelClient(
        responses=[
            boom_edit,
            "boom remap",
            import_edit,
            "import remap",
            boom_edit,
            "boom remap",
            import_edit,
            "import remap",
        ]
    )
    report = apply_sites(
        sites,
        ApplyConfig(root=root, settings=_settings(), write=True, client=client, recheck_impact=True),
    )
    assert len(report.results) == 2
    for result in report.results:
        assert result.status in {
            SiteStatus.FIXED_UNVERIFIED,
            SiteStatus.FIXED_VERIFIED,
            SiteStatus.FIXED_NOT_COVERED,
        }, (result.status, result.error)
    text = (root / "llm.py").read_text(encoding="utf-8")
    top_imports = [
        line.strip()
        for line in text.splitlines()
        if line.startswith(("import ", "from "))
    ]
    assert top_imports.count("import acmekit") == 1, text
    assert top_imports.index("import json") < top_imports.index("import acmekit")
    assert top_imports.index("import acmekit") < top_imports.index("from typing import Any")
    assert top_imports.index("from typing import Any") < top_imports.index("import os")
