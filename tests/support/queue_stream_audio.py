"""A queue stream build that needs no ffmpeg and no real audio."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from support.object_store import isolate_queue_stream_keys
from support.web_app import web_client

from songmaker_cli import queue_streams
from songmaker_cli.db.models import Generation, Playlist, PlaylistEntry


def stub_audio_build(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_queue_stream_keys(monkeypatch)
    monkeypatch.setattr(queue_streams, "probe_audio_duration", lambda _path: 10.0)

    def fake_concat(_concat_path: Path, output_path: Path) -> None:
        output_path.write_bytes(b"\xff\xfb\x90\x00" * 100)

    monkeypatch.setattr(queue_streams, "run_ffmpeg_concat", fake_concat)


def shared_playlist_stream(client: TestClient, generation_ids: list[str]) -> Response:
    """Share a playlist of the takes and build its stream as an anonymous viewer."""
    with client.app.state.ctx.db() as session:
        playlist = session.get(Playlist, "snapshot-playlist")
        if playlist is None:
            generation = session.get(Generation, generation_ids[0])
            playlist = Playlist(
                id="snapshot-playlist", title="Snapshot proof", slug="snapshot-proof",
                created_by=generation.song.album.created_by,
            )
            session.add(playlist)
            session.flush()
        for entry in list(playlist.entries):
            session.delete(entry)
        session.flush()
        for position, generation_id in enumerate(generation_ids):
            session.add(PlaylistEntry(
                id=f"snapshot-entry-{position}", playlist_id=playlist.id,
                generation_id=generation_id, position=position,
            ))
        session.commit()
    share = client.post("/api/playlists/snapshot-playlist/share")
    assert share.status_code == 200
    slug = share.json()["share_slug"]
    return web_client(client.app, cookies={}).post(f"/shared/playlist/{slug}/stream")
