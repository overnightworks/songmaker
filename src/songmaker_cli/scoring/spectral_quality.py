"""Spectral quality scorer — detects noise artifacts anywhere in a song.

Slides a window across the audio and measures spectral flatness per window.
Music has low flatness (structured harmonics). Noise has high flatness
(flat spectrum). Windows with abnormally high flatness relative to the
song's median are flagged as artifacts.
"""

from __future__ import annotations

import logging
from pathlib import Path

# librosa and scipy attach their submodules lazily (librosa reaches scipy.signal on
# first use); a first import inside a scorer thread can deadlock with another
# scorer thread's, so the main thread loads them here.
import librosa
import librosa.feature.spectral
import numpy as np
import scipy.signal  # noqa: F401 - librosa reaches it through the lazy scipy attribute

from songmaker_cli.constants import (
    SPECTRAL_ABSOLUTE_THRESHOLD,
    SPECTRAL_ARTIFACT_MULTIPLIER,
    SPECTRAL_WINDOW_SECONDS,
)
from songmaker_cli.parser import SongMeta
from songmaker_cli.scoring.models import SpectralQualityScore
from songmaker_cli.scoring.pipeline import AudioData, PipelineConfig, register

log = logging.getLogger(__name__)


@register("spectral_quality")
def score_spectral_quality(
    mp3_path: Path, meta: SongMeta | None = None, audio_data: AudioData | None = None,
    config: PipelineConfig | None = None,
) -> SpectralQualityScore:
    """Detect noise artifacts by analyzing spectral flatness across the song."""
    if audio_data is None:
        from songmaker_cli.scoring.pipeline import load_audio

        audio_data = load_audio(mp3_path)
    audio, sr = audio_data.audio, audio_data.sr

    window_samples = int(SPECTRAL_WINDOW_SECONDS * sr)
    n_windows = max(1, len(audio) // window_samples)

    flatness_values = []
    for i in range(n_windows):
        start = i * window_samples
        end = min(start + window_samples, len(audio))
        chunk = audio[start:end]
        if len(chunk) < sr:
            continue
        flat = float(np.mean(librosa.feature.spectral_flatness(y=chunk)))
        flatness_values.append((start / sr, flat))

    if not flatness_values:
        return SpectralQualityScore(
            mean_flatness=0.0, max_flatness=0.0, artifact_count=0, artifact_windows=(),
        )

    flat_values = [f for _, f in flatness_values]
    median_flat = float(np.median(flat_values))
    relative_threshold = median_flat * SPECTRAL_ARTIFACT_MULTIPLIER
    threshold = max(relative_threshold, SPECTRAL_ABSOLUTE_THRESHOLD)

    artifacts = tuple(
        (round(t, 1), round(f, 4))
        for t, f in flatness_values
        if f > threshold
    )

    mean_flat = float(np.mean(flat_values))
    max_flat = float(np.max(flat_values))

    log.info(
        "spectral_score.computed",
        extra={
            "mean_flatness": mean_flat,
            "max_flatness": max_flat,
            "artifact_count": len(artifacts),
        },
    )

    return SpectralQualityScore(
        mean_flatness=round(mean_flat, 4),
        max_flatness=round(max_flat, 4),
        artifact_count=len(artifacts),
        artifact_windows=artifacts,
    )
