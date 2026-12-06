"""Environment defaults the tests run under, set before any test module imports songmaker code."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

from support.realm import REALM_ENVIRONMENT

# Required env vars for Settings construction at module-import time. Real values from the
# environment win — these are only safe defaults so importing songmaker_cli.music_worker
# (which constructs Settings at class-definition time) does not fail in unit tests.
os.environ["SONGMAKER_SKIP_ENV_FILE"] = "1"
# No dialect has this name, so an engine built from settings fails at once instead of
# reaching SQLite or whatever database the shell names; database tests get an owned URL.
os.environ["DATABASE_URL"] = "unconfigured+no_database_in_tests://"
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("SESSION_SECRET", "x" * 64)
os.environ.setdefault("SONGMAKER_INTERNAL_TOKEN", "test-internal-token")
os.environ.setdefault("SONGMAKER_MONITORING_TOKEN", "test-monitoring-token")
os.environ.setdefault("WORKER_ID", "test-worker")
os.environ.setdefault("PUBLIC_BASE_URL", "https://songmaker.test")
os.environ.setdefault(
    "ALLOWED_HOSTS", "testserver,localhost,127.0.0.1,songmaker-web,songmaker.test")
os.environ.setdefault("OIDC_ISSUER", "https://issuer.test/realms/test")
# Several pytest-xdist workers populating librosa's shared on-disk numba cache at once crash in
# compiled code (Fatal Python error: Segmentation fault); each process gets its own cache.
_numba_cache_dir = tempfile.mkdtemp(prefix="numba-cache-")
os.environ["NUMBA_CACHE_DIR"] = _numba_cache_dir
atexit.register(shutil.rmtree, _numba_cache_dir, ignore_errors=True)

for _realm_key, _realm_value in REALM_ENVIRONMENT.items():
    os.environ.setdefault(_realm_key, _realm_value)
