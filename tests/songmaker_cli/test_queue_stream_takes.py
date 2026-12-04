"""A queue stream and the library pool take their tracks from the bucket or the claim."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from support.library_rows import a_song, a_take, a_version, an_album
from support.object_store import (
    an_object_store,
    an_unreachable_object_store,
    isolate_stored_file_keys,
)
from support.queue_stream_audio import shared_playlist_stream, stub_audio_build
from support.web_app import make_test_app, refusal_body, seed_session

from songmaker_cli import queue_streams
from songmaker_cli.db.models import User
from songmaker_cli.object_store import ObjectStore
from songmaker_cli.queue_streams import write_concat_file
from songmaker_cli.stored_files import stored_file_key

OWNER_ID = "user-a"
MEASURED_SECONDS = 12.5
PROBED_SECONDS = 10.0
STORE = "store"
CLAIM = "claim"
STORE_BYTES = b"bucket-audio"
CLAIM_BYTES = b"claim-audio"


@dataclass(frozen=True)
class TakeHeld:
    """One take of the library: where its file is and whether its row has a duration."""

    take_id: str
    holder: str | None
    duration: float | None = MEASURED_SECONDS
    mp3_path: str | None = None

    @property
    def stored_path(self) -> str:
        return self.mp3_path if self.mp3_path is not None else f"{OWNER_ID}/{self.take_id}.mp3"


@pytest.fixture
def library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_factory,
) -> Callable[..., TestClient]:
    """A signed-in client whose library holds the takes `TakeHeld` describes, one per song."""
    stub_audio_build(monkeypatch)
    isolate_stored_file_keys(monkeypatch)

    def open_library(*takes: TakeHeld, object_store: ObjectStore | None = None) -> TestClient:
        def seed(session: Session) -> None:
            session.add(User(id=OWNER_ID, username="usera"))
            session.flush()
            an_album(session, "a1", created_by=OWNER_ID)
            for number, held in enumerate(takes, start=1):
                a_song(session, f"s-{held.take_id}", "a1", track_number=number)
                a_version(session, f"v-{held.take_id}", f"s-{held.take_id}")
                a_take(
                    session,
                    held.take_id,
                    f"s-{held.take_id}",
                    owner=OWNER_ID,
                    version_id=f"v-{held.take_id}",
                    mp3_path=held.mp3_path,
                    audio_duration_sec=held.duration,
                    is_picked=True,
                )

        client, _ = make_test_app(
            tmp_path, factory=pg_factory, seed_db=seed, object_store=object_store,
        )
        for held in takes:
            _hold(tmp_path, held)
        seed_session(client, "usera")
        return client

    return open_library


def _hold(tmp_path: Path, held: TakeHeld) -> None:
    if held.holder == STORE:
        an_object_store().put_bytes(
            stored_file_key(held.stored_path), STORE_BYTES, content_type="audio/mpeg",
        )
    elif held.holder == CLAIM:
        claim_file = tmp_path / "audio" / held.stored_path
        claim_file.parent.mkdir(parents=True, exist_ok=True)
        claim_file.write_bytes(CLAIM_BYTES)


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


def _pool_queue(client: TestClient) -> dict:
    response = client.get("/api/library/pool-queue", params={"pool": "all"})
    assert response.status_code == 200
    return response.json()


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
    library,
    concat_inputs: ConcatInputs,
    holders: list[str],
    expected_inputs: list[bytes],
    expected_seconds: float,
) -> None:
    takes = [TakeHeld(f"g{number}", holder) for number, holder in enumerate(holders)]

    response = shared_playlist_stream(library(*takes), [take.take_id for take in takes])

    assert response.status_code == 200
    assert response.json()["total_duration"] == expected_seconds
    assert concat_inputs.contents == expected_inputs


def test_a_take_fetched_from_the_bucket_leaves_no_file_behind(
    library, concat_inputs: ConcatInputs,
) -> None:
    shared_playlist_stream(library(TakeHeld("g0", STORE)), ["g0"])

    assert concat_inputs.paths != []
    assert [path for path in concat_inputs.paths if path.exists()] == []


@pytest.mark.parametrize(
    ("held", "reason"),
    [
        pytest.param(TakeHeld("g0", None, mp3_path=""), "missing_path", id="missing-path"),
        pytest.param(TakeHeld("g0", None), "missing_file", id="held-nowhere"),
        pytest.param(
            TakeHeld("g0", STORE, duration=None), "unreadable_file", id="store-take-no-duration",
        ),
    ],
)
def test_a_take_the_pool_cannot_play_is_skipped_with_its_reason(
    library, held: TakeHeld, reason: str,
) -> None:
    answer = _pool_queue(library(held, TakeHeld("g1", STORE)))

    assert [(skip["generation_id"], skip["reason"]) for skip in answer["skipped"]] == [
        ("g0", reason),
    ]
    assert [track["generation_id"] for track in answer["takes"]] == ["g1"]


def test_a_claim_take_the_probe_cannot_read_is_skipped_as_unreadable(
    library, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_probe(_path: Path) -> float:
        raise queue_streams.HTTPException(422, "unreadable")

    client = library(TakeHeld("g0", CLAIM), TakeHeld("g1", STORE))
    monkeypatch.setattr(queue_streams, "probe_audio_duration", failing_probe)

    answer = _pool_queue(client)

    assert [(skip["generation_id"], skip["reason"]) for skip in answer["skipped"]] == [
        ("g0", "unreadable_file"),
    ]


def test_a_claim_take_without_a_measured_duration_is_probed_not_skipped(library) -> None:
    answer = _pool_queue(library(TakeHeld("g0", CLAIM, duration=None)))

    assert answer["skipped"] == []
    assert [track["generation_id"] for track in answer["takes"]] == ["g0"]


def test_the_pool_answers_503_not_from_the_claim_while_the_bucket_cannot_be_reached(
    library, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = library(
        TakeHeld("g0", CLAIM), object_store=an_unreachable_object_store(monkeypatch),
    )

    response = client.get("/api/library/pool-queue", params={"pool": "all"})

    assert (response.status_code, response.json()) == (
        503, refusal_body("objectStoreRefusal.unavailable"),
    )
