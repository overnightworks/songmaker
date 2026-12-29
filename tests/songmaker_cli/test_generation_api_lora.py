"""Integration tests: user_lora_id flows from request → version → config."""

from __future__ import annotations

import pytest
from support.web_app import make_authenticated_user, make_router_app, make_router_ctx, web_client

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME
from songmaker_cli.api_helpers import check_lora_ready_for_generation
from songmaker_cli.constants import LoraStatus
from songmaker_cli.db.models import Album, Song, User, UserLora, Version
from songmaker_cli.db.queries.loras import create_user_lora, update_user_lora
from songmaker_cli.generation_params import (
    BaseGenerationParams,
    StoredGenerationParams,
)
from songmaker_cli.jobs._runtime import (
    USER_LORA_UNAVAILABLE,
    GenerationSetupError,
    sanitize_error,
)
from songmaker_cli.jobs.generation_inputs import voice_adapter
from songmaker_cli.jobs.take_persistence import extract_user_lora_id
from songmaker_cli.words import SOURCE_LANGUAGE, message_text, text

pytestmark = pytest.mark.integration


USER_A = "u-alice"
USER_B = "u-bob"


@pytest.fixture
def db_factory(pg_factory):
    with pg_factory() as session:
        session.add(User(id=USER_A, username="alice"))
        session.add(User(id=USER_B, username="bob"))
        session.commit()
    return pg_factory


def _make_ready_lora(
    db_factory,
    user_id: str,
    storage_path: str = "user_loras/u/l/lora",
    model_mode: str = "sft",
) -> str:
    with db_factory() as session:
        lora = create_user_lora(
            session, user_id, "voice", "voice", model_mode=model_mode,
        )
        update_user_lora(
            session, lora.id, status=LoraStatus.READY, storage_path=storage_path,
        )
        session.commit()
        return lora.id


def test_user_lora_id_accepted_on_base_generation_params() -> None:
    params = BaseGenerationParams.model_validate({"user_lora_id": "abc-123"})
    assert params.user_lora_id == "abc-123"


def test_user_lora_id_persisted_on_stored_generation_params() -> None:
    stored = StoredGenerationParams(user_lora_id="abc-123", bpm=120)
    dumped = stored.model_dump(exclude_none=True)
    assert dumped["user_lora_id"] == "abc-123"


def test_extract_user_lora_id_from_pydantic() -> None:
    params = BaseGenerationParams(user_lora_id="L")
    assert extract_user_lora_id(params) == "L"


def test_extract_user_lora_id_from_dict() -> None:
    assert extract_user_lora_id({"user_lora_id": "L"}) == "L"


def test_extract_user_lora_id_from_none() -> None:
    assert extract_user_lora_id(None) is None


def test_extract_user_lora_id_from_invalid() -> None:
    assert extract_user_lora_id({"not_a_field": 1, "user_lora_id": 42}) is None


def test_check_lora_ready_accepts_ready_lora(db_factory) -> None:
    lora_id = _make_ready_lora(db_factory, USER_A)
    with db_factory() as session:
        lora = check_lora_ready_for_generation(session, lora_id, make_authenticated_user(USER_A))
        assert lora is not None
        assert lora.id == lora_id


def test_check_lora_ready_none_is_noop(db_factory) -> None:
    with db_factory() as session:
        assert (
            check_lora_ready_for_generation(session, None, make_authenticated_user(USER_A)) is None
        )


def test_check_lora_ready_rejects_non_ready(db_factory) -> None:
    from fastapi import HTTPException

    with db_factory() as session:
        lora = create_user_lora(session, USER_A, "x", "x")
        lora_id = lora.id
        session.commit()

    with db_factory() as session:
        auth = make_authenticated_user(USER_A)
        with pytest.raises(HTTPException) as exc:
            check_lora_ready_for_generation(session, lora_id, auth)
    assert exc.value.status_code == 422
    assert exc.value.detail == text(SOURCE_LANGUAGE, "voiceRefusal.notReady")


def test_check_lora_ready_rejects_deleted(db_factory) -> None:
    from datetime import datetime, timezone

    from fastapi import HTTPException

    lora_id = _make_ready_lora(db_factory, USER_A)
    with db_factory() as session:
        lora = session.query(UserLora).filter_by(id=lora_id).first()
        lora.deleted_at = datetime.now(timezone.utc)
        session.commit()
    with db_factory() as session:
        auth = make_authenticated_user(USER_A)
        with pytest.raises(HTTPException) as exc:
            check_lora_ready_for_generation(session, lora_id, auth)
    assert exc.value.status_code == 422


def test_check_lora_ready_rejects_cross_user(db_factory) -> None:
    from fastapi import HTTPException

    lora_id = _make_ready_lora(db_factory, USER_A)
    with db_factory() as session:
        auth = make_authenticated_user(USER_B)
        with pytest.raises(HTTPException) as exc:
            check_lora_ready_for_generation(session, lora_id, auth)
    assert exc.value.status_code == 404


def test_check_lora_ready_admin_cannot_access_another_users_lora(db_factory) -> None:
    from fastapi import HTTPException

    lora_id = _make_ready_lora(db_factory, USER_A)
    with db_factory() as session:
        auth = make_authenticated_user(USER_B, role="admin")
        with pytest.raises(HTTPException) as exc:
            check_lora_ready_for_generation(session, lora_id, auth)
    assert exc.value.status_code == 404


def test_check_lora_ready_404_when_missing(db_factory) -> None:
    from fastapi import HTTPException

    with db_factory() as session:
        auth = make_authenticated_user(USER_A)
        with pytest.raises(HTTPException) as exc:
            check_lora_ready_for_generation(session, "does-not-exist", auth)
    assert exc.value.status_code == 404


def test_a_ready_voice_names_its_adapter_file_below_the_audio_root(db_factory) -> None:
    lora_id = _make_ready_lora(db_factory, USER_A, "user_loras/alice/L/lora")
    params = BaseGenerationParams(user_lora_id=lora_id)

    adapter = voice_adapter(db_factory, params, USER_A, "sft")

    assert adapter == f"user_loras/alice/L/lora/{LOKR_WEIGHTS_FILENAME}"


def _unavailable_sentence() -> str:
    return message_text(SOURCE_LANGUAGE, USER_LORA_UNAVAILABLE)


@pytest.mark.parametrize(
    "lora_state",
    ["missing", "deleted", "not_ready", "wrong_model_mode"],
)
def test_an_unavailable_voice_is_refused(
    db_factory, lora_state: str,
) -> None:
    if lora_state == "missing":
        lora_id = "missing"
    else:
        model_mode = "turbo" if lora_state == "wrong_model_mode" else "sft"
        lora_id = _make_ready_lora(db_factory, USER_A, model_mode=model_mode)
        if lora_state == "deleted":
            from datetime import datetime, timezone

            with db_factory() as session:
                lora = session.get(UserLora, lora_id)
                assert lora is not None
                lora.deleted_at = datetime.now(timezone.utc)
                session.commit()
        elif lora_state == "not_ready":
            with db_factory() as session:
                update_user_lora(session, lora_id, status=LoraStatus.TRAINING)
                session.commit()

    params = BaseGenerationParams(user_lora_id=lora_id)
    with pytest.raises(GenerationSetupError, match=_unavailable_sentence()):
        voice_adapter(db_factory, params, USER_A, "sft")


def test_another_users_voice_is_refused(db_factory) -> None:
    lora_id = _make_ready_lora(db_factory, USER_B)
    params = BaseGenerationParams(user_lora_id=lora_id)

    with pytest.raises(GenerationSetupError, match=_unavailable_sentence()):
        voice_adapter(db_factory, params, USER_A, "sft")


def test_unavailable_voice_setup_error_is_exposed_to_the_job() -> None:
    error = GenerationSetupError(USER_LORA_UNAVAILABLE)

    reason = sanitize_error(error, "job-1")
    assert message_text(SOURCE_LANGUAGE, reason) == _unavailable_sentence()


def test_without_a_chosen_voice_there_is_no_adapter(db_factory) -> None:
    assert voice_adapter(db_factory, BaseGenerationParams(), USER_A, "sft") is None


def test_generate_endpoint_rejects_foreign_lora_for_admin(tmp_path, pg_factory) -> None:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    with pg_factory() as session:
        session.add(User(id=USER_A, username="alice"))
        session.add(User(id=USER_B, username="bob", role="admin"))
        session.flush()
        lora = create_user_lora(session, USER_A, "voice", "voice")
        update_user_lora(
            session, lora.id, status=LoraStatus.READY, storage_path="user_loras/alice/voice",
        )
        session.add(Album(id="A1", title="A", artist="a", created_by=USER_A))
        session.flush()
        session.add(
            Song(id="S1", title="S", album_id="A1", track_number=1),
        )
        session.flush()
        session.add(
            Version(
                id="V1", song_id="S1", version_number=1,
                lyrics="la", prompt="pop", bpm=120, audio_duration=30,
                generation_params={"user_lora_id": lora.id},
            ),
        )
        session.commit()

    (tmp_path / "data").mkdir()
    app = make_router_app(
        make_router_ctx(tmp_path, db=pg_factory), user=make_authenticated_user(USER_B, role="admin")
    )
    client = web_client(app)

    resp = client.post("/api/songs/S1/generate", json={"count": 1, "model": "sft"})
    assert resp.status_code == 404
