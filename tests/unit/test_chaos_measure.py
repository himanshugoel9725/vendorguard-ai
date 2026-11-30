"""scripts/chaos_measure.py: the MTTD/MTTR arithmetic on hand-made samples (no cluster)."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def chaos() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "chaos_measure", ROOT / "scripts" / "chaos_measure.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _probe(t: float, ok: bool = True, latency: float = 0.05) -> dict[str, object]:
    return {"t": t, "ok": ok, "latency_s": latency}


def _deploy(t: float, ready: int, desired: int = 2) -> dict[str, object]:
    return {"t": t, "ready": ready, "desired": desired}


def test_mttd_and_mttr_from_a_pod_kill(chaos: ModuleType) -> None:
    probes = [_probe(t) for t in range(0, 30)]  # the service never fails (one replica stays)
    deploys = [_deploy(t, 2) for t in range(0, 10)]
    deploys += [_deploy(t, 1) for t in range(10, 16)]  # injected at 10 -> detected at once
    deploys += [_deploy(t, 2) for t in range(16, 30)]
    r = chaos.summarize(probes, deploys, t_inject=10.0, slow_s=1.0, stable=3)
    assert r["mttd_s"] == 0.0
    # healthy again from t=16; three healthy samples in a row are reached at t=17 -> 17 - 10
    assert r["mttr_s"] == 7.0
    assert r["recovered"] is True and r["failed_probes"] == 0 and r["availability_pct"] == 100.0


def test_failed_and_slow_probes_count_as_degraded(chaos: ModuleType) -> None:
    probes = [_probe(t) for t in range(0, 5)]
    probes += [_probe(5, ok=False, latency=2.0), _probe(6, ok=False, latency=2.0)]
    probes += [_probe(7, latency=1.5)]  # slow: still degraded
    probes += [_probe(t) for t in range(8, 20)]
    r = chaos.summarize(probes, [], t_inject=4.5, slow_s=1.0, stable=3)
    assert r["mttd_s"] == 0.5 and r["failed_probes"] == 2
    assert r["mttr_s"] == 5.0  # detected at t=5, three healthy samples (8, 9, 10) -> t=10
    assert r["availability_pct"] < 100


def test_no_visible_effect_means_no_mttd(chaos: ModuleType) -> None:
    probes = [_probe(t) for t in range(0, 20)]
    deploys = [_deploy(t, 2) for t in range(0, 20)]
    r = chaos.summarize(probes, deploys, t_inject=5.0, slow_s=1.0, stable=3)
    assert r["mttd_s"] is None and r["mttr_s"] is None and r["recovered"] is True


def test_never_healed_is_reported(chaos: ModuleType) -> None:
    probes = [_probe(t, ok=t < 5) for t in range(0, 20)]
    r = chaos.summarize(probes, [], t_inject=5.0, slow_s=1.0, stable=3)
    assert r["mttd_s"] == 0.0 and r["mttr_s"] is None and r["recovered"] is False
