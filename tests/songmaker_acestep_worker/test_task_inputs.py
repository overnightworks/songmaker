"""A generation's inputs enter the worker only as authenticated uploads into a bounded pool."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from support.wrapper_deps import INTERNAL_HEADERS, http_scope, input_ref, make_deps, run

from songmaker_acestep_engine.models import AceStepConfig
from songmaker_acestep_worker import task_inputs
from songmaker_acestep_worker.models import GenerationTaskResult
from songmaker_acestep_worker.settings import DEFAULT_INPUT_MAX_BYTES, DEFAULT_INPUT_POOL_MAX_BYTES
from songmaker_acestep_worker.task_inputs import InputPool, InputRef, InputRole, InputSuffix
from songmaker_acestep_worker.task_store import TaskStore
from songmaker_acestep_worker.wrapper import WorkerDeps, create_app
from songmaker_cli.constants import USER_LORA_MAX_SAMPLES, USER_LORA_SAMPLE_MAX_BYTES

_INPUT_BOUND = 64
_POOL_BOUND = 160


def _body_of(fill: bytes, size: int = 40) -> bytes:
    return fill * size


def _pool_files(pool: InputPool) -> list[str]:
    return sorted(entry.name for entry in pool.root.iterdir()) if pool.root.exists() else []


def _pool_deps(tmp_path: Path, pool_bound: int = _POOL_BOUND) -> WorkerDeps:
    deps, _ = make_deps(tmp_path)
    deps.input_pool = InputPool(tmp_path / "pool", _INPUT_BOUND, pool_bound)
    return deps


@asynccontextmanager
async def _serving_pool(
    deps: WorkerDeps, headers: dict[str, str] = INTERNAL_HEADERS,
) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(deps)),
        base_url="http://worker",
        headers=headers,
    ) as client:
        yield client


async def _chunks(parts: list[bytes]) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


async def _put_input(
    client: httpx.AsyncClient, ref: InputRef, body: bytes | list[bytes],
) -> httpx.Response:
    return await client.put(
        f"/inputs/{ref.sha256}",
        params={"suffix": ref.suffix.value},
        content=_chunks(body) if isinstance(body, list) else body,
    )


async def _present(client: httpx.AsyncClient, ref: InputRef) -> bool:
    response = await client.get(f"/inputs/{ref.sha256}", params={"suffix": ref.suffix.value})
    assert response.status_code == 200
    return response.json()["present"]


async def _submit_generation(
    client: httpx.AsyncClient, inputs: dict[InputRole, InputRef], **config: str,
) -> httpx.Response:
    return await client.post(
        "/generate",
        json={
            "mode": "sft",
            "config": {"prompt": "p", "lyrics": "", **config},
            "inputs": {role.value: ref.model_dump(mode="json") for role, ref in inputs.items()},
        },
    )


async def _until_released(deps: WorkerDeps) -> None:
    async def settled() -> None:
        while deps.gpu_hold_generation_tasks:
            await asyncio.sleep(0)

    await asyncio.wait_for(settled(), timeout=10)


def test_an_upload_is_stored_under_its_digest_and_suffix_and_reported_present(
    tmp_path: Path,
) -> None:
    deps = _pool_deps(tmp_path)
    content = _body_of(b"a")
    ref = input_ref(content, InputSuffix.FLAC)

    async def go() -> None:
        async with _serving_pool(deps) as client:
            assert not await _present(client, ref)
            response = await _put_input(client, ref, content)
            assert response.status_code == 204
            assert await _present(client, ref)

    run(go())

    assert _pool_files(deps.input_pool) == [f"{ref.sha256}.flac"]
    assert (deps.input_pool.root / f"{ref.sha256}.flac").read_bytes() == content


_HELD = _body_of(b"h", 10)


@pytest.mark.parametrize(
    ("body", "digest", "suffix", "status", "held"),
    [
        pytest.param(
            [_body_of(b"a", 40), _body_of(b"a", 40)], None, ".wav", 413, None,
            id="body-growing-past-the-bound-while-streaming",
        ),
        pytest.param(
            [_body_of(b"a", 40), _body_of(b"a", 40)], input_ref(_HELD).sha256, ".wav", 413, _HELD,
            id="body-growing-past-the-bound-under-a-held-digest",
        ),
        pytest.param(
            _body_of(b"a"), input_ref(b"other").sha256, ".wav", 422, None, id="digest-mismatch",
        ),
        pytest.param(
            _body_of(b"a"), input_ref(_HELD).sha256, ".wav", 422, _HELD,
            id="digest-mismatch-under-a-held-digest",
        ),
        pytest.param(
            _body_of(b"a"), None, ".exe", 422, None, id="suffix-outside-the-closed-list",
        ),
        pytest.param(
            _body_of(b"a"), "not-a-digest", ".wav", 422, None, id="digest-that-is-no-sha256",
        ),
    ],
)
def test_a_refused_upload_leaves_no_file(
    tmp_path: Path,
    body: bytes | list[bytes],
    digest: str | None,
    suffix: str,
    status: int,
    held: bytes | None,
) -> None:
    deps = _pool_deps(tmp_path)
    announced = digest or input_ref(body if isinstance(body, bytes) else b"".join(body)).sha256

    async def go() -> httpx.Response:
        async with _serving_pool(deps) as client:
            if held is not None:
                await _put_input(client, input_ref(held), held)
            return await client.put(
                f"/inputs/{announced}",
                params={"suffix": suffix},
                content=_chunks(body) if isinstance(body, list) else body,
            )

    assert run(go()).status_code == status
    assert _pool_files(deps.input_pool) == ([f"{input_ref(held).sha256}.wav"] if held else [])


def test_an_announced_length_over_the_bound_is_refused_before_the_body_is_read(
    tmp_path: Path,
) -> None:
    deps = _pool_deps(tmp_path)
    content = _body_of(b"a", _INPUT_BOUND + 1)
    pulled: list[bytes] = []

    async def body() -> AsyncIterator[bytes]:
        pulled.append(content)
        yield content

    async def go() -> httpx.Response:
        async with _serving_pool(deps) as client:
            return await client.put(
                f"/inputs/{input_ref(content).sha256}",
                params={"suffix": ".wav"},
                content=body(),
                headers={"Content-Length": str(len(content))},
            )

    assert run(go()).status_code == 413
    assert pulled == []
    assert _pool_files(deps.input_pool) == []


def test_a_client_that_disconnects_mid_upload_leaves_no_file_and_raises_nothing(
    tmp_path: Path,
) -> None:
    deps = _pool_deps(tmp_path)
    content = b"half-sent upload body"
    events = iter(
        [
            {"type": "http.request", "body": content[:8], "more_body": True},
            {"type": "http.disconnect"},
        ]
    )

    async def receive() -> dict[str, Any]:
        return next(events)

    async def send(message: dict[str, Any]) -> None:
        pass

    scope = http_scope(
        f"/inputs/{input_ref(content).sha256}", method="PUT", query_string=b"suffix=.wav",
    )

    run(create_app(deps)(scope, receive, send))

    assert _pool_files(deps.input_pool) == []


@pytest.mark.parametrize(
    ("token", "status"), [("wrong-token", 401), (None, 422)], ids=["wrong-token", "no-token"],
)
def test_an_upload_without_the_right_token_stores_nothing(
    tmp_path: Path, token: str | None, status: int,
) -> None:
    deps = _pool_deps(tmp_path)
    content = _body_of(b"a")
    headers = {} if token is None else {"X-Internal-Token": token}

    async def go() -> httpx.Response:
        async with _serving_pool(deps, headers) as client:
            return await _put_input(client, input_ref(content), content)

    assert run(go()).status_code == status
    assert not deps.input_pool.root.exists()


def test_a_reader_never_sees_an_input_before_its_digest_matched(tmp_path: Path) -> None:
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, _POOL_BOUND)
    content = _body_of(b"a")
    ref = input_ref(content)
    seen_mid_stream: list[tuple[bool, bool]] = []

    async def body() -> AsyncIterator[bytes]:
        yield content[:20]
        seen_mid_stream.append((pool.contains(ref), (pool.root / ref.file_name).exists()))
        yield content[20:]

    run(pool.store(ref, body()))

    assert seen_mid_stream == [(False, False)]
    assert pool.contains(ref)
    assert (pool.root / ref.file_name).read_bytes() == content


def test_a_body_that_fails_while_streaming_leaves_no_file(tmp_path: Path) -> None:
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, _POOL_BOUND)

    async def body() -> AsyncIterator[bytes]:
        yield b"partial"
        raise ConnectionError("client went away")

    storing = pool.store(input_ref(b"partial-and-more"), body())

    with pytest.raises(ConnectionError):
        run(storing)

    assert _pool_files(pool) == []


def test_an_upload_that_needs_room_evicts_the_least_recently_used_input(tmp_path: Path) -> None:
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, 100)
    oldest, used, newest = (_body_of(fill) for fill in (b"a", b"b", b"c"))

    async def go() -> None:
        await pool.store(input_ref(oldest), _chunks([oldest]))
        await pool.store(input_ref(used), _chunks([used]))
        pool.release(pool.admit({InputRole.ADAPTER: input_ref(oldest)}, AceStepConfig("", "")))
        await pool.store(input_ref(newest), _chunks([newest]))

    run(go())

    assert [pool.contains(input_ref(c)) for c in (oldest, used, newest)] == [True, False, True]
    assert _pool_files(pool) == sorted(f"{input_ref(c).sha256}.wav" for c in (oldest, newest))


def test_uploading_an_input_the_pool_holds_again_verifies_the_body_and_evicts_nothing(
    tmp_path: Path,
) -> None:
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, 100)
    other, held = _body_of(b"b"), _body_of(b"a")
    pulled: list[bytes] = []

    async def repeated_body() -> AsyncIterator[bytes]:
        pulled.append(held)
        yield held

    async def go() -> None:
        await pool.store(input_ref(other), _chunks([other]))
        await pool.store(input_ref(held), _chunks([held]))
        await pool.store(input_ref(held), repeated_body())

    run(go())

    assert pulled == [held]
    assert [pool.contains(input_ref(c)) for c in (held, other)] == [True, True]
    assert _pool_files(pool) == sorted(f"{input_ref(c).sha256}.wav" for c in (held, other))


def test_uploading_an_input_the_pool_holds_again_makes_it_the_most_recently_used(
    tmp_path: Path,
) -> None:
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, 100)
    held, other, newest = (_body_of(fill) for fill in (b"a", b"b", b"c"))

    async def go() -> None:
        await pool.store(input_ref(held), _chunks([held]))
        await pool.store(input_ref(other), _chunks([other]))
        await pool.store(input_ref(held), _chunks([held]))
        await pool.store(input_ref(newest), _chunks([newest]))

    run(go())

    assert [pool.contains(input_ref(c)) for c in (held, other, newest)] == [True, False, True]


class _PresenceWatchedStore(OrderedDict[InputRef, int]):
    """The pool's held inputs, asking the pool whether a held input is present after each step."""

    def __init__(self, pool_of: Callable[[], InputPool], watched: InputRef) -> None:
        super().__init__()
        self._pool_of = pool_of
        self._watched = watched
        self.misses = 0

    def _watch(self, step: str) -> Callable[..., Any]:
        unwatched = getattr(super(), step)

        def watched_step(*arguments: Any) -> Any:
            was_held = self._watched in self
            result = unwatched(*arguments)
            if was_held and not self._pool_of().contains(self._watched):
                self.misses += 1
            return result

        return watched_step

    def __setitem__(self, key: InputRef, value: int) -> None:
        self._watch("__setitem__")(key, value)

    def pop(self, key: InputRef, *default: int) -> int:
        return self._watch("pop")(key, *default)

    def move_to_end(self, key: InputRef, last: bool = True) -> None:
        self._watch("move_to_end")(key, last)


def _watched_pool(tmp_path: Path, ref: InputRef) -> tuple[InputPool, _PresenceWatchedStore]:
    holder: list[InputPool] = []
    watched = _PresenceWatchedStore(lambda: holder[0], ref)
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, 100, watched)
    holder.append(pool)
    return pool, watched


def test_a_presence_check_never_misses_an_input_between_the_steps_that_refresh_its_recency(
    tmp_path: Path,
) -> None:
    held = _body_of(b"a")
    ref = input_ref(held)
    pool, watched = _watched_pool(tmp_path, ref)
    run(pool.store(ref, _chunks([held])))

    pool.unpin(pool.admit({InputRole.SOURCE: ref}, AceStepConfig("", "")))
    run(pool.store(ref, _chunks([held])))

    assert watched.misses == 0


def test_a_presence_check_never_misses_an_input_between_the_steps_of_overlapping_uploads(
    tmp_path: Path,
) -> None:
    held = _body_of(b"a")
    ref = input_ref(held)
    pool, watched = _watched_pool(tmp_path, ref)
    first_may_finish = asyncio.Event()

    async def paused_body() -> AsyncIterator[bytes]:
        yield held[:20]
        await first_may_finish.wait()
        yield held[20:]

    async def overlapping_uploads() -> None:
        first = asyncio.create_task(pool.store(ref, paused_body()))
        await asyncio.sleep(0)
        await pool.store(ref, _chunks([held]))
        first_may_finish.set()
        await first

    run(overlapping_uploads())

    assert watched.misses == 0


def test_an_input_a_task_releases_while_its_digest_is_uploaded_again_stays_in_the_pool(
    tmp_path: Path,
) -> None:
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, 100)
    held = _body_of(b"a")
    ref = input_ref(held)

    async def go() -> None:
        await pool.store(ref, _chunks([held]))
        admitted = pool.admit({InputRole.SOURCE: ref}, AceStepConfig("", ""))

        async def body() -> AsyncIterator[bytes]:
            yield held[:20]
            pool.release(admitted)
            yield held[20:]

        await pool.store(ref, body())

    run(go())

    assert pool.contains(ref)
    assert _pool_files(pool) == [ref.file_name]


def test_an_upload_the_pool_cannot_fit_without_evicting_a_named_input_is_refused(
    tmp_path: Path,
) -> None:
    deps = _pool_deps(tmp_path, pool_bound=100)
    named, other = _body_of(b"a", 60), _body_of(b"b", 60)

    async def go() -> None:
        async with _serving_pool(deps) as client:
            await _put_input(client, input_ref(named), named)
            deps.input_pool.admit({InputRole.ADAPTER: input_ref(named)}, AceStepConfig("", ""))
            assert (await _put_input(client, input_ref(other), other)).status_code == 507

    run(go())

    assert _pool_files(deps.input_pool) == [input_ref(named).file_name]


def test_the_default_pool_bound_admits_one_training_and_a_generations_three_inputs() -> None:
    training_samples = USER_LORA_MAX_SAMPLES * USER_LORA_SAMPLE_MAX_BYTES

    assert DEFAULT_INPUT_POOL_MAX_BYTES >= training_samples + 3 * DEFAULT_INPUT_MAX_BYTES


_GenerationRunner = Callable[[TaskStore, str], Awaitable[None]]


async def _succeeds(store: TaskStore, task_id: str) -> None:
    await store.complete(task_id, GenerationTaskResult(mode="sft", seed=1))


async def _fails(store: TaskStore, task_id: str) -> None:
    await store.fail(task_id, "boom")


async def _is_cancelled(store: TaskStore, task_id: str) -> None:
    raise asyncio.CancelledError


@pytest.mark.parametrize(
    "ending", [_succeeds, _fails, _is_cancelled], ids=["success", "failure", "cancel"],
)
def test_a_generation_runs_on_pool_paths_and_frees_its_source_and_reference_afterwards(
    tmp_path: Path, ending: _GenerationRunner,
) -> None:
    deps = _pool_deps(tmp_path)
    contents = {
        InputRole.SOURCE: (_body_of(b"s"), InputSuffix.WAV),
        InputRole.REFERENCE: (_body_of(b"r"), InputSuffix.MP3),
        InputRole.ADAPTER: (_body_of(b"l"), InputSuffix.SAFETENSORS),
    }
    refs = {role: input_ref(content, suffix) for role, (content, suffix) in contents.items()}
    seen: dict[str, bytes] = {}

    async def runner(store: TaskStore, task_id: str, *, config: AceStepConfig, **_: Any) -> None:
        for path in (config.src_audio_path, config.reference_audio_path, config.lora_path):
            assert not Path(path).is_relative_to(deps.shared_audio_root)
            seen[path] = Path(path).read_bytes()
        await store.mark_running(task_id)
        await ending(store, task_id)

    deps.generate_runner = runner

    async def go() -> None:
        async with _serving_pool(deps) as client:
            await client.post("/load_model", json={"mode": "sft"})
            for role, (content, _) in contents.items():
                assert (await _put_input(client, refs[role], content)).status_code == 204
            assert (await _submit_generation(client, refs)).status_code == 200
            await _until_released(deps)

    run(go())

    assert sorted(seen.values()) == sorted(content for content, _ in contents.values())
    assert _pool_files(deps.input_pool) == [refs[InputRole.ADAPTER].file_name]


def test_an_input_two_tasks_name_is_deleted_only_when_the_last_one_ends(tmp_path: Path) -> None:
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, _POOL_BOUND)
    content = _body_of(b"a")
    ref = input_ref(content)
    run(pool.store(ref, _chunks([content])))
    config = AceStepConfig("", "")

    first = pool.admit({InputRole.SOURCE: ref}, config)
    second = pool.admit({InputRole.SOURCE: ref}, config)
    pool.release(first)
    kept_while_named = pool.contains(ref)
    pool.release(second)

    assert kept_while_named
    assert _pool_files(pool) == []


def test_a_generation_naming_an_absent_input_is_refused_with_its_digest_until_uploaded(
    tmp_path: Path,
) -> None:
    deps = _pool_deps(tmp_path)
    content = _body_of(b"a")
    ref = input_ref(content)

    async def go() -> tuple[httpx.Response, httpx.Response]:
        async with _serving_pool(deps) as client:
            await client.post("/load_model", json={"mode": "sft"})
            refused = await _submit_generation(client, {InputRole.SOURCE: ref})
            await _put_input(client, ref, content)
            retried = await _submit_generation(client, {InputRole.SOURCE: ref})
            await _until_released(deps)
            return refused, retried

    refused, retried = run(go())

    assert refused.status_code not in {200, 409}
    assert refused.json()["detail"] == {"absent": [ref.model_dump(mode="json")]}
    assert retried.status_code == 200


def test_a_generation_naming_an_input_and_a_path_for_one_role_is_refused(tmp_path: Path) -> None:
    deps = _pool_deps(tmp_path)
    content = _body_of(b"a")
    ref = input_ref(content)

    async def go() -> httpx.Response:
        async with _serving_pool(deps) as client:
            await client.post("/load_model", json={"mode": "sft"})
            await _put_input(client, ref, content)
            return await _submit_generation(
                client, {InputRole.SOURCE: ref}, src_audio_path="/x/a.wav",
            )

    assert run(go()).status_code == 422
    assert _pool_files(deps.input_pool) == [ref.file_name]


def test_a_refused_generation_keeps_its_input_for_the_retry_but_stops_naming_it(
    tmp_path: Path,
) -> None:
    deps = _pool_deps(tmp_path, pool_bound=100)
    named, filler = _body_of(b"a", 60), _body_of(b"b", 60)
    ref = input_ref(named)

    async def go() -> httpx.Response:
        async with _serving_pool(deps) as client:
            await _put_input(client, ref, named)
            refused = await _submit_generation(client, {InputRole.SOURCE: ref})
            assert await _present(client, ref)
            assert (await _put_input(client, input_ref(filler), filler)).status_code == 204
            return refused

    assert run(go()).status_code == 409
    assert _pool_files(deps.input_pool) == [input_ref(filler).file_name]


def test_an_input_that_cannot_be_removed_is_logged_and_does_not_stop_the_release(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    pool = InputPool(tmp_path / "pool", _INPUT_BOUND, _POOL_BOUND)
    content = _body_of(b"a")
    ref = input_ref(content)
    run(pool.store(ref, _chunks([content])))
    admitted = pool.admit({InputRole.SOURCE: ref}, AceStepConfig("", ""))
    (pool.root / ref.file_name).unlink()
    (pool.root / ref.file_name).mkdir()

    with caplog.at_level(logging.ERROR):
        pool.release(admitted)

    assert not pool.contains(ref)
    records = [record for record in caplog.records if record.name == task_inputs.log.name]
    assert logging.ERROR in [record.levelno for record in records]
    assert [record.input_sha256 for record in records] == [ref.sha256]
