"""What songmaker's tests add to the package's fake issuer: the realm's people, the clock a test
advances and the slot one test app's relying party talks to."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from support.realm import LOGIN_GROUP
from webauth.issuer_exchange import KeySetFetchError
from webauth.oidc import TokenEndpointAnswer, TokenEndpointError, TokenRequest
from webauth.testing import FakeIssuer
from webauth.web_auth import IssuerCalls

from songmaker_cli.settings import RealmSettings, get_settings

if TYPE_CHECKING:
    from fastapi import FastAPI


@dataclass(frozen=True)
class Person:
    """Who the realm vouches for."""

    subject: str
    username: str = "someone"
    groups: tuple[str, ...] = (LOGIN_GROUP,)

    @property
    def claims(self) -> dict[str, object]:
        return {"preferred_username": self.username, "groups": list(self.groups)}


class RealmIssuer(FakeIssuer):
    """The package's issuer on a clock a test advances, which the app under test shares."""

    def __init__(self, *, issuer: str, client_id: str) -> None:
        super().__init__(issuer=issuer, client_id=client_id, clock=lambda: self.now)
        self.issuer = issuer
        self.client_id = client_id
        self.now = time.time()

    def admit(self, person: Person) -> None:
        """Make the realm answer ``person``'s claims for their subject from now on."""
        self.subject_claims[person.subject] = person.claims

    def become_unreachable(self) -> None:
        self.token_endpoint_down = True
        self.key_set_down = True

    def serve(self, app: FastAPI) -> None:
        """Make this issuer the realm the app's relying party talks to, and its clock the app's."""
        app.state.issuer_slot.issuer = self


@dataclass
class IssuerSlot:
    """The realm one test app's relying party talks to, which a test fills with an issuer.

    The app is built with the slot's calls; the relying party is bound at build time, so the slot
    is what lets a test name its issuer afterwards. Until it does, the realm is unreachable.
    """

    issuer: RealmIssuer | None = None

    def calls(self) -> IssuerCalls:
        return IssuerCalls(
            post_token_request=self._post_token_request,
            fetch_key_set=self._fetch_key_set,
            monotonic_clock=self.clock,
        )

    def clock(self) -> float:
        return time.time() if self.issuer is None else self.issuer.now

    def _post_token_request(self, request: TokenRequest) -> TokenEndpointAnswer:
        if self.issuer is None:
            raise TokenEndpointError("no issuer is served")
        return self.issuer.post_token_request(request)

    def _fetch_key_set(self, url: str) -> bytes:
        if self.issuer is None:
            raise KeySetFetchError("no issuer is served")
        return self.issuer.fetch_key_set(url)


def a_fake_issuer() -> RealmIssuer:
    settings = get_settings()
    assert settings.oidc_issuer
    return RealmIssuer(issuer=settings.oidc_issuer, client_id=RealmSettings().client_id)
