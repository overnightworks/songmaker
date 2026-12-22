"""Tests for audio I/O functions."""

from __future__ import annotations

import os
import struct
import subprocess
from pathlib import Path
from typing import Callable

import numpy as np
import pytest
from mutagen.id3 import ID3
from support.log_fields import logged_events

from songmaker_audio_engine.audio_io import (
    build_ffmpeg_cmd,
    encode_mp3,
    master_audio,
    read_wav_bytes,
    sanitize_metadata,
    write_stereo_wav,
)
from songmaker_audio_engine.constants import AI_MARK_ID3_DESCRIPTION, IPTC_TRAINED_ALGORITHMIC_MEDIA
from songmaker_audio_engine.errors import MasteringError

pytestmark = pytest.mark.integration


def test_read_wav_bytes_int16(make_wav_bytes: Callable[..., bytes]) -> None:
    samples = np.array([16384, -16384, 0], dtype=np.int16)
    data = make_wav_bytes(samples.tobytes(), n_channels=1, sampwidth=2)
    left, right, rate = read_wav_bytes(data)
    assert rate == 44100
    assert len(left) == 3
    assert abs(left[0] - 0.5) < 0.01
    assert np.array_equal(left, right)


def test_read_wav_bytes_float32(make_wav_bytes: Callable[..., bytes]) -> None:
    samples = np.array([0.5, -0.5], dtype=np.float32)
    data = make_wav_bytes(
        samples.tobytes(), n_channels=1, sampwidth=4, audio_format=3,
    )
    left, right, rate = read_wav_bytes(data)
    assert rate == 44100
    assert len(left) == 2
    assert abs(left[0] - 0.5) < 0.001
    assert np.array_equal(left, right)


def test_read_wav_bytes_stereo(make_wav_bytes: Callable[..., bytes]) -> None:
    left_in = np.array([0.8, 0.4], dtype=np.float32)
    right_in = np.array([0.2, 0.6], dtype=np.float32)
    interleaved = np.empty(4, dtype=np.float32)
    interleaved[0::2] = left_in
    interleaved[1::2] = right_in
    data = make_wav_bytes(
        interleaved.tobytes(), n_channels=2, sampwidth=4, audio_format=3,
    )
    left, right, rate = read_wav_bytes(data)
    assert rate == 44100
    assert len(left) == 2
    assert abs(left[0] - 0.8) < 0.001
    assert abs(right[0] - 0.2) < 0.001


def test_read_wav_bytes_invalid() -> None:
    from songmaker_audio_engine.errors import AudioDecodeError

    with pytest.raises(AudioDecodeError, match="Not a valid WAV"):
        read_wav_bytes(b"not a wav file")


def test_build_ffmpeg_cmd_basic() -> None:
    cmd = build_ffmpeg_cmd("in.wav", "out.mp3", "320k", None)
    assert cmd[0] == "ffmpeg"
    assert "-y" in cmd
    assert "in.wav" in cmd
    assert "out.mp3" in cmd
    assert "320k" in cmd


def test_build_ffmpeg_cmd_with_metadata() -> None:
    meta = {"title": "Song", "artist": "Me", "lyrics": "Hello"}
    cmd = build_ffmpeg_cmd("in.wav", "out.mp3", "320k", meta)
    joined = " ".join(cmd)
    assert "title=Song" in joined
    assert "artist=Me" in joined
    assert "lyrics=Hello" in joined


def test_sanitize_metadata_strips_newlines() -> None:
    assert sanitize_metadata("Hello\nWorld\r\n") == "Hello World  "


def test_sanitize_metadata_strips_null() -> None:
    assert sanitize_metadata("Hello\x00World") == "Hello World"


def test_sanitize_metadata_passes_normal_text() -> None:
    assert sanitize_metadata('Song "With" Quotes & Stuff') == 'Song "With" Quotes & Stuff'


def test_sanitize_metadata_escapes_equals() -> None:
    assert sanitize_metadata("Rock = Life") == "Rock \\= Life"


def test_sanitize_metadata_escapes_backslash() -> None:
    assert sanitize_metadata("path\\to\\file") == "path\\\\to\\\\file"


def test_read_wav_bytes_int32(make_wav_bytes: Callable[..., bytes]) -> None:
    samples = np.array([1073741824, -1073741824], dtype=np.int32)
    data = make_wav_bytes(samples.tobytes(), n_channels=1, sampwidth=4, audio_format=1)
    left, right, rate = read_wav_bytes(data)
    assert rate == 44100
    assert len(left) == 2
    assert abs(left[0] - 0.5) < 0.01


def test_read_wav_bytes_unsupported_format(make_wav_bytes: Callable[..., bytes]) -> None:
    from songmaker_audio_engine.errors import AudioDecodeError

    data = make_wav_bytes(b"\x00" * 8, n_channels=1, sampwidth=8, audio_format=99)
    with pytest.raises(AudioDecodeError):
        read_wav_bytes(data)


def test_read_wav_bytes_missing_data_chunk() -> None:
    from songmaker_audio_engine.errors import AudioDecodeError

    buf = bytearray()
    buf += b"RIFF"
    buf += struct.pack("<I", 20)
    buf += b"WAVE"
    buf += b"fmt "
    fmt_chunk = struct.pack("<HHIIHH", 1, 1, 44100, 88200, 2, 16)
    buf += struct.pack("<I", len(fmt_chunk))
    buf += fmt_chunk
    audio_bytes = bytes(buf)
    with pytest.raises(AudioDecodeError):
        read_wav_bytes(audio_bytes)


def test_master_audio_empty() -> None:
    empty = np.array([], dtype=np.float64)
    with pytest.raises(MasteringError, match="empty"):
        master_audio(empty, empty)


def test_master_audio_returns_arrays() -> None:
    signal = np.sin(np.linspace(0, 100, 44100 * 3)).astype(np.float64) * 0.5
    left, right = master_audio(signal, signal.copy())
    assert len(left) == len(signal)
    assert len(right) == len(signal)


def _logged(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return logged_events(caplog, "songmaker_audio_engine.audio_io")


def test_master_audio_writes_one_ended_line_and_no_started_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    signal = np.sin(np.linspace(0, 100, 44100 * 3)).astype(np.float64) * 0.5

    with caplog.at_level("DEBUG"):
        master_audio(signal, signal.copy(), target_lufs=-14.0, stereo_width=1.0)

    [line] = _logged(caplog)
    assert line["event"] == "mastering.ended"
    assert line["outcome"] == "ok"
    assert line["target_lufs"] == -14.0
    assert line["stereo_width_ratio"] == 1.0


def test_encode_mp3_writes_one_ended_line_and_no_started_line(
    tmp_path: Path, locked_ffmpeg: Path, caplog: pytest.LogCaptureFixture
) -> None:
    left, right = _one_second_of_tone()

    with caplog.at_level("DEBUG"):
        encode_mp3(left, right, str(tmp_path / "song.mp3"), sample_rate=8000)

    [line] = _logged(caplog)
    assert line["event"] == "mp3_encoding.ended"
    assert line["outcome"] == "ok"


def test_encode_mp3_ffmpeg_failure_writes_one_failed_ended_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "ffmpeg"
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(stub_dir))
    signal = np.zeros(100, dtype=np.float64)
    other_signal = signal.copy()
    output_path = str(tmp_path / "test.mp3")

    with caplog.at_level("DEBUG"), pytest.raises(MasteringError):
        encode_mp3(signal, other_signal, output_path)

    [line] = _logged(caplog)
    assert line["event"] == "mp3_encoding.ended"
    assert line["outcome"] == "failed"
    assert line["error_type"] == "CalledProcessError"


def test_encode_mp3_no_ffmpeg(tmp_path: Path) -> None:
    from unittest.mock import patch

    signal = np.zeros(100, dtype=np.float64)
    other_signal = signal.copy()
    with patch("songmaker_audio_engine.audio_io.shutil.which", return_value=None):
        with pytest.raises(MasteringError, match="ffmpeg not found"):
            encode_mp3(signal, other_signal, str(tmp_path / "test.mp3"))


def test_encode_mp3_ffmpeg_failure(tmp_path: Path) -> None:
    from unittest.mock import patch

    signal = np.zeros(100, dtype=np.float64)

    with (
        patch("songmaker_audio_engine.audio_io.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "ffmpeg", stderr=b"error"),
        ),
    ):
        other_signal = signal.copy()
        with pytest.raises(MasteringError, match="MP3 encoding failed"):
            encode_mp3(signal, other_signal, str(tmp_path / "test.mp3"))


def test_an_ffmpeg_that_never_ends_fails_the_encode_and_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stand_in = tmp_path / "bin" / "ffmpeg"
    stand_in.parent.mkdir()
    stand_in.write_text("#!/bin/sh\nexec sleep 5\n")
    stand_in.chmod(0o700)
    monkeypatch.setenv("PATH", f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr("songmaker_audio_engine.audio_io.MP3_ENCODE_TIMEOUT_SECONDS", 0.2)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    signal = np.zeros(100, dtype=np.float64)

    with pytest.raises(MasteringError, match="MP3 encoding failed"):
        encode_mp3(signal, signal.copy(), str(out_dir / "song.mp3"))

    assert list(out_dir.iterdir()) == []


def test_build_ffmpeg_cmd_pipe_input() -> None:
    cmd = build_ffmpeg_cmd("-", "out.mp3", "320k", None)
    assert "pipe:0" in cmd
    assert "-f" in cmd


# ── normalize_dtype edge cases ────────────────────────────────────


def test_read_wav_bytes_uint8(make_wav_bytes: Callable[..., bytes]) -> None:
    samples = np.array([0, 128, 255], dtype=np.uint8)
    data = make_wav_bytes(samples.tobytes(), n_channels=1, sampwidth=1, audio_format=1)
    left, right, rate = read_wav_bytes(data)
    assert rate == 44100
    assert len(left) == 3
    assert abs(left[0] - (-1.0)) < 0.01
    assert abs(left[1] - 0.0) < 0.01
    assert abs(left[2] - (127.0 / 128.0)) < 0.01
    assert np.array_equal(left, right)


def test_read_wav_bytes_float64(make_wav_bytes: Callable[..., bytes]) -> None:
    from songmaker_audio_engine.audio_io import normalize_dtype

    raw = np.array([0.5, -0.5], dtype=np.float64)
    result = normalize_dtype(raw)
    assert result is not None
    assert result.dtype == np.float64
    assert abs(result[0] - 0.5) < 0.001


def test_normalize_dtype_unsupported() -> None:
    from songmaker_audio_engine.audio_io import normalize_dtype

    raw = np.array([1, 2, 3], dtype=np.complex128)
    result = normalize_dtype(raw)
    assert result is None


def test_normalize_dtype_uint8() -> None:
    from songmaker_audio_engine.audio_io import normalize_dtype

    raw = np.array([0, 128, 255], dtype=np.uint8)
    result = normalize_dtype(raw)
    assert result is not None
    assert abs(result[0] - (-1.0)) < 0.01
    assert abs(result[1] - 0.0) < 0.01


def test_normalize_dtype_float32() -> None:
    from songmaker_audio_engine.audio_io import normalize_dtype

    raw = np.array([0.5, -0.5], dtype=np.float32)
    result = normalize_dtype(raw)
    assert result is not None
    assert result.dtype == np.float64


def test_read_wav_bytes_unsupported_dtype() -> None:
    from unittest.mock import patch

    from songmaker_audio_engine.audio_io import read_wav_bytes
    from songmaker_audio_engine.errors import AudioDecodeError

    fake_data = np.array([1, 2, 3], dtype=np.complex128)
    with patch(
        "songmaker_audio_engine.audio_io.scipy_wavfile.read", return_value=(44100, fake_data)
    ):
        valid_header = b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 32
        with pytest.raises(AudioDecodeError, match="Unsupported WAV dtype"):
            read_wav_bytes(valid_header)


def test_read_wav_bytes_2d_single_column() -> None:
    from unittest.mock import patch

    from songmaker_audio_engine.audio_io import read_wav_bytes

    fake_data = np.array([[0.5], [-0.3], [0.1]], dtype=np.float32)
    with patch(
        "songmaker_audio_engine.audio_io.scipy_wavfile.read", return_value=(44100, fake_data)
    ):
        valid_header = b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 32
        left, right, rate = read_wav_bytes(valid_header)
        assert rate == 44100
        assert len(left) == 3
        assert np.array_equal(left, right)


def _one_second_of_tone() -> tuple[np.ndarray, np.ndarray]:
    time = np.arange(8000) / 8000
    tone = 0.3 * np.sin(2 * np.pi * 440 * time)
    return tone, tone


def test_encoded_mp3_carries_the_ai_mark_with_and_without_other_metadata(
    tmp_path: Path, locked_ffmpeg: Path
) -> None:
    left, right = _one_second_of_tone()
    for name, metadata in (("tagged.mp3", {"title": "Song"}), ("bare.mp3", None)):
        path = tmp_path / name
        encode_mp3(left, right, str(path), sample_rate=8000, metadata=metadata)

        frames = ID3(str(path)).getall(f"TXXX:{AI_MARK_ID3_DESCRIPTION}")
        assert [frame.text for frame in frames] == [[IPTC_TRAINED_ALGORITHMIC_MEDIA]]


def test_written_wav_carries_the_ai_mark_in_its_info_chunk(
    tmp_path: Path, locked_ffmpeg: Path
) -> None:
    left, right = _one_second_of_tone()
    path = tmp_path / "take.wav"
    write_stereo_wav(str(path), left, right, 8000)

    tags = subprocess.run(
        [str(locked_ffmpeg), "-v", "error", "-i", str(path), "-f", "ffmetadata", "-"],
        check=True, capture_output=True, text=True,
    ).stdout
    comment = next(line for line in tags.splitlines() if line.startswith("comment="))
    assert IPTC_TRAINED_ALGORITHMIC_MEDIA in comment
    samples, _right, sample_rate = read_wav_bytes(path.read_bytes())
    assert (sample_rate, len(samples)) == (8000, 8000)
