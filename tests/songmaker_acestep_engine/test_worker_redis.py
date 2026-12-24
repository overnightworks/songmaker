from __future__ import annotations

import asyncio

import fakeredis.aioredis
import pytest

from songmaker_acestep_engine.worker_redis import read_queue_depth

pytestmark = pytest.mark.integration


def test_read_queue_depth_missing_returns_zero() -> None:
    assert asyncio.run(read_queue_depth(fakeredis.aioredis.FakeRedis(), "w1")) == 0
