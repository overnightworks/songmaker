"""Failures of the route that copies a take into a voice's samples."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from support.lora_api_world import make_lora, make_take, post_sample_from_take, take_stored_path
from support.object_store import a_mid_body_dropping_object_store, write_object

from songmaker_cli.app_context import AppContext
from songmaker_cli.audio_paths import stored_file_key
from songmaker_cli.db.models import Generation, UserLoraSample
from songmaker_cli.object_store import ObjectStore, ObjectStoreUnavailableError

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("leftover", ["nothing", "a directory"])
def test_a_take_whose_audio_is_no_longer_a_file_adds_no_sample(
    client_and_ctx: tuple[TestClient, AppContext], leftover: str,
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    take_id = make_take(ctx)
    with ctx.db() as session:
        audio_path = ctx.audio_dir / session.get(Generation, take_id).mp3_path
    audio_path.unlink()
    if leftover == "a directory":
        audio_path.mkdir()

    response = post_sample_from_take(client, lora_id, take_id)

    assert response.status_code == 404
    with ctx.db() as session:
        assert session.query(UserLoraSample).count() == 0


@pytest.mark.usefixtures("object_store")
def test_a_failed_copy_of_a_take_leaves_no_sample_row_and_no_file(
    client_and_ctx_on_store: Callable[[ObjectStore], tuple[TestClient, AppContext]],
) -> None:
    store = a_mid_body_dropping_object_store()
    client, ctx = client_and_ctx_on_store(store)
    lora_id = make_lora(ctx)
    take_id = make_take(ctx)
    write_object(
        stored_file_key(take_stored_path(ctx, take_id)), b"take bytes", content_type="audio/mpeg",
    )
    audio_before = {path for path in ctx.audio_dir.rglob("*") if path.is_file()}

    with pytest.raises(ObjectStoreUnavailableError):
        post_sample_from_take(client, lora_id, take_id)

    with ctx.db() as session:
        assert session.query(UserLoraSample).count() == 0
    assert {path for path in ctx.audio_dir.rglob("*") if path.is_file()} == audio_before
