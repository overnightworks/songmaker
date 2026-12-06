"""The one way this package reaches an ACE-Step child: plain HTTP, proven by the request."""

from __future__ import annotations

from http.client import HTTPResponse
from urllib.request import Request, build_opener

_OPENER = build_opener()


class HttpRequest(Request):
    """A request that refuses any scheme but ``http``: ``file:`` and custom schemes never open."""

    def __init__(
        self,
        url: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        method: str | None = None,
    ) -> None:
        super().__init__(url, data=data, headers=headers or {}, method=method)
        if self.type != "http":
            raise ValueError(f"ACE-Step children speak plain http, not {self.type!r}")


def open_http(request: HttpRequest, *, timeout: float) -> HTTPResponse:
    return _OPENER.open(request, timeout=timeout)
