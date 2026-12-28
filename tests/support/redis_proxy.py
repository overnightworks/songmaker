"""A TCP hop between web processes and the case's Redis that can cut the line or lose every key.

The processes connect to the proxy; the proxy forwards bytes to the real server, so every
command is the real server's answer.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit

from redis import Redis
from support.tcp_proxy import LOOPBACK, TcpProxy, running


class RedisProxy(TcpProxy):
    def __init__(self, server_url: str) -> None:
        parts = urlsplit(server_url)
        super().__init__((parts.hostname, parts.port))
        self._server_url = server_url

    @property
    def url(self) -> str:
        """The server's URL with the proxy's address."""
        parts = urlsplit(self._server_url)
        return urlunsplit(parts._replace(netloc=f"{LOOPBACK}:{self.port}"))

    def restart_empty(self) -> None:
        """Lose every key and every connection, as a server that restarted empty does."""
        with Redis.from_url(self._server_url) as server:
            server.flushdb()
        self.drop_connections()


@contextmanager
def redis_proxy(server_url: str) -> Iterator[RedisProxy]:
    with running(RedisProxy(server_url)) as proxy:
        yield proxy
