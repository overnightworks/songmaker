"""The checkpoint restore script asks the stock Hub client for pinned repositories.

A stub stands in for the client, so no test reaches the Hub. Like the client, its download leaves
the listing of the commit's files behind, unless that listing failed, and beside each file it
confirmed a record naming the commit. A file it keeps without the Hub's answer gets none.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from support.repository_root import REPOSITORY_ROOT

SCRIPT = REPOSITORY_ROOT / "scripts" / "download_models.sh"
MAIN_REPOSITORY = "ACE-Music/Ace-Step1.5"


@dataclass(frozen=True)
class Restore:
    """A copy of the script in a tree of its own, with a stand-in for the Hub client.

    The stand-in records its calls and leaves on disk what the client would leave.
    """

    script: Path
    call_log: Path
    target: Path

    def run(self, *arguments: str, failing: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.script), *arguments],
            env={**os.environ, "CALL_LOG": str(self.call_log), "FAILING": failing},
            capture_output=True,
            text=True,
        )

    def calls(self, command: str) -> list[list[str]]:
        if not self.call_log.exists():
            return []
        lines = self.call_log.read_text().splitlines()
        return [line.split()[len(command.split()) :] for line in lines if line.startswith(command)]


@pytest.fixture
def restore(tmp_path: Path) -> Restore:
    script = tmp_path / "scripts" / SCRIPT.name
    script.parent.mkdir()
    shutil.copy(SCRIPT, script)
    client = tmp_path / ".venv" / "bin" / "hf"
    client.parent.mkdir(parents=True)
    client.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$CALL_LOG"\n'
        'case "$*" in *"$FAILING"*) [ -z "$FAILING" ] || exit 1 ;; esac\n'
        # download <repository> --revision <commit> --local-dir <directory> ...
        'if [ "$1" != download ] || [ "$FAILING" = "tree listing" ]; then exit 0; fi\n'
        'records="$6/.cache/huggingface"\n'
        'mkdir -p "$records/trees" "$records/download"\n'
        """echo '{"files": {"config.json": {}, "modeling.py": {}}}' > "$records/trees/$4.json"\n"""
        'echo weights > "$6/config.json"\n'
        "commit=$4 written=$(date +%s)\n"
        'case "$FAILING" in\n'
        '    "no record") exit 0 ;;\n'
        '    "older record") commit=0000000000000000000000000000000000000000 ;;\n'
        '    "changed after its record") written=0 ;;\n'
        "esac\n"
        """printf '%s\\netag\\n%s\\n' "$commit" "$written" """
        '> "$records/download/config.json.metadata"\n'
    )
    client.chmod(0o755)
    (client.parent / "python").symlink_to(sys.executable)
    return Restore(script, tmp_path / "calls", tmp_path / "checkpoints")


def _option(call: list[str], name: str) -> str:
    return call[call.index(name) + 1]


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param((), id="no argument"),
        pytest.param(("--help",), id="an option instead of a directory"),
    ],
)
def test_without_a_directory_the_script_says_how_it_is_called(
    restore: Restore, arguments: tuple[str, ...]
) -> None:
    completed = restore.run(*arguments)

    assert completed.returncode != 0
    assert "usage:" in completed.stderr
    assert restore.calls("download") == []


@pytest.fixture
def downloads(restore: Restore) -> list[list[str]]:
    completed = restore.run(str(restore.target))
    assert completed.returncode == 0, completed.stderr
    return restore.calls("download")


def test_all_six_repositories_are_fetched_at_a_pinned_commit(downloads: list[list[str]]) -> None:
    assert len({call[0] for call in downloads}) == len(downloads) == 6
    for call in downloads:
        assert re.fullmatch("[0-9a-f]{40}", _option(call, "--revision"))


def test_the_main_repository_fills_the_directory_and_each_other_one_a_directory_of_its_name(
    restore: Restore, downloads: list[list[str]]
) -> None:
    for call in downloads:
        directory = "" if call[0] == MAIN_REPOSITORY else call[0].split("/")[1]
        assert Path(_option(call, "--local-dir")).resolve() == restore.target / directory


def test_the_python_files_the_worker_writes_are_not_fetched(downloads: list[list[str]]) -> None:
    for call in downloads:
        assert _option(call, "--exclude") == "*.py"


@pytest.mark.parametrize(
    "failing",
    [
        pytest.param("models info", id="the hub does not answer for the commit"),
        pytest.param("download", id="a download fails"),
        pytest.param("tree listing", id="a listing fails but the download succeeds"),
        pytest.param("no record", id="a kept file has no record"),
        pytest.param("older record", id="a kept file's record names another commit"),
        pytest.param("changed after its record", id="a kept file changed after its record"),
    ],
)
def test_a_failed_repository_ends_non_zero(restore: Restore, failing: str) -> None:
    completed = restore.run(str(restore.target), failing=failing)

    assert completed.returncode != 0


def test_every_repository_is_looked_up_on_the_hub_at_the_commit_it_is_fetched_at(
    restore: Restore,
) -> None:
    restore.run(str(restore.target))

    looked_up = [(call[0], _option(call, "--revision")) for call in restore.calls("models info")]
    fetched = [(call[0], _option(call, "--revision")) for call in restore.calls("download")]
    assert looked_up == fetched
