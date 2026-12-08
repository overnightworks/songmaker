"""A voice sample is copied from a take and deleted in both places: the bucket and the claim."""

from __future__ import annotations

import logging
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from support.log_fields import logged_orphan_keys
from support.lora_api_world import (
    make_lora,
    make_take,
    post_sample_from_take,
    post_sample_upload,
    sample_routes,
    take_stored_path,
)
from support.object_store import StoredFilePlace, an_unreachable_object_store

from songmaker_cli.app_context import AppContext
from songmaker_cli.audio_paths import stored_file_key
from songmaker_cli.db.models import UserLoraSample
from songmaker_cli.object_store import ObjectStore, ObjectStoreUnavailableError

pytestmark = pytest.mark.integration


CLAIM = StoredFilePlace.CLAIM
BUCKET = StoredFilePlace.BUCKET
CLAIM_BYTES = b"claim take bytes"
BUCKET_BYTES = b"bucket take bytes"
TAKE_ID = "take-1"
HELD_IN = [
    pytest.param((CLAIM,), CLAIM_BYTES, id="claim"),
    pytest.param((BUCKET,), BUCKET_BYTES, id="bucket"),
    pytest.param((CLAIM, BUCKET), BUCKET_BYTES, id="both"),
]
ClientOnStore = Callable[[ObjectStore], tuple[TestClient, AppContext]]


def _hold_take_in(
    ctx: AppContext, store: ObjectStore, places: tuple[StoredFilePlace, ...],
) -> None:
    make_take(ctx, take_id=TAKE_ID, audio=CLAIM_BYTES)
    take_path = take_stored_path(ctx, TAKE_ID)
    if CLAIM not in places:
        (ctx.audio_dir / take_path).unlink()
    if BUCKET in places:
        store.put_bytes(stored_file_key(take_path), BUCKET_BYTES, content_type="audio/mpeg")


def _sample_rows(ctx: AppContext) -> list[UserLoraSample]:
    with ctx.db() as session:
        return session.query(UserLoraSample).all()


@pytest.mark.parametrize(("places", "expected_bytes"), HELD_IN)
def test_a_take_held_in_either_place_is_copied_into_a_sample(
    places: tuple[StoredFilePlace, ...], expected_bytes: bytes,
    client_and_ctx_on_store: ClientOnStore, object_store: ObjectStore,
) -> None:
    client, ctx = client_and_ctx_on_store(object_store)
    lora_id = make_lora(ctx)
    _hold_take_in(ctx, object_store, places)

    response = post_sample_from_take(client, lora_id, TAKE_ID)

    assert response.status_code == 200
    assert (ctx.audio_dir / response.json()["audio_path"]).read_bytes() == expected_bytes


def test_a_take_held_in_neither_place_adds_no_sample(
    client_and_ctx_on_store: ClientOnStore, object_store: ObjectStore,
) -> None:
    client, ctx = client_and_ctx_on_store(object_store)
    lora_id = make_lora(ctx)
    _hold_take_in(ctx, object_store, ())

    response = post_sample_from_take(client, lora_id, TAKE_ID)

    assert response.status_code == 404
    assert _sample_rows(ctx) == []


def test_an_unreachable_store_adds_no_sample_and_is_not_answered_from_the_claim(
    client_and_ctx_on_store: ClientOnStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = an_unreachable_object_store(monkeypatch)
    client, ctx = client_and_ctx_on_store(store)
    lora_id = make_lora(ctx)
    make_take(ctx, take_id=TAKE_ID, audio=CLAIM_BYTES)

    with pytest.raises(ObjectStoreUnavailableError):
        post_sample_from_take(client, lora_id, TAKE_ID)

    assert _sample_rows(ctx) == []


def _upload_sample(
    client: TestClient, ctx: AppContext, lora_id: str, places: tuple[StoredFilePlace, ...],
    store: ObjectStore,
) -> UserLoraSample:
    sample_id = post_sample_upload(client, lora_id, TAKE_ID).json()["id"]
    sample_row = next(row for row in _sample_rows(ctx) if row.id == sample_id)
    if CLAIM not in places:
        (ctx.audio_dir / sample_row.audio_path).unlink()
    if BUCKET in places:
        store.put_bytes(
            stored_file_key(sample_row.audio_path), BUCKET_BYTES, content_type="audio/wav",
        )
    return sample_row


@pytest.mark.parametrize("places", [(CLAIM,), (BUCKET,), (CLAIM, BUCKET)])
def test_deleting_a_sample_removes_its_file_from_every_place_that_holds_it(
    places: tuple[StoredFilePlace, ...], client_and_ctx_on_store: ClientOnStore,
    object_store: ObjectStore,
) -> None:
    client, ctx = client_and_ctx_on_store(object_store)
    lora_id = make_lora(ctx)
    sample = _upload_sample(client, ctx, lora_id, places, object_store)

    response = client.delete(f"/api/loras/{lora_id}/samples/{sample.id}")

    assert response.status_code == 200
    assert _sample_rows(ctx) == []
    assert not (ctx.audio_dir / sample.audio_path).exists()
    assert not object_store.exists(stored_file_key(sample.audio_path))


def test_a_store_that_cannot_be_reached_leaves_the_row_gone_the_claim_clean_and_the_orphan_logged(
    client_and_ctx_on_store: ClientOnStore, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = an_unreachable_object_store(monkeypatch)
    client, ctx = client_and_ctx_on_store(store)
    lora_id = make_lora(ctx)
    sample = _upload_sample(client, ctx, lora_id, (CLAIM,), store)

    with caplog.at_level(logging.WARNING):
        response = client.delete(f"/api/loras/{lora_id}/samples/{sample.id}")

    assert response.status_code == 200
    assert _sample_rows(ctx) == []
    assert not (ctx.audio_dir / sample.audio_path).exists()
    assert stored_file_key(sample.audio_path) in logged_orphan_keys(caplog)


@sample_routes
def test_a_sample_whose_save_fails_leaves_its_file_in_neither_place(
    post_sample, client_and_ctx_on_store: ClientOnStore, object_store: ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, ctx = client_and_ctx_on_store(object_store)
    lora_id = make_lora(ctx)
    make_take(ctx, take_id=TAKE_ID, audio=CLAIM_BYTES)
    sample_paths: list[str] = []

    commit_of_the_gate = Session.commit

    def commit_failing_after_the_object_is_stored(session: Session) -> None:
        sample_paths.extend(
            row.audio_path for row in session.identity_map.values()
            if isinstance(row, UserLoraSample)
        )
        if not sample_paths:
            return commit_of_the_gate(session)
        for sample_path in sample_paths:
            object_store.put_bytes(
                stored_file_key(sample_path), BUCKET_BYTES, content_type="audio/wav",
            )
        raise RuntimeError("the sample could not be saved")

    monkeypatch.setattr(Session, "commit", commit_failing_after_the_object_is_stored)

    with pytest.raises(RuntimeError, match="could not be saved"):
        post_sample(client, lora_id, TAKE_ID)

    (sample_path,) = sample_paths
    assert not (ctx.audio_dir / sample_path).exists()
    assert not object_store.exists(stored_file_key(sample_path))
