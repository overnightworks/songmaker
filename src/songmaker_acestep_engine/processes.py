"""The one place the web server and the audio engine start operating-system processes (ffmpeg, uv).

It lives in this package because every image installs it, the ACE-Step worker image included; the
three one-file scripts and the test support start their own processes.
Every caller passes an argument list: no shell reads it, and each caller keeps its own values
from starting with a dash.
No child started here needs a secret: ``run_process`` removes them itself, and a caller of
``start_process_with_merged_output`` builds its environment on ``environment_without_secrets``.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Final

# The names removed from a child process's environment: by environment_without_secrets() before a
# program starts, and by the scorer child from its own. A direct run and the tests pass secrets as
# variables. A login is removed as a pair: the name half is no secret on its own, but handing a
# child one half of a credential buys nothing.
#
# HF_TOKEN: the ACE-Step child does call Hugging Face itself (download_from_huggingface in
# vendor/acestep/acestep/api/model_download.py, at its start-up and at request time) and passes no
# explicit token=, so huggingface_hub would pick HF_TOKEN up from the environment. Removing it
# breaks no download: every repository the child resolves on its own (MODEL_REPO_MAPPING and
# DEFAULT_REPO_ID there) is public and answers anonymously, and the only two gated repositories in
# the ACE-Step catalog (ACE-Step/acestep-v15-turbo and ACE-Step/acestep-5Hz-lm-1.7B) are fetched
# by songmaker_acestep_worker.downloads.run_download alone, which passes token= itself. The
# child's own requests go out anonymously, under Hugging Face's stricter rate limits.
SECRET_ENV_KEYS: Final[frozenset[str]] = frozenset({
    "ANTHROPIC_API_KEY",
    "XAI_API_KEY",
    "OPENAI_API_KEY",
    "SESSION_SECRET",
    "SONGMAKER_INTERNAL_TOKEN",
    "SONGMAKER_MONITORING_TOKEN",
    "DATABASE_URL",
    "REDIS_URL",
    "REDIS_PASSWORD",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "HF_TOKEN",
})


def environment_without_secrets() -> dict[str, str]:
    """A copy of this process's environment without ``SECRET_ENV_KEYS``."""
    return {name: value for name, value in os.environ.items() if name not in SECRET_ENV_KEYS}


def run_process(
    argv: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    timeout_seconds: float | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``argv`` to its end with its output captured and no secret in its environment."""
    return subprocess.run(
        argv,
        env=environment_without_secrets(),
        input=input_bytes,
        timeout=timeout_seconds,
        check=check,
        capture_output=True,
    )


def start_process_with_merged_output(
    argv: Sequence[str],
    *,
    environment: dict[str, str],
    working_directory: Path,
) -> subprocess.Popen[bytes]:
    """Start ``argv`` with its error stream folded into the stdout pipe the caller reads."""
    return subprocess.Popen(
        argv,
        env=environment,
        cwd=working_directory,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
