#!/usr/bin/env python3
"""The readiness probe of every worker: it reads the record the running worker keeps.

It imports the standard library and the record's module alone, so that a busy machine still
answers within the probe's limit.

Exit codes: 0 = ready, 1 = not ready.
"""

import os
import sys
import time
from pathlib import Path

from songmaker_cli.worker_readiness_file import (
    READINESS_FILE_VARIABLE,
    pid_one_start_ticks,
    readiness_file_says_ready,
)


def main() -> int:
    readiness_file = os.environ.get(READINESS_FILE_VARIABLE)
    if not readiness_file:
        print(f"{READINESS_FILE_VARIABLE}: not set", file=sys.stderr)
        return 1
    ready = readiness_file_says_ready(
        Path(readiness_file), pid_one_start_ticks(), time.monotonic(),
    )
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
