#!/usr/bin/env python3
"""The readiness probe of every worker, without importing a worker module.

A worker is ready once this container start's worker holds a live owner lease: the file it
wrote at its start names the lease and PID 1's start ticks.

Exit codes: 0 = ready, 1 = not ready.
"""

import asyncio
import sys
from pathlib import Path

from pydantic import ValidationError

from songmaker_cli.redis_client import RedisConnectionSettings, create_async_redis
from songmaker_cli.worker_liveness import (
    WorkerReadinessSettings,
    owner_leases,
    pid_one_start_ticks,
    worker_is_ready,
)


async def is_ready(redis_url: str, readiness_file: Path) -> bool:
    redis = create_async_redis(redis_url)
    try:
        return await worker_is_ready(
            owner_leases(redis), readiness_file, pid_one_start_ticks(),
        )
    finally:
        await redis.aclose()


def main() -> int:
    try:
        redis_url = RedisConnectionSettings().redis_url
    except ValidationError:
        print("REDIS_URL is not set", file=sys.stderr)
        return 1

    try:
        readiness_file = WorkerReadinessSettings().worker_readiness_file
    except ValidationError:
        print("WORKER_READINESS_FILE is not set", file=sys.stderr)
        return 1

    try:
        ready = asyncio.run(is_ready(redis_url, readiness_file))
    except Exception as exc:
        print(f"Redis connection failed: {exc}", file=sys.stderr)
        return 1

    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
