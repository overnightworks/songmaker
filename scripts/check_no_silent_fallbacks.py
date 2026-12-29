"""CI smell-checker for the no-silent-fallbacks, transaction and ownership invariants.

Run from the project root:

    python scripts/check_no_silent_fallbacks.py src/

Each rule is a regex over a physical line or an AST walk, scoped to the
files whose role it governs. There is no per-violation allowlist: a hit
is a defect to fix. A legitimate exception is expressed in the code
itself — as the file's role (a settings module owns env reads,
``env_override.py`` owns the one save-and-restore idiom, ``cowriter/
tools.py`` owns the one untyped tool-dispatch boundary) — or as a
named type (``ComputedTimestamp`` owns a timestamp whose None is real;
``getattr(..., None)`` is the honest absent answer, while a literal
string or number default invents a value the code cannot know). A role
exemption is narrow (one file, one documented reason on the ``Rule``
and here), never a growing list of one-off hits.

Every run prints how many sites each rule inspected, so a clean report
is distinguishable from a rule that never ran.

The rules encode the lessons of the no-silent-fallbacks-v2 cleanup:

* W1 — env vars are read once via Settings, never via os.environ.* in
  application code.
* W2 — domain dicts go through typed Pydantic models. ``next(iter(...))``
  on dict-like collections is forbidden (the 2026-04-08 surface).
* W2 — generic ``dict[str, Any]`` in function parameters masks domain
  shapes. Use a Pydantic model. Return annotations and nested forms are
  not this rule. Exempt: ``cowriter/tools.py`` — ``execute_cowriter_tool``
  dispatches raw tool-call JSON across the heterogeneous handlers
  whose only shared shape is the per-tool JSON Schema already carried in
  ``CowriterTool.parameters``; turning that into named per-tool argument
  models is a multi-file rework, tracked as a follow-up rather than
  fixed by this checker slice.
* W3 — silent dict-fallback patterns like ``cfg.get("key", "default")``
  on domain variables hide config drift.
* W4 — ``Optional`` on timestamp fields lies about non-null DB columns.
* getattr with a literal default invents a value the code cannot know.
  No default, a named constant, or ``None`` is honest. Calls such as
  ``set()`` and ``frozenset()`` are intentionally not literals.

Three rules guard written rules of AGENTS.md:

* commit-in-queries — a query function flushes; the transaction owner
  commits. No ``.commit(`` call under ``db/queries/``.
* share-field-write — ``is_shared`` and ``share_slug`` are written only by
  ``db/queries/sharing.py`` and by migrations.
* route-without-access-proof — a route whose path has a parameter names an
  access proof (``ACCESS_PROOF_NAMES``, any ``check_*access*``, or the slug
  of a ``/shared/`` path) in its handler or in a module-level function of the
  same module that the handler references, transitively.

The route rule does not prove that the proof is applied to the right id, with
the right ``require_owner``, or before the effect; it does not see ids in the
body or query of a route without a path parameter, routes registered without
a decorator, a path that is not a string literal, or a parameter that only a
router prefix carries. Those stay with the reviewer and the ownership audit.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

PACKAGE_SETTINGS_MODULE = r"^src/[^/]+/settings\.py$"
ALEMBIC_ENV_MODULE = r"^src/[^/]+/db/migrations/env\.py$"
ENV_OVERRIDE_MODULE = r"^src/[^/]+/env_override\.py$"
COWRITER_TOOL_DISPATCH_MODULE = r"^src/songmaker_cli/cowriter/tools\.py$"
QUERY_MODULES = r"^src/[^/]+/db/queries/"
SHARING_QUERIES_MODULE = r"^src/[^/]+/db/queries/sharing\.py$"
MIGRATION_MODULES = r"^src/[^/]+/db/migrations/"

SITE_UNIT_FILES: Final = "files"
SITE_UNIT_FUNCTIONS: Final = "functions"
SITE_UNIT_CALLS: Final = "calls"
SITE_UNIT_WRITES: Final = "writes"
SITE_UNIT_ROUTES: Final = "routes"
CHECKED_LABEL: Final = "checked"
DICT_ANY_IN_SIGNATURE: Final = "dict-any-in-signature"
GETATTR_LITERAL_DEFAULT: Final = "getattr-literal-default"
GETATTR_NAME: Final = "getattr"
BUILTINS_MODULE: Final = "builtins"
GETATTR_DEFAULT_KEYWORD: Final = "default"
DICT_TYPE_NAMES: Final = frozenset({"dict", "Dict"})
STR_TYPE_NAME: Final = "str"
ANY_TYPE_NAME: Final = "Any"
COMMIT_METHOD: Final = "commit"
SHARE_FIELDS: Final = frozenset({"is_shared", "share_slug"})
SETATTR_NAME: Final = "setattr"
BULK_WRITE_METHODS: Final = frozenset({"values", "update"})
ROUTE_METHODS: Final = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "api_route", "websocket"},
)
ROUTE_PATH_KEYWORD: Final = "path"
SHARED_PATH_PREFIX: Final = "/shared/"
SLUG_PARAMETER: Final = "{slug}"
ACCESS_CHECK_NAME: Final = re.compile(r"check_\w*access\w*")
# The one table of access proofs besides the ``check_*access*`` names: a new
# entry is a function that itself refuses another person's resource.
ACCESS_PROOF_NAMES: Final = frozenset({
    "require_admin",
    "_check_job_access",
    "_verify_owns_conversation",
    "get_owned_reference_recording",
    "keep_reference",
    "unkeep_reference",
    "get_preset",
    "delete_preset",
    "request_cover_suggestions",
})

InspectTree = Callable[
    [ast.AST, Sequence[str]],
    tuple[list[tuple[int, str, str | None]], int],
]


@dataclass
class Rule:
    name: str
    description: str
    pattern: str | None = None
    inspect_tree: InspectTree | None = None
    site_unit: str = SITE_UNIT_FILES
    exempt_roles: tuple[str, ...] = ()
    governed_roles: tuple[str, ...] = ()
    """The only files the rule judges; empty means every file."""
    _compiled: re.Pattern[str] | None = field(init=False)
    _governed: tuple[re.Pattern[str], ...] = field(init=False)
    _exempt: tuple[re.Pattern[str], ...] = field(init=False)

    def __post_init__(self) -> None:
        self._compiled = re.compile(self.pattern) if self.pattern is not None else None
        self._exempt = tuple(re.compile(role) for role in self.exempt_roles)
        self._governed = tuple(re.compile(role) for role in self.governed_roles)

    def applies_to(self, rel_path: str) -> bool:
        if self._governed and not any(role.search(rel_path) for role in self._governed):
            return False
        return not any(role.search(rel_path) for role in self._exempt)


def _source_line(lines: Sequence[str], lineno: int) -> str:
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1]
    return ""


def _name_or_attr_is(node: ast.expr, name: str) -> bool:
    if isinstance(node, ast.Name):
        return node.id == name
    if isinstance(node, ast.Attribute):
        return node.attr == name
    return False


def _is_dict_type(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id in DICT_TYPE_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in DICT_TYPE_NAMES
    return False


def _is_dict_str_any(node: ast.expr) -> bool:
    if not isinstance(node, ast.Subscript):
        return False
    if not _is_dict_type(node.value):
        return False
    slice_node = node.slice
    if not isinstance(slice_node, ast.Tuple) or len(slice_node.elts) != 2:
        return False
    key_node, value_node = slice_node.elts
    return (
        _name_or_attr_is(key_node, STR_TYPE_NAME)
        and _name_or_attr_is(value_node, ANY_TYPE_NAME)
    )


def _bitor_alternatives(node: ast.expr) -> list[ast.expr]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return [*_bitor_alternatives(node.left), *_bitor_alternatives(node.right)]
    return [node]


def _annotation_flags_dict_str_any(node: ast.expr | None) -> bool:
    if node is None:
        return False
    return any(_is_dict_str_any(alternative) for alternative in _bitor_alternatives(node))


def _iter_parameters(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterable[ast.arg]:
    args = fn.args
    yield from args.posonlyargs
    yield from args.args
    if args.vararg is not None:
        yield args.vararg
    yield from args.kwonlyargs
    if args.kwarg is not None:
        yield args.kwarg


def _inspect_dict_any_in_signature(
    tree: ast.AST, lines: Sequence[str],
) -> tuple[list[tuple[int, str, str | None]], int]:
    hits: list[tuple[int, str, str | None]] = []
    functions = 0
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        functions += 1
        for param in _iter_parameters(node):
            if _annotation_flags_dict_str_any(param.annotation):
                lineno = param.lineno
                hits.append((lineno, _source_line(lines, lineno), None))
    return hits, functions


def _is_getattr_func(func: ast.expr) -> bool:
    if isinstance(func, ast.Name):
        return func.id == GETATTR_NAME
    if isinstance(func, ast.Attribute) and func.attr == GETATTR_NAME:
        return isinstance(func.value, ast.Name) and func.value.id == BUILTINS_MODULE
    return False


def _getattr_default(node: ast.Call) -> ast.expr | None:
    if len(node.args) >= 3:
        return node.args[2]
    for keyword in node.keywords:
        if keyword.arg == GETATTR_DEFAULT_KEYWORD:
            return keyword.value
    return None


def _is_signed_numeric_constant(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.UAdd, ast.USub))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
    )


def _is_non_none_constant(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return node.value is not None
    return _is_signed_numeric_constant(node)


def _literal_default_type(node: ast.expr) -> str | None:
    if _is_non_none_constant(node):
        return "constant"
    literal_types = (
        (ast.Tuple, "tuple"),
        (ast.List, "list"),
        (ast.Dict, "dict"),
        (ast.Set, "set"),
    )
    for literal_type, name in literal_types:
        if isinstance(node, literal_type):
            return name
    return None


def _inspect_getattr_literal_default(
    tree: ast.AST, lines: Sequence[str],
) -> tuple[list[tuple[int, str, str | None]], int]:
    hits: list[tuple[int, str, str | None]] = []
    calls = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_getattr_func(node.func):
            continue
        calls += 1
        default = _getattr_default(node)
        literal_type = (
            _literal_default_type(default) if default is not None else None
        )
        if literal_type is not None:
            lineno = node.lineno
            hits.append((lineno, _source_line(lines, lineno), literal_type))
    return hits, calls


def _inspect_commit_calls(
    tree: ast.AST, lines: Sequence[str],
) -> tuple[list[tuple[int, str, str | None]], int]:
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    hits = [
        (node.lineno, _source_line(lines, node.lineno), None)
        for node in calls
        if isinstance(node.func, ast.Attribute) and node.func.attr == COMMIT_METHOD
    ]
    return hits, len(calls)


def _is_share_field_key(node: ast.expr | None) -> bool:
    if isinstance(node, ast.Constant):
        return node.value in SHARE_FIELDS
    return isinstance(node, ast.Attribute) and node.attr in SHARE_FIELDS


def _bulk_write_share_fields(call: ast.Call) -> Iterable[int]:
    """Line numbers of the share fields a ``.values()`` or ``.update()`` names."""
    arguments = [*call.args]
    for keyword in call.keywords:
        if keyword.arg in SHARE_FIELDS:
            yield keyword.lineno
        arguments.append(keyword.value)
    for argument in arguments:
        rows = argument.elts if isinstance(argument, (ast.List, ast.Tuple)) else [argument]
        for row in rows:
            if isinstance(row, ast.Dict):
                yield from (key.lineno for key in row.keys if _is_share_field_key(key))


def _share_write_lines(node: ast.AST) -> list[int] | None:
    """Share-field lines of a node that writes; ``None`` when it writes nothing."""
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
        return [node.lineno] if node.attr in SHARE_FIELDS else []
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Name) and node.func.id == SETATTR_NAME:
        return [node.lineno] if any(map(_is_share_field_key, node.args[1:2])) else []
    if isinstance(node.func, ast.Attribute) and node.func.attr in BULK_WRITE_METHODS:
        return list(_bulk_write_share_fields(node))
    return None


def _inspect_share_field_writes(
    tree: ast.AST, lines: Sequence[str],
) -> tuple[list[tuple[int, str, str | None]], int]:
    hits: list[tuple[int, str, str | None]] = []
    writes = 0
    for node in ast.walk(tree):
        share_lines = _share_write_lines(node)
        if share_lines is None:
            continue
        writes += 1
        hits.extend((lineno, _source_line(lines, lineno), None) for lineno in share_lines)
    return hits, writes


def _route_path(decorator: ast.expr) -> str | None:
    """The literal path of a route decorator, ``None`` for any other decorator."""
    if not (
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr in ROUTE_METHODS
    ):
        return None
    paths = decorator.args[:1] or [
        keyword.value for keyword in decorator.keywords if keyword.arg == ROUTE_PATH_KEYWORD
    ]
    for path in paths:
        if isinstance(path, ast.Constant) and isinstance(path.value, str):
            return path.value
    return None


def _referenced_names(node: ast.AST) -> set[str]:
    return {
        child.id if isinstance(child, ast.Name) else child.attr
        for child in ast.walk(node)
        if isinstance(child, (ast.Name, ast.Attribute))
    }


def _loaded_names(node: ast.AST) -> set[str]:
    return {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
    }


def _is_access_proof(name: str) -> bool:
    return name in ACCESS_PROOF_NAMES or ACCESS_CHECK_NAME.fullmatch(name) is not None


def _names_access_proof(
    handler: ast.FunctionDef | ast.AsyncFunctionDef,
    module_functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
) -> bool:
    pending: list[ast.AST] = [handler]
    followed: set[str] = set()
    while pending:
        node = pending.pop()
        if any(map(_is_access_proof, _referenced_names(node))):
            return True
        # An attribute such as ``store.delete_song`` is not the module's function.
        local = _loaded_names(node) & module_functions.keys() - followed
        followed |= local
        pending.extend(module_functions[name] for name in local)
    return False


def _inspect_route_access_proofs(
    tree: ast.AST, lines: Sequence[str],
) -> tuple[list[tuple[int, str, str | None]], int]:
    functions = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    top_level = set(ast.iter_child_nodes(tree))
    module_functions = {node.name: node for node in functions if node in top_level}
    hits: list[tuple[int, str, str | None]] = []
    routes = 0
    for handler in functions:
        for decorator in handler.decorator_list:
            path = _route_path(decorator)
            if path is None or "{" not in path:
                continue
            routes += 1
            if path.startswith(SHARED_PATH_PREFIX) and SLUG_PARAMETER in path:
                continue
            if not _names_access_proof(handler, module_functions):
                lineno = decorator.lineno
                hits.append((lineno, _source_line(lines, lineno), None))
    return hits, routes


RULES: list[Rule] = [
    Rule(
        name="env-read-outside-settings",
        pattern=(
            r"os\.(environ\.(get|pop|setdefault)|getenv)\("
            r"|^(?!\s*del\s).*os\.environ\[[^\]]+\](?!\s*[-+*/|&^]?=[^=])"
        ),
        description=(
            "Env vars must be read via the settings module of the package "
            "that needs them — including the reads that carry a fallback "
            "(get/pop/setdefault). Three roles are out of scope: the "
            "package's settings.py, the Alembic migration env.py (it runs "
            "before Settings exists), and env_override.py, which owns the "
            "one idiom that legitimately reads and writes live process "
            "state. Plain writes and deletes are process state, not "
            "configuration, and are not reported."
        ),
        exempt_roles=(
            PACKAGE_SETTINGS_MODULE,
            ALEMBIC_ENV_MODULE,
            ENV_OVERRIDE_MODULE,
        ),
    ),
    Rule(
        name="next-iter-fallback",
        pattern=r"next\(iter\(",
        description=(
            "next(iter(some_dict)) returns whatever happens to come first "
            "in dict insertion order — exactly the 2026-04-08 surface. "
            "Use an explicit lookup or raise."
        ),
    ),
    Rule(
        name="dict-get-domain-fallback",
        pattern=(
            r"(config|params|defaults|preset_params|generation_params)"
            r"\.get\([^,)]+,\s*([\"'\[{]|\d|False|True)"
        ),
        description=(
            "Silent dict-get fallback on a domain variable. Use a typed "
            "Pydantic model whose missing fields are explicit None."
        ),
    ),
    Rule(
        name=DICT_ANY_IN_SIGNATURE,
        inspect_tree=_inspect_dict_any_in_signature,
        site_unit=SITE_UNIT_FUNCTIONS,
        description=(
            "Function signature uses dict[str, Any] for what should be a "
            "domain object. Define a Pydantic model."
        ),
        exempt_roles=(COWRITER_TOOL_DISPATCH_MODULE,),
    ),
    Rule(
        name="optional-on-default-utcnow-column",
        pattern=r"(created_at|updated_at|attempted_at|expires_at):\s*(str|datetime)\s*\|\s*None",
        description=(
            "Timestamp field marked Optional but the underlying DB column "
            "is NOT NULL with default=utcnow. Drop the | None and the "
            "matching `if x else None` in from_orm. A timestamp the "
            "response computes, whose None is a real answer, is declared "
            "as ComputedTimestamp (api_models/fields.py)."
        ),
    ),
    Rule(
        name=GETATTR_LITERAL_DEFAULT,
        inspect_tree=_inspect_getattr_literal_default,
        site_unit=SITE_UNIT_CALLS,
        description=(
            "getattr with a literal default invents a value the code cannot "
            "know. Omit the default so a missing attribute raises, pass a "
            "named constant, or pass None as the honest absent answer."
        ),
    ),
    Rule(
        name="commit-in-queries",
        inspect_tree=_inspect_commit_calls,
        site_unit=SITE_UNIT_CALLS,
        description=(
            "A query function flushes and never commits; the transaction "
            "owner commits."
        ),
        governed_roles=(QUERY_MODULES,),
    ),
    Rule(
        name="share-field-write",
        inspect_tree=_inspect_share_field_writes,
        site_unit=SITE_UNIT_WRITES,
        description=(
            "is_shared and share_slug are written only in "
            "db/queries/sharing.py. Go through enable_sharing() and "
            "disable_sharing()."
        ),
        exempt_roles=(SHARING_QUERIES_MODULE, MIGRATION_MODULES),
    ),
    Rule(
        name="route-without-access-proof",
        inspect_tree=_inspect_route_access_proofs,
        site_unit=SITE_UNIT_ROUTES,
        description=(
            "A route with a path parameter proves no access. Call a "
            "check_*_access() of api_helpers.py or a query keyed by the owner."
        ),
    ),
]


@dataclass
class _Hit:
    rule: Rule
    rel_path: str
    lineno: int
    line: str
    detail: str | None = None


def _try_parse(text: str, filename: str) -> ast.AST | None:
    try:
        return ast.parse(text, filename=filename)
    except SyntaxError:
        return None


def _line_hits(
    lines: Sequence[str], rel_path: str, rules: Sequence[Rule],
) -> tuple[list[_Hit], dict[str, int]]:
    pattern_rules = [(rule, rule._compiled) for rule in rules if rule._compiled is not None]
    hits = [
        _Hit(rule=rule, rel_path=rel_path, lineno=lineno, line=line)
        for lineno, line in enumerate(lines, start=1)
        for rule, pattern in pattern_rules
        if pattern.search(line)
    ]
    return hits, {rule.name: 1 for rule, _ in pattern_rules}


def _tree_hits(
    tree: ast.AST, lines: Sequence[str], rel_path: str, rules: Iterable[Rule],
) -> tuple[list[_Hit], dict[str, int]]:
    hits: list[_Hit] = []
    counts: dict[str, int] = {}
    for rule in rules:
        if rule.inspect_tree is None:
            continue
        ast_hits, n_sites = rule.inspect_tree(tree, lines)
        counts[rule.name] = n_sites
        hits.extend(
            _Hit(rule=rule, rel_path=rel_path, lineno=lineno, line=line, detail=detail)
            for lineno, line, detail in ast_hits
        )
    return hits, counts


def _scan_file(
    path: Path, rel_path: str, rules: Iterable[Rule],
) -> tuple[list[_Hit], dict[str, int]]:
    applicable = [rule for rule in rules if rule.applies_to(rel_path)]
    counts = {rule.name: 0 for rule in applicable}
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return [], counts
    lines = text.splitlines()
    hits, line_counts = _line_hits(lines, rel_path, applicable)
    counts.update(line_counts)
    tree = _try_parse(text, rel_path)
    if tree is not None:
        ast_hits, ast_counts = _tree_hits(tree, lines, rel_path, applicable)
        hits.extend(ast_hits)
        counts.update(ast_counts)
    return hits, counts


def _walk_python_files(roots: Iterable[Path], project_root: Path) -> Iterable[tuple[Path, str]]:
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if any(part == "__pycache__" for part in path.parts):
                continue
            rel = path.relative_to(project_root).as_posix()
            yield path, rel


def _checked_summary(checked: dict[str, int]) -> str:
    parts = [
        f"{rule.name}={checked[rule.name]} {rule.site_unit}"
        for rule in RULES
    ]
    return f"{CHECKED_LABEL}: {', '.join(parts)}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "roots", nargs="*", default=["src/"],
        help="Directories to scan (default: src/)",
    )
    args = parser.parse_args(argv)

    project_root = Path.cwd()
    roots = [project_root / r for r in args.roots]
    missing = [r for r in roots if not r.exists()]
    if missing:
        for r in missing:
            print(f"error: {r} does not exist", file=sys.stderr)
        return 2

    all_hits: list[_Hit] = []
    checked = {rule.name: 0 for rule in RULES}
    for path, rel in _walk_python_files(roots, project_root):
        hits, counts = _scan_file(path, rel, RULES)
        all_hits.extend(hits)
        for name, n in counts.items():
            checked[name] += n

    summary = _checked_summary(checked)
    if not all_hits:
        print(f"No silent-fallback smells in {', '.join(str(r) for r in roots)}.")
        print(summary)
        return 0

    by_rule: dict[str, list[_Hit]] = {}
    for hit in all_hits:
        by_rule.setdefault(hit.rule.name, []).append(hit)

    for name in sorted(by_rule):
        hits = by_rule[name]
        rule = hits[0].rule
        print(f"\n[{name}] {len(hits)} violation(s)")
        print(f"  {rule.description}")
        for hit in hits:
            detail = f" ({hit.detail} literal)" if hit.detail is not None else ""
            print(f"    {hit.rel_path}:{hit.lineno}{detail}: {hit.line.strip()}")

    print(f"\n{len(all_hits)} total violation(s) across {len(by_rule)} rule(s).")
    print(summary)
    return 1


if __name__ == "__main__":
    sys.exit(main())
