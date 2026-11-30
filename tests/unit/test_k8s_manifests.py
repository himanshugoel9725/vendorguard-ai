"""Static checks of deploy/: well formed, hardened, and in step with the app's settings."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from vendorguard.config import load_settings

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "deploy" / "k8s" / "base"


def _docs(path: Path) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def _all() -> list[dict[str, Any]]:
    return [
        d for f in sorted(BASE.glob("*.yaml")) if f.name != "kustomization.yaml" for d in _docs(f)
    ]


def _kind(kind: str, name: str | None = None) -> dict[str, Any]:
    found = [
        d for d in _all() if d["kind"] == kind and (name is None or d["metadata"]["name"] == name)
    ]
    assert len(found) == 1, f"{kind} {name}: {len(found)} found"
    return found[0]


def test_kustomization_lists_every_manifest() -> None:
    listed = set(yaml.safe_load((BASE / "kustomization.yaml").read_text())["resources"])
    assert listed == {f.name for f in BASE.glob("*.yaml") if f.name != "kustomization.yaml"}


def test_every_namespaced_object_is_in_the_vendorguard_namespace() -> None:
    for d in _all():
        if d["kind"] != "Namespace":
            assert d["metadata"]["namespace"] == "vendorguard", d["metadata"]["name"]


def test_api_deployment_has_probes_limits_and_a_hardened_container() -> None:
    dep = _kind("Deployment", "vendorguard-api")
    spec = dep["spec"]["template"]["spec"]
    c = spec["containers"][0]
    assert c["livenessProbe"]["httpGet"]["path"] == "/health"
    assert c["readinessProbe"]["httpGet"]["path"] == "/ready"
    assert "startupProbe" in c
    assert set(c["resources"]) == {"requests", "limits"}
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert c["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["restartPolicy"] == "Always" and spec["automountServiceAccountToken"] is False
    assert dep["spec"]["replicas"] >= 2
    assert not c["image"].endswith(":latest") and ":" in c["image"]


def test_grace_period_covers_the_api_shutdown_wait() -> None:
    settings = load_settings(env_file=None)
    grace = _kind("Deployment", "vendorguard-api")["spec"]["template"]["spec"]
    assert grace["terminationGracePeriodSeconds"] > settings.api.shutdown_wait_s


def test_secrets_come_from_a_secret_never_from_the_config_map() -> None:
    cm = _kind("ConfigMap", "vendorguard-config")["data"]
    assert not any(w in k for k in cm for w in ("KEY", "TOKEN", "PASSWORD", "SECRET"))
    envfrom = _kind("Deployment", "vendorguard-api")["spec"]["template"]["spec"]["containers"][0][
        "envFrom"
    ]
    assert {"secretRef": {"name": "vendorguard-secrets"}} in envfrom
    assert not [f for f in BASE.rglob("*") if f.is_file() and "kind: Secret" in f.read_text()]


def test_config_map_values_are_valid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _kind("ConfigMap", "vendorguard-config")["data"].items():
        monkeypatch.setenv(k, v)
    settings = load_settings(env_file=None)
    assert settings.observability.otel_enabled is True
    assert settings.observability.otel_endpoint.startswith("http://otel-collector.vendorguard")
    assert settings.api.host == "0.0.0.0"  # noqa: S104 - inside the pod; the Service is the boundary


def test_hpa_and_pdb_target_the_api() -> None:
    hpa, pdb = _kind("HorizontalPodAutoscaler"), _kind("PodDisruptionBudget")
    assert hpa["spec"]["scaleTargetRef"]["name"] == "vendorguard-api"
    assert (
        hpa["spec"]["minReplicas"] >= 2 and hpa["spec"]["maxReplicas"] > hpa["spec"]["minReplicas"]
    )
    assert hpa["spec"]["metrics"][0]["resource"]["name"] == "cpu"
    assert pdb["spec"]["selector"]["matchLabels"] == {"app": "vendorguard-api"}


def test_service_selects_the_pods_and_pins_a_client_to_one_pod() -> None:
    svc = _kind("Service", "vendorguard-api")
    assert svc["spec"]["selector"] == {"app": "vendorguard-api"}
    assert svc["spec"]["sessionAffinity"] == "ClientIP"


def test_kind_overlay_exposes_the_node_port_the_cluster_config_maps() -> None:
    cfg = yaml.safe_load((ROOT / "deploy" / "k8s" / "kind-config.yaml").read_text())
    mapping = cfg["nodes"][0]["extraPortMappings"][0]
    assert mapping["listenAddress"] == "127.0.0.1" and mapping["containerPort"] == 30080
    overlay = (ROOT / "deploy" / "k8s" / "overlays" / "kind" / "kustomization.yaml").read_text()
    assert "nodePort" in overlay and "30080" in overlay


def test_chaos_experiments_target_only_the_vendorguard_pods() -> None:
    files = sorted((ROOT / "deploy" / "chaos").glob("*.yaml"))
    assert {f.stem for f in files} == {"pod-kill", "network-delay", "pod-failure"}
    for f in files:
        d = _docs(f)[0]
        assert d["apiVersion"] == "chaos-mesh.org/v1alpha1"
        assert d["spec"]["selector"]["namespaces"] == ["vendorguard"]
        assert d["spec"]["selector"]["labelSelectors"] == {"app": "vendorguard-api"}


def test_base_image_is_not_the_release_that_lacks_ready_and_the_collector_is_non_root() -> None:
    c = _kind("Deployment", "vendorguard-api")["spec"]["template"]["spec"]["containers"][0]
    # v1.0.0 has no /ready (its pods would never be Ready): use 1.1.0 or later, pinned by digest
    assert ":1.1.0@sha256:" in c["image"] and len(c["image"].split("@sha256:")[1]) == 64
    collector = _kind("Deployment", "otel-collector")["spec"]["template"]["spec"]
    assert collector["securityContext"]["runAsNonRoot"] is True
    assert collector["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}


def test_network_policies_deny_by_default_and_limit_the_collector_to_the_api() -> None:
    policies = {d["metadata"]["name"]: d for d in _all() if d["kind"] == "NetworkPolicy"}
    assert set(policies) == {
        "default-deny-ingress",
        "api-ingress",
        "collector-ingress-from-api-only",
    }
    deny = policies["default-deny-ingress"]["spec"]
    assert (
        deny["podSelector"] == {} and deny["policyTypes"] == ["Ingress"] and "ingress" not in deny
    )
    api = policies["api-ingress"]["spec"]
    assert api["ingress"] == [{"ports": [{"protocol": "TCP", "port": 8000}]}]
    coll = policies["collector-ingress-from-api-only"]["spec"]
    assert coll["ingress"][0]["from"] == [
        {"podSelector": {"matchLabels": {"app": "vendorguard-api"}}}
    ]
    assert coll["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 4318}]
    assert coll["egress"] == []  # the collector may not open connections


def test_collector_image_is_pinned_by_digest() -> None:
    image = _kind("Deployment", "otel-collector")["spec"]["template"]["spec"]["containers"][0][
        "image"
    ]
    assert "@sha256:" in image and len(image.split("@sha256:")[1]) == 64


def test_the_api_key_never_appears_on_a_command_line() -> None:
    script = (ROOT / "scripts" / "k8s_up.sh").read_text(encoding="utf-8")
    assert "--from-literal" not in script and "--from-file=VG_API__AUTH_KEY=/dev/stdin" in script
