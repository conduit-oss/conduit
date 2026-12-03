"""Relocated classes must not report unchanged members as removed.

Made-up acmekit / acmesdk fixtures only. No real third-party packages.

When ``class Index`` moves from ``acmekit.index`` to ``acmekit.data.index``
with the same public members, impact should flag only stub constructors
(``acmekit.Index``, ``acmekit.init``), not ``query`` / ``upsert``.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from conduit.impact.api import diff_wheels
from conduit.impact.run import collect_impacts
from conduit.outside_in.analyze import analyze_repo


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def _relocated_index_trees(tmp_path: Path) -> tuple[Path, Path]:
    """acmekit 1.0 Index in acmekit.index → 2.0 Index in acmekit.data.index."""
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmekit" / "__init__.py",
        """
        from . import index as _index

        def init(api_key):
            return None

        def Index(name):
            return _index.Index(name)
        """,
    )
    _write(
        old / "acmekit" / "index.py",
        """
        class Index:
            def __init__(self, name):
                self.name = name

            def query(self, vector, *, top_k=5):
                return []

            def upsert(self, items):
                return None
        """,
    )
    _write(
        old / "acmekit" / "search.py",
        """
        class TextIndex:
            def query(self, text):
                return []
        """,
    )
    _write(
        new / "acmekit" / "__init__.py",
        """
        from .client import Client
        from .deprecations import *

        def init(*args, **kwargs):
            raise AttributeError("init removed; use Client(api_key=...)")
        """,
    )
    _write(
        new / "acmekit" / "deprecations.py",
        """
        def Index(*args, **kwargs):
            raise AttributeError(
                "Index is no longer a top-level attribute of acmekit. "
                "Please create a Client and call client.Index(name)."
            )
        """,
    )
    _write(
        new / "acmekit" / "client.py",
        """
        from .data.index import Index as _Index

        class Client:
            def __init__(self, api_key):
                self.api_key = api_key

            def Index(self, name):
                return _Index(name)
        """,
    )
    _write(new / "acmekit" / "data" / "__init__.py", "")
    _write(
        new / "acmekit" / "data" / "index.py",
        """
        class Index:
            def __init__(self, name):
                self.name = name

            def query(self, vector, *, top_k=5):
                return []

            def upsert(self, items):
                return None
        """,
    )
    _write(
        new / "acmekit" / "search.py",
        """
        class TextIndex:
            def query(self, text):
                return []
        """,
    )
    return old, new


def _store_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "app"
    _write(
        repo / "app.py",
        """
        import acmekit

        class Store:
            def __init__(self):
                acmekit.init(api_key="k")
                self.index = acmekit.Index("name")

            def put(self, items):
                self.index.upsert(items)

            def find(self, v):
                return self.index.query(v, top_k=3)
        """,
    )
    _write(repo / "requirements.txt", "acmekit==1.0.0\n")
    return repo


def _fixtures_from_trees(tmp_path: Path, old: Path, new: Path) -> Path:
    import shutil

    fixtures = tmp_path / "fixtures"
    wheels = fixtures / "wheels"
    shutil.copytree(old / "acmekit", wheels / "acmekit-1.0.0" / "acmekit")
    shutil.copytree(new / "acmekit", wheels / "acmekit-2.0.0" / "acmekit")
    (fixtures / "index.json").write_text(
        json.dumps(
            {
                "packages": {
                    "acmekit": {
                        "from": "1.0.0",
                        "to": "2.0.0",
                        "wheels": {
                            "1.0.0": "wheels/acmekit-1.0.0",
                            "2.0.0": "wheels/acmekit-2.0.0",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return fixtures


def test_relocated_class_members_not_removed(tmp_path: Path):
    """Unchanged members on a moved class are not emitted as removed."""
    old, new = _relocated_index_trees(tmp_path)
    diff = diff_wheels(old, new)
    removed = {item.symbol for item in diff if item.kind == "removed"}
    assert "acmekit.index.Index.query" not in removed
    assert "acmekit.index.Index.upsert" not in removed
    # Module-level stubs still count as removals.
    assert any(item.symbol.endswith(".Index") and item.kind == "removed" for item in diff)
    assert any(item.symbol.endswith(".init") and item.kind == "removed" for item in diff)
    # Class path itself is moved (or omitted), never a hard removal of unchanged members.
    assert not any(
        item.kind == "removed" and item.symbol == "acmekit.index.Index" for item in diff
    )


def test_relocated_class_with_member_removed_reports_under_new_path(tmp_path: Path):
    """A real member loss on the relocated class is reported at the new qualname."""
    old, new = _relocated_index_trees(tmp_path)
    # Drop upsert on the new Index only.
    _write(
        new / "acmekit" / "data" / "index.py",
        """
        class Index:
            def __init__(self, name):
                self.name = name

            def query(self, vector, *, top_k=5):
                return []
        """,
    )
    diff = diff_wheels(old, new)
    removed = [item for item in diff if item.kind == "removed"]
    assert not any(item.symbol == "acmekit.index.Index.upsert" for item in removed)
    assert any(item.symbol == "acmekit.data.index.Index.upsert" for item in removed)
    assert not any(item.symbol.endswith(".Index.query") and item.kind == "removed" for item in diff)


def test_removed_class_without_same_name_reports_all_members(tmp_path: Path):
    """A class deleted with no same-named successor still removes every member."""
    old = tmp_path / "old"
    new = tmp_path / "new"
    _write(
        old / "acmesdk" / "__init__.py",
        """
        class Widget:
            def render(self, text):
                return text

            def close(self):
                return None
        """,
    )
    _write(
        new / "acmesdk" / "__init__.py",
        """
        class Other:
            def run(self):
                return None
        """,
    )
    diff = diff_wheels(old, new)
    removed = {item.symbol for item in diff if item.kind == "removed"}
    assert "acmesdk.Widget" in removed
    assert "acmesdk.Widget.render" in removed
    assert "acmesdk.Widget.close" in removed


def test_relocated_index_impacts_only_stub_sites(tmp_path: Path):
    """Store fixture: impacts only for init / Index stubs, never query or upsert."""
    old, new = _relocated_index_trees(tmp_path / "wheels_src")
    fixtures = _fixtures_from_trees(tmp_path, old, new)
    repo = _store_repo(tmp_path)
    service_map = analyze_repo(repo, service="acmekit")
    impacts, _diffed, _notes = collect_impacts(
        repo,
        service_map,
        fixtures=fixtures,
        dep="acmekit",
        from_version="1.0.0",
        to_version="2.0.0",
        allow_network=False,
    )
    symbols = {item.symbol for item in impacts}
    assert any(s.endswith(".init") for s in symbols), impacts
    assert any(s.endswith(".Index") and "index.Index" not in s for s in symbols), impacts
    assert not any(s.endswith(".query") for s in symbols), impacts
    assert not any(s.endswith(".upsert") for s in symbols), impacts
    exprs = [site.expr for item in impacts for site in item.sites]
    assert not any("query" in (expr or "") for expr in exprs), exprs
    assert not any("upsert" in (expr or "") for expr in exprs), exprs


def test_apply_leaves_query_untouched_on_relocated_index(tmp_path: Path):
    """Apply with a fake model only rewrites stub sites; query stays as written."""
    import json as json_mod

    from conduit.apply.client import FakeModelClient
    from conduit.apply.config import TokenFactorySettings
    from conduit.apply.engine import ApplyConfig, apply_sites
    from conduit.apply.impact_input import sites_from_payload
    from conduit.apply.models import SiteStatus

    old, new = _relocated_index_trees(tmp_path / "wheels_src")
    fixtures = _fixtures_from_trees(tmp_path, old, new)
    repo = _store_repo(tmp_path)
    service_map = analyze_repo(repo, service="acmekit")
    impacts, _diffed, _notes = collect_impacts(
        repo,
        service_map,
        fixtures=fixtures,
        dep="acmekit",
        from_version="1.0.0",
        to_version="2.0.0",
        allow_network=False,
    )
    assert impacts
    assert not any(
        "query" in (site.expr or "") or "upsert" in (site.expr or "")
        for item in impacts
        for site in item.sites
    )

    # Fake model rewrites only the stub construction / init sites it is asked about.
    client_rewrite = json_mod.dumps(
        {
            "edits": [
                {
                    "path": "app.py",
                    "start_line": 4,
                    "end_line": 6,
                    "new_text": (
                        "    def __init__(self):\n"
                        "        self._client = acmekit.Client(api_key=\"k\")\n"
                        "        self.index = self._client.Index(\"name\")\n"
                    ),
                }
            ]
        }
    )
    # Some apply paths expect function_source; provide both shapes via sequential replies.
    fn_rewrite = json_mod.dumps(
        {
            "function_source": (
                "def __init__(self):\n"
                "    self._client = acmekit.Client(api_key=\"k\")\n"
                "    self.index = self._client.Index(\"name\")\n"
            ),
            "new_imports": [],
        }
    )
    payload = {
        "dependency": "acmekit",
        "impacts": [item.to_dict() for item in impacts],
        "deprecations": [],
        "diffed": ["acmekit"],
        "notes": [],
    }
    client = FakeModelClient(responses=[fn_rewrite, "use Client", fn_rewrite, "use Client", client_rewrite, "ok"])
    before = (repo / "app.py").read_text(encoding="utf-8")
    assert "self.index.query" in before
    report = apply_sites(
        sites_from_payload(payload),
        ApplyConfig(
            root=repo,
            settings=TokenFactorySettings.from_env(
                api_key="test-key-not-for-logging", max_attempts=2
            ),
            write=True,
            client=client,
            recheck_impact=True,
            fixtures=fixtures,
            allow_network=False,
        ),
    )
    after = (repo / "app.py").read_text(encoding="utf-8")
    assert "self.index.query" in after
    assert "self.index.upsert" in after
    # No site should be needs-human because of query / upsert.
    for result in report.results:
        err = (result.error or "") + (result.why or "")
        assert "query" not in err.lower() or result.status != SiteStatus.NEEDS_HUMAN
