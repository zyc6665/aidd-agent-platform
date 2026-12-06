"""GPU 温度指标的 provider 契约（Q-32）。

原实现有两个叠加缺陷，前者掩盖了后者：

1. ``await detector.get_gpu_stats()`` —— ``get_gpu_stats(self, gpu_index: int)``
   是**同步且必传参**的方法，这一行必然抛 ``TypeError``；
2. ``max(s.temperature for s in stats)`` —— ``GPUStats`` 的字段是
   ``temperature_celsius``，没有 ``temperature``，第 1 条修好后会变成
   ``AttributeError``。

两条都会被 ``get_metric_value`` 吞成 ``provider_error``，于是接入周期巡检后
所有部署都会在 180 秒后永久报 ``metric_provider_error:gpu_temperature``。
"""

from __future__ import annotations

import pytest

from app.monitoring import alert_rules


class _Stat:
    def __init__(self, temperature_celsius: int | None) -> None:
        self.temperature_celsius = temperature_celsius


class _Detector:
    def __init__(self, stats: list[_Stat]) -> None:
        self._stats = stats
        self.calls: list[str] = []

    def get_all_gpu_stats(self) -> list[_Stat]:
        self.calls.append("get_all_gpu_stats")
        return self._stats


@pytest.fixture()
def patch_detector(monkeypatch):
    def _install(stats):
        detector = _Detector(stats)
        monkeypatch.setattr(
            "app.gpu.detector.get_gpu_detector", lambda: detector, raising=True
        )
        return detector

    return _install


@pytest.mark.asyncio
async def test_gpu_temperature_reads_all_gpus_via_sync_api(patch_detector) -> None:
    """走 ``get_all_gpu_stats()``（同步），取所有卡的最大值，不调用 ``get_gpu_stats``。"""
    detector = patch_detector([_Stat(63), _Stat(71), _Stat(58)])

    assert await alert_rules.check_gpu_temperature() == 71.0
    assert detector.calls == ["get_all_gpu_stats"]


@pytest.mark.asyncio
async def test_gpu_temperature_returns_none_without_gpu(patch_detector) -> None:
    """无 GPU 时返回 ``None`` 而不是 ``0.0``——``0.0`` 是假 0，会让规则看起来"很凉快"。"""
    patch_detector([])

    assert await alert_rules.check_gpu_temperature() is None


@pytest.mark.asyncio
async def test_gpu_temperature_returns_none_when_readings_missing(patch_detector) -> None:
    """卡在但读数缺失时同样返回 ``None``，不能把 ``None`` 当 0 参与比较。"""
    patch_detector([_Stat(None)])

    assert await alert_rules.check_gpu_temperature() is None


@pytest.mark.asyncio
async def test_gpu_temperature_provider_does_not_report_error(patch_detector) -> None:
    """端到端：注册 provider 后取到真实值，不会落到 ``provider_error`` 分支。"""
    patch_detector([_Stat(80)])

    engine = alert_rules.AlertRuleEngine()
    engine.register_metric_provider(
        "gpu_temperature", alert_rules.check_gpu_temperature
    )

    assert await engine.get_metric_value("gpu_temperature") == 80.0
