"""Empty the settings caches that are filled, without importing the application's settings."""

from __future__ import annotations

import sys

from songmaker_acestep_worker.settings import get_worker_settings

APPLICATION_SETTINGS_MODULE = "songmaker_cli.settings"


def clear_settings_caches() -> None:
    """Clear the worker's settings cache and the application's, if a test has loaded its module.

    A module nothing has loaded holds no cache, and importing it here would load the sign-in
    and agents libraries into every test.
    """
    get_worker_settings.cache_clear()
    application_settings = sys.modules.get(APPLICATION_SETTINGS_MODULE)
    if application_settings is not None:
        application_settings.get_settings.cache_clear()
