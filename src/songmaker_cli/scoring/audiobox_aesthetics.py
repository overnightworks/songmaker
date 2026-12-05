"""AudioBox Aesthetics scorer — Meta's audio quality prediction model.

Scores audio on four dimensions (1-10 each):
- Content Enjoyment (CE): how enjoyable is the content
- Content Understanding (CU): how understandable is the content
- Production Complexity (PC): how complex is the production
- Production Quality (PQ): how well-produced is the audio
"""

from __future__ import annotations

import logging
import threading
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Final, Protocol

from songmaker_cli.env_override import temporary_env_override
from songmaker_cli.invariants import expect_present
from songmaker_cli.parser import SongMeta
from songmaker_cli.scoring.models import AudioBoxScore
from songmaker_cli.scoring.pipeline import AudioData, PipelineConfig, register

log = logging.getLogger(__name__)



class AestheticsPredictor(Protocol):
    """The one call of the loaded AudioBox model that scoring makes."""

    def forward(self, batch: list[dict[str, str]]) -> list[dict[str, float]]: ...


_predictor: AestheticsPredictor | None = None
_predictor_device: str | None = None
_predictor_lock = threading.Lock()

_CUDA_VISIBLE_DEVICES: Final = "CUDA_VISIBLE_DEVICES"


def clear_cache() -> None:
    import gc

    global _predictor, _predictor_device
    with _predictor_lock:
        if _predictor is not None:
            if hasattr(_predictor, "model") and hasattr(_predictor.model, "cpu"):
                try:
                    _predictor.model.cpu()
                except Exception:
                    log.warning("audiobox_model_move.failed", exc_info=True)
        _predictor = None
        _predictor_device = None
    gc.collect()
    log.info("audiobox_cache.cleared")


def force_cpu_env() -> AbstractContextManager[None]:
    """Temporarily hide CUDA devices to force CPU model loading.

    Must be used under _predictor_lock for thread safety.
    IMPORTANT: Scoring must remain sequential — the lock only protects
    against Songmaker threads, not other processes reading CUDA_VISIBLE_DEVICES.

    Known limitation: AesPredictor has no explicit device parameter, so
    env mutation is the only way to force CPU. If upstream adds device
    support, replace this with direct device passing.
    """
    return temporary_env_override(_CUDA_VISIBLE_DEVICES, "")


@register("audiobox")
def score_audiobox(
    mp3_path: Path, meta: SongMeta | None = None, audio_data: AudioData | None = None,
    config: PipelineConfig | None = None,
) -> AudioBoxScore:
    """Score audio quality using Meta's AudioBox Aesthetics model."""
    effective_config = config if isinstance(config, PipelineConfig) else PipelineConfig()
    predictor = get_predictor(
        effective_config.audiobox_checkpoint_path(), device=effective_config.device,
    )
    result = predictor.forward([{"path": str(mp3_path)}])

    scores = result[0]
    log.info(
        "audiobox_score.computed",
        extra={axis: scores[axis] for axis in ("CE", "CU", "PC", "PQ")},
    )

    return AudioBoxScore(
        content_enjoyment=round(scores["CE"], 2),
        content_understanding=round(scores["CU"], 2),
        production_complexity=round(scores["PC"], 2),
        production_quality=round(scores["PQ"], 2),
    )


def get_predictor(
    checkpoint: Path,
    device: str = "cpu",
) -> AestheticsPredictor:
    """Return a cached AudioBox predictor, loading on first use.

    Uses a threading lock around CUDA_VISIBLE_DEVICES mutation
    to prevent race conditions with concurrent scorers.
    """
    from audiobox_aesthetics.infer import AesPredictor

    global _predictor, _predictor_device
    with _predictor_lock:
        if _predictor_device != device:
            if device == "cpu":
                log.info("audiobox_model.started", extra={"device": "cpu"})
                with force_cpu_env():
                    _predictor = AesPredictor(checkpoint_pth=str(checkpoint))
            else:
                log.info("audiobox_model.started", extra={"device": device})
                _predictor = AesPredictor(checkpoint_pth=str(checkpoint))
            _predictor_device = device
    return expect_present(_predictor, "A predictor is loaded for the requested device")
