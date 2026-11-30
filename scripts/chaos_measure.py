#!/usr/bin/env python3
"""Run one Chaos Mesh experiment against the cluster and measure MTTD and MTTR.

    python scripts/chaos_measure.py deploy/chaos/pod-kill.yaml --out docs/resilience/pod-kill.json

While the experiment runs, two watchers sample the system every ``--interval`` seconds:
  * a probe: GET <base-url>/ready (bad = no answer, non-200, or slower than --slow-s)
  * the deployment: ready replicas vs desired replicas (``kubectl get deploy``)
A moment is DEGRADED when the probe is bad OR ready < desired.
  MTTD = first degraded moment - injection time      (how long until the fault is visible)
  MTTR = first stable healthy moment - detection time (how long until it is healed)
"Stable" means ``--stable`` consecutive healthy samples. Times are wall-clock seconds.
Needs kubectl, Chaos Mesh in the cluster and the API reachable at --base-url (kind: 127.0.0.1:8080).
"""

import argparse
import json
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

Sample = dict[str, Any]


def summarize(
    probes: list[Sample], deploys: list[Sample], t_inject: float, slow_s: float, stable: int
) -> dict[str, Any]:
    """Pure analysis of the samples: MTTD, MTTR, availability and latency. Unit-tested."""
    # One merged timeline. The state at any moment is the latest probe AND the latest deployment
    # sample: degraded if either is bad. (Healthy samples are counted on this merged state.)
    events = sorted(
        [(p["t"], "probe", (not p["ok"]) or p["latency_s"] > slow_s) for p in probes]
        + [(d["t"], "deploy", d["ready"] < d["desired"]) for d in deploys]
    )
    state = {"probe": False, "deploy": False}
    after: list[tuple[float, bool]] = []
    for t, kind, bad in events:
        state[kind] = bad
        if t >= t_inject:
            after.append((t, state["probe"] or state["deploy"]))
    detected = next((t for t, bad in after if bad), None)
    recovered = None
    if detected is not None:
        run = 0
        for t, bad in after:
            if t < detected:
                continue
            run = 0 if bad else run + 1
            if run >= stable:
                recovered = t
                break
    window = [p for p in probes if p["t"] >= t_inject]
    lat = sorted(p["latency_s"] for p in window if p["ok"])
    return {
        "mttd_s": None if detected is None else round(detected - t_inject, 2),
        "mttr_s": None if detected is None or recovered is None else round(recovered - detected, 2),
        "recovered": detected is None or recovered is not None,
        "probes": len(window),
        "failed_probes": sum(1 for p in window if not p["ok"]),
        "availability_pct": round(100 * sum(p["ok"] for p in window) / max(len(window), 1), 2),
        "latency_p50_s": round(statistics.median(lat), 3) if lat else None,
        "latency_p95_s": round(lat[int(0.95 * (len(lat) - 1))], 3) if lat else None,
    }


def _probe(url: str) -> Sample:
    start = time.time()
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            ok = r.status == 200
    except (urllib.error.URLError, OSError):
        ok = False
    return {"t": start, "ok": ok, "latency_s": time.time() - start}


def _deploy(namespace: str, name: str) -> Sample:
    out = subprocess.run(
        ["kubectl", "-n", namespace, "get", "deploy", name, "-o", "json"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    t = time.time()
    try:
        st = json.loads(out.stdout)
        return {
            "t": t,
            "ready": st["status"].get("readyReplicas", 0),
            "desired": st["spec"]["replicas"],
        }
    except (ValueError, KeyError):
        return {"t": t, "ready": 0, "desired": 1}


def _watch(stop: threading.Event, fn: Any, sink: list[Sample], interval: float) -> None:
    while not stop.is_set():
        sink.append(fn())
        stop.wait(interval)


def main() -> None:
    """Inject, observe until healed (or timeout), clean up, write the result."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("experiment", type=Path)
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--namespace", default="vendorguard")
    ap.add_argument("--deployment", default="vendorguard-api")
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--slow-s", type=float, default=1.0, help="a probe slower than this is bad")
    ap.add_argument("--stable", type=int, default=6, help="healthy samples in a row = healed")
    ap.add_argument("--max-s", type=float, default=240, help="give up observing after this long")
    ap.add_argument("--settle-s", type=float, default=20, help="healthy time before injecting")
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    if not a.base_url.startswith(("http://", "https://")):
        ap.error("--base-url must start with http:// or https://")

    probes: list[Sample] = []
    deploys: list[Sample] = []
    stop = threading.Event()
    threads = [
        threading.Thread(
            target=_watch, args=(stop, lambda: _probe(f"{a.base_url}/ready"), probes, a.interval)
        ),
        threading.Thread(
            target=_watch,
            args=(stop, lambda: _deploy(a.namespace, a.deployment), deploys, a.interval),
        ),
    ]
    for t in threads:
        t.start()
    try:
        time.sleep(a.settle_s)
        t_inject = time.time()
        subprocess.run(["kubectl", "apply", "-f", str(a.experiment)], check=True)
        deadline = t_inject + a.max_s
        while time.time() < deadline:
            time.sleep(2)
            r = summarize(probes, deploys, t_inject, a.slow_s, a.stable)
            if r["mttd_s"] is not None and r["recovered"]:
                break
            if r["mttd_s"] is None and time.time() > t_inject + 45:
                break  # nothing became visible in 45 s: report that honestly
    finally:
        subprocess.run(
            ["kubectl", "delete", "-f", str(a.experiment), "--ignore-not-found"], check=False
        )
        time.sleep(a.interval * a.stable + 2)
        stop.set()
        for t in threads:
            t.join()
    result = {
        "experiment": a.experiment.name,
        "injected_at_unix": round(t_inject, 2),
        "settings": {"slow_s": a.slow_s, "stable_samples": a.stable, "interval_s": a.interval},
        **summarize(probes, deploys, t_inject, a.slow_s, a.stable),
    }
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
