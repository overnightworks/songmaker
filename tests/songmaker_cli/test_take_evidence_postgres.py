"""A take's evidence record is written with the take and checked against its files and recipe."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opentimestamps.core.serialize import BytesDeserializationContext
from opentimestamps.core.timestamp import DetachedTimestampFile
from sqlalchemy.orm import Session, sessionmaker
from support.fake_calendars import (
    ALICE,
    BLOCK_HEIGHT,
    BOB,
    CAROL,
    FakeCalendar,
    FakeCalendars,
    attestations_in,
)
from support.generation_job_world import post_process_with_stubbed_audio
from support.library_rows import a_song, a_take, a_version, an_album
from support.object_store import StoredFilePlace, an_unreachable_object_store
from support.reference_rows import a_reference
from support.take_evidence_builder import an_evidence_record
from support.web_app import make_test_app, seed_session, seed_user, web_client

from songmaker_acestep_engine.models import AceStepConfig
from songmaker_cli.anchor_evidence import run_anchor
from songmaker_cli.audio_paths import stored_file_key
from songmaker_cli.db.models import Generation, Job
from songmaker_cli.db.queries.take_evidence import latest_anchor_proofs
from songmaker_cli.db.take_evidence_model import EvidenceAnchor, TakeEvidence
from songmaker_cli.jobs.generation import GenerationContext
from songmaker_cli.object_store import ObjectStore
from songmaker_cli.parser import AlbumMeta, SongMeta
from songmaker_cli.take_evidence import anchored_record_document
from songmaker_cli.timestamps import utcnow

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
    '{"generation_params":{"acestep_model":"turbo","audio_duration":0,"guidance_scale":2.5,'
    '"infer_method":"sde","inference_steps":12,"key_scale":"D minor","lm_temperature":0.5,'
    '"shift":2.0,"thinking":false},"lyrics":"la la la, with a bridge the generator was sent",'
    '"model_mode":"turbo","prompt":"warm tenor over piano, close-miked",'
    '"reference_recording_id":"reference-1","seed":7,"src_generation_id":"older"}'
)
EXPECTED_RECIPE_SHA256 = "0d2bb91fa783926372fcfa72039cdfaa67278b8bc4f451e1bfad928e86dcb971"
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
            meta=SongMeta(title="S", lyrics=LYRICS, prompt=PROMPT, key_scale="D minor"),
            album_meta=AlbumMeta(title="A", artist="A"),
            ace_config=AceStepConfig(
                prompt=SENT_PROMPT, lyrics=SENT_LYRICS, audio_duration=0, inference_steps=12,
                guidance_scale=2.5, shift=2.0, thinking=False, lm_temperature=0.5,
                infer_method="sde",
            ),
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

    def anchor_the_day(self, calendars: FakeCalendars) -> None:
        """Run the daily anchor on a day after the records were written."""
        run_anchor(
            self.factory, now=utcnow() + timedelta(days=2), calendars=calendars.aggregators,
            client_for=calendars,
        )

    def add_record_of_another_take(self) -> None:
        """A second record created at the take's own instant, so its proof has a path to climb."""
        [take_record] = self.records()
        with self.factory.begin() as session:
            session.add(TakeEvidence(
                generation_id="older", created_at=take_record.created_at,
                **asdict(an_evidence_record()),
            ))

    def anchored_day(self) -> tuple[EvidenceAnchor, bytes]:
        with self.factory() as session:
            anchor = session.query(EvidenceAnchor).one()
            [proof] = [row.proof for row in latest_anchor_proofs(session) if row.day == anchor.day]
            return anchor, proof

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


def _verdict(response) -> dict:
    """The status and changed parts of an answer; the anchor is judged on its own."""
    return {key: response.json()[key] for key in ("status", "changed_parts")}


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
    recorded_digests = [record.raw_sha256, record.master_sha256, record.mp3_sha256]
    assert recorded_digests == [SHA256_OF_FILE_NAME[part] for part in PARTS]
    assert record.recipe_sha256 == EXPECTED_RECIPE_SHA256


def test_a_written_take_keeps_the_recipe_it_was_generated_from_as_a_canonical_document(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    [record] = world.records()

    recipe = json.loads(record.recipe_document)

    assert recipe["generation_params"] == world.stored_generation_params()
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

    assert _verdict(response) == {"status": "intact", "changed_parts": []}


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

    assert _verdict(response) == {"status": "changed", "changed_parts": [part]}


def test_a_file_gone_from_both_places_is_a_change_of_that_part(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    world.claim_file("master").unlink()

    assert _verdict(world.evidence()) == {"status": "changed", "changed_parts": ["master"]}


def test_a_recipe_document_that_no_longer_matches_its_digest_is_a_change_of_the_recipe(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    with world.factory() as session:
        record = session.query(TakeEvidence).one()
        record.recipe_document = record.recipe_document.replace(SENT_LYRICS, "other words")
        session.commit()

    assert _verdict(world.evidence()) == {"status": "changed", "changed_parts": ["recipe"]}


def test_a_take_made_before_records_existed_is_unrecorded(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)

    assert _verdict(world.evidence("older")) == {"status": "unrecorded", "changed_parts": []}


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


LOWEST_CLAIMED_HEIGHT = BLOCK_HEIGHT
ANCHOR_CASES = {
    "unanchored": (0, {}, None),
    "pending": (1, {}, None),
    "complete": (2, {ALICE: BLOCK_HEIGHT + 5, BOB: LOWEST_CLAIMED_HEIGHT}, LOWEST_CLAIMED_HEIGHT),
}


def _calendars(confirmed: dict[str, int]) -> FakeCalendars:
    return FakeCalendars(*(
        FakeCalendar(uri, confirmed_in_block=confirmed.get(uri)) for uri in (ALICE, BOB, CAROL)
    ))


@pytest.mark.parametrize("state", ANCHOR_CASES)
def test_the_answer_carries_the_anchor_state_of_the_take(
    state: str, world_of, object_store: ObjectStore,
) -> None:
    runs, confirmed, claimed_height = ANCHOR_CASES[state]
    world = world_of(object_store)
    world.write_take()
    calendars = _calendars(confirmed)
    for _ in range(runs):
        world.anchor_the_day(calendars)

    anchor = world.evidence().json()["anchor"]

    assert anchor["state"] == state
    assert anchor["calendar_claimed_bitcoin_block_height"] == claimed_height
    assert (anchor["day"] is None) == (state == "unanchored")


def test_an_unanchored_take_answers_no_day_document_or_proof(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()

    anchor = world.evidence().json()["anchor"]

    assert anchor["day"] is None
    assert anchor["record_document"] is None
    assert anchor["proof_base64"] is None


def test_an_unrecorded_take_is_unanchored(world_of, object_store: ObjectStore) -> None:
    world = world_of(object_store)

    assert world.evidence("older").json()["anchor"]["state"] == "unanchored"


def test_the_answered_proof_verifies_the_record_document_up_to_the_days_attested_root(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    world.add_record_of_another_take()
    calendars = _calendars(ANCHOR_CASES["complete"][1])
    world.anchor_the_day(calendars)
    world.anchor_the_day(calendars)
    day, day_proof = world.anchored_day()

    anchor = world.evidence().json()["anchor"]

    proof = DetachedTimestampFile.deserialize(
        BytesDeserializationContext(base64.b64decode(anchor["proof_base64"])),
    )
    assert anchor["day"] == day.day.isoformat()
    assert proof.file_digest == hashlib.sha256(anchor["record_document"].encode()).digest()
    reached_root = {
        attestation for message, attestation in proof.timestamp.all_attestations()
        if message == bytes.fromhex(day.root_sha256)
    }
    assert reached_root == attestations_in(day_proof)


def test_a_take_changed_after_its_anchor_answers_the_changed_part_and_its_anchor(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    world.anchor_the_day(_calendars({}))
    world.claim_file("mp3").write_bytes(b"replaced")

    response = world.evidence()

    assert _verdict(response) == {"status": "changed", "changed_parts": ["mp3"]}
    assert response.json()["anchor"]["state"] == "pending"
    assert response.json()["anchor"]["proof_base64"] is not None


@pytest.mark.parametrize(
    "changed_column", ["raw_sha256", "master_sha256", "mp3_sha256", "recipe_sha256"],
)
def test_a_record_changed_after_its_anchor_answers_the_changed_record_and_no_proof(
    changed_column: str, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    world.add_record_of_another_take()
    world.anchor_the_day(_calendars({}))
    with world.factory() as session:
        record = session.query(TakeEvidence).filter_by(generation_id=world.take_id()).one()
        setattr(record, changed_column, "0" * 64)
        session.commit()

    response = world.evidence()

    assert response.status_code == 200
    assert "record" in response.json()["changed_parts"]
    anchor = response.json()["anchor"]
    assert anchor["state"] == "pending"
    assert anchor["day"] is not None
    assert anchor["record_document"] is None
    assert anchor["proof_base64"] is None


def test_a_day_whose_leaves_no_longer_reach_its_stamped_root_answers_a_changed_record(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.write_take()
    world.add_record_of_another_take()
    world.anchor_the_day(_calendars({}))
    own_leaf = anchored_record_document(world.records()[0])[1]
    with world.factory() as session:
        day = session.query(EvidenceAnchor).one()
        day.leaf_sha256s = [own_leaf, "0" * 64]
        session.commit()

    response = world.evidence()

    assert _verdict(response) == {"status": "changed", "changed_parts": ["record"]}
    assert response.json()["anchor"]["proof_base64"] is None
