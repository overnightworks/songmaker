"""A generation's uploaded inputs: the pool that stores them, its routes and their lifetime.

The only caller is the music worker, which holds the internal token; no ownership check exists
here, so the router's token check is the boundary and runs before a body is read. A client
names an input only by its SHA-256 and a suffix from a closed list; the stored name is built
here from those two, so no client string reaches a path.
"""

from __future__ import annotations

import hashlib
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi import Path as PathParameter
from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.requests import ClientDisconnect

from songmaker_acestep_engine.models import AceStepConfig
from songmaker_acestep_worker.settings import (
    DEFAULT_INPUT_MAX_BYTES,
    DEFAULT_INPUT_POOL_DIR,
    DEFAULT_INPUT_POOL_MAX_BYTES,
)

log = logging.getLogger(__name__)

SHA256_PATTERN: Final = r"^[0-9a-f]{64}$"
INPUT_TOO_LARGE_DETAIL: Final = "Input exceeds the worker's input size bound"
DIGEST_MISMATCH_DETAIL: Final = "Body does not match the announced SHA-256"
POOL_FULL_DETAIL: Final = "Input pool is full of inputs that running tasks name"
ROLE_CONFLICT_DETAIL: Final = "Role {role} names an uploaded input and a path in the config"
INPUT_ABSENT_STATUS: Final = 424
_TEMPORARY_SUFFIX: Final = ".part"


class InputRole(StrEnum):
    SOURCE = "source"
    REFERENCE = "reference"
    ADAPTER = "adapter"


class InputSuffix(StrEnum):
    MP3 = ".mp3"
    WAV = ".wav"
    FLAC = ".flac"
    OGG = ".ogg"
    SAFETENSORS = ".safetensors"


AUDIO_SUFFIXES: Final = frozenset(InputSuffix) - {InputSuffix.SAFETENSORS}

Sha256Hex = Annotated[str, StringConstraints(pattern=SHA256_PATTERN)]
Sha256Path = Annotated[str, PathParameter(pattern=SHA256_PATTERN)]

# The AceStepConfig field each role fills with the stored input's path.
_CONFIG_PATH_FIELDS: Final = {
    InputRole.SOURCE: "src_audio_path",
    InputRole.REFERENCE: "reference_audio_path",
    InputRole.ADAPTER: "lora_path",
}
# An adapter is reused across generations, so it stays in the pool until it is evicted.
_CACHED_ROLES: Final = frozenset({InputRole.ADAPTER})


class InputRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sha256: Sha256Hex
    suffix: InputSuffix

    @property
    def file_name(self) -> str:
        return f"{self.sha256}{self.suffix}"


class InputPresence(BaseModel):
    present: bool


@dataclass(frozen=True)
class AdmittedInputs:
    """A generation's inputs while it holds them: its config, and what to release afterwards."""

    config: AceStepConfig
    named: tuple[tuple[InputRole, InputRef], ...]


@dataclass(frozen=True)
class AdmittedSamples:
    """A training's samples while it holds them; the task's end deletes them."""

    refs: tuple[InputRef, ...]


@dataclass
class InputPool:
    """Inputs on the container's own disk, bounded in size each and in total.

    Pins and recency live in memory because the directory is emptied at start; the order of
    `held` is the recency, oldest first. A presence check from a worker thread reads
    `held` while the event loop reorders it, so a reorder is one `move_to_end` and a key is
    never absent in between. `held` is a field so a test can watch it at that boundary.
    """

    root: Path = Path(DEFAULT_INPUT_POOL_DIR)
    max_input_bytes: int = DEFAULT_INPUT_MAX_BYTES
    max_pool_bytes: int = DEFAULT_INPUT_POOL_MAX_BYTES
    held: OrderedDict[InputRef, int] = field(default_factory=OrderedDict)
    _pins: dict[InputRef, int] = field(default_factory=dict, init=False)
    _in_flight_bytes: int = field(default=0, init=False)

    def contains(self, ref: InputRef) -> bool:
        return ref in self.held

    async def store(self, ref: InputRef, body: AsyncIterator[bytes]) -> None:
        """Hash a body into a temporary file and rename it to `ref` only when the digest matches.

        A body for an input the pool already holds is hashed without being written, so it is
        verified like any other, takes no room and evicts nothing.
        """
        if ref in self.held:
            await self._verify_held(ref, body)
            return
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.root / f"{uuid4().hex}{_TEMPORARY_SUFFIX}"
        digest = hashlib.sha256()
        written = 0
        try:
            with temporary.open("xb") as sink:
                async for chunk in body:
                    self.refuse_over_bound(written + len(chunk))
                    self._make_room(len(chunk))
                    self._in_flight_bytes += len(chunk)
                    written += len(chunk)
                    # A chunk is at most one socket read: hashing and writing it takes
                    # microseconds, so the event loop and the heartbeat keep running.
                    digest.update(chunk)
                    sink.write(chunk)
            self._refuse_mismatch(digest.hexdigest(), ref)
            temporary.replace(self._path(ref))
            self.held[ref] = written
            self.held.move_to_end(ref)
        finally:
            self._in_flight_bytes -= written
            temporary.unlink(missing_ok=True)

    async def _verify_held(self, ref: InputRef, body: AsyncIterator[bytes]) -> None:
        """Hash a body for an input the pool holds and make that input the most recent.

        The input is pinned while the body streams, so no eviction or release removes it
        between the check and the answer.
        """
        digest = hashlib.sha256()
        read = 0
        self._pin(ref)
        try:
            async for chunk in body:
                self.refuse_over_bound(read + len(chunk))
                read += len(chunk)
                digest.update(chunk)
            self._refuse_mismatch(digest.hexdigest(), ref)
            self._touch(ref)
        finally:
            self._unpin(ref)

    def refuse_over_bound(self, size: int) -> None:
        if size > self.max_input_bytes:
            raise HTTPException(status_code=413, detail=INPUT_TOO_LARGE_DETAIL)

    @staticmethod
    def _refuse_mismatch(actual_sha256: str, ref: InputRef) -> None:
        if actual_sha256 != ref.sha256:
            raise HTTPException(status_code=422, detail=DIGEST_MISMATCH_DETAIL)

    def admit(self, inputs: Mapping[InputRole, InputRef], config: AceStepConfig) -> AdmittedInputs:
        """Pin the named inputs and fill the config's path fields; refuse what cannot run."""
        for role in inputs:
            if getattr(config, _CONFIG_PATH_FIELDS[role]):
                raise HTTPException(
                    status_code=422, detail=ROLE_CONFLICT_DETAIL.format(role=role.value),
                )
        self._pin_present(inputs.values())
        paths = {_CONFIG_PATH_FIELDS[role]: str(self._path(ref)) for role, ref in inputs.items()}
        return AdmittedInputs(replace(config, **paths), tuple(inputs.items()))

    def admit_samples(self, samples: Sequence[InputRef]) -> AdmittedSamples:
        """Pin a training's samples; refuse the training when one is absent."""
        self._pin_present(samples)
        return AdmittedSamples(tuple(samples))

    def _pin_present(self, refs: Iterable[InputRef]) -> None:
        named = tuple(refs)
        absent = [ref for ref in named if ref not in self.held]
        if absent:
            raise HTTPException(
                status_code=INPUT_ABSENT_STATUS,
                detail={"absent": [ref.model_dump(mode="json") for ref in absent]},
            )
        for ref in named:
            self._pin(ref)
            self._touch(ref)

    def path_of(self, ref: InputRef) -> Path:
        return self._path(ref)

    def unpin(self, admitted: AdmittedInputs) -> None:
        """Let go of what a refused task named; the inputs stay for the retry."""
        self._unpin_all(ref for _, ref in admitted.named)

    def unpin_samples(self, admitted: AdmittedSamples) -> None:
        """Let go of what a refused training named; the samples stay for the retry."""
        self._unpin_all(admitted.refs)

    def release(self, admitted: AdmittedInputs) -> None:
        """Unpin a finished task's inputs; delete its source and reference no other task names."""
        self.unpin(admitted)
        self._remove_unpinned(ref for role, ref in admitted.named if role not in _CACHED_ROLES)

    def release_samples(self, admitted: AdmittedSamples) -> None:
        """Unpin a finished training's samples; delete those no other task names."""
        self.unpin_samples(admitted)
        self._remove_unpinned(admitted.refs)

    def _unpin_all(self, refs: Iterable[InputRef]) -> None:
        for ref in refs:
            self._unpin(ref)

    def _remove_unpinned(self, refs: Iterable[InputRef]) -> None:
        for ref in refs:
            if ref not in self._pins:
                self._remove(ref)

    def _pin(self, ref: InputRef) -> None:
        self._pins[ref] = self._pins.get(ref, 0) + 1

    def _unpin(self, ref: InputRef) -> None:
        self._pins[ref] -= 1
        if not self._pins[ref]:
            del self._pins[ref]

    def _touch(self, ref: InputRef) -> None:
        """Make a held input the most recently used one: the order of `held` is the recency."""
        self.held.move_to_end(ref)

    def _path(self, ref: InputRef) -> Path:
        return self.root / ref.file_name

    def _remove(self, ref: InputRef) -> None:
        self.held.pop(ref, None)
        try:
            self._path(ref).unlink(missing_ok=True)
        except OSError:
            log.exception("task_input.remove_failed", extra={"input_sha256": ref.sha256})

    def _make_room(self, size: int) -> None:
        """Evict the least recently used unpinned inputs, or refuse when that is not enough."""
        overflow = sum(self.held.values()) + self._in_flight_bytes + size - self.max_pool_bytes
        if overflow <= 0:
            return
        victims: list[InputRef] = []
        freed = 0
        for ref, stored_bytes in self.held.items():
            if freed >= overflow:
                break
            if ref not in self._pins:
                victims.append(ref)
                freed += stored_bytes
        if freed < overflow:
            raise HTTPException(status_code=507, detail=POOL_FULL_DETAIL)
        for ref in victims:
            self._remove(ref)


def register_input_routes(router: APIRouter, pool: InputPool) -> None:
    """Store an input by its digest and say whether one is present; the router checks the token."""

    async def put_input(
        request: Request,
        sha256: Sha256Path,
        suffix: InputSuffix,
    ) -> None:
        announced = request.headers.get("content-length")
        if announced is not None:
            pool.refuse_over_bound(int(announced))
        try:
            await pool.store(InputRef(sha256=sha256, suffix=suffix), request.stream())
        except ClientDisconnect:
            # Nobody is left to answer and the pool removed its temporary file; raising would
            # only log an unhandled ASGI exception for every aborted upload.
            return

    def get_input(
        sha256: Sha256Path,
        suffix: InputSuffix,
    ) -> InputPresence:
        return InputPresence(present=pool.contains(InputRef(sha256=sha256, suffix=suffix)))

    router.add_api_route(
        "/inputs/{sha256}",
        put_input,
        methods=["PUT"],
        status_code=204,
        responses={
            413: {"description": "Input exceeds the byte bound"},
            422: {"description": "Body does not match the SHA-256"},
            507: {"description": "Pool is full of inputs that running tasks name"},
        },
    )
    router.add_api_route("/inputs/{sha256}", get_input, methods=["GET"])
