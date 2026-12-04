"""A take's evidence record is written with the take and checked against its files and recipe."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from support.generation_job_world import post_process_with_stubbed_audio
from support.library_rows import a_song, a_take, a_version, an_album
from support.object_store import StoredFilePlace, an_unreachable_object_store
from support.reference_rows import a_reference
from support.web_app import make_test_app, seed_session, seed_user, web_client

from songmaker_acestep_engine.models import AceStepConfig
from songmaker_cli.audio_paths import stored_file_key
from songmaker_cli.db.models import Generation, Job
from songmaker_cli.db.take_evidence_model import TakeEvidence
from songmaker_cli.jobs.generation import GenerationContext
from songmaker_cli.object_store import ObjectStore
from songmaker_cli.parser import AlbumMeta, SongMeta

OWNER_ID = "owner-id"
OTHER_ID = "other-id"
ADMIN_ID = "admin-id"
TAKE = "take-1"
LYRICS = "la la la"
PROMPT = "warm tenor over piano"
SENT_LYRICS = "la la la, with a bridge the generator was sent"
SENT_PROMPT = "warm tenor over piano, close-miked"
SOURCE_TAKE_ID = "older"
REFERENCE_ID = "reference-1"
WORKER_SEED = 7
SHA256_OF_FILE_NAME = {
    "raw": "dbcf75e666df1d4688f09abf62bc0df65a1784ab9ccc9eecd21972ccec5611fa",
    "master": "f513b242ad68cbc831964a6d8e3f4827b9a7701e9525c8a41f3cca6b11f1ad8c",
    "mp3": "2c6fe27cc46ae521152f1766976fa8467ae1c8aeeb7ff686cf222198a94f826b",
}
FILE_NAMES = {"raw": f"{TAKE}.raw.wav", "master": f"{TAKE}.wav", "mp3": f"{TAKE}.mp3"}
EXPECTED_RECIPE_DOCUMENT = (
    '{"generation_params":{"acestep_model":"turbo","audio_duration":0,"guidance_scale":0.0,'
    '"infer_method":"ode","inference_steps":8,"key_scale":"","lm_temperature":0.85,"shift":3.0,'
    '"thinking":true},"lyrics":"la la la, with a bridge the generator was sent",'
    '"model_mode":"turbo","prompt":"warm tenor over piano, close-miked",'
    '"reference_recording_id":"reference-1","seed":7,"src_generation_id":"older"}'
)
EXPECTED_RECIPE_SHA256 = "a8be62df114e794d0d705631ff7a3f710e7e533e68bac673d41d2fe147c4241e"
PARTS = list(FILE_NAMES)
PLACES = [StoredFilePlace.CLAIM, StoredFilePlace.BUCKET]


def _seed_owner_other_and_two_takes(session: Session) -> None:
    seed_user(session, "owner", user_id=OWNER_ID)
    seed_user(session, "other", user_id=OTHER_ID)
    seed_user(session, "admin", role="admin", user_id=ADMIN_ID)
    a_reference(session, OWNER_ID, name="reference.wav", reference_id=REFERENCE_ID)
    an_album(session, "album", created_by=OWNER_ID)
    a_song(session, "s1", "album")
    a_version(session, "v1", "s1", lyrics=LYRICS, prompt=PROMPT)
    session.add(Job(id="job-1", type="generate", status="running", user_id=OWNER_ID))
    a_take(session, "older", "s1", owner=OWNER_ID, version_id="v1", generation_number=2)
    an_album(session, "album-other", created_by=OTHER_ID)
    a_song(session, "s2", "album-other")
    a_take(session, "foreign", "s2", owner=OTHER_ID, generation_number=1)


@dataclass(frozen=True)
class World:
    owner: TestClient
    other: TestClient
    admin: TestClient
    audio_dir: Path
    factory: sessionmaker[Session]

    def write_take(
        self, on_outputs_written: Callable[[list[Path]], None] = lambda _written: None,
    ) -> str | None:
        """The take written by the real post-processing; only the audio encoding is stubbed."""
        worker_audio = self.audio_dir / "worker.wav"
        worker_audio.write_bytes(b"worker audio")
        context = GenerationContext(
            song_id="s1", version_id="v1",
            meta=SongMeta(title="S", lyrics=LYRICS, prompt=PROMPT),
            album_meta=AlbumMeta(title="A", artist="A"),
            ace_config=AceStepConfig(prompt=SENT_PROMPT, lyrics=SENT_LYRICS, audio_duration=0),
            audio_dir=self.audio_dir, user_id=OWNER_ID, reference_recording_id=REFERENCE_ID,
            model_name="turbo", src_generation_id=SOURCE_TAKE_ID,
        )
        return post_process_with_stubbed_audio(
            on_outputs_written=on_outputs_written,
            worker_audio_path=str(worker_audio), worker_seed=WORKER_SEED, worker_cot_caption="",
            worker_cot_lyrics="", worker_delivered_batch_size=None, ctx=context,
            generation_id=TAKE, db_factory=self.factory, job_id="job-1",
        )

    def claim_file(self, part: str) -> Path:
        return self.audio_dir / OWNER_ID / FILE_NAMES[part]

    def records(self) -> list[TakeEvidence]:
        with self.factory() as session:
            return session.query(TakeEvidence).order_by(TakeEvidence.created_at).all()

    def evidence(self, take_id: str = "", client: TestClient | None = None):
        return (client or self.owner).get(f"/api/generations/{take_id or self.take_id()}/evidence")

    def stored_generation_params(self) -> dict:
        with self.factory() as session:
            return session.get(Generation, self.take_id()).generation_params

    def take_id(self) -> str:
        with self.factory() as session:
            return session.query(Generation).filter_by(seed=WORKER_SEED).one().id


@pytest.fixture
def world_of(tmp_path: Path, pg_factory) -> Callable[[ObjectStore], World]:
    def build(store: ObjectStore) -> World:
        owner, _ = make_test_app(
            tmp_path, seed_db=_seed_owner_other_and_two_takes, factory=pg_factory,
            object_store=store,
        )
        seed_session(owner, "owner")
        other = web_client(owner.app, cookies={})
        seed_session(other, "other")
        admin = web_client(owner.app, cookies={})
        seed_session(admin, "admin")
        return World(owner, other, admin, tmp_path / "audio", pg_factory)

    return build


def _flip_first_byte(content: bytes) -> bytes:
    return bytes([content[0] ^ 1]) + content[1:]


def _hold_in_bucket(store: ObjectStore, part: str, content: bytes) -> None:
    store.put_bytes(
        stored_file_key(f"{OWNER_ID}/{FILE_NAMES[part]}"), content,
        content_type="audio/mpeg" if part == "mp3" else "audio/wav",
    )


def _hold_every_file_in_bucket(world: World, store: ObjectStore) -> None:
    for part in PARTS:
        _hold_in_bucket(store, part, world.claim_file(part).read_bytes())


def test_a_written_take_has_one_record_of_its_three_files_and_its_recipe(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)

    take_id = world.write_take()

    [record] = world.records()
    assert record.generation_id == take_id
    assert [record.raw_sha256, record.master_sha256, record.mp3_sha256] == [
        SHA256_OF_FILE_NAME[part] for part in PARTS
    ]
    assert record.recipe_sha256 == EXPECTED_RECIPE_SHA256


def test_a_written_take_keeps_the_recipe_it_was_generated_from_as_a_canonical_document(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    [record] = world.records()

    recipe = json.loads(record.recipe_document)

    assert recipe == {
        "seed": WORKER_SEED,
        "model_mode": "turbo",
        "lyrics": SENT_LYRICS,
        "prompt": SENT_PROMPT,
        "generation_params": world.stored_generation_params(),
        "src_generation_id": SOURCE_TAKE_ID,
        "reference_recording_id": REFERENCE_ID,
    }
    assert list(recipe) == sorted(recipe)
    assert record.recipe_document == EXPECTED_RECIPE_DOCUMENT


def test_a_take_whose_job_ended_before_it_was_saved_leaves_no_record(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    with world.factory() as session:
        session.get(Job, "job-1").status = "cancelled"
        session.commit()

    assert world.write_take() is None

    assert world.records() == []


def test_a_take_with_a_file_that_cannot_be_hashed_fails_and_leaves_no_record_or_file(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)

    def lose_the_mp3(written: list[Path]) -> None:
        next(path for path in written if path.suffix == ".mp3").unlink()

    with pytest.raises(OSError):
        world.write_take(lose_the_mp3)

    assert world.records() == []
    assert not any((world.audio_dir / OWNER_ID).iterdir())


def test_a_take_deleted_takes_its_record_with_it(world_of, object_store: ObjectStore) -> None:
    world = world_of(object_store)
    take_id = world.write_take()

    assert world.owner.delete(f"/api/generations/{take_id}").status_code == 200

    assert world.records() == []


@pytest.mark.parametrize("place", PLACES)
def test_a_take_whose_files_are_unchanged_is_intact_in_either_place(
    place: StoredFilePlace, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    if place is StoredFilePlace.BUCKET:
        _hold_every_file_in_bucket(world, object_store)
        for part in PARTS:
            world.claim_file(part).unlink()

    response = world.evidence()

    assert response.json() == {"status": "intact", "changed_parts": []}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("part", PARTS)
def test_a_flipped_byte_in_a_file_is_a_change_of_that_part(
    part: str, place: StoredFilePlace, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    original = world.claim_file(part).read_bytes()
    if place is StoredFilePlace.CLAIM:
        world.claim_file(part).write_bytes(_flip_first_byte(original))
    else:
        _hold_every_file_in_bucket(world, object_store)
        _hold_in_bucket(object_store, part, _flip_first_byte(original))

    response = world.evidence()

    assert response.json() == {"status": "changed", "changed_parts": [part]}


def test_a_file_gone_from_both_places_is_a_change_of_that_part(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    world.claim_file("master").unlink()

    assert world.evidence().json() == {"status": "changed", "changed_parts": ["master"]}


def test_a_recipe_document_that_no_longer_matches_its_digest_is_a_change_of_the_recipe(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    with world.factory() as session:
        record = session.query(TakeEvidence).one()
        record.recipe_document = record.recipe_document.replace(SENT_LYRICS, "other words")
        session.commit()

    assert world.evidence().json() == {"status": "changed", "changed_parts": ["recipe"]}


def test_a_take_made_before_records_existed_is_unrecorded(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)

    assert world.evidence("older").json() == {"status": "unrecorded", "changed_parts": []}


def test_a_store_that_cannot_be_reached_is_answered_503_not_from_the_claim(
    world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    world.write_take()

    assert world.evidence().status_code == 503


@pytest.mark.parametrize("asker", ["other", "admin"])
def test_another_persons_take_is_answered_like_a_missing_one(
    asker: str, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    take_id = world.write_take()
    client = getattr(world, asker)

    foreign = world.evidence(take_id, client=client)
    missing = world.evidence("no-such-take", client=client)

    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
