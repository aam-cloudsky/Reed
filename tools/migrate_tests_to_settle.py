"""
Migrate the tests of Reed to the helper push_and_settle (Reed 3, slice S1).

In Reed 3, push() returns at once and the propagation runs on the thread of
Reed; a test that reads the state right after a push must first wait for the
work of that push. The helper tests/support/settle.py does that, using only
events. This script rewrites the tests mechanically, so that the diff can be
reviewed file by file:

- a statement `X.push()` in a test function (not inside a function nested
  in it, such as a node or a callback) becomes `push_and_settle(X)`;
- a statement `Y = X.invoke(V)` becomes `X.feed(V)`, `push_and_settle(X)`
  and `Y = X.snapshot()`; a statement `X.invoke(V)` becomes the first two;
- `from support.settle import push_and_settle` is added after the last
  top-level import of a file that needs it.

Anything else (a push inside a nested function, a push whose result is
used, an invoke inside an expression) is left as it is and listed, for a
change by hand.

Usage: python tools/migrate_tests_to_settle.py tests/
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

IMPORT = "from support.settle import push_and_settle\n"


def _receiver(node: ast.expr) -> str | None:
    """The source of `X` for an expression `X.method(...)`, if X is a name or an attribute chain."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _call_of(node: ast.expr | None, method: str) -> ast.Call | None:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == method
        and _receiver(node.func.value) is not None
    ):
        return node
    return None


class _Finder(ast.NodeVisitor):
    def __init__(self) -> None:
        self.depth = 0
        self.edits: dict[int, tuple[str, ...]] = {}
        self.manual: list[tuple[int, str]] = []

    def visit_FunctionDef(self, node):  # noqa: N802
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Expr(self, node):  # noqa: N802
        push = _call_of(node.value, "push")
        invoke = _call_of(node.value, "invoke")
        if push is not None and not push.args and self.depth == 1 and node.lineno == node.end_lineno:
            self.edits[node.lineno] = ("push", _receiver(push.func.value))
        elif invoke is not None and self.depth == 1 and len(invoke.args) == 1:
            self.edits[node.lineno] = ("invoke_stmt", _receiver(invoke.func.value), ast.unparse(invoke.args[0]), node.end_lineno)
        self.generic_visit(node)

    def visit_Assign(self, node):  # noqa: N802
        invoke = _call_of(node.value, "invoke")
        if invoke is not None and self.depth == 1 and len(node.targets) == 1 and len(invoke.args) == 1:
            self.edits[node.lineno] = (
                "invoke_assign",
                _receiver(invoke.func.value),
                ast.unparse(invoke.args[0]),
                node.end_lineno,
                ast.unparse(node.targets[0]),
            )
            return
        self.generic_visit(node)

    def visit_Call(self, node):  # noqa: N802
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("push", "invoke"):
            if _receiver(node.func.value) is not None:
                self.manual.append((node.lineno, node.func.attr))
        self.generic_visit(node)


def migrate(path: Path) -> list[str]:
    source = path.read_text()
    tree = ast.parse(source)
    finder = _Finder()
    finder.depth = 0
    finder.visit(tree)
    if not finder.edits:
        return [f"{path}:{line}: {kind} left for a change by hand" for line, kind in finder.manual]

    lines = source.splitlines(keepends=True)
    done = set()
    for lineno in sorted(finder.edits, reverse=True):
        edit = finder.edits[lineno]
        line = lines[lineno - 1]
        indent = line[: len(line) - len(line.lstrip())]
        kind, receiver = edit[0], edit[1]
        if kind == "push":
            text = line.lstrip()
            call = f"{receiver}.push()"
            assert text.startswith(call), (path, lineno, line)
            lines[lineno - 1] = indent + f"push_and_settle({receiver})" + text[len(call):]
        else:
            value, end = edit[2], edit[3]
            new = [f"{indent}{receiver}.feed({value})\n", f"{indent}push_and_settle({receiver})\n"]
            if kind == "invoke_assign":
                new.append(f"{indent}{edit[4]} = {receiver}.snapshot()\n")
            comment = line.rstrip("\n").partition("#")[2] if end == lineno and ")" in line and "#" in line.split(")")[-1] else ""
            if comment:
                new[0] = new[0].rstrip("\n") + "  #" + comment + "\n"
            lines[lineno - 1 : end] = new
        done.add(lineno)

    text = "".join(lines)
    if IMPORT not in text:
        tree = ast.parse(text)
        last_import = max(
            (n.end_lineno for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))),
            default=0,
        )
        out = text.splitlines(keepends=True)
        out.insert(last_import, IMPORT)
        text = "".join(out)
    path.write_text(text)
    return [
        f"{path}:{line}: {kind} left for a change by hand"
        for line, kind in finder.manual
        if line not in done
    ]


def main(root: Path) -> None:
    files = sorted(root.glob("test_*.py"))
    manual: list[str] = []
    for path in files:
        manual += migrate(path)
    print("\n".join(manual))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
