from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from pathlib import Path

import pytest

from songmaker_acestep_engine.progress import AceStepPhase
from songmaker_acestep_worker.clock import utcnow
from songmaker_acestep_worker.models import (
    GenerationTaskResult,
    TaskErrorKind,
    TaskKind,
    TaskSnapshot,
)
from songmaker_acestep_worker.task_store import TaskStore

pytestmark = pytest.mark.integration


def _run(coro):
    return asyncio.run(coro)


def _generated(seed: int = 42) -> GenerationTaskResult:
    return GenerationTaskResult(mode="sft", seed=seed)


def test_create_returns_unique_ids() -> None:
    async def go() -> tuple[str, str]:
        store = TaskStore()
        a = await store.create("generate")
        b = await store.create("generate")
        return a, b

    a, b = _run(go())
    assert a.startswith("gen-")
    assert b.startswith("gen-")
    assert a != b


def test_create_download_prefix() -> None:
    async def go() -> str:
        store = TaskStore()
        return await store.create("download")

    task_id = _run(go())
    assert task_id.startswith("dow-")


def test_get_returns_snapshot() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        snap = await store.get(task_id)
        return task_id, snap

    task_id, snap = _run(go())
    assert snap is not None
    assert snap.task_id == task_id
    assert snap.state == "pending"
    assert snap.kind == "generate"


def test_get_unknown_returns_none() -> None:
    async def go():
        store = TaskStore()
        return await store.get("nope")

    assert _run(go()) is None


def test_mark_running_updates_state() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        await store.mark_running(task_id)
        return await store.get(task_id)

    snap = _run(go())
    assert snap is not None
    assert snap.state == "running"


def test_update_progress() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("download")
        await store.update_progress(task_id, 0.42)
        return await store.get(task_id)

    snap = _run(go())
    assert snap is not None
    assert snap.progress == 0.42


def test_generation_progress_carries_its_phase_into_every_event() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate", phase=AceStepPhase.WRITING)
        events = store.subscribe(task_id)
        born = await anext(events)
        await store.mark_running(task_id)
        running = await anext(events)
        await store.update_progress(task_id, 0.25, phase=AceStepPhase.RENDERING)
        rendering = await anext(events)
        await events.aclose()
        return born, running, rendering

    born, running, rendering = _run(go())

    events = (born, running, rendering)
    assert [(event.data["phase"], event.data["progress"]) for event in events] == [
        ("writing", 0.0),
        ("writing", 0.0),
        ("rendering", 0.25),
    ]


def test_training_progress_carries_real_epochs() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("train_lora", train_epochs=500)
        await store.update_progress(task_id, 0.34, current_epoch=100)
        await store.mark_training_started(task_id)
        return await store.get(task_id)

    snapshot = _run(go())

    assert snapshot is not None
    assert snapshot.current_epoch == 100
    assert snapshot.train_epochs == 500
    assert snapshot.training_started_at is not None


def test_complete_terminal() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        await store.complete(task_id, _generated())
        return await store.get(task_id)

    snap = _run(go())
    assert snap is not None
    assert snap.state == "done"
    assert snap.progress == 1.0
    assert snap.result == _generated()


def test_done_event_carries_the_result_as_json() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        events = []

        async def consume():
            async for ev in store.subscribe(task_id):
                events.append(ev)

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0)
        await store.complete(task_id, _generated(seed=99))
        await consumer
        return events

    events = _run(go())
    assert events[-1].data["result"] == {
        "mode": "sft",
        "seed": 99,
        "cot_caption": "",
        "cot_lyrics": "",
        "delivered_batch_size": None,
    }


@pytest.mark.parametrize("kind", ["generate", "download", "train_lora"])
def test_fail_terminal(kind: TaskKind) -> None:
    """Two-argument failure remains compatible for every task kind."""

    async def go():
        store = TaskStore()
        task_id = await store.create(kind)
        await store.fail(task_id, "boom")
        return await store.get(task_id)

    snap = _run(go())
    assert snap is not None
    assert snap.state == "error"
    assert snap.error == "boom"
    assert snap.error_kind is None


def test_update_unknown_raises() -> None:
    async def go():
        store = TaskStore()
        await store.mark_running("ghost")

    operation = go()
    with pytest.raises(KeyError):
        _run(operation)


def test_subscribe_replays_initial_then_terminal() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        events = []

        async def consume():
            async for ev in store.subscribe(task_id):
                events.append(ev)

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0)
        await store.mark_running(task_id)
        await store.update_progress(task_id, 0.5)
        await store.complete(task_id, _generated())
        await consumer
        return events

    events = _run(go())
    assert len(events) >= 2
    assert events[-1].type == "done"
    assert events[-1].data["state"] == "done"


def test_subscribe_unknown_raises() -> None:
    async def go():
        store = TaskStore()
        async for _ in store.subscribe("ghost"):
            pass

    operation = go()
    with pytest.raises(KeyError):
        _run(operation)


def test_subscribe_already_terminal_yields_only_initial() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        await store.complete(task_id, _generated())
        events = []
        async for ev in store.subscribe(task_id):
            events.append(ev)
        return events

    events = _run(go())
    assert len(events) == 1
    assert events[0].type == "done"


def test_a_stream_closes_cleanly_after_the_sweep_dropped_its_finished_task() -> None:
    async def go():
        store = TaskStore(retention_seconds=-1)
        task_id = await store.create("generate")
        stream = store.subscribe(task_id)
        await anext(stream)
        await store.complete(task_id, _generated())
        assert await store.cleanup_terminal() == 1
        await stream.aclose()
        return await store.get(task_id)

    assert _run(go()) is None


@pytest.mark.parametrize("error_kind", [None, "gpu_out_of_memory"])
def test_subscribe_already_failed_yields_only_initial(error_kind: TaskErrorKind | None) -> None:
    """Live and late subscribers receive the identical failure snapshot."""

    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        live = store.subscribe(task_id)
        initial = await anext(live)
        assert initial.data["error_kind"] is None
        await store.fail(task_id, "nope", error_kind=error_kind)
        events = [event async for event in live]
        replay = [event async for event in store.subscribe(task_id)]
        snapshot = await store.get(task_id)
        assert snapshot is not None
        assert snapshot.error_kind == error_kind
        assert len(events) == 1
        assert events == replay
        assert events[0].type == "error"
        assert events[0].data == snapshot.model_dump(mode="json")

    _run(go())


@pytest.mark.parametrize("state", ["pending", "running", "done"])
def test_error_kind_is_null_without_failure(state: str) -> None:
    """Non-failure snapshots and events explicitly serialize null."""

    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        if state == "running":
            await store.mark_running(task_id)
        elif state == "done":
            await store.complete(task_id, _generated())
        snapshot = await store.get(task_id)
        assert snapshot is not None
        assert snapshot.state == state
        assert snapshot.model_dump(mode="json")["error_kind"] is None
        events = store.subscribe(task_id)
        try:
            assert (await anext(events)).data["error_kind"] is None
        finally:
            await events.aclose()

    _run(go())


def test_subscribe_progress_then_done() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("download")
        events = []

        async def consume():
            async for ev in store.subscribe(task_id):
                events.append(ev)
                if ev.type == "done":
                    return

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0)
        await store.update_progress(task_id, 0.3)
        await store.complete(task_id, _generated())
        await consumer
        return events

    events = _run(go())
    types = [e.type for e in events]
    assert "progress" in types
    assert types[-1] == "done"


def test_subscribe_cleanup_on_unsubscribe() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate")

        async def consume_one():
            async for ev in store.subscribe(task_id):
                _ = ev
                return

        await consume_one()
        task = store._tasks[task_id]
        return task.subscribers

    subscribers = _run(go())
    assert subscribers == []


def test_cleanup_terminal_drops_old() -> None:
    async def go():
        store = TaskStore(retention_seconds=0.0)
        task_id = await store.create("generate")
        await store.complete(task_id, _generated())
        store._tasks[task_id].terminal_at = utcnow() - timedelta(seconds=10)
        return await store.cleanup_terminal()

    assert _run(go()) == 1


def test_cleanup_terminal_keeps_running() -> None:
    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        dropped = await store.cleanup_terminal()
        return dropped, await store.get(task_id)

    dropped, snapshot = _run(go())
    assert dropped == 0
    assert snapshot is not None


class _SweepClock:
    """Fake clock whose sleep parks the sweep loop until the test releases the next tick."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = utcnow()
        self.parked = asyncio.Event()
        self._release = asyncio.Event()
        monkeypatch.setattr("songmaker_acestep_worker.task_store.utcnow", lambda: self.now)

    async def sleep(self, seconds: float) -> None:
        self.parked.set()
        await self._release.wait()
        self._release.clear()
        self.now += timedelta(seconds=seconds)

    async def next_tick(self) -> None:
        self.parked.clear()
        self._release.set()
        await self.parked.wait()


async def _finish(store: TaskStore) -> str:
    task_id = await store.create("generate")
    await store.complete(task_id, _generated())
    return task_id


def test_sweep_loop_drops_expired_terminal_tasks_and_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def go() -> tuple[TaskSnapshot | None, TaskSnapshot | None, TaskSnapshot | None]:
        clock = _SweepClock(monkeypatch)
        store = TaskStore()
        old_done = await _finish(store)
        running = await store.create("generate")
        await store.mark_running(running)
        sweep = asyncio.create_task(store.sweep_terminal_tasks(sleep=clock.sleep))
        await clock.parked.wait()
        await clock.next_tick()
        fresh_done = await _finish(store)
        await clock.next_tick()
        survivors = (
            await store.get(old_done),
            await store.get(running),
            await store.get(fresh_done),
        )
        sweep.cancel()
        await asyncio.wait([sweep])
        return survivors

    old_done, running, fresh_done = _run(go())
    assert old_done is None
    assert running is not None
    assert fresh_done is not None


def test_a_result_that_cannot_be_removed_is_logged_without_its_file_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    undeletable = tmp_path / "take-0123abcd.wav"
    undeletable.mkdir()

    async def go():
        store = TaskStore()
        task_id = await store.create("generate")
        await store.complete(task_id, _generated(), result_file=undeletable)
        return await store.discard_result(task_id)

    with caplog.at_level(logging.WARNING):
        _run(go())

    assert caplog.records
    assert "take-0123abcd" not in repr(
        [
            {k: v for k, v in record.__dict__.items() if k not in {"exc_info", "exc_text"}}
            for record in caplog.records
        ]
    )


def test_sweep_loop_continues_after_a_failed_sweep(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def go():
        clock = _SweepClock(monkeypatch)
        store = TaskStore()
        task_id = await _finish(store)
        real_cleanup = store.cleanup_terminal
        calls = 0

        async def flaky_cleanup() -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("sweep failed")
            return await real_cleanup()

        monkeypatch.setattr(store, "cleanup_terminal", flaky_cleanup)
        sweep = asyncio.create_task(store.sweep_terminal_tasks(sleep=clock.sleep))
        await clock.parked.wait()
        await clock.next_tick()
        await clock.next_tick()
        await clock.next_tick()
        snapshot = await store.get(task_id)
        sweep.cancel()
        await asyncio.wait([sweep])
        return snapshot

    assert _run(go()) is None
    assert "sweep failed" in caplog.text


def test_sweep_loop_ends_when_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def go() -> bool:
        clock = _SweepClock(monkeypatch)
        store = TaskStore()
        sweep = asyncio.create_task(store.sweep_terminal_tasks(sleep=clock.sleep))
        await clock.parked.wait()
        sweep.cancel()
        await asyncio.wait([sweep])
        return sweep.cancelled()

    assert _run(go())
