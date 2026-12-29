"""Tests for ``scripts/check_no_silent_fallbacks.py``."""

from __future__ import annotations

import re
from pathlib import Path

import check_no_silent_fallbacks as checker
import pytest

LINE_REGEX_RULES = (
    "env-read-outside-settings",
    "next-iter-fallback",
    "dict-get-domain-fallback",
    "optional-on-default-utcnow-column",
)


def _seed(tmp_path: Path, files: dict[str, str]) -> Path:
    src = tmp_path / "src"
    for rel, content in files.items():
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return src


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *args: str) -> int:
    monkeypatch.chdir(tmp_path)
    return checker.main(list(args) if args else ["src/"])


def _checked_site_count(output: str, rule_name: str) -> int:
    match = re.search(rf"{re.escape(rule_name)}=(\d+)", output)
    assert match is not None, output
    return int(match.group(1))


def test_clean_codebase_returns_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path, {"foo/bar.py": "x = 1\n"})
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert "No silent-fallback smells" in out
    assert f"{checker.CHECKED_LABEL}:" in out


@pytest.mark.parametrize(("statement", "is_read"), [
    ("value = os.environ.get('FOO')", True),
    ("value = os.environ.pop('FOO', None)", True),
    ("value = os.environ.setdefault('FOO', 'fallback')", True),
    ("value = os.getenv('FOO')", True),
    ("value = os.environ['FOO']", True),
    ("if os.environ['FOO'] == 'on':", True),
    ("os.environ['FOO'] = 'value'", False),
    ("del os.environ['FOO']", False),
    ("del  os.environ['FOO']", False),
    ("del\tos.environ['FOO']", False),
    ("os.environ['PATH'] += ':/opt/bin'", False),
    ("child_env = os.environ.copy()", False),
])
def test_only_reads_of_the_environment_are_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], statement: str, is_read: bool,
) -> None:
    """Reading configuration belongs in Settings; changing process state
    does not, so writes and deletes pass."""
    _seed(tmp_path, {"songmaker_cli/foo.py": f"import os\n{statement}\n"})
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == (1 if is_read else 0)
    if is_read:
        assert "env-read-outside-settings" in out
        assert "songmaker_cli/foo.py:2" in out


@pytest.mark.parametrize("rel_path", [
    "songmaker_cli/settings.py",
    "songmaker_acestep_worker/settings.py",
    "songmaker_cli/db/migrations/env.py",
    "songmaker_cli/env_override.py",
])
def test_env_owning_roles_may_read_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rel_path: str,
) -> None:
    _seed(tmp_path, {rel_path: "import os\nos.environ.get('X')\n"})
    assert _run(monkeypatch, tmp_path) == 0


def test_a_settings_named_api_model_is_not_an_env_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path, {
        "songmaker_cli/api_models/settings.py": "import os\nos.environ.get('X')\n",
    })
    rc = _run(monkeypatch, tmp_path)
    assert rc == 1
    assert "env-read-outside-settings" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("rel_path", "line"),
    [
        ("songmaker_cli/api_models/songs.py", "    expires_at: str | None = None"),
        ("songmaker_cli/api_models/settings.py", "    updated_at: str | None = None"),
        (
            "songmaker_acestep_worker/task_store.py",
            "def complete(self, r: dict[str, Any]) -> None: ...",
        ),
        ("songmaker_cli/claude/provider.py", "x = os.getenv('FOO')"),
    ],
)
def test_no_file_or_line_buys_an_exemption(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], rel_path: str, line: str,
) -> None:
    """Every path that used to sit in the allowlist is now judged like
    any other file — the only way out is fixing the code."""
    _seed(tmp_path, {rel_path: "\n" * 200 + line + "\n"})
    rc = _run(monkeypatch, tmp_path)
    assert rc == 1
    assert rel_path in capsys.readouterr().out


def test_next_iter_caught(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path, {"songmaker_cli/m.py": "d = {'a': 1}\nfirst = next(iter(d))\n"})
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 1
    assert "next-iter-fallback" in out


def test_dict_get_domain_fallback_caught(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path, {
        "songmaker_cli/m.py": "x = generation_params.get('bpm', 120)\n",
    })
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 1
    assert "dict-get-domain-fallback" in out


@pytest.mark.parametrize("signature", [
    "def f(x: dict[str, Any]) -> None: ...",
    "def f(x: dict[str, Any], /) -> None: ...",
    "def f(*, x: dict[str, Any]) -> None: ...",
    "def f(*x: dict[str, Any]) -> None: ...",
    "def f(**x: dict[str, Any]) -> None: ...",
    "def f(x: Dict[str, Any]) -> None: ...",
    "async def f(x: dict[str, Any]) -> None: ...",
])
def test_dict_any_in_signature_caught(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], signature: str,
) -> None:
    _seed(tmp_path, {
        "songmaker_cli/m.py": f"from typing import Any\n{signature}\n",
    })
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 1
    assert checker.DICT_ANY_IN_SIGNATURE in out


def test_cowriter_tool_dispatch_module_is_exempt_from_dict_any_in_signature(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """execute_cowriter_tool dispatches raw tool-call JSON across ten
    handlers whose only shared shape is each tool's own JSON Schema —
    collapsing that into named argument models is a tracked follow-up,
    not owed by this rule."""
    _seed(tmp_path, {
        "songmaker_cli/cowriter/tools.py": (
            "from typing import Any\n"
            "def execute_cowriter_tool(x: dict[str, Any]) -> None: ...\n"
        ),
    })
    assert _run(monkeypatch, tmp_path) == 0


def test_multiline_dict_any_parameter_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path, {
        "songmaker_cli/m.py": (
            "from typing import Any\n"
            "def f(\n"
            "    x: dict[str, Any],\n"
            ") -> None: ...\n"
        ),
    })
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 1
    assert checker.DICT_ANY_IN_SIGNATURE in out
    assert "songmaker_cli/m.py:3" in out


def test_dict_any_outside_a_parameter_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path, {
        "songmaker_cli/m.py": (
            "from typing import Any\n"
            "class C:\n"
            "    config: dict[str, Any]\n"
            "def f(\n"
            "    x: dict[str, str],\n"
            ") -> dict[str, Any]:\n"
            "    nested: list[dict[str, Any]] = []\n"
            "    return {}\n"
        ),
    })
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert f"[{checker.DICT_ANY_IN_SIGNATURE}]" not in out
    assert f"{checker.CHECKED_LABEL}:" in out


def test_getattr_literal_default_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path, {
        "songmaker_cli/m.py": 'value = getattr(obj, "status", "ok")\n',
    })
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 1
    assert checker.GETATTR_LITERAL_DEFAULT in out
    assert "songmaker_cli/m.py:1" in out


@pytest.mark.parametrize(
    ("default", "literal_type", "keyword"),
    [
        ("()", "tuple", ""),
        ("(1,)", "tuple", "default="),
        ("[]", "list", ""),
        ("[1]", "list", "default="),
        ("{}", "dict", ""),
        ("{'key': 'value'}", "dict", "default="),
        ("{1}", "set", ""),
        ("{1, 2}", "set", "default="),
        ("dict()", None, ""),
        ("set()", None, ""),
        ("frozenset()", None, "default="),
    ],
)
def test_getattr_container_literal_defaults_are_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], default: str,
    literal_type: str | None, keyword: str,
) -> None:
    _seed(tmp_path, {
        "songmaker_cli/m.py": (
            f'value = getattr(obj, "status", {keyword}{default})\n'
        ),
    })
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    if literal_type is None:
        assert rc == 0
        assert f"[{checker.GETATTR_LITERAL_DEFAULT}]" not in out
    else:
        assert rc == 1
        assert checker.GETATTR_LITERAL_DEFAULT in out
        assert f"{literal_type} literal" in out
        assert "songmaker_cli/m.py:1" in out


def test_getattr_signed_numeric_literal_default_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """getattr(obj, "retries", -1) is a UnaryOp(USub, Constant) in the AST,
    not a bare Constant — must still be recognized as a literal default."""
    _seed(tmp_path, {
        "songmaker_cli/m.py": 'value = getattr(obj, "retries", -1)\n',
    })
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 1
    assert checker.GETATTR_LITERAL_DEFAULT in out
    assert "songmaker_cli/m.py:1" in out


@pytest.mark.parametrize("source", [
    'value = getattr(obj, "status")\n',
    'value = getattr(obj, "status", None)\n',
    'DEFAULT = "ok"\nvalue = getattr(obj, "status", DEFAULT)\n',
    'DEFAULT = 1\nvalue = getattr(obj, "retries", -DEFAULT)\n',
])
def test_getattr_without_a_literal_default_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], source: str,
) -> None:
    _seed(tmp_path, {"songmaker_cli/m.py": source})
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert f"[{checker.GETATTR_LITERAL_DEFAULT}]" not in out


def test_optional_timestamp_caught(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path, {
        "songmaker_cli/m.py": "class R:\n    created_at: str | None = None\n",
    })
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 1
    assert "optional-on-default-utcnow-column" in out


def _route(body: str, path: str = "/songs/{song_id}/x", parameters: str = "song_id: str") -> str:
    return f'@router.get("{path}")\ndef handler({parameters}):\n    {body}\n'


@pytest.mark.parametrize(("rule", "rel_path", "source", "line"), [
    pytest.param(
        "commit-in-queries", "songmaker_cli/db/queries/songs.py",
        "def save(session):\n    session.commit()\n", 2,
        id="a-query-function-commits",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/song_api.py",
        "def share(song):\n    song.is_shared = True\n", 2,
        id="assignment",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/song_api.py",
        "song.share_slug += 'x'\n", 1,
        id="augmented-assignment",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/song_api.py",
        "song.is_shared: bool = True\n", 1,
        id="annotated-assignment",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/song_api.py",
        "song.share_slug, other = slug, 1\n", 1,
        id="unpacking-assignment",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/db/queries/songs.py",
        "setattr(song, 'share_slug', slug)\n", 1,
        id="setattr-by-name",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/song_api.py",
        "statement = update(Song).values(\n    is_shared=False,\n)\n", 2,
        id="values-keyword",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/song_api.py",
        "query.update({Song.share_slug: None})\n", 1,
        id="update-column-key",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/song_api.py",
        "statement.values(**{'is_shared': True})\n", 1,
        id="values-string-key",
    ),
    pytest.param(
        "share-field-write", "songmaker_cli/song_api.py",
        "statement.values([{'is_shared': True}])\n", 1,
        id="values-row-list",
    ),
    pytest.param(
        "route-without-access-proof", "songmaker_cli/song_api.py",
        _route("return get_song(session, song_id)"), 1,
        id="query-by-id-without-a-proof",
    ),
    pytest.param(
        "route-without-access-proof", "songmaker_cli/song_api.py",
        "def _load(song_id):\n    return check_song_access(song_id)\n"
        + _route("return get_song(session, song_id)"), 3,
        id="a-proof-in-a-function-the-handler-does-not-reference",
    ),
    pytest.param(
        "route-without-access-proof", "songmaker_cli/song_api.py",
        "def delete_song(song_id):\n    return check_song_access(song_id)\n"
        + _route("return store.delete_song(song_id)"), 3,
        id="a-method-named-like-a-module-function-with-a-proof",
    ),
    pytest.param(
        "route-without-access-proof", "songmaker_cli/song_api.py",
        _route("return slug", path="/songs/{slug}", parameters="slug: str"), 1,
        id="a-slug-outside-shared",
    ),
    pytest.param(
        "route-without-access-proof", "songmaker_cli/song_api.py",
        _route("return song_id", path="/shared/songs/{song_id}"), 1,
        id="shared-without-a-slug",
    ),
    pytest.param(
        "route-without-access-proof", "songmaker_cli/song_api.py",
        '@router.delete(path="/songs/{song_id}")\nasync def handler(song_id: str):\n'
        "    return song_id\n", 1,
        id="path-given-as-keyword",
    ),
])
def test_a_planted_breach_is_reported_with_its_rule_and_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rule: str, rel_path: str, source: str, line: int,
) -> None:
    _seed(tmp_path, {rel_path: source})
    rc = _run(monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert rc == 1
    assert f"[{rule}]" in out
    assert f"src/{rel_path}:{line}:" in out


@pytest.mark.parametrize(("rel_path", "source"), [
    pytest.param(
        "songmaker_cli/api_helpers.py", "session.commit()\n",
        id="commit-outside-the-query-layer",
    ),
    pytest.param(
        "songmaker_cli/db/queries/songs.py", "session.flush()\n",
        id="flush-in-a-query",
    ),
    pytest.param(
        "songmaker_cli/db/queries/sharing.py",
        "song.is_shared = True\nsong.share_slug = slug\n",
        id="the-sharing-owner-writes",
    ),
    pytest.param(
        "songmaker_cli/db/migrations/versions/a1.py",
        "statement.values(is_shared=False)\n",
        id="a-migration-writes",
    ),
    pytest.param(
        "songmaker_cli/song_api.py",
        "response = SongResponse(is_shared=song.is_shared)\n"
        "query.filter_by(share_slug=slug)\nif song.is_shared:\n    pass\n",
        id="response-model-filter-and-read",
    ),
    pytest.param(
        "songmaker_cli/song_api.py",
        "def _inner(song_id):\n    return check_song_access(song_id)\n"
        "def _outer(song_id):\n    return _inner(song_id)\n"
        + _route("return _outer(song_id)"),
        id="proof-two-module-calls-deep",
    ),
    pytest.param(
        "songmaker_cli/song_api.py",
        "def _load(song_id):\n    return keep_reference(song_id)\n"
        + _route("return run_in_thread(_load, song_id)"),
        id="helper-passed-as-an-argument",
    ),
    pytest.param(
        "songmaker_cli/song_api.py",
        _route(
            "return song_id",
            parameters="song_id: str, user=Depends(require_admin)",
        ),
        id="require-admin-default",
    ),
    pytest.param(
        "songmaker_cli/song_api.py",
        '@router.get("/songs/{song_id}", dependencies=[Depends(require_admin)])\n'
        "def handler(song_id: str):\n    return song_id\n",
        id="require-admin-on-the-decorator",
    ),
    pytest.param(
        "songmaker_cli/song_api.py",
        _route("return queries.get_preset(session, song_id, user.id)"),
        id="owner-keyed-query-as-attribute",
    ),
    pytest.param(
        "songmaker_cli/sharing_api.py",
        _route("return slug", path="/shared/songs/{slug}", parameters="slug: str"),
        id="public-share-slug",
    ),
    pytest.param(
        "songmaker_cli/song_api.py",
        _route("return list_songs()", path="/songs", parameters=""),
        id="route-without-a-path-parameter",
    ),
])
def test_a_permitted_form_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rel_path: str, source: str,
) -> None:
    _seed(tmp_path, {rel_path: source})
    assert _run(monkeypatch, tmp_path) == 0


def test_real_codebase_passes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The real src/ tree must be clean under every rule — exit 0, not just
    a quiet stdout. A future real violation must fail this test, not only
    print louder; checked-site counts must be non-zero per rule too, so a
    rule that silently stopped running would fail it as well."""
    project_root = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(project_root)
    rc = checker.main(["src/"])
    out = capsys.readouterr().out
    assert rc == 0
    for name in LINE_REGEX_RULES:
        assert f"[{name}]" not in out
    assert f"{checker.CHECKED_LABEL}:" in out
    for rule in checker.RULES:
        assert _checked_site_count(out, rule.name) > 0


def test_missing_root_returns_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    assert checker.main(["nonexistent/"]) == 2
