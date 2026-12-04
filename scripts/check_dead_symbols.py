"""Find module symbols without a reference in production Python files, and test-support
symbols (tests/support) that no test uses.

This conservative name scan is not a reachability proof: same-name references,
including external forward annotations and lookup strings, can keep a symbol alive.
Allow entries are exact src-relative path:name pairs followed by # and a reason;
an entry for a symbol that is not unreferenced suppresses nothing and fails.
Same-file uses count only as AST name/attribute references, never strings/docstrings.
An import is not a use: a re-export such as `from .auth import name as name` keeps
nothing alive unless the importing file itself uses the bound name.
"""
# ruff: noqa: T201 - this check reports unreferenced symbols on stdout

from __future__ import annotations

import argparse
import ast
import re
from collections import defaultdict
from pathlib import Path


def declarations(tree: ast.Module) -> set[str]:
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(
                target.id
                for target in targets
                if isinstance(target, ast.Name) and target.id.isupper()
            )
    return names


def imported_originals(tree: ast.AST, used: set[str]) -> set[str]:
    """Original names of `from x import name as alias` bindings whose bound name is used."""
    return {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if (alias.asname or alias.name) in used
    }


def references(tree: ast.AST, *, external: bool = False, fixtures: bool = False) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif fixtures and isinstance(node, ast.arg):
            names.add(node.arg)  # a pytest fixture is used by naming it as a parameter
        elif external and isinstance(node, ast.Constant) and isinstance(node.value, str):
            names.update(re.findall(r"\b[A-Za-z_]\w*\b", node.value))
    if external:
        names |= imported_originals(tree, names)
    return names


def python_files(root: Path, *, production: bool) -> list[Path]:
    return sorted(
        path
        for path in root.rglob("*.py")
        if not production
        or (
            "tests" not in path.relative_to(root).parts and not path.name.startswith("test_")
        )
    )


def unreferenced_in(
    declaring: list[Path], users: list[Path], label_root: Path, *, fixtures: bool = False
) -> set[str]:
    symbols = {}
    referenced_by = defaultdict(set)
    trees = {path: ast.parse(path.read_text(), filename=str(path)) for path in set(declaring + users)}
    for path in declaring:
        symbols[path] = {
            name
            for name in declarations(trees[path]) - references(trees[path])
            if not (fixtures and name.startswith("test_"))  # pytest collects a test function
        }
    for path in users:
        for name in references(trees[path], external=True, fixtures=fixtures):
            referenced_by[name].add(path)
    return {
        f"{path.relative_to(label_root).as_posix()}:{name}"
        for path, names in symbols.items()
        for name in names
        if not referenced_by[name] - {path}
    }


def unreferenced_symbols(source: Path, support: Path | None = None) -> set[str]:
    """Production symbols no other production file uses, and test-support symbols no test uses."""
    paths = python_files(source, production=True)
    if not paths:
        raise ValueError(f"No production Python files found in {source}")
    unreferenced = unreferenced_in(paths, paths, source)
    if support is not None:
        tests = support.parent
        unreferenced |= unreferenced_in(
            python_files(support, production=False),
            python_files(tests, production=False),
            tests.parent,
            fixtures=True,
        )
    return unreferenced


def read_allowlist(path: Path) -> set[str]:
    entries = set()
    lines = path.read_text().splitlines()
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        symbol, separator, reason = line.partition("#")
        symbol = symbol.strip()
        if not separator or not reason.strip() or ":" not in symbol or symbol in entries:
            raise ValueError(f"{path}:{number}: expected unique path:name # reason")
        entries.add(symbol)
    return entries


def run(source: Path, allow: Path, support: Path | None = None) -> int:
    try:
        unreferenced = unreferenced_symbols(source, support)
        allowed = read_allowlist(allow)
    except (OSError, SyntaxError, ValueError) as error:
        print(error)
        return 1
    missing = unreferenced - allowed
    unneeded = allowed - unreferenced
    for symbol in sorted(missing):
        print(f"Unreferenced symbol: {symbol}")
    for entry in sorted(unneeded):
        print(f"Allow entry suppresses nothing: {entry}")
    if missing or unneeded:
        return 1
    print(
        f"Dead-symbol gate passed: {len(unreferenced)} unreferenced symbols, "
        f"{len(allowed)} allowed."
    )
    return 0


def main() -> int:
    repository = Path(__file__).resolve().parent.parent
    argparse.ArgumentParser(description=__doc__).parse_args()
    return run(
        repository / "src",
        repository / "scripts/dead-symbols.allow",
        repository / "tests/support",
    )


if __name__ == "__main__":
    raise SystemExit(main())
