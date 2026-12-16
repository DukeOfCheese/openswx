"""Tests: no SHA-1 anywhere in the package (SHA-256 for cache keys, fingerprints and the rebuild chain)."""
from pathlib import Path

import openswx


def test_no_sha1_in_openswx():
    root = Path(openswx.__file__).resolve().parent
    hits = []
    for src in root.rglob("*.py"):
        text = src.read_text(encoding="utf-8")
        if "sha1(" in text or '"sha1"' in text:
            hits.append(src.relative_to(root).as_posix())
    assert hits == []
