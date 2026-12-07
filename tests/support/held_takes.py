"""A signed-in library whose takes sit in the bucket, on the claim or nowhere."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from support.library_rows import a_song, a_take, a_version, an_album
from support.object_store import an_object_store, isolate_stored_file_keys
from support.web_app import make_test_app, sign_in_as

from songmaker_cli.audio_paths import stored_file_key
from songmaker_cli.db.models import User

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session

    from songmaker_cli.object_store import ObjectStore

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
def held_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_factory,
) -> Callable[..., TestClient]:
    """A signed-in client whose library holds the takes `TakeHeld` describes, one per song."""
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
        sign_in_as(client, "usera")
        return client

    return open_library


def _hold(tmp_path: Path, held: TakeHeld) -> None:
    if held.holder == STORE:
        an_object_store().put_bytes(
            stored_file_key(held.stored_path), STORE_BYTES, content_type="audio/mpeg",
        )
    elif held.holder == CLAIM:
        write_audio_stubs(tmp_path, held.stored_path, content=CLAIM_BYTES)


def write_audio_stubs(root: Path, *stored_paths: str, content: bytes = b"source") -> None:
    """Put a file of `content` on the claim under `root` for each stored path."""
    for stored_path in stored_paths:
        claim_file = root / "audio" / stored_path
        claim_file.parent.mkdir(parents=True, exist_ok=True)
        claim_file.write_bytes(content)
