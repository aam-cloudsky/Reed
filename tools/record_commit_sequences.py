"""
Record the sequence of commits made by Reed while running the test suite
and the examples, so that two versions of the engine can be compared.

Every call of `Session._commit` (the one shared commit path of Reed,
architectural invariant #27) is recorded as one line: the origin, the
producing node, the domain type, the instance, the version and the value.
The lines are grouped by test (pytest node id) and by example script.

Usage:

    python tools/record_commit_sequences.py OUT.json
    python tools/record_commit_sequences.py --compare A.json B.json

The comparison prints, for each test or example whose sequence differs,
the first position where the two sequences part. Tests present in one
recording only are listed apart (a test added or removed between the two
versions).

This tool is part of the work on Reed 3 (the asynchronous engine): a flow
made only of def nodes must commit in the same order as in Reed 2.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import os
import runpy
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_lock = threading.Lock()
_current: list[str] = ["<none>"]
_sequences: dict[str, list[list[str]]] = {}


def _describe(value: object) -> str:
    text = re.sub(r" at 0x[0-9a-f]+", " at 0x?", repr(value))
    return text if len(text) <= 200 else text[:200] + "..."


def _install_hook() -> None:
    from reed.execution import session as session_module

    original = session_module.Session._commit

    def recording_commit(self, value, *, origin, producer=None, instance=None):
        record = original(self, value, origin=origin, producer=producer, instance=instance)
        line = [
            origin.name,
            producer.flow_node.node_id if producer is not None else "",
            f"{type(value).__module__}.{type(value).__qualname__}",
            repr(instance.key) if instance is not None else "",
            str(record.version.number),
            _describe(value),
        ]
        with _lock:
            _sequences.setdefault(_current[0], []).append(line)
        return record

    session_module.Session._commit = recording_commit


class _Plugin:
    def pytest_runtest_setup(self, item):
        _current[0] = item.nodeid

    def pytest_runtest_teardown(self, item):
        _current[0] = "<none>"


def _run_examples() -> None:
    examples = sorted((ROOT / "examples").rglob("*.py"))
    for path in examples:
        name = "examples/" + str(path.relative_to(ROOT / "examples"))
        _current[0] = name
        cwd = os.getcwd()
        os.chdir(path.parent)
        sys.path.insert(0, str(path.parent))
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                runpy.run_path(str(path), run_name="__main__")
        except BaseException as exc:  # noqa: BLE001 -- recorded, not raised
            with _lock:
                _sequences.setdefault(name, []).append(["EXCEPTION", type(exc).__name__, str(exc)[:200]])
        finally:
            sys.path.remove(str(path.parent))
            os.chdir(cwd)
        _current[0] = "<none>"


def record(out: Path) -> int:
    import pytest

    sys.path.insert(0, str(ROOT / "src"))
    _install_hook()
    code = pytest.main(
        ["-q", "-p", "no:cacheprovider", "-p", "no:randomly", str(ROOT / "tests")],
        plugins=[_Plugin()],
    )
    _run_examples()
    out.write_text(json.dumps(_sequences, indent=0, sort_keys=True))
    print(f"recorded {len(_sequences)} sequences, {sum(map(len, _sequences.values()))} commits -> {out}")
    return int(code)


def compare(a_path: Path, b_path: Path) -> int:
    a = json.loads(a_path.read_text())
    b = json.loads(b_path.read_text())
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    differ = []
    for key in sorted(set(a) & set(b)):
        if a[key] != b[key]:
            seq_a, seq_b = a[key], b[key]
            first = next(
                (i for i, (x, y) in enumerate(zip(seq_a, seq_b)) if x != y),
                min(len(seq_a), len(seq_b)),
            )
            differ.append((key, first, seq_a[first:first + 1], seq_b[first:first + 1], len(seq_a), len(seq_b)))
    same = len(set(a) & set(b)) - len(differ)
    print(f"identical: {same}; different: {len(differ)}; only in {a_path.name}: {len(only_a)}; only in {b_path.name}: {len(only_b)}")
    for key, first, x, y, la, lb in differ:
        print(f"DIFF {key} at {first} (lengths {la} / {lb}): {x} != {y}")
    for key in only_a:
        print(f"ONLY {a_path.name}: {key}")
    for key in only_b:
        print(f"ONLY {b_path.name}: {key}")
    return 1 if differ else 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--compare":
        sys.exit(compare(Path(sys.argv[2]), Path(sys.argv[3])))
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(record(Path(sys.argv[1])))
