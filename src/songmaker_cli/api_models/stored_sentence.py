"""The sentence of a message a database row holds."""

from __future__ import annotations

import logging

from songmaker_cli.words import SOURCE_LANGUAGE, Message, message_text

log = logging.getLogger(__name__)


def stored_sentence(stored: Message | None, owner: str) -> str | None:
    """The source-language sentence; a key the catalog lacks logs `owner` and fails."""
    if stored is None:
        return None
    try:
        return message_text(SOURCE_LANGUAGE, stored)
    except (KeyError, TypeError):
        log.exception("stored_message.key_unknown", extra={"owner": owner, "key": stored["key"]})
        raise
