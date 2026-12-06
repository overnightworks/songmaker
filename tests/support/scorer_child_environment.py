"""A scorer child that reports its environment from outside the production protocol."""

from __future__ import annotations

import json
import os
from pathlib import Path

from songmaker_cli.scoring.subprocess_runner import ChildEnd, child_main

REPORT_PATH_VARIABLE = "SONGMAKER_TEST_CHILD_ENVIRONMENT_REPORT"


def child_main_reporting_environment(conn: ChildEnd) -> None:
    """Run ``child_main`` and write the names left in the child's environment when it returns."""
    child_main(conn)
    Path(os.environ[REPORT_PATH_VARIABLE]).write_text(json.dumps(sorted(os.environ)))
