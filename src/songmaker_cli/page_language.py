"""The language of a page the server answers, and the one built page it is written into.

`request_language` is the one place a request's language is decided: webauth's own, over the
languages `APP_LANGUAGES` offers, narrowed to songmaker's `Language`. The sign-in start, the
sign-out page and the page shell all ask it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from fastapi.responses import HTMLResponse
from webauth.dependencies import request_language as webauth_request_language
from webauth.languages import AppLanguages

from songmaker_cli.request_policies import SPA_SHELL_HEADERS
from songmaker_cli.words import LANGUAGES, SOURCE_LANGUAGE

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import Request

    from songmaker_cli.words import Language

APP_LANGUAGES: Final = AppLanguages(offered=LANGUAGES, default=SOURCE_LANGUAGE)

LANGUAGE_PLACEHOLDER: Final = "%page-language%"


class PageShellError(ValueError):
    """The built page cannot take a language: it does not hold its placeholder exactly once."""


def request_language(request: Request) -> Language:
    """One of the app's languages for this request."""
    # The resolver answers only a tag `APP_LANGUAGES` offers, and it offers `LANGUAGES`.
    return cast("Language", webauth_request_language(request))


@dataclass(frozen=True)
class PageShell:
    """The built page, read once; every answer writes its language into `<html lang>`."""

    html: str

    def __post_init__(self) -> None:
        if self.html.count(LANGUAGE_PLACEHOLDER) != 1:
            raise PageShellError(
                f"the built page must hold exactly one {LANGUAGE_PLACEHOLDER} to take a language"
            )

    @classmethod
    def read(cls, path: Path) -> PageShell | None:
        """The shell the build wrote at `path`, or `None` where there is no build."""
        if not path.exists():
            return None
        return cls(path.read_text(encoding="utf-8"))

    def answer(self, request: Request, *, status_code: int = 200) -> HTMLResponse:
        language = request_language(request)
        html = self.html.replace(LANGUAGE_PLACEHOLDER, language, 1)
        return HTMLResponse(html, status_code=status_code, headers=SPA_SHELL_HEADERS)
