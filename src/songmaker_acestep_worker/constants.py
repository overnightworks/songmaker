"""Non-model constants for the acestep-worker package."""

from __future__ import annotations

from pathlib import Path
from typing import Final

# Copy of songmaker_cli/settings.py: this package never imports songmaker_cli.
SECRETS_DIRECTORY: Final[Path] = Path("/run/secrets")
