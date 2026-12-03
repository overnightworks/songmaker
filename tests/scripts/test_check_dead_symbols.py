"""Behavior of the production-reference gate."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest

CHECKER = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_dead_symbols.py"))


@pytest.fixture
def run_gate(tmp_path, capsys):
    source = tmp_path / "src"
    source.mkdir()
    allow = tmp_path / "dead-symbols.allow"

    def run(files, exemptions="", test_files=None):
        for root, tree in ((source, files), (tmp_path / "tests", test_files or {})):
            for relative, text in tree.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        allow.write_text(exemptions)
        status = CHECKER["run"](source, allow, tmp_path / "tests" / "support")
        return status, capsys.readouterr().out

    return run


@pytest.mark.parametrize(
    "definition, same_file_use",
    [
        ("def orphan(): pass", "orphan()"),
        ("async def orphan(): pass", "callback = orphan"),
        ("class orphan: pass", "instance = orphan()"),
        ("ORPHAN = 1", "value = ORPHAN"),
        ("ORPHAN: int = 1", "value = ORPHAN"),
    ],
)
@pytest.mark.parametrize("used_locally", [True, False])
def test_same_file_use_keeps_alive_but_test_only_use_does_not(
    run_gate, definition, same_file_use, used_locally
):
    status, output = run_gate(
        {
            "owner.py": f"{definition}\n{same_file_use if used_locally else ''}\n",
            "tests/consumer.py": "from owner import orphan, ORPHAN\n",
            "test_owner.py": "from owner import orphan, ORPHAN\n",
        }
    )
    assert status == (0 if used_locally else 1)
    assert ("owner.py:" in output) is not used_locally


@pytest.mark.parametrize(
    "user, is_alive",
    [
        ("from support.owner import helper\nhelper()", True),
        ("def test_it(helper): pass", True),
        ("# helper", False),
    ],
    ids=["imported", "named-as-fixture-parameter", "only-mentioned-in-a-comment"],
)
def test_a_test_support_symbol_lives_only_while_a_test_uses_it(run_gate, user, is_alive):
    status, output = run_gate(
        {"owner.py": "value = 1\n"},
        test_files={"support/owner.py": "def helper(): pass", "test_user.py": user},
    )
    assert status == (0 if is_alive else 1)
    assert ("tests/support/owner.py:helper" in output) is not is_alive


@pytest.mark.parametrize(
    "consumer",
    [
        "from owner import alive as alias\nalias()",
        "import owner\nowner.alive()",
        "callback = alive",
        "annotation: 'alive'",
        "getattr(owner, 'alive')",
    ],
)
def test_external_production_reference_keeps_symbol_alive(run_gate, consumer):
    assert run_gate({"owner.py": "def alive(): pass", "consumer.py": consumer})[0] == 0


def test_a_definition_or_comment_in_another_file_is_not_a_reference(run_gate):
    status, output = run_gate(
        {
            "one.py": "def unused(): pass",
            "two.py": "def unused(): pass\n# unused",
        }
    )
    assert status == 1
    assert "one.py:unused" in output
    assert "two.py:unused" in output


def test_a_parameter_name_in_another_production_file_is_not_a_reference(run_gate):
    status, output = run_gate(
        {"owner.py": "def session_for(): pass", "other.py": "def user(session_for): pass"}
    )
    assert status == 1
    assert "owner.py:session_for" in output


def test_allow_entry_is_exact_and_requires_a_reason(run_gate):
    status, output = run_gate(
        {"routes.py": "@router.get('/')\ndef endpoint(): pass", "other.py": "def endpoint(): pass"},
        "routes.py:endpoint # FastAPI route dispatcher\n",
    )
    assert status == 1
    assert "other.py:endpoint" in output
    assert "Unreferenced symbol: routes.py:endpoint" not in output


@pytest.mark.parametrize("allow", ["owner.py:unused", "owner.py:unused # ", "*:unused # wildcard"])
def test_unjustified_or_nonmatching_exemption_does_not_pass(run_gate, allow):
    assert run_gate({"owner.py": "def unused(): pass"}, allow)[0] == 1


def test_class_methods_and_nested_functions_are_outside_the_module_rule(run_gate):
    assert (
        run_gate(
            {
                "owner.py": "class Live:\n def method(self):\n  def local(): pass\n",
                "consumer.py": "from owner import Live\nLive()",
            }
        )[0]
        == 0
    )


@pytest.mark.parametrize("files", [{}, {"bad.py": "def broken("}])
def test_empty_or_invalid_source_tree_fails(run_gate, files):
    assert run_gate(files)[0] == 1


def test_duplicate_allow_entries_fail(run_gate):
    status, output = run_gate(
        {"owner.py": "def callback(): pass"},
        "owner.py:callback # protocol\nowner.py:callback # duplicate\n",
    )
    assert status == 1
    assert "expected unique path:name # reason" in output


@pytest.mark.parametrize("use", ['"unused"', "text = 'unused'", "getattr(owner, 'unused')"])
def test_same_file_strings_and_docstrings_do_not_keep_a_symbol_alive(run_gate, use):
    status, output = run_gate({"owner.py": f"{use}\ndef unused(): pass\n"})
    assert status == 1
    assert "owner.py:unused" in output


def test_same_file_attribute_reference_keeps_a_symbol_alive(run_gate):
    assert run_gate({"owner.py": "def alive(): pass\nowner.alive()\n"})[0] == 0


@pytest.mark.parametrize(
    "re_export",
    [
        "from songmaker_cli.db.queries.auth import list_audit_log as list_audit_log",
        "from songmaker_cli.db.queries.auth import list_audit_log",
        "from .auth import list_audit_log as list_audit_log",
    ],
)
def test_a_re_export_used_only_by_tests_does_not_keep_a_symbol_alive(run_gate, re_export):
    status, output = run_gate(
        {
            "songmaker_cli/db/queries/auth.py": "def list_audit_log(session): pass\n",
            "songmaker_cli/db/queries/__init__.py": f"{re_export}\n",
            "tests/test_admin_api.py": "from songmaker_cli.db.queries import list_audit_log\n",
        }
    )
    assert status == 1
    assert "songmaker_cli/db/queries/auth.py:list_audit_log" in output


def test_a_re_export_used_by_production_code_keeps_the_symbol_alive(run_gate):
    assert (
        run_gate(
            {
                "queries/auth.py": "def create_user(session): pass\n",
                "queries/__init__.py": "from queries.auth import create_user as create_user\n",
                "admin_api.py": "from queries import create_user\ncreate_user(None)\n",
            }
        )[0]
        == 0
    )


@pytest.mark.parametrize(
    "entry",
    ["used.py:used", "nowhere.py:nowhere"],
    ids=["symbol with a production reference", "symbol that does not exist"],
)
def test_allow_entry_that_suppresses_nothing_fails_and_is_named(run_gate, entry):
    status, output = run_gate(
        {"used.py": "def used(): pass", "caller.py": "from used import used\nused()\n"},
        f"{entry} # no longer needed\n",
    )
    assert status == 1
    assert f"Allow entry suppresses nothing: {entry}" in output


def test_gate_takes_no_path_from_the_command_line(monkeypatch):
    monkeypatch.setattr("sys.argv", ["gate", "--source", "/etc", "--allow", "/etc/passwd"])
    with pytest.raises(SystemExit) as exit_info:
        CHECKER["main"]()
    assert exit_info.value.code == 2


@pytest.mark.parametrize(
    "name, is_alive", [("test_probe", True), ("probe_helper", False)], ids=["pytest-test", "helper"]
)
def test_a_test_function_in_test_support_is_a_pytest_entry_point(run_gate, name, is_alive):
    status, output = run_gate(
        {"owner.py": "value = 1\n"}, test_files={"support/owner.py": f"def {name}(): pass"}
    )
    assert status == (0 if is_alive else 1)
    assert (f"tests/support/owner.py:{name}" in output) is not is_alive
