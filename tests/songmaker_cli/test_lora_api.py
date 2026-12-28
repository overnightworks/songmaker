"""Tests for LoRA CRUD + training HTTP endpoints."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from support.lora_api_world import (
    USER_A,
    USER_B,
    client_for_user,
    make_lora,
    make_take,
    post_sample_upload,
    sample_audio_url,
    sample_routes,
    sample_stored_path,
)
from support.web_app import make_authenticated_user, make_router_app, web_client
from tandem import StoreError

from songmaker_cli.app_context import AppContext
from songmaker_cli.constants import (
    MODEL_AVAILABLE_MODES,
    USER_LORA_MAX_SAMPLES,
    USER_LORA_SAMPLE_MAX_BYTES,
    LoraStatus,
)
from songmaker_cli.db.models import (
    LORA_SLUG_MAX_LENGTH,
    Generation,
    Job,
    UserLora,
    UserLoraSample,
)
from songmaker_cli.db.queries.jobs import JobStatusUpdate, update_job_status
from songmaker_cli.db.queries.loras import add_user_lora_sample, create_user_lora, update_user_lora
from songmaker_cli.db.queries.settings import toggle_model
from songmaker_cli.job_queue import JobQueue
from songmaker_cli.job_types import JobStatus

pytestmark = pytest.mark.integration


def _train(client: TestClient, lora_id: str, model: str = "sft") -> Response:
    return client.post(f"/api/loras/{lora_id}/train", json={"model": model})


# ── Create ────────────────────────────────────────────────────────────


def test_create_lora_happy_path(client_a: TestClient) -> None:
    resp = client_a.post("/api/loras", json={"name": "My Voice"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "My Voice"
    assert data["slug"] == "my-voice"
    assert data["status"] == LoraStatus.DRAFT
    assert data["samples"] == []


def test_create_lora_allows_requests_below_configured_voice_limit(
    client_a: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_USER_LORAS", "2")

    first = client_a.post("/api/loras", json={"name": "First"})
    second = client_a.post("/api/loras", json={"name": "Second"})

    assert first.status_code == 200
    assert second.status_code == 200


def test_create_lora_returns_named_voice_limit_error(
    client_a: TestClient, monkeypatch: pytest.MonkeyPatch, fresh_settings,
) -> None:
    monkeypatch.setenv("MAX_USER_LORAS", "1")
    assert client_a.post("/api/loras", json={"name": "First"}).status_code == 200

    response = client_a.post("/api/loras", json={"name": "Second"})

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Could not create voice\n"
        "You have reached the limit of 1 voices. Delete a voice before creating another.",
        "message": {"key": "voiceRefusal.limit", "values": {"limit": "1"}},
    }


def test_create_lora_does_not_count_a_deleted_voice_toward_the_limit(
    client_a: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_USER_LORAS", "1")
    first = client_a.post("/api/loras", json={"name": "First"})
    assert first.status_code == 200
    assert client_a.delete(f"/api/loras/{first.json()['id']}").status_code == 200

    replacement = client_a.post("/api/loras", json={"name": "Replacement"})

    assert replacement.status_code == 200


def test_create_lora_slug_collision_appends_suffix(client_a: TestClient) -> None:
    first = client_a.post("/api/loras", json={"name": "My Voice"})
    assert first.status_code == 200
    assert first.json()["slug"] == "my-voice"

    second = client_a.post("/api/loras", json={"name": "My Voice"})
    assert second.status_code == 200
    assert second.json()["slug"] == "my-voice-2"

    third = client_a.post("/api/loras", json={"name": "My Voice"})
    assert third.status_code == 200
    assert third.json()["slug"] == "my-voice-3"


def test_create_lora_empty_name_rejected(client_a: TestClient) -> None:
    resp = client_a.post("/api/loras", json={"name": "   "})
    assert resp.status_code == 422


def test_create_lora_with_100_char_name_succeeds(client_a: TestClient) -> None:
    resp = client_a.post("/api/loras", json={"name": "a" * 100})
    assert resp.status_code == 200
    assert len(resp.json()["slug"]) <= LORA_SLUG_MAX_LENGTH


def test_create_lora_with_cjk_name_succeeds(client_a: TestClient) -> None:
    resp = client_a.post("/api/loras", json={"name": "音" * 100})
    assert resp.status_code == 200
    assert len(resp.json()["slug"]) <= LORA_SLUG_MAX_LENGTH


def test_create_lora_slug_collision_at_budget_edge_appends_suffix(
    client_a: TestClient,
) -> None:
    """Two CJK names that only differ in their last character collide on
    the same base slug: 99 CJK characters transliterate to far more than
    LORA_SLUG_MAX_LENGTH characters, so truncation always lands inside the
    shared 99-character prefix regardless of the exact budget — the second
    create must still fit within LORA_SLUG_MAX_LENGTH once the "-2" counter
    suffix is appended."""
    name_a = "音" * 99 + "A"
    name_b = "音" * 99 + "B"

    first = client_a.post("/api/loras", json={"name": name_a})
    assert first.status_code == 200
    first_slug = first.json()["slug"]
    assert len(first_slug) <= LORA_SLUG_MAX_LENGTH

    second = client_a.post("/api/loras", json={"name": name_b})
    assert second.status_code == 200
    second_slug = second.json()["slug"]
    assert second_slug == f"{first_slug}-2"
    assert len(second_slug) <= LORA_SLUG_MAX_LENGTH


def test_create_lora_integrity_error(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    from sqlalchemy.exc import IntegrityError

    with patch(
        "songmaker_cli.lora_api.create_user_lora",
        side_effect=IntegrityError("x", "y", Exception("boom")),
    ):
        resp = client.post("/api/loras", json={"name": "Boom"})
    assert resp.status_code == 409


# ── List / Get ────────────────────────────────────────────────────────


def test_list_loras_excludes_soft_deleted_by_default(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    with ctx.db() as session:
        keep = create_user_lora(session, USER_A, "Keep", "keep")
        gone = create_user_lora(session, USER_A, "Gone", "gone")
        session.commit()
        keep_id = keep.id
        gone_id = gone.id
        from songmaker_cli.db.queries.loras import soft_delete_user_lora
        soft_delete_user_lora(session, gone_id)
        session.commit()

    resp = client.get("/api/loras")
    assert resp.status_code == 200
    ids = {row["id"] for row in resp.json()["loras"]}
    assert ids == {keep_id}

    resp = client.get("/api/loras?include_deleted=true")
    assert resp.status_code == 200
    ids = {row["id"] for row in resp.json()["loras"]}
    assert ids == {keep_id, gone_id}


def test_lora_response_includes_its_training_model_mode(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    with ctx.db() as session:
        lora = create_user_lora(
            session,
            USER_A,
            "Turbo Voice",
            "turbo-voice",
            model_mode="turbo",
        )
        session.commit()
        lora_id = lora.id

    response = client.get(f"/api/loras/{lora_id}")

    assert response.status_code == 200
    assert response.json()["model_mode"] == "turbo"


def test_get_lora_returns_samples_in_position_order(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    with ctx.db() as session:
        lora = create_user_lora(session, USER_A, "L", "l")
        add_user_lora_sample(
            session, lora.id, "a/1.wav", caption="c1", lyrics="y1", position=2,
        )
        add_user_lora_sample(
            session, lora.id, "a/2.wav", caption="c2", lyrics="y2", position=0,
        )
        add_user_lora_sample(
            session, lora.id, "a/3.wav", caption="c3", lyrics="y3", position=1,
        )
        session.commit()
        lora_id = lora.id

    resp = client.get(f"/api/loras/{lora_id}")
    assert resp.status_code == 200
    positions = [s["position"] for s in resp.json()["samples"]]
    assert positions == [0, 1, 2]


def test_get_lora_missing_returns_404(client_a: TestClient) -> None:
    resp = client_a.get("/api/loras/missing")
    assert resp.status_code == 404


def test_cross_user_access_is_404(client_and_ctx: tuple[TestClient, AppContext]) -> None:
    client_a, ctx = client_and_ctx
    with ctx.db() as session:
        lora_a = create_user_lora(session, USER_A, "Secret", "secret")
        session.commit()
        lora_id = lora_a.id

    app_b = make_router_app(ctx, user=make_authenticated_user(USER_B))
    client_b = web_client(app_b)

    assert client_b.get(f"/api/loras/{lora_id}").status_code == 404
    assert client_b.delete(f"/api/loras/{lora_id}").status_code == 404
    assert _train(client_b, lora_id).status_code == 404
    assert client_b.get("/api/loras").json()["loras"] == []


def test_admin_cannot_access_another_users_lora(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    _, ctx = client_and_ctx
    lora_id = make_lora(ctx, USER_A)
    with ctx.db() as session:
        sample = add_user_lora_sample(
            session, lora_id, "alice/sample.wav", caption="c", lyrics="l",
        )
        session.commit()
        sample_id = sample.id
    admin = client_for_user(ctx, "u-admin", role="admin")

    assert admin.get(f"/api/loras/{lora_id}").status_code == 404
    assert admin.delete(f"/api/loras/{lora_id}").status_code == 404
    assert _train(admin, lora_id).status_code == 404
    assert admin.patch(
        f"/api/loras/{lora_id}/samples/{sample_id}", json={"caption": "x"},
    ).status_code == 404
    assert admin.delete(f"/api/loras/{lora_id}/samples/{sample_id}").status_code == 404


# ── Delete ────────────────────────────────────────────────────────────


def test_delete_lora_soft_deletes(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    with ctx.db() as session:
        lora = create_user_lora(session, USER_A, "Bye", "bye")
        session.commit()
        lora_id = lora.id

    resp = client.delete(f"/api/loras/{lora_id}")
    assert resp.status_code == 200

    with ctx.db() as session:
        row = session.query(UserLora).filter_by(id=lora_id).first()
        assert row is not None
        assert row.deleted_at is not None

    resp = client.get("/api/loras")
    assert lora_id not in {r["id"] for r in resp.json()["loras"]}


def test_delete_lora_missing_returns_404(client_a: TestClient) -> None:
    resp = client_a.delete("/api/loras/missing")
    assert resp.status_code == 404


# ── Samples ───────────────────────────────────────────────────────────


def test_add_sample_from_own_take_copies_audio_and_take_version(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    take_id = make_take(ctx, audio=b"source take bytes")

    response = client.post(
        f"/api/loras/{lora_id}/samples/from-generation",
        json={"generation_id": take_id},
    )

    assert response.status_code == 200, response.text
    sample = response.json()
    assert sample["caption"] == "Warm tenor over piano"
    assert sample["lyrics"] == "A line from the take"
    stored_path = sample_stored_path(ctx, sample["id"])
    assert (ctx.audio_dir / stored_path).read_bytes() == b"source take bytes"
    assert stored_path != f"{USER_A}/{take_id}.mp3"


def test_add_sample_from_foreign_take_returns_404(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    _, ctx = client_and_ctx
    lora_id = make_lora(ctx, USER_B)
    take_id = make_take(ctx, owner_id=USER_A)
    client_b = client_for_user(ctx, USER_B)

    response = client_b.post(
        f"/api/loras/{lora_id}/samples/from-generation",
        json={"generation_id": take_id},
    )

    assert response.status_code == 404


def test_add_sample_from_unplayable_take_is_rejected(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    take_id = make_take(ctx, is_archived=True)

    response = client.post(
        f"/api/loras/{lora_id}/samples/from-generation",
        json={"generation_id": take_id},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Generation is not playable"


def test_add_sample_from_missing_take_returns_404(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    response = client.post(
        f"/api/loras/{lora_id}/samples/from-generation",
        json={"generation_id": "missing"},
    )

    assert response.status_code == 404


def test_add_sample_from_take_with_escaping_audio_path_returns_404(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    take_id = make_take(ctx)
    (ctx.audio_dir.parent / "secret.mp3").write_bytes(b"secret audio")
    with ctx.db() as session:
        session.get(Generation, take_id).mp3_path = "../secret.mp3"
        session.commit()

    response = client.post(
        f"/api/loras/{lora_id}/samples/from-generation",
        json={"generation_id": take_id},
    )

    assert response.status_code == 404
    assert not (ctx.audio_dir / "user_loras").exists()
    with ctx.db() as session:
        assert session.query(UserLoraSample).filter_by(user_lora_id=lora_id).count() == 0



def _files_outside_data_dir(root: Path) -> set[Path]:
    return {
        path for path in root.rglob("*")
        if path.is_file() and not path.is_relative_to(root / "data")
    }


@sample_routes
@pytest.mark.parametrize(
    "crafted_lora_id", ["..", "%2E%2E", "..%2F..%2F..%2Fetc", "%2E%2E%2F%2E%2E%2Foutside"],
)
def test_a_crafted_lora_id_adds_no_sample_and_writes_nothing(
    client_and_ctx: tuple[TestClient, AppContext], post_sample, crafted_lora_id: str,
) -> None:
    client, ctx = client_and_ctx
    make_lora(ctx)
    take_id = make_take(ctx)
    tmp_root = ctx.audio_dir.parent
    files_before = _files_outside_data_dir(tmp_root)

    response = post_sample(client, crafted_lora_id, take_id)

    assert response.status_code == 404
    assert _files_outside_data_dir(tmp_root) == files_before
    with ctx.db() as session:
        assert session.query(UserLoraSample).count() == 0


@sample_routes
def test_a_sample_target_resolving_outside_the_audio_dir_is_refused(
    client_and_ctx: tuple[TestClient, AppContext], post_sample,
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    take_id = make_take(ctx)
    outside = ctx.audio_dir.parent / "outside"
    outside.mkdir()
    (ctx.audio_dir / "user_loras").symlink_to(outside, target_is_directory=True)

    response = post_sample(client, lora_id, take_id)

    assert response.status_code == 404
    assert list(outside.rglob("*")) == []
    with ctx.db() as session:
        assert session.query(UserLoraSample).count() == 0


def test_versionless_own_take_is_listed_and_copied_with_empty_metadata(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    take_id = make_take(ctx, has_version=False, audio=b"reimported take")

    catalogue = client.get("/api/own-playable-takes")
    response = client.post(
        f"/api/loras/{lora_id}/samples/from-generation",
        json={"generation_id": take_id},
    )

    assert catalogue.status_code == 200
    assert catalogue.json()["takes"][0] == {
        "generation_id": take_id,
        "song_title": f"Take song {take_id}",
        "generation_number": 4,
        "audio_url": f"/audio/{USER_A}/{take_id}.mp3",
        "caption": "",
        "lyrics": "",
    }
    assert response.status_code == 200, response.text
    sample = response.json()
    assert sample["caption"] == ""
    assert sample["lyrics"] == ""
    stored_path = sample_stored_path(ctx, sample["id"])
    assert (ctx.audio_dir / stored_path).read_bytes() == b"reimported take"


def test_add_sample_from_generation_rejects_audio_path_payload(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    take_id = make_take(ctx)

    response = client.post(
        f"/api/loras/{lora_id}/samples/from-generation",
        json={"generation_id": take_id, "audio_path": "/etc/passwd"},
    )

    assert response.status_code == 422
    with ctx.db() as session:
        assert session.query(UserLoraSample).filter_by(user_lora_id=lora_id).count() == 0


def test_own_take_catalogue_only_returns_callers_playable_takes(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    own_take = make_take(ctx, take_id="own-take")
    make_take(ctx, owner_id=USER_B, take_id="foreign-take")
    make_take(ctx, take_id="archived-take", is_archived=True)

    response = client.get("/api/own-playable-takes")

    assert response.status_code == 200
    assert response.json() == {
        "takes": [{
            "generation_id": own_take,
            "song_title": "Take song own-take",
            "generation_number": 4,
            "audio_url": f"/audio/{USER_A}/own-take.mp3",
            "caption": "Warm tenor over piano",
            "lyrics": "A line from the take",
        }],
    }


def test_admin_cannot_browse_or_copy_another_users_takes(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    _, ctx = client_and_ctx
    lora_id = make_lora(ctx, USER_A)
    take_id = make_take(ctx)
    admin = client_for_user(ctx, "u-admin", role="admin")

    catalogue = admin.get("/api/own-playable-takes")
    response = admin.post(
        f"/api/loras/{lora_id}/samples/from-generation",
        json={"generation_id": take_id},
    )

    assert catalogue.status_code == 200
    assert catalogue.json() == {"takes": []}
    assert response.status_code == 404


def test_add_sample_happy_path(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    audio = b"RIFFxxxxWAVE" + b"\0" * 200
    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "chill verse", "lyrics": "oh yeah"},
        files={"audio": ("clip.wav", audio, "audio/wav")},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["caption"] == "chill verse"
    assert payload["lyrics"] == "oh yeah"
    assert "audio_path" not in payload
    stored_path = sample_stored_path(ctx, payload["id"])
    assert stored_path.endswith(".wav")
    assert (ctx.audio_dir / stored_path).read_bytes() == audio


def test_add_sample_rejects_wrong_extension(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("clip.ogg", b"oggg", "audio/ogg")},
    )
    assert resp.status_code == 422


def test_add_sample_rejects_empty_filename(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("", b"data", "audio/wav")},
    )
    assert resp.status_code == 422


def test_add_sample_rejects_empty_file(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("clip.wav", b"", "audio/wav")},
    )
    assert resp.status_code == 422


def test_add_sample_rejects_empty_caption(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "   ", "lyrics": "hello"},
        files={"audio": ("c.wav", b"abc" * 50, "audio/wav")},
    )
    assert resp.status_code == 422


def test_add_sample_rejects_empty_lyrics(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "cap", "lyrics": "   "},
        files={"audio": ("c.wav", b"abc" * 50, "audio/wav")},
    )
    assert resp.status_code == 422


def test_add_sample_rejects_oversize(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    big = b"\0" * (USER_LORA_SAMPLE_MAX_BYTES + 1)
    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("clip.wav", big, "audio/wav")},
    )
    assert resp.status_code == 413


@sample_routes
def test_add_sample_rejects_when_max_reached(
    client_and_ctx: tuple[TestClient, AppContext], post_sample,
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    take_id = make_take(ctx)
    with ctx.db() as session:
        for i in range(USER_LORA_MAX_SAMPLES):
            add_user_lora_sample(
                session, lora_id, f"p{i}.wav",
                caption=f"c{i}", lyrics=f"l{i}",
            )
        session.commit()

    resp = post_sample(client, lora_id, take_id)

    assert resp.status_code == 409
    with ctx.db() as session:
        assert (
            session.query(UserLoraSample).filter_by(user_lora_id=lora_id).count()
            == USER_LORA_MAX_SAMPLES
        )


def test_add_sample_rejected_on_active_status(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        update_user_lora(session, lora_id, status=LoraStatus.TRAINING)
        session.commit()

    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("c.wav", b"abc" * 50, "audio/wav")},
    )
    assert resp.status_code == 409


def test_add_sample_rejected_on_deleted_lora(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        from songmaker_cli.db.queries.loras import soft_delete_user_lora
        soft_delete_user_lora(session, lora_id)
        session.commit()

    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("c.wav", b"abc" * 50, "audio/wav")},
    )
    assert resp.status_code == 409


def test_add_sample_rollback_on_write_failure(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    with (
        patch("shutil.copyfileobj", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        client.post(
            f"/api/loras/{lora_id}/samples",
            data={"caption": "c", "lyrics": "l"},
            files={"audio": ("c.wav", b"abc" * 50, "audio/wav")},
        )
    with ctx.db() as session:
        count = session.query(UserLoraSample).filter_by(user_lora_id=lora_id).count()
    assert count == 0
    assert [path for path in ctx.audio_dir.rglob("*") if path.is_file()] == []


def test_add_sample_missing_lora_404(client_a: TestClient) -> None:
    resp = client_a.post(
        "/api/loras/missing/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("c.wav", b"abc" * 50, "audio/wav")},
    )
    assert resp.status_code == 404


def test_add_sample_cross_user_404(client_and_ctx: tuple[TestClient, AppContext]) -> None:
    client_a, ctx = client_and_ctx
    lora_id = make_lora(ctx, USER_A)

    app_b = make_router_app(ctx, user=make_authenticated_user(USER_B))
    client_b = web_client(app_b)
    resp = client_b.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("c.wav", b"abc" * 50, "audio/wav")},
    )
    assert resp.status_code == 404


# ── Patch sample ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("field", "other_field"), [("caption", "lyrics"), ("lyrics", "caption")],
)
def test_patch_sample_saves_one_field_while_the_other_is_still_empty(
    client_and_ctx: tuple[TestClient, AppContext], field: str, other_field: str,
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        sample = add_user_lora_sample(session, lora_id, "a/1.wav", caption="", lyrics="")
        session.commit()
        sample_id = sample.id

    resp = client.patch(
        f"/api/loras/{lora_id}/samples/{sample_id}", json={field: "entered"},
    )

    assert resp.status_code == 200
    with ctx.db() as session:
        stored = session.get(UserLoraSample, sample_id)
        assert getattr(stored, field) == "entered"
        assert getattr(stored, other_field) == ""


def test_patch_sample_reorders_positions(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        s1 = add_user_lora_sample(session, lora_id, "a/1.wav", caption="c", lyrics="l")
        s2 = add_user_lora_sample(session, lora_id, "a/2.wav", caption="c", lyrics="l")
        s3 = add_user_lora_sample(session, lora_id, "a/3.wav", caption="c", lyrics="l")
        session.commit()
        s1_id, s2_id, s3_id = s1.id, s2.id, s3.id

    resp = client.patch(
        f"/api/loras/{lora_id}/samples/{s1_id}",
        json={"position": 2},
    )
    assert resp.status_code == 200
    with ctx.db() as session:
        positions = {
            s.id: s.position
            for s in session.query(UserLoraSample).filter_by(user_lora_id=lora_id).all()
        }
    assert positions[s2_id] == 0
    assert positions[s3_id] == 1
    assert positions[s1_id] == 2


@pytest.mark.parametrize("field", ["caption", "lyrics"])
def test_patch_sample_blank_field_rejected(
    client_and_ctx: tuple[TestClient, AppContext], field: str,
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        sample = add_user_lora_sample(session, lora_id, "a/1.wav", caption="c", lyrics="l")
        session.commit()
        sample_id = sample.id

    resp = client.patch(
        f"/api/loras/{lora_id}/samples/{sample_id}", json={field: "   "},
    )
    assert resp.status_code == 422


def test_patch_sample_lora_mismatch_404(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        other = create_user_lora(session, USER_A, "Other", "other")
        sample = add_user_lora_sample(
            session, other.id, "a/1.wav", caption="c", lyrics="l",
        )
        session.commit()
        sample_id = sample.id

    resp = client.patch(
        f"/api/loras/{lora_id}/samples/{sample_id}",
        json={"caption": "x"},
    )
    assert resp.status_code == 404


def test_patch_sample_missing_404(client_a: TestClient) -> None:
    resp = client_a.patch(
        "/api/loras/any/samples/missing",
        json={"caption": "x"},
    )
    assert resp.status_code == 404


def test_patch_sample_cross_user_404(client_and_ctx: tuple[TestClient, AppContext]) -> None:
    client_a, ctx = client_and_ctx
    lora_id = make_lora(ctx, USER_A)
    with ctx.db() as session:
        sample = add_user_lora_sample(
            session, lora_id, "a/1.wav", caption="c", lyrics="l",
        )
        session.commit()
        sample_id = sample.id

    app_b = make_router_app(ctx, user=make_authenticated_user(USER_B))
    client_b = web_client(app_b)
    resp = client_b.patch(
        f"/api/loras/{lora_id}/samples/{sample_id}",
        json={"caption": "x"},
    )
    assert resp.status_code == 404


# ── Delete sample ─────────────────────────────────────────────────────


def test_delete_sample_removes_row_and_file(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)

    resp = client.post(
        f"/api/loras/{lora_id}/samples",
        data={"caption": "c", "lyrics": "l"},
        files={"audio": ("c.wav", b"abc" * 100, "audio/wav")},
    )
    assert resp.status_code == 200
    sample = resp.json()
    file_path = ctx.audio_dir / sample_stored_path(ctx, sample["id"])
    assert file_path.exists()

    resp = client.delete(f"/api/loras/{lora_id}/samples/{sample['id']}")
    assert resp.status_code == 200
    assert not file_path.exists()

    with ctx.db() as session:
        assert (
            session.query(UserLoraSample).filter_by(id=sample["id"]).first() is None
        )


def test_delete_sample_unlink_failure_is_logged(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        sample = add_user_lora_sample(
            session, lora_id, "nonexistent/path.wav", caption="c", lyrics="l",
        )
        session.commit()
        sample_id = sample.id

    with patch("pathlib.Path.unlink", side_effect=OSError("boom")):
        resp = client.delete(f"/api/loras/{lora_id}/samples/{sample_id}")
    assert resp.status_code == 200


def test_delete_sample_active_parent_rejected(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        sample = add_user_lora_sample(
            session, lora_id, "a/1.wav", caption="c", lyrics="l",
        )
        update_user_lora(session, lora_id, status=LoraStatus.TRAINING)
        session.commit()
        sample_id = sample.id

    resp = client.delete(f"/api/loras/{lora_id}/samples/{sample_id}")
    assert resp.status_code == 409


def test_delete_sample_mismatched_lora_404(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        other = create_user_lora(session, USER_A, "Other", "other")
        sample = add_user_lora_sample(
            session, other.id, "a/1.wav", caption="c", lyrics="l",
        )
        session.commit()
        sample_id = sample.id

    resp = client.delete(f"/api/loras/{lora_id}/samples/{sample_id}")
    assert resp.status_code == 404


def test_delete_sample_missing_404(client_a: TestClient) -> None:
    resp = client_a.delete("/api/loras/any/samples/missing")
    assert resp.status_code == 404


def test_delete_sample_cross_user_404(client_and_ctx: tuple[TestClient, AppContext]) -> None:
    client_a, ctx = client_and_ctx
    lora_id = make_lora(ctx, USER_A)
    with ctx.db() as session:
        sample = add_user_lora_sample(
            session, lora_id, "a/1.wav", caption="c", lyrics="l",
        )
        session.commit()
        sample_id = sample.id

    app_b = make_router_app(ctx, user=make_authenticated_user(USER_B))
    client_b = web_client(app_b)
    resp = client_b.delete(f"/api/loras/{lora_id}/samples/{sample_id}")
    assert resp.status_code == 404


# ── Hear sample ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("user_id", "role", "asked_voice", "asked_sample"),
    [
        (USER_B, "user", "own", "own"),
        ("u-admin", "admin", "own", "own"),
        (USER_A, "user", "own", "unknown"),
        (USER_A, "user", "other", "own"),
        (USER_A, "user", "unknown", "own"),
    ],
    ids=[
        "another-person", "admin", "unknown-sample", "sample-of-another-voice", "unknown-voice",
    ],
)
def test_a_sample_nobody_may_hear_at_that_address_answers_sample_not_found(
    client_and_ctx: tuple[TestClient, AppContext],
    user_id: str, role: str, asked_voice: str, asked_sample: str,
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        other_id = create_user_lora(session, USER_A, "Other", "other").id
        session.commit()
    sample_id = post_sample_upload(client, lora_id, "").json()["id"]
    voices = {"own": lora_id, "other": other_id, "unknown": "no-such-voice"}
    samples = {"own": sample_id, "unknown": "no-such-sample"}

    response = client_for_user(ctx, user_id, role=role).get(
        sample_audio_url(voices[asked_voice], samples[asked_sample]),
    )

    assert response.status_code == 404
    assert response.json()["message"]["key"] == "voiceRefusal.sampleNotFound"


def test_a_sample_of_a_voice_in_training_still_plays(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    sample_id = post_sample_upload(client, lora_id, "").json()["id"]
    with ctx.db() as session:
        update_user_lora(session, lora_id, status=LoraStatus.TRAINING)
        session.commit()

    response = client.get(sample_audio_url(lora_id, sample_id))

    assert response.status_code == 200


# ── Training preflight ────────────────────────────────────────────────


def _seed_trainable_lora(ctx: AppContext) -> str:
    with ctx.db() as session:
        lora = create_user_lora(session, USER_A, "Trainable", "trainable")
        for i in range(3):
            add_user_lora_sample(
                session, lora.id, f"a/{i}.wav",
                caption=f"caption {i}", lyrics=f"lyrics {i}",
            )
        session.commit()
        return lora.id


@pytest.mark.parametrize(
    "body",
    [None, {}, {"model": None}, {"model": "no-such-model"}],
    ids=["no-body", "missing-model", "null-model", "unknown-model"],
)
def test_train_refuses_a_missing_or_unknown_model_and_queues_nothing(
    client_and_ctx: tuple[TestClient, AppContext], body: dict | None,
) -> None:
    client, ctx = client_and_ctx
    lora_id = _seed_trainable_lora(ctx)

    response = client.post(f"/api/loras/{lora_id}/train", json=body)

    assert response.status_code == 422
    with ctx.db() as session:
        assert session.query(Job).count() == 0
        assert session.get_one(UserLora, lora_id).status == LoraStatus.DRAFT


@pytest.mark.parametrize("model", MODEL_AVAILABLE_MODES)
def test_every_model_songmaker_offers_can_be_picked_for_a_training(
    client_and_ctx: tuple[TestClient, AppContext], model: str,
) -> None:
    """Spec: REQ-MODEL-02 -- switched off or not, the picked model is the one queued."""
    client, ctx = client_and_ctx
    lora_id = _seed_trainable_lora(ctx)
    with ctx.db() as session:
        toggle_model(session, model, False)
        session.commit()

    response = _train(client, lora_id, model)

    assert response.status_code == 200
    assert response.json()["training_model"] == model
    with ctx.db() as session:
        job = session.query(Job).filter_by(id=response.json()["training_job_id"]).one()
        assert job.payload.target_mode == model


def test_the_voice_list_offers_every_model_in_order_and_says_which_are_on(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    """Spec: REQ-MODEL-02 -- a switched-off model is offered like every other."""
    client, ctx = client_and_ctx
    with ctx.db() as session:
        toggle_model(session, "xl-sft", False)
        toggle_model(session, "turbo", True)
        session.commit()

    models = client.get("/api/loras").json()["models"]

    assert [model["id"] for model in models] == list(MODEL_AVAILABLE_MODES)
    switched_on = {model["id"]: model["is_active"] for model in models}
    assert switched_on["turbo"] is True
    assert switched_on["xl-sft"] is False


def test_each_voice_names_the_model_of_its_last_training(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    tried = _seed_trainable_lora(ctx)
    assert _train(client, tried, "xl-base").status_code == 200
    with ctx.db() as session:
        never_trained = create_user_lora(session, USER_A, "New", "new").id
        trained_before = create_user_lora(
            session, USER_A, "Old", "old", model_mode="turbo",
        ).id
        update_user_lora(session, trained_before, storage_path="user_loras/a/old/lora")
        session.commit()

    listed = {row["id"]: row for row in client.get("/api/loras").json()["loras"]}

    expected = {tried: "xl-base", never_trained: None, trained_before: "turbo"}
    assert {lora_id: row["training_model"] for lora_id, row in listed.items()} == expected
    assert {
        lora_id: client.get(f"/api/loras/{lora_id}").json()["training_model"]
        for lora_id in expected
    } == expected


@pytest.mark.parametrize("status", [LoraStatus.QUEUED, LoraStatus.TRAINING])
@pytest.mark.parametrize(
    ("method", "path", "body", "key"),
    [
        pytest.param(
            "PATCH", "/api/loras/{lora}/samples/{sample}", {"caption": "x"},
            "voiceRefusal.modifyDuringTraining", id="modify",
        ),
        pytest.param(
            "DELETE", "/api/loras/{lora}", None,
            "voiceRefusal.deleteDuringTraining", id="delete",
        ),
        pytest.param(
            "POST", "/api/loras/{lora}/train", {"model": "sft"},
            "voiceRefusal.alreadyTraining", id="train",
        ),
    ],
)
def test_a_voice_in_training_refuses_a_change_without_naming_its_status(
    client_and_ctx: tuple[TestClient, AppContext],
    status: LoraStatus, method: str, path: str, body: dict | None, key: str,
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        sample_id = add_user_lora_sample(
            session, lora_id, "a/1.wav", caption="c", lyrics="l",
        ).id
        update_user_lora(session, lora_id, status=status)
        session.commit()

    response = client.request(method, path.format(lora=lora_id, sample=sample_id), json=body)

    assert response.status_code == 409
    assert response.json()["message"] == {"key": key, "values": {}}
    assert "LoRA" not in response.json()["detail"]


@pytest.mark.parametrize(
    ("job_status", "voice_status", "cancelled"),
    [
        pytest.param(JobStatus.CANCELLED, LoraStatus.TRAINING, True, id="cancelled-still-stopping"),
        pytest.param(JobStatus.CANCELLED, LoraStatus.DRAFT, True, id="cancelled-and-stopped"),
        pytest.param(JobStatus.CANCELLED, LoraStatus.READY, True, id="cancelled-old-model-kept"),
        pytest.param(JobStatus.FAILED, LoraStatus.FAILED, False, id="failed"),
        pytest.param(JobStatus.COMPLETED, LoraStatus.READY, False, id="completed"),
        pytest.param(None, LoraStatus.DRAFT, False, id="never-trained"),
    ],
)
def test_a_voice_says_whether_its_last_training_was_cancelled(
    client_and_ctx: tuple[TestClient, AppContext],
    job_status: JobStatus | None, voice_status: LoraStatus, cancelled: bool,
) -> None:
    client, ctx = client_and_ctx
    lora_id = _seed_trainable_lora(ctx)
    if job_status is not None:
        job_id = _train(client, lora_id).json()["training_job_id"]
        with ctx.db() as session:
            update_job_status(session, job_id, JobStatusUpdate(job_status))
            update_user_lora(session, lora_id, status=voice_status)
            session.commit()

    listed = client.get("/api/loras").json()["loras"]
    read = client.get(f"/api/loras/{lora_id}").json()

    assert [voice["training_cancelled"] for voice in listed] == [cancelled]
    assert read["training_cancelled"] is cancelled


def test_train_rejects_below_min_samples(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        add_user_lora_sample(
            session, lora_id, "a/1.wav", caption="c", lyrics="l",
        )
        session.commit()

    resp = _train(client, lora_id)
    assert resp.status_code == 422


def test_train_rejects_when_caption_or_lyrics_empty(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = make_lora(ctx)
    with ctx.db() as session:
        add_user_lora_sample(session, lora_id, "a/1.wav", caption="c", lyrics="l")
        add_user_lora_sample(session, lora_id, "a/2.wav", caption="c", lyrics="l")
        add_user_lora_sample(session, lora_id, "a/3.wav", caption="", lyrics="l")
        session.commit()

    resp = _train(client, lora_id)
    assert resp.status_code == 422


def test_train_returns_named_training_queue_limit_error(
    client_and_ctx: tuple[TestClient, AppContext], monkeypatch: pytest.MonkeyPatch,
    fresh_settings,
) -> None:
    client, ctx = client_and_ctx
    monkeypatch.setenv("MAX_QUEUED_LORA_TRAINING_JOBS", "1")
    lora_id = _seed_trainable_lora(ctx)
    with ctx.db() as session:
        session.add(Job(
            id="already-waiting", type="lora_training", status=JobStatus.QUEUED,
        ))
        session.commit()

    response = _train(client, lora_id)

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Training queue is full\n"
        "1 trainings are already waiting. Try again when one training starts or finishes.",
        "message": {"key": "voiceRefusal.trainingQueueFull", "values": {"waiting": "1"}},
    }


def test_train_rejects_when_soft_deleted(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = _seed_trainable_lora(ctx)
    with ctx.db() as session:
        from songmaker_cli.db.queries.loras import soft_delete_user_lora
        soft_delete_user_lora(session, lora_id)
        session.commit()

    resp = _train(client, lora_id)
    assert resp.status_code == 404


def test_train_happy_path_queues_wakes_and_audits(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    client, ctx = client_and_ctx
    lora_id = _seed_trainable_lora(ctx)

    publish = AsyncMock()
    with patch.object(ctx.wake_channel, "publish", publish):
        resp = _train(client, lora_id)

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == LoraStatus.QUEUED
    assert data["training_job_id"]
    publish.assert_awaited_once_with(JobQueue.MUSIC)

    with ctx.db() as session:
        job = session.query(Job).filter_by(id=data["training_job_id"]).first()
        assert job is not None
        assert job.type == "lora_training"
        assert job.payload.lora_id == lora_id

        from songmaker_cli.db.models import AuditLog
        audits = session.query(AuditLog).filter_by(
            action="train_lora", resource_id=lora_id,
        ).all()
        assert len(audits) == 1


def test_a_voice_is_queued_for_training_though_its_wake_cannot_be_sent(
    client_and_ctx: tuple[TestClient, AppContext],
) -> None:
    """The committed row is the queue entry: a Redis that is down only costs the wake."""
    client, ctx = client_and_ctx
    lora_id = _seed_trainable_lora(ctx)

    refused = AsyncMock(side_effect=StoreError("redis down", outage=True))
    with patch.object(ctx.wake_channel, "publish", refused):
        resp = _train(client, lora_id)

    assert (resp.status_code, resp.json()["status"]) == (200, LoraStatus.QUEUED)
    with ctx.db() as session:
        job = session.query(Job).filter_by(id=resp.json()["training_job_id"]).one()
        assert job.status == JobStatus.QUEUED


def test_train_missing_lora_404(client_a: TestClient) -> None:
    resp = _train(client_a, "missing")
    assert resp.status_code == 404
