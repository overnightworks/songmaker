"""The router fixture seeds committed data and keeps authentication explicit."""

from pathlib import Path

import pytest
from sqlalchemy.orm import Session
from support.web_app import make_authenticated_user, make_router_app, make_router_ctx, web_client

from songmaker_cli.db.models import Album, User

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("authenticated", [False, True])
def test_seeded_router_data_is_committed_before_authenticated_requests(
    tmp_path: Path, authenticated: bool, pg_factory,
) -> None:
    def seed_album(session: Session) -> None:
        session.add(User(id="owner", username="owner", role="user"))
        session.flush()
        session.add(Album(id="album", title="Seeded album", artist="Artist", created_by="owner"))

    user = make_authenticated_user("owner")
    app = make_router_app(
        make_router_ctx(tmp_path, db=pg_factory, seed_db=seed_album),
        user=user if authenticated else None,
    )

    with app.state.ctx.db() as session:
        assert session.get(Album, "album").title == "Seeded album"
    response = web_client(app).get("/api/albums")
    assert response.status_code == (200 if authenticated else 401)
    if authenticated:
        assert response.json()["items"][0]["title"] == "Seeded album"
