"""A queue stream takes its tracks from the bucket or the claim."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from support.held_takes import (
    CLAIM,
    CLAIM_BYTES,
    MEASURED_SECONDS,
    PROBED_SECONDS,
    STORE,
    STORE_BYTES,
    TakeHeld,
)
from support.queue_stream_audio import shared_playlist_stream

from songmaker_cli import queue_streams
from songmaker_cli.queue_streams import write_concat_file

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("fake_queue_stream_build")]


@dataclass
class ConcatInputs:
    """What ffmpeg's concat is handed: each input's bytes in order, and where the inputs lay."""

    contents: list[bytes]
    paths: list[Path]


@pytest.fixture
def concat_inputs(monkeypatch: pytest.MonkeyPatch) -> ConcatInputs:
    seen = ConcatInputs([], [])

    def recording_concat_file(concat_path: Path, audio_paths: list[Path]) -> None:
        seen.paths.extend(audio_paths)
        seen.contents.extend(path.read_bytes() for path in audio_paths)
        write_concat_file(concat_path, audio_paths)

    def concat(_concat_path: Path, output_path: Path) -> None:
        output_path.write_bytes(b"\xff\xfb\x90\x00" * 100)

    monkeypatch.setattr(queue_streams, "write_concat_file", recording_concat_file)
    monkeypatch.setattr(queue_streams, "run_ffmpeg_concat", concat)
    return seen


@pytest.mark.parametrize(
    ("holders", "expected_inputs", "expected_seconds"),
    [
        pytest.param(
            [STORE, STORE], [STORE_BYTES, STORE_BYTES], 2 * MEASURED_SECONDS, id="store-only",
        ),
        pytest.param(
            [CLAIM, CLAIM], [CLAIM_BYTES, CLAIM_BYTES], 2 * PROBED_SECONDS, id="claim-only",
        ),
        pytest.param(
            [CLAIM, STORE],
            [CLAIM_BYTES, STORE_BYTES],
            PROBED_SECONDS + MEASURED_SECONDS,
            id="mixed",
        ),
    ],
)
def test_a_stream_is_built_from_the_takes_wherever_they_are_held(
    held_library,
    concat_inputs: ConcatInputs,
    holders: list[str],
    expected_inputs: list[bytes],
    expected_seconds: float,
) -> None:
    takes = [TakeHeld(f"g{number}", holder) for number, holder in enumerate(holders)]

    response = shared_playlist_stream(held_library(*takes), [take.take_id for take in takes])

    assert response.status_code == 200
    assert response.json()["total_duration"] == expected_seconds
    assert concat_inputs.contents == expected_inputs


def test_a_take_fetched_from_the_bucket_leaves_no_file_behind(
    held_library, concat_inputs: ConcatInputs,
) -> None:
    shared_playlist_stream(held_library(TakeHeld("g0", STORE)), ["g0"])

    assert concat_inputs.paths != []
    assert [path for path in concat_inputs.paths if path.exists()] == []
