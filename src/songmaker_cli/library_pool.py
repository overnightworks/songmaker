"""The library pool: the queue of a person's own takes that `GET /api/library/pool-queue` answers.

A pool is a rule that picks takes from the person's songs (`mix`, `picks` or `all`). The pool
orders them, optionally shuffled or rotated to a start take, and scans them for playability up to
a bounded number, so one request does bounded database and audio-file work.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session
from webauth.ports import AuthenticatedUser
from webauth.rate_limit import RedisRateLimitBackend

import songmaker_cli.constants as _consts
from songmaker_cli import audio_files
from songmaker_cli.api_helpers import (
    RateLimiterUnavailable,
    RateLimitRejected,
    check_generation_access,
    enforce_rate_limit,
)
from songmaker_cli.api_models.library import LibraryPoolSkipResponse, LibraryTakePool
from songmaker_cli.app_context import AppContext
from songmaker_cli.audio_paths import (
    AudioPathRejectedError,
    resolve_audio_path,
)
from songmaker_cli.constants import REDIS_RL_LIBRARY_POOL_PREFIX, LimiterFailurePolicy
from songmaker_cli.db.models import Generation, Song
from songmaker_cli.db.queries.songs import list_songs
from songmaker_cli.redis_client import get_cached_redis_limiter
from songmaker_cli.refusals import Refusal
from songmaker_cli.stored_files import stored_take

LIBRARY_POOL_MAX_TRACKS = 200
LIBRARY_POOL_SCAN_LIMIT = 1_000
UNREADABLE_DURATION_DETAIL: Final = "Could not read audio duration"

# Library pool reads fail closed so an unavailable limiter cannot permit
# unbounded database and audio-file scans.
_LIBRARY_POOL_LIMITER_FAILURE_POLICY = LimiterFailurePolicy.FAIL_CLOSED


def get_library_pool_limiter(request: Request) -> RedisRateLimitBackend:
    return get_cached_redis_limiter(request, "_library_pool_limiter", REDIS_RL_LIBRARY_POOL_PREFIX)


def check_library_pool_rate_limit(request: Request, user: AuthenticatedUser) -> None:
    try:
        enforce_rate_limit(
            get_library_pool_limiter(request),
            user.id,
            policy=_LIBRARY_POOL_LIMITER_FAILURE_POLICY,
            limit=_consts.LIBRARY_POOL_RATE_LIMIT,
            window_seconds=_consts.LIBRARY_POOL_RATE_WINDOW_SECONDS,
            limiter_name="library_pool",
        )
    except RateLimitRejected as rejected:
        raise Refusal(
            429,
            "libraryQueueRefusal.tooManyRequests",
            headers={"Retry-After": str(rejected.retry_after_seconds)},
        ) from rejected
    except RateLimiterUnavailable as unavailable:
        raise Refusal(503, "libraryQueueRefusal.limiterUnavailable") from unavailable


def probe_audio_duration(audio_path: Path) -> float:
    """Request-boundary wrapper: an unreadable file is a 422, not a None."""
    duration = audio_files.read_audio_duration(audio_path)
    if duration is None:
        raise HTTPException(422, UNREADABLE_DURATION_DETAIL)  # unread: share
    return duration


def measured_duration(generation: Generation) -> float:
    """The duration of a take in the bucket; raises `HTTPException` when its row has none."""
    if generation.audio_duration_sec is None:
        raise HTTPException(422, UNREADABLE_DURATION_DETAIL)  # unread: share
    return generation.audio_duration_sec


def take_skip(
    ctx: AppContext,
    generation: Generation,
    probe: Callable[[Path], float],
) -> LibraryPoolSkipResponse | None:
    """Why a library pool leaves the take out, or None when it is playable."""
    if not generation.mp3_path:
        return _skip(generation, "missing_path")
    try:
        if stored_take(ctx, generation.mp3_path) is not None:
            measured_duration(generation)
            return None
        claim_path = resolve_audio_path(ctx.audio_dir, generation.mp3_path)
    except AudioPathRejectedError, OSError:
        return _skip(generation, "missing_file")
    except HTTPException:
        return _skip(generation, "unreadable_file")
    try:
        with claim_path.open("rb") as audio_file:
            audio_file.read(1)
        probe(claim_path)
    except HTTPException, OSError:
        return _skip(generation, "unreadable_file")
    return None


def _skip(generation: Generation, reason: str) -> LibraryPoolSkipResponse:
    return LibraryPoolSkipResponse(
        song_id=generation.song_id,
        generation_id=generation.id,
        reason=reason,
    )


def library_skip(ctx: AppContext, generation: Generation) -> LibraryPoolSkipResponse | None:
    return take_skip(ctx, generation, probe_audio_duration)


def generation_matches_pool(generation: Generation, pool: LibraryTakePool) -> bool:
    if generation.is_archived:
        return False
    if pool == "mix":
        return bool(generation.is_picked or generation.is_kept)
    if pool == "picks":
        return bool(generation.is_picked)
    return True


def _take_sort_key(generation: Generation) -> tuple[float, str]:
    created = generation.created_at
    timestamp = -created.timestamp() if created is not None else 0.0
    return (timestamp, generation.id)


def collect_library_pool_generations(
    songs: list[Song],
    pool: LibraryTakePool,
    start_gen: Generation | None,
) -> list[Generation]:
    selected: list[Generation] = []
    seen: set[str] = set()
    for song in songs:
        takes = [gen for gen in song.generations if generation_matches_pool(gen, pool)]
        takes.sort(key=_take_sort_key)
        for gen in takes:
            seen.add(gen.id)
            selected.append(gen)
    if start_gen is not None and start_gen.id not in seen and not start_gen.is_archived:
        selected.insert(0, start_gen)
    return selected


@dataclass
class LibraryPoolMembership:
    pool: LibraryTakePool
    generations: list[Generation]
    skipped: list[LibraryPoolSkipResponse]
    skipped_complete: bool


def shuffle_library_generations(
    generations: list[Generation],
    start_generation_id: str | None,
    shuffle_seq: Callable[[list[Generation]], None] | None = None,
) -> list[Generation]:
    seen: set[str] = set()
    unique: list[Generation] = []
    for generation in generations:
        if generation.id in seen:
            continue
        seen.add(generation.id)
        unique.append(generation)
    mix = shuffle_seq if shuffle_seq is not None else random.shuffle
    if start_generation_id is None:
        mix(unique)
        return unique
    start = unique.pop(_generation_position(unique, start_generation_id))
    mix(unique)
    return [start, *unique]


def resolve_library_pool_membership(
    session: Session,
    user: AuthenticatedUser,
    ctx: AppContext,
    *,
    pool: LibraryTakePool,
    start_generation_id: str | None,
    shuffle: bool,
) -> LibraryPoolMembership:
    songs = list_songs(
        session,
        user_id=user.id,
        light=True,
        with_generations=True,
        exclude_archived_albums=True,
    )
    songs = sorted(
        songs,
        key=lambda song: (
            song.album.title if song.album is not None else "",
            song.track_number,
            song.id,
        ),
    )

    start_gen: Generation | None = None
    if start_generation_id is not None:
        start_gen = check_generation_access(session, start_generation_id, user)
        if start_gen.is_archived:
            raise Refusal(422, "libraryQueueRefusal.startUnplayable")

    candidates = collect_library_pool_generations(songs, pool, start_gen)
    canonical_rank = {generation.id: rank for rank, generation in enumerate(candidates)}
    candidates = _order_library_candidates(candidates, start_gen, shuffle)

    skipped, playable, unscanned_tail = _scan_library_candidates(ctx, candidates, start_gen)
    if not playable:
        _raise_empty_library_pool(pool, unscanned_tail)

    skipped.sort(key=lambda item: canonical_rank[item.generation_id])
    return LibraryPoolMembership(
        pool=pool,
        generations=playable,
        skipped=skipped,
        skipped_complete=not unscanned_tail,
    )


def _order_library_candidates(
    generations: list[Generation],
    start_gen: Generation | None,
    shuffle: bool,
) -> list[Generation]:
    if shuffle:
        return shuffle_library_generations(
            generations, start_gen.id if start_gen is not None else None
        )
    if start_gen is None:
        return generations
    return _rotate_generations_to_start(generations, start_gen.id)


def _rotate_generations_to_start(
    generations: list[Generation],
    start_generation_id: str,
) -> list[Generation]:
    rotation_pos = _generation_position(generations, start_generation_id)
    return generations[rotation_pos:] + generations[:rotation_pos]


def _generation_position(generations: list[Generation], generation_id: str) -> int:
    return [generation.id for generation in generations].index(generation_id)


def _scan_library_candidates(
    ctx: AppContext,
    candidates: list[Generation],
    start_gen: Generation | None,
) -> tuple[list[LibraryPoolSkipResponse], list[Generation], bool]:
    skipped: list[LibraryPoolSkipResponse] = []
    playable: list[Generation] = []
    scanned = 0
    playable_scan_limit = LIBRARY_POOL_MAX_TRACKS + 1
    for generation in candidates:
        if scanned >= LIBRARY_POOL_SCAN_LIMIT or len(playable) >= playable_scan_limit:
            break
        scanned += 1
        skip = library_skip(ctx, generation)
        if skip is not None:
            if start_gen is not None and generation.id == start_gen.id:
                raise Refusal(422, "libraryQueueRefusal.startUnplayable")
            skipped.append(skip)
        else:
            playable.append(generation)
    return skipped, playable, scanned < len(candidates)


def _raise_empty_library_pool(pool: LibraryTakePool, unscanned_tail: bool) -> None:
    if unscanned_tail:
        raise Refusal(422, "libraryQueueRefusal.emptyWindow")
    raise Refusal(422, "libraryQueueRefusal.emptyPool", pool=pool)
