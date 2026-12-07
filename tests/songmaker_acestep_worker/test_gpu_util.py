from __future__ import annotations

import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from songmaker_acestep_worker.gpu_util import (
    GpuHealthStatus,
    check_gpu_health,
    read_gpu_vram_stats,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _clear_pynvml_module():
    sys.modules.pop("pynvml", None)
    yield
    sys.modules.pop("pynvml", None)


def test_check_gpu_health_when_pynvml_not_installed_is_not_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CI box or a laptop with no NVIDIA driver is expected, not an incident."""
    monkeypatch.setitem(sys.modules, "pynvml", None)
    health = check_gpu_health()
    assert health.status is GpuHealthStatus.NOT_INSTALLED
    assert health.is_broken is False


def test_read_gpu_vram_stats_when_pynvml_not_installed_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pynvml", None)
    assert read_gpu_vram_stats() is None


class _FakeNVMLError(Exception):
    pass


class _FakePynvml(ModuleType):
    def __init__(self, *, fails: bool) -> None:
        super().__init__("pynvml")
        self.NVMLError = _FakeNVMLError
        self.nvmlInit = MagicMock()
        self.nvmlShutdown = MagicMock()
        self.nvmlDeviceGetHandleByIndex = MagicMock(
            return_value=MagicMock(),
            side_effect=_FakeNVMLError("Driver/library version mismatch") if fails else None,
        )
        info = MagicMock(used=2 * 1024 * 1024 * 1024, total=24 * 1024 * 1024 * 1024)
        self.nvmlDeviceGetMemoryInfo = MagicMock(return_value=info)


def _install_fake_pynvml(monkeypatch: pytest.MonkeyPatch, *, fails: bool) -> _FakePynvml:
    fake = _FakePynvml(fails=fails)
    monkeypatch.setitem(sys.modules, "pynvml", fake)
    return fake


def test_check_gpu_health_when_nvml_init_fails_is_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install_fake_pynvml(monkeypatch, fails=False)
    fake.nvmlInit = MagicMock(side_effect=_FakeNVMLError("NVML Shared Library Not Found"))
    health = check_gpu_health()
    assert health.status is GpuHealthStatus.UNAVAILABLE
    assert "NVML Shared Library Not Found" in health.detail


def test_read_gpu_vram_stats_survives_a_failing_nvml_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install_fake_pynvml(monkeypatch, fails=False)
    fake.nvmlShutdown = MagicMock(side_effect=_FakeNVMLError("shutdown failed"))
    stats = read_gpu_vram_stats()
    assert stats is not None
    assert stats.total_gb == 24.0
    assert check_gpu_health().status is GpuHealthStatus.OK


def test_check_gpu_health_when_nvml_call_fails_is_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NVML is present but the GPU itself does not answer — the real incident:
    a driver/GPU mismatch after a host reboot. This, and only this, must
    turn a worker's healthcheck red."""
    fake = _install_fake_pynvml(monkeypatch, fails=True)
    health = check_gpu_health()
    assert health.status is GpuHealthStatus.UNAVAILABLE
    assert health.is_broken is True
    assert "Driver/library version mismatch" in health.detail
    fake.nvmlShutdown.assert_called_once()


def test_read_gpu_vram_stats_when_nvml_call_fails_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_pynvml(monkeypatch, fails=True)
    assert read_gpu_vram_stats() is None


def test_check_gpu_health_when_nvml_reachable_is_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_pynvml(monkeypatch, fails=False)
    health = check_gpu_health()
    assert health.status is GpuHealthStatus.OK
    assert health.is_broken is False


def test_read_gpu_vram_stats_when_nvml_reachable_returns_stats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_pynvml(monkeypatch, fails=False)
    stats = read_gpu_vram_stats()
    assert stats is not None
    assert stats.used_gb == 2.0
    assert stats.total_gb == 24.0
