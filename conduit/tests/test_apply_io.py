from __future__ import annotations

from pathlib import Path

from conduit.apply.io import read_source


def test_apply_modules_do_not_define_local_read_helper():
    src = Path(__file__).resolve().parents[1] / "src" / "conduit" / "apply"
    for rel in ("engine.py", "covered.py", "inventory.py"):
        text = (src / rel).read_text(encoding="utf-8")
        assert "def _read(" not in text, rel
        assert "def read_source(" not in text, rel


def test_read_source_roundtrip(tmp_path: Path):
    path = tmp_path / "x.py"
    path.write_text("hello\n", encoding="utf-8")
    assert read_source(path) == "hello\n"
    assert read_source(tmp_path / "missing.py") == ""
