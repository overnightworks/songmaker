"""An HTTPS issuer stand-in a child web process reaches by URL.

``FakeIssuer``'s key set and token answers sit behind a certificate a throwaway ``trustme``
authority issues. A child trusts it only through ``SSL_CERT_FILE``, which the production HTTPS
client honours, so the refresh runs the production transport and verification end to end.
"""

from __future__ import annotations

import ssl
import threading
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

import trustme
from pydantic import SecretStr
from webauth.oidc import TokenRequest
from webauth_testing import FakeIssuer

LOOPBACK: Final = "127.0.0.1"
REALM_PATH: Final = "/realms/test"
_KEY_SET_PATH: Final = f"{REALM_PATH}/protocol/openid-connect/certs"
_TOKEN_PATH: Final = f"{REALM_PATH}/protocol/openid-connect/token"
_NOT_FOUND: Final = 404


@dataclass(frozen=True)
class HttpsIssuer:
    """The stand-in's issuer URL, the certificate to trust, and the realm it answers for."""

    url: str
    ca_file: Path
    realm: FakeIssuer


def _write_certificates(directory: Path) -> tuple[Path, Path]:
    authority = trustme.CA()
    ca_file = directory / "issuer-ca.pem"
    server_file = directory / "issuer-server.pem"
    authority.cert_pem.write_to_path(ca_file)
    authority.issue_cert(LOOPBACK).private_key_and_cert_chain_pem.write_to_path(server_file)
    return ca_file, server_file


class _RealmServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, handler_class: type[BaseHTTPRequestHandler]) -> None:
        super().__init__((LOOPBACK, 0), handler_class)
        self.realm: FakeIssuer


def _realm_handler() -> type[BaseHTTPRequestHandler]:
    class IssuerRequestHandler(BaseHTTPRequestHandler):
        server: _RealmServer

        def do_GET(self) -> None:
            if self.path == _KEY_SET_PATH:
                self._answer(200, self.server.realm.fetch_key_set(self.path))
            else:
                self._answer(_NOT_FOUND, b"")

        def do_POST(self) -> None:
            if self.path != _TOKEN_PATH:
                self._answer(_NOT_FOUND, b"")
                return
            body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
            form = {name: values[0] for name, values in urllib.parse.parse_qs(body).items()}
            request = TokenRequest(
                self.path,
                form,
                SecretStr(self.headers.get("authorization", "")),
            )
            answer = self.server.realm.post_token_request(request)
            self._answer(answer.status, answer.body)

        def _answer(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """Keep the test output free of per-request lines."""

    return IssuerRequestHandler


@contextmanager
def serve_issuer(directory: Path, *, client_id: str) -> Iterator[HttpsIssuer]:
    """Serve a realm over HTTPS on a free loopback port; stop it on exit."""
    ca_file, server_file = _write_certificates(directory)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(server_file)
    server = _RealmServer(_realm_handler())
    server.socket = context.wrap_socket(server.socket, server_side=True)
    url = f"https://{LOOPBACK}:{server.server_address[1]}{REALM_PATH}"
    server.realm = FakeIssuer(issuer=url, client_id=client_id)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield HttpsIssuer(url, ca_file, server.realm)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
