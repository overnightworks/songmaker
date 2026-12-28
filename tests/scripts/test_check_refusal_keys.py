"""Tests for ``scripts/check_refusal_keys.py``."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import check_refusal_keys as checker
import pytest

REPOSITORY_SOURCE = Path(__file__).resolve().parents[2] / checker.DEFAULT_SOURCE

WORDS_MODULE = """
SOURCE_LANGUAGE = "en"
WORDS = {
    "en": {
        "takeRefusal.archived": "Restore this take first.",
        "modelRefusal.unavailable": "Model '{model}' is not currently available",
        "plainSentence": "A sentence without a refusal name.",
        "pageRefusal.headers": "Sent with {headers}",
        "songCount": {"one": "{count} song", "other": "{count} songs"},
    },
}
"""

REFUSAL_IMPORT = "from songmaker_cli.refusals import Refusal\n"
WORDS_IMPORT = "from songmaker_cli.words import text\n"
WORDS_MODULE_IMPORT = "from songmaker_cli import words\n"
MESSAGE_IMPORT = "from songmaker_cli.words import message\n"
MESSAGE_TYPE_IMPORT = "from songmaker_cli.words import Message\n"


STORED_KEYS = ("takeRefusal.archived", "modelRefusal.unavailable")
MIGRATIONS = "db/migrations/versions"
MESSAGE_FORM = 'message["<literal key>"](...)'


def _retired_lines(retired: dict[str, str]) -> str:
    return "".join(f"{revision} {key}\n" for key, revision in retired.items())


def _scan(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    source: str,
    *,
    stored: tuple[str, ...] = STORED_KEYS,
    migrations: dict[str, str] | None = None,
    retired: dict[str, str] | None = None,
    retired_text: str | None = None,
    extra_arguments: tuple[str, ...] = (),
    module: str = "route.py",
    words: str = WORDS_MODULE,
) -> tuple[int, str]:
    package = tmp_path / "songmaker_cli"
    package.mkdir(exist_ok=True)
    (package / "words.py").write_text(words, encoding="utf-8")
    (package / module).parent.mkdir(parents=True, exist_ok=True)
    (package / module).write_text(source, encoding="utf-8")
    versions = package / MIGRATIONS
    versions.mkdir(parents=True, exist_ok=True)
    for name, content in (migrations or {}).items():
        (versions / f"{name}.py").write_text(content, encoding="utf-8")
    stored_file = tmp_path / "stored.txt"
    stored_file.write_text("".join(f"{key}\n" for key in stored), encoding="utf-8")
    retired_file = tmp_path / "retired.txt"
    retired_file.write_text(
        _retired_lines(retired or {}) if retired_text is None else retired_text, encoding="utf-8"
    )
    code = checker.main(
        [str(package), "--stored-keys", str(stored_file), "--retired-keys", str(retired_file),
         *extra_arguments]
    )
    captured = capsys.readouterr()
    return code, captured.out + captured.err


@pytest.mark.parametrize(
    ("language", "entry"),
    [
        ("en", '"LoRA not found"'),
        ("de", '"LoRA-Sample nicht gefunden"'),
        ("de", '{"one": "{count} Stimme", "other": "{count} loras"}'),
    ],
    ids=["source-sentence", "translation-compound", "plural-form"],
)
def test_a_catalog_text_that_says_lora_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], language: str, entry: str
) -> None:
    words = (
        'SOURCE_LANGUAGE = "en"\n'
        'WORDS = {"en": {}, "de": {}}\n'
        f'WORDS["{language}"]["voiceRefusal.notFound"] = {entry}\n'
    )

    code, output = _scan(tmp_path, capsys, "x = 1\n", stored=(), words=words)

    assert code == 1, output
    assert f"'voiceRefusal.notFound' ({language}) says LoRA" in output
    assert "violations=1" in output


@pytest.mark.parametrize(
    "source",
    [
        REFUSAL_IMPORT + 'Refusal(409, "takeRefusal.archived")\n',
        REFUSAL_IMPORT + 'Refusal(404, "takeRefusal.archived")\n',
        REFUSAL_IMPORT + 'Refusal(400, "modelRefusal.unavailable", model=name)\n',
        REFUSAL_IMPORT + 'Refusal(429, "takeRefusal.archived", headers=retry_after)\n',
        REFUSAL_IMPORT + 'Refusal(400, "modelRefusal.unavailable", model=name, headers=h)\n',
        WORDS_IMPORT + 'text("en", "takeRefusal.archived")\n',
        WORDS_IMPORT.replace("text", "text as sentence") + 'sentence("en", "plainSentence")\n',
        "from songmaker_cli import words\n" + 'words.text("en", "takeRefusal.archived")\n',
        "import songmaker_cli.words as w\n" + 'w.text("en", "takeRefusal.archived")\n',
        "import songmaker_cli.words\n" + 'songmaker_cli.words.text("en", "takeRefusal.archived")\n',
        MESSAGE_IMPORT + 'message["takeRefusal.archived"]()\n',
        MESSAGE_IMPORT + 'message["modelRefusal.unavailable"](model=name)\n',
        WORDS_MODULE_IMPORT + 'words.message["takeRefusal.archived"]()\n',
    ],
    ids=[
        "refusal",
        "not-found-refusal",
        "refusal-with-gap",
        "refusal-with-headers",
        "refusal-with-gap-and-headers",
        "text-by-import",
        "text-by-alias",
        "text-on-words-module",
        "text-on-aliased-module",
        "text-on-dotted-module",
        "message-by-import",
        "message-with-gap",
        "message-on-words-module",
    ],
)
def test_a_call_with_a_plain_key_and_its_gaps_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    code, output = _scan(tmp_path, capsys, source)

    assert code == 0, output
    assert "calls=1, violations=0" in output


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        (REFUSAL_IMPORT + 'Refusal(409, "takeRefusal.gone")\n', "not a plain entry"),
        (REFUSAL_IMPORT + 'Refusal(409, "songCount")\n', "not a plain entry"),
        (REFUSAL_IMPORT + "Refusal(409, key)\n", "not a string literal"),
        (REFUSAL_IMPORT + 'Refusal(409, f"take{kind}")\n', "not a string literal"),
        (REFUSAL_IMPORT + "Refusal(409)\n", "not a string literal"),
        (REFUSAL_IMPORT + 'Refusal(409, "plainSentence")\n', "does not match"),
        (REFUSAL_IMPORT + 'Refusal(code, "takeRefusal.archived")\n', "not an int literal"),
        (REFUSAL_IMPORT + 'Refusal(True, "takeRefusal.archived")\n', "not an int literal"),
        (REFUSAL_IMPORT + 'Refusal(400, "modelRefusal.unavailable")\n', "missing ['model']"),
        (
            REFUSAL_IMPORT + 'Refusal(400, "modelRefusal.unavailable", model=m, other=o)\n',
            "unexpected ['other']",
        ),
        (REFUSAL_IMPORT + 'Refusal(400, "modelRefusal.unavailable", **gaps)\n', "** spread"),
        (
            REFUSAL_IMPORT + 'Refusal(409, "takeRefusal.archived", count=2)\n',
            "unexpected ['count']",
        ),
        (
            REFUSAL_IMPORT + 'Refusal(400, "pageRefusal.headers", headers=h)\n',
            "may not be named headers",
        ),
        (WORDS_IMPORT + 'text("en", "takeRefusal.gone")\n', "not a plain entry"),
        (WORDS_IMPORT + 'text("en", key)\n', "not a string literal"),
        (WORDS_IMPORT + 'text("en", "modelRefusal.unavailable")\n', "missing ['model']"),
        (WORDS_MODULE_IMPORT + 'words.text("en", "songCount", count=2)\n', "plain entry"),
        (
            MESSAGE_IMPORT + "message[key]()\n",
            MESSAGE_FORM,
        ),
        (
            MESSAGE_IMPORT + "message[FINAL_KEY]()\n",
            MESSAGE_FORM,
        ),
        (
            WORDS_MODULE_IMPORT + "words.message[key]()\n",
            MESSAGE_FORM,
        ),
        (
            MESSAGE_IMPORT + 'message("takeRefusal.archived")\n',
            MESSAGE_FORM,
        ),
        (
            MESSAGE_IMPORT + "build = message\n",
            MESSAGE_FORM,
        ),
        (
            MESSAGE_IMPORT + 'build = message.get("takeRefusal.archived")\n',
            MESSAGE_FORM,
        ),
        (
            MESSAGE_IMPORT + 'tokens = map(message["takeRefusal.archived"], rows)\n',
            MESSAGE_FORM,
        ),
        (
            MESSAGE_IMPORT + 'message["modelRefusal.unavailable"](**gaps)\n',
            MESSAGE_FORM,
        ),
        ("x = 1\nfrom songmaker_cli.words import message_of\n", "message_of"),
        (WORDS_MODULE_IMPORT + "build = words.message_of\n", "message_of"),
        ("from ..words import message\nbuild = message\n", MESSAGE_FORM),
        ("from .. import words\nbuild = words.message\n", MESSAGE_FORM),
        ("x = 1\nfrom songmaker_cli.refusals import message_of\n", "message_of"),
        ("from songmaker_cli import refusals\nbuild = refusals.message_of\n", "message_of"),
        (MESSAGE_TYPE_IMPORT + "token = Message(key=key, values={})\n", "Message(...)"),
        (WORDS_MODULE_IMPORT + "token = words.Message(key=key, values={})\n", "Message(...)"),
        (
            "from songmaker_cli.refusals import Message\ntoken = Message(key=key, values={})\n",
            "Message(...)",
        ),
        ("from songmaker_cli.refusals import message\nmessage[key]()\n", MESSAGE_FORM),
        ('x = 1\ntoken = {"key": key, "values": {}}\n', "dict of exactly 'key' and 'values'"),
    ],
    ids=[
        "unknown-key",
        "plural-family-key",
        "non-literal-key",
        "formatted-key",
        "key-missing",
        "key-without-refusal-suffix",
        "non-literal-status",
        "bool-status",
        "missing-gap",
        "extra-gap",
        "gap-spread",
        "count-on-a-plain-key",
        "gap-named-headers",
        "text-unknown-key",
        "text-non-literal-key",
        "text-missing-gap",
        "text-plural-family-key",
        "message-key-as-a-parameter",
        "message-key-as-a-final-name",
        "message-key-as-a-parameter-on-the-words-module",
        "message-called-without-a-subscript",
        "message-bound-to-another-name",
        "message-read-with-get",
        "message-constructor-passed-on",
        "message-gap-spread",
        "message-of-imported",
        "message-of-on-the-words-module",
        "message-imported-relatively",
        "words-module-imported-relatively",
        "message-of-imported-from-the-refusals",
        "message-of-on-the-refusals-module",
        "message-type-called",
        "message-type-called-on-the-words-module",
        "message-type-imported-from-the-refusals",
        "message-imported-from-the-refusals",
        "token-as-a-dict-literal",
    ],
)
def test_a_breach_of_the_contract_is_reported_with_its_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str, problem: str
) -> None:
    code, output = _scan(tmp_path, capsys, source)

    assert code == 1
    assert "route.py:2:" in output
    assert problem in output


@pytest.mark.parametrize("module", ["db/message_column.py", f"{MIGRATIONS}/a1.py"])
def test_the_column_and_the_migrations_may_build_a_token_themselves(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], module: str
) -> None:
    source = 'token = {"key": key, "values": {}}\n'

    code, output = _scan(tmp_path, capsys, source, module=module)

    assert code == 0, output


def test_sqlalchemy_text_is_not_a_catalog_call(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = 'from sqlalchemy import text\nstatement = text("select 1")\n'

    code, output = _scan(tmp_path, capsys, source)

    assert code == 0, output
    assert "calls=0, violations=0" in output


def test_a_catalog_text_call_beside_sqlalchemy_text_is_the_only_one_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = (
        "from sqlalchemy import text\nfrom songmaker_cli import words\n"
        'statement = text("select 1")\nsentence = words.text("en", "plainSentence")\n'
    )

    code, output = _scan(tmp_path, capsys, source)

    assert code == 0, output
    assert "calls=1, violations=0" in output


RAW_IMPORT = "from fastapi import HTTPException\n"


def _unread_counts(output: str) -> dict[str, int]:
    tags = re.findall(r"(\w+)=(\d+)", output.split("unread:")[1])
    return {tag: int(count) for tag, count in tags}


@pytest.mark.parametrize(
    "source",
    [
        RAW_IMPORT + 'raise HTTPException(404, "Gone")  # unread: media\n',
        RAW_IMPORT + 'raise HTTPException(\n    429, "Slow",  # unread: share\n    headers=h,\n)\n',
        "import fastapi\n" + 'raise fastapi.HTTPException(401, "No")  # unread: session\n',
    ],
    ids=["one-line", "multi-line", "attribute"],
)
def test_a_marked_raw_exception_passes_and_is_counted_under_its_tag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    code, output = _scan(tmp_path, capsys, source)

    assert code == 0, output
    assert "violations=0" in output
    assert sum(_unread_counts(output).values()) == 1


def test_the_summary_counts_every_tag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = RAW_IMPORT + "".join(
        f'raise HTTPException(404, "Gone")  # unread: {tag}\n' for tag in checker.UNREAD_TAGS
    )

    code, output = _scan(tmp_path, capsys, source)

    assert code == 0, output
    assert _unread_counts(output) == dict.fromkeys(checker.UNREAD_TAGS, 1)


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        (RAW_IMPORT + 'raise HTTPException(404, "Gone")\n', "answers English only"),
        (RAW_IMPORT + 'raise HTTPException(404)  # unread: whatever\n', "unknown unread tag"),
        (RAW_IMPORT + 'raise HTTPException(404, "Gone")  # unread:\n', "unknown unread tag"),
        (
            RAW_IMPORT + 'raise HTTPException(  # unread: media\n    404  # unread: typo\n)\n',
            "unknown unread tag 'typo'",
        ),
        (
            RAW_IMPORT + 'raise HTTPException(\n    404, "Gone",\n)\n# unread: media\n',
            "answers English only",
        ),
        (RAW_IMPORT + 'x = 1  # unread: media\n' + 'raise HTTPException(404)  # unread: sse\n',
         "marks no raw HTTPException call"),
    ],
    ids=[
        "unmarked", "unknown-tag", "empty-tag", "second-marker-unknown",
        "marker-below-the-call", "orphan-marker",
    ],
)
def test_a_raw_exception_without_a_known_tag_or_a_marker_without_a_call_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str, problem: str
) -> None:
    code, output = _scan(tmp_path, capsys, source)

    assert code == 1
    assert "route.py:2:" in output
    assert problem in output


def test_a_missing_words_module_stops_the_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = checker.main([str(tmp_path / "songmaker_cli")])

    assert code == 2
    assert "words.py does not exist" in capsys.readouterr().err


def test_the_repository_source_passes(capsys: pytest.CaptureFixture[str]) -> None:
    code = checker.main([str(REPOSITORY_SOURCE)])

    assert code == 0, capsys.readouterr().out


def _migration_source(revision: str, down: str | None, *, table: dict | None = None) -> str:
    lines = [f'revision: str = "{revision}"', f"down_revision: str | None = {down!r}"]
    if table is not None:
        lines.append(f"STORED_MESSAGE_KEYS: dict[str, str] = {table!r}")
    return "\n".join(lines) + "\n"


def test_a_message_key_missing_from_the_stored_set_is_reported_with_its_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = _scan(
        tmp_path, capsys, MESSAGE_IMPORT + 'message["takeRefusal.archived"]()\n', stored=()
    )

    assert code == 1
    assert "route.py:2:" in output
    assert "'takeRefusal.archived' is stored by message[...] but not in stored.txt" in output


def test_a_migration_key_missing_from_the_stored_set_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    migrations = {"a1": _migration_source("a1", None, table={"Wait.": "takeRefusal.archived"})}

    code, output = _scan(tmp_path, capsys, "", stored=(), migrations=migrations)

    assert code == 1
    assert "'takeRefusal.archived' is stored by the migration but not in stored.txt" in output


@pytest.mark.parametrize(
    ("migrations", "retiring_revision"),
    [
        pytest.param(
            {
                "a1": _migration_source("a1", None, table={"Wait.": "takeRefusal.archived"}),
                "a2": _migration_source("a2", "a1"),
            },
            "a2",
            id="adjacent",
        ),
        pytest.param(
            {
                "a1": _migration_source("a1", None, table={"Wait.": "takeRefusal.archived"}),
                "a2": _migration_source("a2", "a1"),
                "a3": _migration_source("a3", "a2"),
            },
            "a3",
            id="behind_an_ordinary_migration",
        ),
    ],
)
def test_a_migration_key_a_later_migration_on_the_chain_retires_may_leave_the_stored_set(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], migrations: dict[str, str],
    retiring_revision: str,
) -> None:
    code, output = _scan(
        tmp_path, capsys, "", stored=(), migrations=migrations,
        retired={"takeRefusal.archived": retiring_revision},
    )

    assert code == 0, output


def test_a_migration_key_retired_only_by_an_earlier_migration_is_still_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    migrations = {
        "a1": _migration_source("a1", None),
        "a2": _migration_source("a2", "a1", table={"Wait.": "takeRefusal.archived"}),
    }

    code, output = _scan(
        tmp_path, capsys, "", stored=(), migrations=migrations,
        retired={"takeRefusal.archived": "a1"},
    )

    assert code == 1
    assert "'takeRefusal.archived' is stored by the migration" in output


def test_a_writer_key_a_migration_retires_is_still_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    migrations = {"a1": _migration_source("a1", None)}

    code, output = _scan(
        tmp_path, capsys, MESSAGE_IMPORT + 'message["takeRefusal.archived"]()\n',
        stored=(), migrations=migrations, retired={"takeRefusal.archived": "a1"},
    )

    assert code == 1
    assert "'takeRefusal.archived' is stored by message[...]" in output


@pytest.mark.parametrize(
    ("key", "problem"),
    [
        ("ghostWait.never", "is not a plain entry of words.py"),
        ("plainSentence", "does not match <resource>(Failure|Wait|Refusal).<reason>"),
        ("songCount", "is not a plain entry of words.py"),
    ],
    ids=["unknown-key", "key-of-another-form", "plural-family"],
)
def test_a_key_of_the_stored_set_must_be_a_plain_entry_of_the_stored_form(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], key: str, problem: str
) -> None:
    code, output = _scan(tmp_path, capsys, "", stored=(key,))

    assert code == 1
    assert f"{key!r} {problem}" in output


def _git(directory: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         *arguments],
        cwd=directory, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _commit_stored_keys(directory: Path, *keys: str) -> str:
    if not (directory / ".git").exists():
        _git(directory, "init", "-q")
    (directory / "stored.txt").write_text("".join(f"{key}\n" for key in keys), encoding="utf-8")
    _git(directory, "add", "-A")
    _git(directory, "commit", "-q", "--allow-empty", "-m", "base")
    return _git(directory, "rev-parse", "HEAD")


def _scan_against(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], base_sha: str,
    *, stored: tuple[str, ...], retiring: tuple[str, ...] | None = None,
    retired: dict[str, str] | None = None,
) -> tuple[int, str]:
    migrations = None
    if retiring is not None:
        migrations = {"a2": _migration_source("a2", "a1")}
        retired = {key: "a2" for key in retiring}
        versions = tmp_path / "songmaker_cli" / MIGRATIONS
        versions.mkdir(parents=True)
        (versions / "a2.py").write_text(migrations["a2"], encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-q", "-m", "the pull request adds a migration")
    return _scan(
        tmp_path, capsys, "", stored=stored, migrations=migrations, retired=retired,
        extra_arguments=("--base-sha", base_sha),
    )


def test_a_key_dropped_from_the_set_since_the_base_is_reported_without_a_retiring_migration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _commit_stored_keys(tmp_path, *STORED_KEYS)

    code, output = _scan_against(tmp_path, capsys, base, stored=STORED_KEYS[:1])

    assert code == 1
    assert f"{STORED_KEYS[1]!r} left the set since" in output


def test_a_key_dropped_from_the_set_passes_when_a_migration_the_diff_adds_retires_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _commit_stored_keys(tmp_path, *STORED_KEYS)

    code, output = _scan_against(
        tmp_path, capsys, base, stored=STORED_KEYS[:1], retiring=STORED_KEYS[1:]
    )

    assert code == 0, output


def test_a_key_dropped_by_a_migration_the_base_already_had_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    versions = tmp_path / "songmaker_cli" / MIGRATIONS
    versions.mkdir(parents=True)
    (versions / "a2.py").write_text(
        _migration_source("a2", "a1"), encoding="utf-8"
    )
    (tmp_path / "songmaker_cli" / "words.py").write_text(WORDS_MODULE, encoding="utf-8")
    base = _commit_stored_keys(tmp_path, *STORED_KEYS)

    code, output = _scan_against(
        tmp_path, capsys, base, stored=STORED_KEYS[:1], retired={STORED_KEYS[1]: "a2"}
    )

    assert code == 1
    assert f"{STORED_KEYS[1]!r} left the set since" in output


def test_a_base_without_a_stored_set_drops_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")

    code, output = _scan_against(tmp_path, capsys, base, stored=STORED_KEYS)

    assert code == 0, output


def test_an_unresolvable_base_commit_is_red(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit_stored_keys(tmp_path, *STORED_KEYS)

    code, output = _scan_against(tmp_path, capsys, "0" * 40, stored=STORED_KEYS)

    assert code == 1
    assert "cannot be resolved" in output


def test_without_a_base_commit_only_the_local_rules_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = _scan(tmp_path, capsys, "", stored=STORED_KEYS)

    assert code == 0, output


@pytest.mark.parametrize("not_a_commit_id", ["HEAD", "HEAD~0", "abc123"])
def test_a_base_that_is_no_full_commit_id_is_red(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], not_a_commit_id: str
) -> None:
    _commit_stored_keys(tmp_path, *STORED_KEYS)

    code, output = _scan_against(tmp_path, capsys, not_a_commit_id, stored=STORED_KEYS)

    assert code == 1
    assert "cannot be resolved" in output


@pytest.mark.parametrize(
    ("retired_text", "problem"),
    [
        ("takeRefusal.archived\n", "expected '<revision> <key>'"),
        ("a1 takeRefusal.archived extra\n", "expected '<revision> <key>'"),
        ("a1  takeRefusal.archived\n", "expected '<revision> <key>'"),
        ("a1 takeRefusal.archived\na1 takeRefusal.archived\n", "is listed twice"),
    ],
    ids=["missing-revision", "extra-field", "double-space", "duplicate-key"],
)
def test_a_malformed_line_of_the_retired_keys_file_stops_the_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], retired_text: str, problem: str
) -> None:
    code, output = _scan(tmp_path, capsys, "", stored=(), retired_text=retired_text)

    assert code == 2
    assert problem in output


def test_a_retired_key_naming_a_revision_no_migration_has_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = _scan(
        tmp_path, capsys, "", migrations={"a1": _migration_source("a1", None)},
        retired={"takeRefusal.archived": "ghost"},
    )

    assert code == 1
    assert "'takeRefusal.archived' names revision 'ghost', which no migration has" in output
