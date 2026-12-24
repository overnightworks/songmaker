"""CI check of what the types leave open about catalog keys and texts: a refusal names a plain key
with exactly its gaps, every stored key is listed, a raw `HTTPException` is one no person reads,
and no catalog text says LoRA.

Run from the project root:

    python scripts/check_refusal_keys.py

It walks `src/songmaker_cli` and reads the entries of the generated `words.py`.

* No text of any language in `words.py`, plural forms included, says LoRA. Why: it is the name of
  the technique, and a person reads of their voice.
* `Refusal(...)` takes an int literal status and a string-literal key that is a plain entry of the
  source language of the form `<resource>Refusal.<reason>`, and names exactly the sentence's gaps,
  with no `**` spread. It may add the keyword `headers=` for response headers, which is no gap, so
  a sentence may not name a gap `headers`. Why: its signature takes any `**gaps: str` whatever the
  key and any status, a plural family is a key like any other to the types, and a wrong gap would
  raise only when the refusal does.
* A call of `songmaker_cli.words.text` takes a plain literal key and exactly its gaps, with no
  `**` spread. Why: `text` takes any `**gaps: str` for every key. SQLAlchemy's `text` is another
  function and is not counted.
* Every use of `songmaker_cli.words.message` is `message["<literal key>"](...)` without `**`, so a
  module that imports it binds that name to nothing else. Why: the list of stored keys is read
  from the source, and the types let through a key held in a `Final` name or in a parameter typed
  as a literal, a `**` spread of a dict, and `message` handed on or read with `.get`.
* `message_of`, `Message(...)` and a dict literal with exactly the keys `key` and `values` are
  findings. Why: each builds a token past the list of stored keys, and the types hold no gap of a
  token built so to its key. `db/message_column.py` writes the stored shape of a token it has
  checked, and a migration writes the rows of its own revision.

The types prove the key and the gaps of a `message[...]` call only in a function with
annotations. In one without, a wrong or marked key or a wrong gap raises when it runs.

Every `HTTPException(...)` call (by name or attribute) carries a `# unread: <tag>` comment on one
of its lines, the tag naming why no person reads its English answer. An unmarked call, an
unknown tag and a marker with no such call on its lines fail. No type tells who reads an answer.

`words.py` (generated) and `refusals.py` (which forwards the key of its caller) are not walked.

A `message[...]` key is a stored one: a row of the database may hold it long after the code that
wrote it has changed, and no type knows the rows. `scripts/stored_message_keys.txt`
(`--stored-keys`) lists every stored key, one per line, and the check holds three rules over it:

* (a) every key a `message[...]` call or a migration's `STORED_MESSAGE_KEYS` table (sentence to
  key) can store is in the set; a key that `scripts/retired_stored_message_keys.txt`
  (`--retired-keys`) lists for a later migration of the chain is left out of the earlier
  migration's table;
* (b) every key in the set is a plain entry of the source language of the form
  `<resource>(Failure|Wait|Refusal).<reason>` or `coverProblem.<reason>`;
* (c) with `--base-sha` (CI passes the pull request's base commit, as the quality gate reads it;
  an unresolvable commit fails), a key the set lost since that commit has a line in the retired
  keys file whose revision belongs to a migration the diff adds. Locally (a) and (b) run alone.

The retired keys file holds one line per retired key: the revision of the migration that retires
it, a space, the key. A line without both, a key listed twice or a revision no migration has
fails the check.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import io
import re
import subprocess
import sys
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from string import Formatter
from types import ModuleType
from typing import Final

DEFAULT_SOURCE: Final = "src/songmaker_cli"
WORDS_FILE: Final = "words.py"
REFUSALS_FILE: Final = "refusals.py"
COLUMN_FILE: Final = "db/message_column.py"
PACKAGE_MODULE: Final = "songmaker_cli"
# An absolute executable path; env finds the tool on PATH like every other CI step.
ENV_EXECUTABLE: Final = "/usr/bin/env"
WORDS_NAME: Final = "words"
TEXT_NAME: Final = "text"
MESSAGE_NAME: Final = "message"
MESSAGE_OF_NAME: Final = "message_of"
MESSAGE_TYPE_NAME: Final = "Message"
TOKEN_FIELDS: Final = frozenset({"key", "values"})
REFUSAL_NAME: Final = "Refusal"
TECHNIQUE_NAME_PATTERN: Final = re.compile(r"\blora", re.IGNORECASE)
REFUSAL_KEY_PATTERN: Final = re.compile(r"^[a-z][A-Za-z0-9]*Refusal\.[a-z][A-Za-z0-9]*$")
KEY_INDEX_OF_TEXT: Final = 1
KEY_INDEX_OF_REFUSAL: Final = 1
STORED_KEYS_FILE: Final = Path(__file__).with_name("stored_message_keys.txt")
RETIRED_KEYS_FILE: Final = Path(__file__).with_name("retired_stored_message_keys.txt")
MIGRATIONS_DIRECTORY: Final = "db/migrations/versions"
STORED_TABLE_NAME: Final = "STORED_MESSAGE_KEYS"
RETIRED_LINE_FIELDS: Final = 2
COMMIT_ID_PATTERN: Final = r"[0-9a-f]{40}|[0-9a-f]{64}"
# why: the stored keys of a failure, a wait or a refusal, and the cover problems the page already
# words under `coverProblem`, which the cover job stores as they are.
STORED_KEY_PATTERN: Final = re.compile(
    r"^(?:[a-z][A-Za-z0-9]*(?:Failure|Wait|Refusal)|coverProblem)\.[a-z][A-Za-z0-9]*$"
)
REFUSAL_HEADERS_KEYWORD: Final = "headers"
HTTP_EXCEPTION_NAME: Final = "HTTPException"
UNREAD_MARKER: Final = re.compile(r"#\s*unread:\s*(?P<tag>\S*)")
UNREAD_TAGS: Final = (
    "share",  # public share routes, the shared-access 429
    "media",  # media and static-file fetches
    "sse",  # EventSource streams
    "machine",  # health and internal answers
    "session",  # the 401 that ends a session
    "token",  # a body whose detail is a typed token the page words from the catalog
)


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    message: str


@dataclass(frozen=True)
class MessageKey:
    """The literal key of one `message[...]` call."""

    path: str
    line: int
    key: str


@dataclass
class FileScan:
    violations: list[Violation] = field(default_factory=list)
    checked: int = 0
    unread: Counter[str] = field(default_factory=Counter)
    message_keys: list[MessageKey] = field(default_factory=list)


def load_words(words_file: Path) -> ModuleType:
    """The generated words module, read from its file."""
    spec = importlib.util.spec_from_file_location("generated_words", words_file)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {words_file}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_plain_gaps(words: ModuleType) -> dict[str, frozenset[str]]:
    """Map each plain entry of the source language to the names of its gaps."""
    return {
        key: frozenset(name for _, name, _, _ in Formatter().parse(sentence) if name is not None)
        for key, sentence in words.WORDS[words.SOURCE_LANGUAGE].items()
        if isinstance(sentence, str)
    }


def _technique_problems(words: ModuleType, file_shown: str) -> Iterator[Violation]:
    """Each catalog entry whose text names the technique behind a voice."""
    for language, entries in words.WORDS.items():
        for key, entry in entries.items():
            sentences = (entry,) if isinstance(entry, str) else entry.values()
            if any(TECHNIQUE_NAME_PATTERN.search(sentence) for sentence in sentences):
                message = f"{key!r} ({language}) says LoRA; a person reads of their voice"
                yield Violation(file_shown, 1, message)


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None


@dataclass(frozen=True)
class FunctionBindings:
    """The names a module binds to one function of a leaf module, and to that leaf module."""

    function: str
    functions: frozenset[str]
    modules: frozenset[str]

    def is_reference(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return isinstance(node.ctx, ast.Load) and node.id in self.functions
        if isinstance(node, ast.Attribute) and node.attr == self.function:
            return _dotted(node.value) in self.modules
        return False

    def is_call(self, call: ast.Call) -> bool:
        return self.is_reference(call.func)


def _imported_module(node: ast.ImportFrom) -> str | None:
    """The module a `from` import names; a relative one names a module of the package."""
    if not node.level:
        return node.module
    return f"{PACKAGE_MODULE}.{node.module}" if node.module else PACKAGE_MODULE


def _is_package_module(module: str | None) -> bool:
    return f"{module}.".startswith(f"{PACKAGE_MODULE}.")


def _from_import_names(
    tree: ast.Module, is_source: Callable[[str | None], bool], name: str
) -> set[str]:
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and is_source(_imported_module(node))
        for alias in node.names
        if alias.name == name
    }


def _import_names(tree: ast.Module, module: str) -> set[str]:
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == module
    }


def function_bindings(tree: ast.Module, leaf: str, function: str) -> FunctionBindings:
    """The bindings of `songmaker_cli.<leaf>.<function>` in a module.

    The function counts from any module of the package, since a module that imports it hands it on.
    """
    module = f"{PACKAGE_MODULE}.{leaf}"
    return FunctionBindings(
        function=function,
        functions=frozenset(_from_import_names(tree, _is_package_module, function)),
        modules=frozenset(
            _from_import_names(tree, PACKAGE_MODULE.__eq__, leaf) | _import_names(tree, module)
        ),
    )


def _is_refusal_call(call: ast.Call) -> bool:
    if isinstance(call.func, ast.Name):
        return call.func.id == REFUSAL_NAME
    return isinstance(call.func, ast.Attribute) and call.func.attr == REFUSAL_NAME


def _literal_key(call: ast.Call, key_index: int) -> str | None:
    if len(call.args) <= key_index:
        return None
    key = call.args[key_index]
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value
    return None


def _gap_problem(call: ast.Call, expected: frozenset[str], *, is_refusal: bool) -> str | None:
    if any(keyword.arg is None for keyword in call.keywords):
        return "gaps are passed with a ** spread; name each one"
    given = {keyword.arg for keyword in call.keywords}
    if is_refusal:
        if REFUSAL_HEADERS_KEYWORD in expected:
            return f"a gap may not be named {REFUSAL_HEADERS_KEYWORD}: Refusal takes it as headers"
        given.discard(REFUSAL_HEADERS_KEYWORD)
    missing, unexpected = sorted(expected - given), sorted(given - expected)
    if missing or unexpected:
        return f"gaps differ from the sentence's: missing {missing}, unexpected {unexpected}"
    return None


def _refusal_problem(call: ast.Call, key: str) -> str | None:
    status = call.args[0]
    if not (isinstance(status, ast.Constant) and type(status.value) is int):
        return "the status is not an int literal"
    if not REFUSAL_KEY_PATTERN.match(key):
        return f"{key!r} does not match <resource>Refusal.<reason>"
    return None


def call_problem(
    call: ast.Call, key_index: int, plain: dict[str, frozenset[str]], *, is_refusal: bool
) -> str | None:
    key = _literal_key(call, key_index)
    if key is None:
        return "the key is not a string literal passed as a positional argument"
    if key not in plain:
        return f"{key!r} is not a plain entry of words.py (a plural family is not a refusal key)"
    problem = _gap_problem(call, plain[key], is_refusal=is_refusal)
    if problem is not None or not is_refusal:
        return problem
    return _refusal_problem(call, key)


def _is_http_exception_call(call: ast.Call) -> bool:
    if isinstance(call.func, ast.Name):
        return call.func.id == HTTP_EXCEPTION_NAME
    return isinstance(call.func, ast.Attribute) and call.func.attr == HTTP_EXCEPTION_NAME


def _unread_markers(source: str) -> dict[int, str]:
    """Map each line holding a `# unread: <tag>` comment to its tag."""
    return {
        token.start[0]: match.group("tag")
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT and (match := UNREAD_MARKER.search(token.string))
    }


def _unread_problem(
    call: ast.Call, markers: dict[int, str]
) -> tuple[str | None, str | None]:
    """The tag a raw call is marked with, and the problem when it has none or an unknown one."""
    end_line = call.end_lineno or call.lineno
    tags = [markers[line] for line in range(call.lineno, end_line + 1) if line in markers]
    if not tags:
        return None, (
            f"a raw {HTTP_EXCEPTION_NAME} answers English only; raise a Refusal, or mark a "
            "no-reader answer with '# unread: <tag>'"
        )
    unknown = next((tag for tag in tags if tag not in UNREAD_TAGS), None)
    if unknown is not None:
        return None, f"unknown unread tag {unknown!r}; the tags are {list(UNREAD_TAGS)}"
    return tags[0], None


def _listed(value: str | None) -> list[str]:
    """The value as a list of zero or one entry."""
    return [] if value is None else [value]


def _key_problem(
    call: ast.Call, text_bindings: FunctionBindings, plain: dict[str, frozenset[str]]
) -> tuple[bool, str | None]:
    """Whether the call is a refusal or text call, and the problem with its key."""
    if _is_refusal_call(call):
        return True, call_problem(call, KEY_INDEX_OF_REFUSAL, plain, is_refusal=True)
    if text_bindings.is_call(call):
        return True, call_problem(call, KEY_INDEX_OF_TEXT, plain, is_refusal=False)
    return False, None


def _literal_message_calls(tree: ast.Module, bindings: FunctionBindings) -> dict[ast.expr, str]:
    """Each use of `message` that calls a literal key with named gaps, with that key."""
    return {
        node.func.value: node.func.slice.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Subscript)
        and bindings.is_reference(node.func.value)
        and isinstance(node.func.slice, ast.Constant)
        and isinstance(node.func.slice.value, str)
        and all(keyword.arg is not None for keyword in node.keywords)
    }


def _is_token_literal(node: ast.Dict) -> bool:
    keys = {key.value for key in node.keys if isinstance(key, ast.Constant)}
    return len(node.keys) == len(TOKEN_FIELDS) and keys == TOKEN_FIELDS


def _built_tokens(tree: ast.Module) -> Iterator[tuple[int, str]]:
    """Each place that gets a token without `message[...]`, with its line."""
    message_type = function_bindings(tree, WORDS_NAME, MESSAGE_TYPE_NAME)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and any(alias.name == MESSAGE_OF_NAME for alias in node.names)
        ) or (isinstance(node, ast.Attribute) and node.attr == MESSAGE_OF_NAME):
            yield node.lineno, f"{MESSAGE_OF_NAME} takes a key the list of stored keys cannot see"
        elif isinstance(node, ast.Call) and message_type.is_call(node):
            yield node.lineno, f"{MESSAGE_TYPE_NAME}(...) builds a token nothing checks"
        elif isinstance(node, ast.Dict) and _is_token_literal(node):
            yield node.lineno, "a dict of exactly 'key' and 'values' is a token nothing checks"


def _record_message_use(scan: FileScan, shown: str, line: int, key: str | None) -> None:
    """Count one use of `message` and list its key, or report a use that names none."""
    scan.checked += 1
    if key is None:
        problem = 'every use of message is message["<literal key>"](...) without **'
        scan.violations.append(Violation(shown, line, problem))
    else:
        scan.message_keys.append(MessageKey(shown, line, key))


def check_file(
    path: Path, shown: str, plain: dict[str, frozenset[str]], *, may_build_tokens: bool
) -> FileScan:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=shown)
    text_bindings = function_bindings(tree, WORDS_NAME, TEXT_NAME)
    message_bindings = function_bindings(tree, WORDS_NAME, MESSAGE_NAME)
    literal_message_calls = _literal_message_calls(tree, message_bindings)
    markers = _unread_markers(source)
    scan = FileScan()
    if not may_build_tokens:
        scan.violations.extend(Violation(shown, line, text) for line, text in _built_tokens(tree))
    raw_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.expr) and message_bindings.is_reference(node):
            _record_message_use(scan, shown, node.lineno, literal_message_calls.get(node))
        if not isinstance(node, ast.Call):
            continue
        if _is_http_exception_call(node):
            raw_lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
            tag, problem = _unread_problem(node, markers)
            scan.unread.update(_listed(tag))
            scan.violations.extend(Violation(shown, node.lineno, text) for text in _listed(problem))
            continue
        is_checked, problem = _key_problem(node, text_bindings, plain)
        if not is_checked:
            continue
        scan.checked += 1
        if problem is not None:
            scan.violations.append(Violation(shown, node.lineno, problem))
    scan.violations.extend(
        Violation(shown, line, f"'# unread: {tag}' marks no raw {HTTP_EXCEPTION_NAME} call")
        for line, tag in markers.items()
        if line not in raw_lines
    )
    return scan


@dataclass(frozen=True)
class Migration:
    """One migration: its place in the chain and the stored keys it names."""

    path: Path
    revision: str
    down_revisions: tuple[str, ...]
    table_keys: tuple[str, ...]


def _module_value(tree: ast.Module, name: str) -> ast.expr | None:
    """The value assigned to a module-level name, or None."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return node.value
        if isinstance(node, ast.AnnAssign) and _dotted(node.target) == name:
            return node.value
    return None


def _literal(tree: ast.Module, name: str) -> object:
    """The literal a module-level name is assigned, with `frozenset(...)` read as its argument."""
    value = _module_value(tree, name)
    if value is None:
        return None
    if isinstance(value, ast.Call) and _dotted(value.func) == "frozenset" and len(value.args) == 1:
        value = value.args[0]
    try:
        return ast.literal_eval(value)
    except ValueError:
        return None


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (tuple, list, set, frozenset)):
        return [item for item in value if isinstance(item, str)]
    return []


def read_migration(path: Path) -> Migration:
    """The migration's chain place and the stored keys it names, none for an ordinary migration."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    table = _literal(tree, STORED_TABLE_NAME)
    revision = _strings(_literal(tree, "revision"))
    return Migration(
        path=path,
        revision=revision[0] if revision else path.stem,
        down_revisions=tuple(_strings(_literal(tree, "down_revision"))),
        table_keys=tuple(_strings(list(table.values()))) if isinstance(table, dict) else (),
    )


def _ancestors(migration: Migration, by_revision: dict[str, Migration]) -> set[str]:
    """Every revision behind a migration on the chain."""
    found: set[str] = set()
    pending = list(migration.down_revisions)
    while pending:
        revision = pending.pop()
        if revision in found:
            continue
        found.add(revision)
        if revision in by_revision:
            pending.extend(by_revision[revision].down_revisions)
    return found


def migrations_in(directory: Path) -> list[Migration]:
    if not directory.is_dir():
        return []
    return [read_migration(path) for path in sorted(directory.glob("*.py"))]


def read_stored_keys(text: str) -> set[str]:
    return {line.strip() for line in text.splitlines() if line.strip()}


def read_retired_keys(text: str) -> dict[str, str]:
    """Each retired key with the revision of the migration that retires it."""
    retired: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        fields = line.split(" ")
        if len(fields) != RETIRED_LINE_FIELDS or not all(fields):
            raise ValueError(f"line {number}: expected '<revision> <key>', got {line!r}")
        revision, key = fields
        if key in retired:
            raise ValueError(f"line {number}: {key!r} is listed twice")
        retired[key] = revision
    return retired


def _unknown_revision_problems(
    retired: dict[str, str], migrations: list[Migration], file_shown: str
) -> list[Violation]:
    known = {migration.revision for migration in migrations}
    return [
        Violation(file_shown, 1, f"{key!r} names revision {revision!r}, which no migration has")
        for key, revision in sorted(retired.items())
        if revision not in known
    ]


def _unlisted_problems(
    keys: Iterable[MessageKey], migrations: list[Migration], stored: set[str],
    retired: dict[str, str], file_shown: str,
) -> list[Violation]:
    """Rule (a): a key a writer or a migration can store, and the set lacks."""
    by_revision = {migration.revision: migration for migration in migrations}
    problems = [
        Violation(
            key.path, key.line, f"{key.key!r} is stored by message[...] but not in {file_shown}"
        )
        for key in keys
        if key.key not in stored
    ]
    for migration in migrations:
        retired_later = {
            key
            for key, retired_by in retired.items()
            if retired_by in by_revision
            and migration.revision in _ancestors(by_revision[retired_by], by_revision)
        }
        problems.extend(
            Violation(
                str(migration.path), 1,
                f"{key!r} is stored by the migration but not in {file_shown}",
            )
            for key in migration.table_keys
            if key not in stored and key not in retired_later
        )
    return problems


def _set_problems(
    stored: set[str], plain: dict[str, frozenset[str]], file_shown: str
) -> list[Violation]:
    """Rule (b): a key of the set that is no plain source-language entry of the stored form."""
    problems = []
    for key in sorted(stored):
        if key not in plain:
            problems.append(Violation(file_shown, 1, f"{key!r} is not a plain entry of words.py"))
        elif not STORED_KEY_PATTERN.match(key):
            problems.append(
                Violation(
                    file_shown, 1,
                    f"{key!r} does not match <resource>(Failure|Wait|Refusal).<reason> "
                    "or coverProblem.<reason>",
                )
            )
    return problems


def _commit_id(text: str) -> str | None:
    """The full commit id ``text`` spells, rebuilt from its number so no raw argument hits git."""
    if not re.fullmatch(COMMIT_ID_PATTERN, text):
        return None
    return f"{int(text, 16):0{len(text)}x}"


def _git(directory: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [ENV_EXECUTABLE, "git", *arguments],
        cwd=directory, capture_output=True, text=True, check=False,
    )


def _base_problems(
    base_sha: str, stored_file: Path, stored: set[str], retired: dict[str, str],
    migrations_directory: Path, migrations: list[Migration],
) -> list[Violation]:
    """Rule (c): a key the set lost since the base commit, and no added migration retires."""
    shown = str(stored_file)
    directory = stored_file.parent
    commit_id = _commit_id(base_sha)
    if commit_id is None or _git(
        directory, "rev-parse", "--verify", "--quiet", f"{commit_id}^{{commit}}"
    ).returncode:
        problem = f"the base commit {base_sha} cannot be resolved; fetch the history"
        return [Violation(shown, 1, problem)]
    tracked = _git(directory, "ls-tree", "--name-only", commit_id).stdout.splitlines()
    # why: git is handed the file name as the base commit lists it, not the argument's spelling.
    base_name = next((entry for entry in tracked if entry == stored_file.name), None)
    base_text = _git(directory, "show", f"{commit_id}:./{base_name}").stdout if base_name else ""
    dropped = read_stored_keys(base_text) - stored
    if not dropped:
        return []
    added = _git(
        migrations_directory, "diff", "--name-only", "--relative", "--diff-filter=A",
        commit_id, "HEAD", "--", ".",
    )
    added_names = set(added.stdout.split())
    added_revisions = {
        migration.revision for migration in migrations if migration.path.name in added_names
    }
    retired_now = {key for key, revision in retired.items() if revision in added_revisions}
    return [
        Violation(shown, 1, f"{key!r} left the set since {base_sha[:12]}; "
                  "the retired keys file has no line for it from an added migration")
        for key in sorted(dropped - retired_now)
    ]


def _scan_package(source: Path, plain: dict[str, frozenset[str]]) -> list[FileScan]:
    """Scan every module of the package but the generated words and the refusals."""
    return [
        check_file(
            path, str(path), plain,
            may_build_tokens=path == source / COLUMN_FILE
            or path.parent == source / MIGRATIONS_DIRECTORY,
        )
        for path in sorted(source.rglob("*.py"))
        if path not in (source / WORDS_FILE, source / REFUSALS_FILE)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", default=DEFAULT_SOURCE, help="package to scan")
    parser.add_argument("--stored-keys", type=Path, default=STORED_KEYS_FILE)
    parser.add_argument("--retired-keys", type=Path, default=RETIRED_KEYS_FILE)
    parser.add_argument("--base-sha", default="", help="the pull request's base commit (CI)")
    arguments = parser.parse_args(argv)
    source = Path(arguments.source)
    words_file = source / WORDS_FILE
    if not words_file.is_file():
        print(f"error: {words_file} does not exist", file=sys.stderr)
        return 2
    words = load_words(words_file)
    plain = load_plain_gaps(words)
    scans = _scan_package(source, plain)
    violations = [violation for scan in scans for violation in scan.violations]
    unread: Counter[str] = Counter()
    for scan in scans:
        unread.update(scan.unread)
    stored_file: Path = arguments.stored_keys
    stored = read_stored_keys(stored_file.read_text(encoding="utf-8"))
    retired_file: Path = arguments.retired_keys
    try:
        retired = read_retired_keys(retired_file.read_text(encoding="utf-8"))
    except ValueError as error:
        print(f"error: {retired_file.name}: {error}", file=sys.stderr)
        return 2
    migrations_directory = source / MIGRATIONS_DIRECTORY
    migrations = migrations_in(migrations_directory)
    violations += _technique_problems(words, WORDS_FILE)
    violations += _unknown_revision_problems(retired, migrations, retired_file.name)
    violations += _unlisted_problems(
        (key for scan in scans for key in scan.message_keys),
        migrations, stored, retired, stored_file.name,
    )
    violations += _set_problems(stored, plain, stored_file.name)
    if arguments.base_sha:
        violations += _base_problems(
            arguments.base_sha, stored_file, stored, retired, migrations_directory, migrations
        )
    for violation in violations:
        print(f"{violation.path}:{violation.line}: {violation.message}")
    per_tag = ", ".join(f"{tag}={unread[tag]}" for tag in UNREAD_TAGS)
    print(
        f"checked: refusal, text and message calls={sum(scan.checked for scan in scans)}, "
        f"violations={len(violations)}; unread: {per_tag}"
    )
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
