"""
End to end: every example runs to its end as a script, with Reed 3, and
leaves no session unclosed (ResourceWarning is an error here).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SCRIPTS = sorted(p for p in EXAMPLES.rglob("*.py") if p.name != "reed_wait.py")


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: str(p.relative_to(EXAMPLES)))
def test_the_example_runs_to_its_end(script):
    result = subprocess.run(
        [sys.executable, "-W", "error::ResourceWarning", script.name],
        cwd=script.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "ResourceWarning" not in result.stderr


def test_the_example_of_consistent_views_tells_its_story():
    script = EXAMPLES / "consistent_views.py"
    out = subprocess.run(
        [sys.executable, script.name], cwd=script.parent, capture_output=True, text=True, timeout=60
    ).stdout
    assert "board is waiting - plan_route is failed" in out
    assert "the board still shows: to north, battery 70% (order 1)" in out
    assert "board: to harbor, battery 80% (order 3)" in out
    assert "session closed: True" in out
