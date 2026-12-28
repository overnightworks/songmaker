"""The language of a page the server answers.

`request_language` is the one place a request's language is decided: webauth's own, over the
languages `APP_LANGUAGES` offers, narrowed to songmaker's `Language`. The sign-in start, the
sign-out page and the page shell all ask it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, cast

from webauth.dependencies import request_language as webauth_request_language
from webauth.languages import AppLanguages

from songmaker_cli.words import LANGUAGES, SOURCE_LANGUAGE

if TYPE_CHECKING:
    from fastapi import Request

    from songmaker_cli.words import Language

APP_LANGUAGES: Final = AppLanguages(offered=LANGUAGES, default=SOURCE_LANGUAGE)


def request_language(request: Request) -> Language:
    """One of the app's languages for this request."""
    # The resolver answers only a tag `APP_LANGUAGES` offers, and it offers `LANGUAGES`.
    return cast("Language", webauth_request_language(request))
