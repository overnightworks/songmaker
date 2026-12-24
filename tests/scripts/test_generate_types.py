"""Tests for the FastAPI API type generator."""

from __future__ import annotations

import sys
from enum import Enum
from pathlib import Path
from typing import Annotated, Literal

import generate_types
import pytest
from fastapi import APIRouter
from pydantic import BaseModel, Field

from songmaker_cli import constants
from songmaker_cli.api_models import BulkDeleteResponse
from songmaker_cli.generation_params import BaseGenerationParams
from songmaker_cli.whisper_cues import WhisperCue
from songmaker_cli.words import Message

pytestmark = pytest.mark.integration


class SeededChild(BaseModel):
    label: str


class SeededRequest(BaseModel):
    children: list[SeededChild | str]


class ExcludedFieldModel(BaseModel):
    label: str
    host_only_handle: str | None = Field(default=None, exclude=True)


class SeededResponse(BaseModel):
    child: SeededChild


class DiscriminatedAlbumHit(BaseModel):
    type: Literal["album"] = "album"


class DiscriminatedSongHit(BaseModel):
    type: Literal["song"] = "song"


DiscriminatedHit = Annotated[
    DiscriminatedAlbumHit | DiscriminatedSongHit,
    Field(discriminator="type"),
]


class DiscriminatedHitResponse(BaseModel):
    items: list[DiscriminatedHit]


def test_check_detects_seeded_route_models_and_accepts_generated_types(
    tmp_path: Path,
    capsys,
) -> None:
    router = APIRouter()

    @router.post("/seed", response_model=SeededResponse)
    async def seed(request: SeededRequest) -> SeededResponse:
        return SeededResponse(child=request.children[0])

    result = generate_types.generate((router,))
    output_path = tmp_path / "types.ts"
    output_path.write_text(generate_types.HEADER)

    assert not generate_types.check_generated_types(result, output_path)
    failed_output = capsys.readouterr().out
    assert "Checked 3 API models (3 from FastAPI routes, 0 from api_models exports" in failed_output
    assert "out of sync" in failed_output
    assert "SeededResponse" in failed_output
    assert "export interface SeededResponse" in result.content
    assert "export interface SeededRequest" in result.content
    assert "children: (SeededChild | string)[]" in result.content

    output_path.write_text(result.content)

    assert generate_types.check_generated_types(result, output_path)
    checked_output = capsys.readouterr().out
    assert (
        "Checked 3 API models (3 from FastAPI routes, 0 from api_models exports" in checked_output
    )


class Flavor(Enum):
    SWEET = "sweet"
    SOUR = "sour"


type NumberList = list[int]


@pytest.mark.parametrize(
    ("annotation", "typescript"),
    [
        (list[DiscriminatedHit], "(DiscriminatedAlbumHit | DiscriminatedSongHit)[]"),
        (str | None, "string | null"),
        (int | str, "number | string"),
        (list[Annotated[int, Field(ge=0)]], "number[]"),
        (Annotated[bool, Field()], "boolean"),
        (dict[str, float], "Record<string, number>"),
        (dict, "Record<string, unknown>"),
        (Literal["draft", 3], "'draft' | 3"),
        (Flavor, "'sweet' | 'sour'"),
        (list[Flavor], "('sweet' | 'sour')[]"),
        (NumberList, "number[]"),
        (SeededChild, "SeededChild"),
    ],
)
def test_translates_python_annotation_to_typescript(annotation: object, typescript: str) -> None:
    """defect:#1499 -- each supported Python annotation becomes its TypeScript type."""
    assert generate_types._py_type_to_ts(annotation) == typescript


def test_refuses_an_annotation_without_a_typescript_counterpart() -> None:
    """defect:#1499 -- an annotation with no TypeScript counterpart raises TypeScriptTypeError."""
    with pytest.raises(generate_types.TypeScriptTypeError, match="unsupported Python annotation"):
        generate_types._py_type_to_ts(bytes)


class WordedResponse(BaseModel):
    message: Message | None = None


def test_a_response_with_a_message_names_the_loaders_type_instead_of_declaring_one() -> None:
    router = APIRouter()

    @router.get("/worded", response_model=WordedResponse)
    async def worded() -> WordedResponse:
        return WordedResponse()

    content = generate_types.generate((router,)).content

    assert "import type { Message } from '#lib/utils/page-words.ts';" in content
    assert "message?: Message | null;" in content
    assert "interface Message " not in content


def test_generates_shared_repaint_mode_alias() -> None:
    from songmaker_cli.generation_params import (
        BaseGenerationParams,
        RepaintTaskParams,
        StoredGenerationParams,
    )

    result = generate_types.generate(())

    assert "export type RepaintMode = 'conservative' | 'balanced' | 'aggressive';" in result.content
    for model in (BaseGenerationParams, RepaintTaskParams, StoredGenerationParams):
        assert "repaint_mode?: RepaintMode | null;" in generate_types._model_to_interface(model)


def test_a_field_the_model_never_serializes_is_skipped() -> None:
    """defect:#1856 -- a field the model never serializes stays out of the TypeScript."""
    interface = generate_types._model_to_interface(ExcludedFieldModel)

    assert "label: string;" in interface
    assert "host_only_handle" not in interface


def test_exempts_internal_routes_and_reports_their_count() -> None:
    router = APIRouter()

    @router.post("/api/internal/worker")
    async def register_worker(request: SeededRequest) -> None:
        del request

    result = generate_types.generate((router,))

    assert SeededRequest not in result.models
    assert "1 exempt routes" in generate_types._checked_message(result)


def test_discovers_routes_from_included_routers() -> None:
    nested_router = APIRouter(prefix="/nested")

    @nested_router.post("/seed", response_model=SeededResponse)
    async def seed(request: SeededRequest) -> SeededResponse:
        return SeededResponse(child=request.children[0])

    aggregate_router = APIRouter(prefix="/api")
    aggregate_router.include_router(nested_router)

    result = generate_types.generate((aggregate_router,))

    assert result.route_models == 3
    assert {SeededChild, SeededRequest, SeededResponse} <= set(result.models)


def test_route_routers_discover_every_openapi_path_in_the_real_app(
    tmp_path: Path, pg_factory,
) -> None:
    from support.web_app import make_test_app

    client, _ = make_test_app(tmp_path, factory=pg_factory)
    discovered_route_paths = {
        route.path.replace(":path", "")
        for router in generate_types._route_routers()
        for route in generate_types._complete_router_routes(router)
        if route.include_in_schema
    }

    assert discovered_route_paths == set(client.app.openapi()["paths"])


@pytest.mark.parametrize("arguments", (["generate_types.py", "--check"], ["generate_types.py"]))
def test_route_introspection_failure_exits_without_writing_types(
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_path = tmp_path / "types.ts"
    output_path.write_text("existing types")

    def unavailable_routers() -> tuple[APIRouter, ...]:
        raise ModuleNotFoundError("router module is unavailable")

    monkeypatch.setattr(generate_types, "OUTPUT_PATH", output_path)
    monkeypatch.setattr(generate_types, "_route_routers", unavailable_routers)
    monkeypatch.setattr(sys, "argv", arguments)

    with pytest.raises(SystemExit) as error:
        generate_types.main()

    assert error.value.code == 1
    assert output_path.read_text() == "existing types"
    error_output = capsys.readouterr().out
    assert "FAIL: route introspection unavailable: router module is unavailable" in error_output


def test_incomplete_router_introspection_fails_without_an_out_of_sync_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_path = tmp_path / "types.ts"
    output_path.write_text("existing types")
    empty_router = APIRouter(prefix="/api")

    monkeypatch.setattr(generate_types, "OUTPUT_PATH", output_path)
    monkeypatch.setattr(generate_types, "_route_routers", lambda: (empty_router,))

    with pytest.raises(SystemExit) as error:
        generate_types.main()

    assert error.value.code == 1
    assert output_path.read_text() == "existing types"
    error_output = capsys.readouterr().out
    assert "FAIL: route introspection incomplete:" in error_output
    assert "router '/api' has no HTTP API routes" in error_output
    assert "out of sync" not in error_output


def test_non_route_import_errors_keep_their_original_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_path = tmp_path / "types.ts"
    output_path.write_text("existing types")

    def unavailable_exports() -> tuple[set[type[BaseModel]], int]:
        raise ImportError("api model exports are unavailable")

    monkeypatch.setattr(generate_types, "OUTPUT_PATH", output_path)
    monkeypatch.setattr(generate_types, "_route_routers", lambda: ())
    monkeypatch.setattr(generate_types, "_exported_models", unavailable_exports)

    with pytest.raises(ImportError, match="api model exports are unavailable"):
        generate_types.main()

    assert output_path.read_text() == "existing types"
    assert "route introspection unavailable" not in capsys.readouterr().out


@pytest.mark.parametrize("arguments", (["generate_types.py", "--check"], ["generate_types.py"]))
def test_routed_model_outside_api_models_fails_without_writing_types(
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_path = tmp_path / "types.ts"
    router = APIRouter()

    @router.get("/api/seeded", response_model=SeededResponse)
    async def read_seeded() -> None:
        return None

    monkeypatch.setattr(generate_types, "OUTPUT_PATH", output_path)
    monkeypatch.setattr(generate_types, "_route_routers", lambda: (router,))
    monkeypatch.setattr(sys, "argv", arguments)

    with pytest.raises(SystemExit) as error:
        generate_types.main()

    assert error.value.code == 1
    assert not output_path.exists()
    assert "SeededResponse" in capsys.readouterr().out


@pytest.mark.parametrize(
    "model",
    (BulkDeleteResponse, BaseGenerationParams, WhisperCue),
)
def test_model_homes_are_api_models_or_a_named_exemption(model: type[BaseModel]) -> None:
    assert generate_types.models_outside_api_models((model,)) == ()


def test_the_real_health_router_generates_no_health_model() -> None:
    from songmaker_cli.api_models.release import ReleaseInfo
    from songmaker_cli.health_api import router as health_router

    result = generate_types.generate((health_router,))

    assert {model.__name__ for model in result.models} <= {ReleaseInfo.__name__}


def test_a_listed_constant_is_written_with_the_servers_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        generate_types, "SHARED_CONSTANTS", ("COWRITER_MAX_SUMMARY_CHARS", "APP_NAME"),
    )

    content = generate_types.generate(()).content

    number = constants.COWRITER_MAX_SUMMARY_CHARS
    assert f"export const COWRITER_MAX_SUMMARY_CHARS = {number};" in content
    assert f"export const APP_NAME = '{constants.APP_NAME}';" in content


@pytest.mark.parametrize(
    ("name", "error"),
    (
        ("NO_SUCH_CONSTANT", AttributeError),
        ("USER_LORA_AUDIO_EXTENSIONS", generate_types.TypeScriptTypeError),
    ),
    ids=("unknown-name", "neither-number-nor-text"),
)
def test_refuses_a_listed_constant_it_cannot_write(
    name: str,
    error: type[Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(generate_types, "SHARED_CONSTANTS", (name,))

    with pytest.raises(error, match=name):
        generate_types.generate(())
