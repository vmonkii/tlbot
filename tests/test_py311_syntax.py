"""Guard: the Docker image runs Python 3.11, but local dev may run 3.12.

Python 3.11 does not allow a backslash inside an f-string expression
(PEP 701 arrived in 3.12). Catch that here before Render does.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _offenders() -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for folder in ("bot",):
        for path in sorted((ROOT / folder).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    for value in ast.walk(node):
                        if isinstance(value, ast.FormattedValue):
                            seg = ast.get_source_segment(source, value.value) or ""
                            if "\\" in seg:
                                hits.append((str(path.relative_to(ROOT)), node.lineno, seg[:80]))
    return hits


def test_no_python312_only_fstrings_in_bot():
    bad = _offenders()
    assert bad == [], f"backslash inside f-string breaks Python 3.11: {bad}"
