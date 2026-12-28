"""Fixtures shared by the tests of `songmaker_cli`."""

import gc
from collections.abc import Iterator

import pytest


@pytest.fixture
def no_task_left_pending(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fails a test for which asyncio logs a task destroyed while pending or a failure left unread.

    asyncio logs that when the task is freed: during the test by reference counting, or only when
    the garbage collector reaches it, so teardown collects."""
    yield
    gc.collect()
    records = [*caplog.get_records("call"), *caplog.records]
    assert [record.getMessage() for record in records if record.name == "asyncio"] == []
