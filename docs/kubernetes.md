# Kubernetes and chaos testing

The manifests in `deploy/k8s/` run the API on Kubernetes. They were applied and exercised on a **local kind
cluster** (Kubernetes v1.37.0, one node, colima on an Intel Mac), not on a managed cluster.

## What is in the box

| Piece | File | Notes |
|---|---|---|
| Namespace, ConfigMap, PVC | `deploy/k8s/base/` | Settings are `VG_*` overrides in the ConfigMap; the API key is in a Secret that `scripts/k8s_up.sh` creates (never in a file) |
| Deployment | `deployment.yaml` | 2 replicas, rolling update with `maxUnavailable: 0`, requests and limits, startup, liveness (`/health`) and readiness (`/ready`) probes, non-root, read-only root filesystem, all capabilities dropped, a 40 s grace period (longer than `api.shutdown_wait_s`) |
| Service | `service.yaml` | ClusterIP with client-IP affinity (a job's status lives in the pod that runs it) |
| Autoscaling | `hpa.yaml`, `pdb.yaml` | HPA on CPU (2 to 4 replicas, 5 minute scale-down window), PodDisruptionBudget `minAvailable: 1` |
| Tracing | `otel-collector.yaml` | A collector that receives OTLP/HTTP and prints spans; the API sends to it when `observability.otel_enabled` is on |
| Local overlay | `overlays/kind/`, `kind-config.yaml` | Local image, NodePort 30080 published on `127.0.0.1:8080` |
| Chaos experiments | `deploy/chaos/` | Chaos Mesh `pod-kill`, `network-delay`, `pod-failure` |

Bring it up (needs docker, kind, kubectl and helm) and tear it down:

```bash
make k8s-up      # kind cluster, image build and load, metrics-server, Chaos Mesh, the app
make k8s-down
```

Then measure an experiment:

```bash
python scripts/chaos_measure.py deploy/chaos/pod-kill.yaml --out docs/resilience/pod-kill.json
```

## Tracing and metrics

* **OpenTelemetry.** With `observability.otel_enabled: true` (set in the ConfigMap) every HTTP request, every
  run (`assessment.run`) and every control (`control.cascade`) is a span; the FastAPI instrumentation accepts an
  incoming W3C `traceparent`. Checked on the cluster: after one upload the collector printed the request
  span, one `assessment.run` span and 25 `control.cascade` spans. **Known gap:** the run runs in a worker
  thread, so its spans are in their own trace (they carry `run_id`, so you can join them), not children of the
  request span.
* **Prometheus.** `GET /metrics` (behind the API key) exposes the stage latency histogram and the run counters.
  No Prometheus server is part of the manifests.
* **Metrics server and HPA.** `kubectl top` and the HPA read CPU (0% of the 70% target at idle). Scaling up under
  load was **not** tested.

## Resilience measurements

`scripts/chaos_measure.py` samples `GET /ready` every 0.5 s and the Deployment's ready replicas, injects the
experiment, and reports two times. A moment is degraded when a probe fails, is slower than `--slow-s`, or ready
replicas are below desired. **MTTD** = first degraded moment minus injection. **MTTR** = from that moment
until 6 consecutive healthy samples. One run per experiment, 2 replicas, mock LLM, kind on a laptop: these are
single measurements, not statistics.

| Experiment | What it does | MTTD | MTTR | Failed probes | Notes |
|---|---|---|---|---|---|
| `pod-kill` | Kill one API pod | 0.84 s | 4.79 s | 0 of 22 | The other replica kept answering; the replacement was Ready within seconds |
| `network-delay` | +400 ms latency on all API pods for 60 s | 0.90 s (slow = over 0.5 s) | 61.88 s (the fault lasted 60 s) | 0 of 64 | Median probe latency rose from about 5 ms to 0.78 s; nothing failed. With the default 1 s threshold this fault is not detected at all |
| `pod-failure` | Make all API pods unavailable for 30 s | 0.47 s | 34.57 s | 46 of 63 (27 % available) | Expected downtime: no replica was left. The pods restarted (restart count 2) and the API served again about 5 s after the fault ended |

What this does and does not show: the 2-replica design survives losing one pod without a failed request, and
a total outage heals by itself in about the fault duration plus a few seconds. It does not show behaviour under
node loss, a multi-node cluster, load, or a real LLM backend. **A running assessment is lost if its pod dies**
(the job queue is in memory): the status then reads `failed` with the message `interrupted`, and the caller must
upload again. The same documents give the same run ID, so nothing is duplicated.

## Failure handling in the application

Timeouts, retries with backoff and fallbacks exist in the application itself (`llm.timeout_s`,
`llm.max_retries`, the decider and retrieval fallbacks, `needs_human_review`), and `restartPolicy: Always` plus
the probes handle crashes. Recorded results are in `docs/resilience/*.json`.

## Security notes

* The manifests pin the API image to a tag that does not exist yet (`1.1.0`): the published `1.0.0` image has
  neither `/ready` nor the `otel` group, so its pods would never become Ready. Cut that release, then pin the
  digest. The local `kind` overlay uses a locally built image and is not affected.
* `/ready` needs no key (probes cannot send one); it queries the memory store at most once per
  `api.ready_cache_s` seconds, so a flood cannot reach the database.
* The pods run as non-root with a read-only root filesystem and no capabilities. The API key lives only in a
  cluster Secret created by `scripts/k8s_up.sh`, which passes it through a pipe (never on a command line).
* **Network policies** (`netpol-*.yaml`): ingress to every pod is denied by default; the API accepts TCP 8000
  only; the collector accepts TCP 4318 only from pods labelled `app=vendorguard-api`, and may open no
  connection itself. Checked on the kind cluster: the API's spans still reached the collector (25 control spans
  after one upload), and a stray pod in the same namespace timed out against the collector but could still
  reach the API on 8000, where the API key is required (401 without it). Two limits: the API policy leaves the
  source open (put your ingress controller's namespace there), and the policy is label-based, so a pod that
  carries the API's label could reach the collector; only RBAC (who may create pods) prevents that. API egress
  is not restricted because the model endpoint depends on your setup.
* The collector pod runs as non-root with the default seccomp profile (verified running), and its image is
  pinned by digest. The API image is not pinned yet because the release that contains it does not exist.

## Not done

* **gRPC and a service split.** The retriever, model and post-processor are modules of one API process, not
  separate services; there are no `.proto` files. That would be a redesign (ADR-022).
* No Helm chart of our own (plain kustomize), no Ingress or TLS, no managed-cluster test, no API egress
  policy, no TLS between the API and the collector.
* Shared state: replicas share one volume and SQLite, which works on one node; a multi-node cluster needs a
  real database. The rate limiter is per process, so the limit is multiplied by the replica count.
