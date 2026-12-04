"""A reference's audio is served and deleted in both places: the bucket and the claim."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext

import pytest
from support import reference_api_world
from support.log_fields import logged_field_values, logged_orphan_keys
from support.object_store import (
    StoredFilePlace,
    a_store_that_refuses_every_call,
    a_store_that_refuses_keys_inside_an_answered_delete,
    an_unreachable_object_store,
)
from support.reference_api_world import (
    AUDIO_BYTES,
    BUCKET_AUDIO_BYTES,
    REFERENCES_PATH,
    audio_path,
    reference_files,
    reference_object_key,
    reference_rows,
    seed_reference,
    seed_reference_held_in,
    signed_in_as,
)

from songmaker_cli.audio_paths import stored_file_key
from songmaker_cli.object_store import ObjectStore
from songmaker_cli.request_policies import API_CACHE_CONTROL

CLAIM = StoredFilePlace.CLAIM
BUCKET = StoredFilePlace.BUCKET
signed_in_to_store = reference_api_world.signed_in_to_store


def test_a_reference_whose_object_exists_is_served_from_the_bucket(
    signed_in_to_store, object_store: ObjectStore,
) -> None:
    client = signed_in_to_store(object_store)
    reference_id = seed_reference_held_in(client, object_store, (CLAIM, BUCKET))

    response = client.get(audio_path(reference_id))

    assert response.status_code == 200
    assert response.content == BUCKET_AUDIO_BYTES
    assert response.headers["Cache-Control"] == API_CACHE_CONTROL


def test_a_range_of_a_reference_in_the_bucket_is_answered_206_and_a_range_beyond_it_416(
    signed_in_to_store, object_store: ObjectStore,
) -> None:
    client = signed_in_to_store(object_store)
    reference_id = seed_reference_held_in(client, object_store, (BUCKET,))

    partial = client.get(audio_path(reference_id), headers={"Range": "bytes=2-5"})
    beyond = client.get(
        audio_path(reference_id), headers={"Range": f"bytes={10 * len(AUDIO_BYTES)}-"},
    )

    assert partial.status_code == 206
    assert partial.headers["Content-Range"] == f"bytes 2-5/{len(BUCKET_AUDIO_BYTES)}"
    assert partial.content == BUCKET_AUDIO_BYTES[2:6]
    assert beyond.status_code == 416


def test_a_reference_without_an_object_is_served_from_the_claim(
    signed_in_to_store, object_store: ObjectStore,
) -> None:
    client = signed_in_to_store(object_store)
    reference_id = seed_reference_held_in(client, object_store, (CLAIM,))

    response = client.get(audio_path(reference_id))

    assert response.status_code == 200
    assert response.content == AUDIO_BYTES


def test_a_reference_with_neither_object_nor_file_is_not_found(
    signed_in_to_store, object_store: ObjectStore,
) -> None:
    client = signed_in_to_store(object_store)
    reference_id = seed_reference_held_in(client, object_store, ())

    assert client.get(audio_path(reference_id)).status_code == 404


def test_an_unreachable_store_is_answered_503_not_from_the_claim(
    signed_in_to_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = an_unreachable_object_store(monkeypatch)
    client = signed_in_to_store(store)
    reference_id = seed_reference_held_in(client, store, (CLAIM,))

    assert signed_in_as(client, "owner").get(audio_path(reference_id)).status_code == 503


def test_a_person_who_does_not_own_the_reference_is_answered_404_before_the_store_is_asked(
    signed_in_to_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = an_unreachable_object_store(monkeypatch)
    client = signed_in_to_store(store)
    reference_id = seed_reference_held_in(client, store, (CLAIM,))

    assert signed_in_as(client, "other").get(audio_path(reference_id)).status_code == 404


def test_a_reference_row_naming_another_persons_directory_is_not_found_and_not_served(
    signed_in_to_store, object_store: ObjectStore,
) -> None:
    client = signed_in_to_store(object_store)
    foreign_path = "other-id/refs/foreign.wav"
    reference_id = seed_reference(client, "owner-id", "foreign.wav", storage_path=foreign_path)
    object_store.put_bytes(
        stored_file_key(foreign_path), BUCKET_AUDIO_BYTES, content_type="audio/wav",
    )

    assert client.get(audio_path(reference_id)).status_code == 404


def test_a_reference_row_naming_another_persons_directory_is_refused_before_the_store_is_asked(
    signed_in_to_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = signed_in_to_store(an_unreachable_object_store(monkeypatch))
    reference_id = seed_reference(
        client, "owner-id", "foreign.wav", storage_path="other-id/refs/foreign.wav",
    )

    assert client.get(audio_path(reference_id)).status_code == 404


@pytest.mark.parametrize(
    "places",
    [(CLAIM,), (BUCKET,), (CLAIM, BUCKET)],
    ids=["claim", "bucket", "both"],
)
def test_deleting_a_reference_removes_its_file_from_every_place_that_holds_it(
    places: tuple[StoredFilePlace, ...], signed_in_to_store, object_store: ObjectStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = signed_in_to_store(object_store)
    reference_id = seed_reference_held_in(client, object_store, places)
    object_key = reference_object_key(client, reference_id)

    with caplog.at_level(logging.INFO):
        response = client.delete(f"{REFERENCES_PATH}/{reference_id}")

    assert response.status_code == 204
    assert reference_rows(client) == []
    assert reference_files(client) == []
    assert logged_field_values(caplog, "object_outcome") == ["removed"]
    assert not object_store.exists(object_key)


REFUSING_STORES = [
    pytest.param(lambda monkeypatch, keys: nullcontext(an_unreachable_object_store(monkeypatch)),
                 id="store-unreachable"),
    pytest.param(lambda monkeypatch, keys: a_store_that_refuses_every_call(monkeypatch),
                 id="call-refused-whole"),
    pytest.param(a_store_that_refuses_keys_inside_an_answered_delete,
                 id="keys-refused-inside-an-answered-call"),
]


@pytest.mark.parametrize("refusing_store", REFUSING_STORES)
def test_a_store_that_cannot_delete_leaves_the_row_gone_the_claim_clean_and_the_orphan_logged(
    refusing_store: Callable[[pytest.MonkeyPatch, list[str]], AbstractContextManager[ObjectStore]],
    signed_in_to_store,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    refused_keys: list[str] = []
    with refusing_store(monkeypatch, refused_keys) as store:
        client = signed_in_to_store(store)
        reference_id = seed_reference_held_in(client, store, (CLAIM,))
        object_key = reference_object_key(client, reference_id)
        refused_keys.append(object_key)

        with caplog.at_level(logging.INFO):
            response = client.delete(f"{REFERENCES_PATH}/{reference_id}")

    assert response.status_code == 204
    assert reference_rows(client) == []
    assert reference_files(client) == []
    assert object_key in logged_orphan_keys(caplog)
    assert logged_field_values(caplog, "object_outcome") == ["orphaned"]
