"""A TCP hop between a client and a real server that can cut the line or leave it unanswered.

The client connects to the proxy; the proxy forwards bytes to the real server, so every
answer is the real server's.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager

from sqlalchemy.engine import URL

LOOPBACK = "127.0.0.1"
CHUNK_BYTES = 65536
ACCEPT_POLL_SECONDS = 0.2


class TcpProxy:
    def __init__(self, server_address: tuple[str, int]) -> None:
        self._server_address = server_address
        self._listener = self._listen(0)
        self.port = self._listener.getsockname()[1]
        self._lock = threading.Lock()
        self._connections: list[socket.socket] = []
        self._cut = False
        self._reply_lost = False
        self._accepts_until_unanswered = 0
        self._closing = threading.Event()
        self._acceptor = threading.Thread(target=self._accept_until_closed, daemon=True)

    def start(self) -> None:
        self._acceptor.start()

    def cut(self) -> None:
        """Drop every connection and refuse new ones, as an unreachable server does."""
        with self._lock:
            self._cut = True
        self.drop_connections()

    def lose_next_reply(self) -> None:
        """Run the next command on the server but drop its reply and the line, as a reset does."""
        with self._lock:
            self._reply_lost = True

    def leave_unanswered(self, connection_number: int) -> None:
        """Accept that connection, counted from 1 for the next one, and never answer it."""
        with self._lock:
            self._accepts_until_unanswered = connection_number

    def refuse(self) -> None:
        """Drop every connection and stop listening, as a stopped server's address does."""
        self.cut()
        self._closing.set()
        self._acceptor.join()
        self._listener.close()
        self._closing.clear()

    def restore(self) -> None:
        if self._listener.fileno() == -1:
            self._listener = self._listen(self.port)
            self._acceptor = threading.Thread(target=self._accept_until_closed, daemon=True)
            self._acceptor.start()
        with self._lock:
            self._cut = False

    def close(self) -> None:
        self._closing.set()
        self._acceptor.join()
        self._listener.close()
        self.drop_connections()

    @staticmethod
    def _listen(port: int) -> socket.socket:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((LOOPBACK, port))
        listener.listen()
        listener.settimeout(ACCEPT_POLL_SECONDS)
        return listener

    def drop_connections(self) -> None:
        with self._lock:
            connections, self._connections = self._connections, []
        for connection in connections:
            _shut(connection)

    def _accept_until_closed(self) -> None:
        while not self._closing.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                cut = self._cut
                self._accepts_until_unanswered -= 1
                unanswered = not cut and self._accepts_until_unanswered == 0
                if unanswered:
                    self._connections.append(client)
            if cut:
                client.close()
                continue
            if unanswered:
                continue
            server = socket.create_connection(self._server_address)
            with self._lock:
                self._connections.extend((client, server))
            threading.Thread(target=_pump, args=(client, server), daemon=True).start()
            threading.Thread(target=self._pump_replies, args=(server, client), daemon=True).start()

    def _pump_replies(self, server: socket.socket, client: socket.socket) -> None:
        try:
            while data := server.recv(CHUNK_BYTES):
                with self._lock:
                    lost, self._reply_lost = self._reply_lost, False
                if lost:
                    return
                client.sendall(data)
        except OSError:
            pass
        finally:
            _shut(server)
            _shut(client)


def _pump(source: socket.socket, sink: socket.socket) -> None:
    try:
        while data := source.recv(CHUNK_BYTES):
            sink.sendall(data)
    except OSError:
        pass
    finally:
        _shut(source)
        _shut(sink)


def _shut(connection: socket.socket) -> None:
    with closing(connection):
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


@contextmanager
def running[Proxy: TcpProxy](proxy: Proxy) -> Iterator[Proxy]:
    """Run ``proxy`` for the block and close it with every connection after it."""
    proxy.start()
    try:
        yield proxy
    finally:
        proxy.close()


@contextmanager
def proxied_database(url: URL) -> Iterator[tuple[TcpProxy, URL]]:
    """A running proxy in front of the server ``url`` names, and ``url`` through it."""
    with running(TcpProxy((url.host, url.port))) as proxy:
        yield proxy, url.set(host=LOOPBACK, port=proxy.port)
