# substrate-helm

Single flat Helm chart (`charts/substrate`) for deploying [Agent Substrate](https://github.com/agent-substrate/substrate) (`v1.1.0-rc.3`) without running external setup CLIs.

Instead of splitting Substrate across three Helm releases (`substrate-base`, `substrate-apiserver`, and `substrate-runtime`), the full stack lives in one flat chart with no subcharts, no Helm hooks, and no `lookup` calls.

> **Preview:** Chart `1.1.0-preview.rc.3` (Substrate `v1.1.0-rc.3`) is an install-only preview. Upgrades across minor releases (1.1 to 1.2) are not yet supported.

For prerequisites, production install (GCS and S3), PostgreSQL setup, bootstrap behavior and tradeoffs, PR 4149 migration notes, and the full values reference, see [`charts/substrate/README.md`](charts/substrate/README.md) (the canonical README packaged with the chart) and [`charts/substrate/CHANGELOG.md`](charts/substrate/CHANGELOG.md) for chart changes.

## Quickstart (Local / Kind)

Requires Kubernetes with `ClusterTrustBundle`, `ClusterTrustBundleProjection`, `PodCertificateRequest`, and `certificates.k8s.io/v1beta1` enabled (verified on `v1.37.0`).

> **Warning:** **NOT RECOMMENDED / NOT SUPPORTED for production.** [`examples/substrate-dev/`](examples/substrate-dev/) is an unpublished example wrapper chart (depending on `charts/substrate` via `alias: core`) that adds single-replica throwaway PostgreSQL and RustFS with static credentials (`rustfsadmin`), keeping `charts/substrate` production-only.

```bash
helm install substrate ./examples/substrate-dev \
  --dependency-update \
  --namespace ate-system --create-namespace \
  --wait --wait-for-jobs
```

Add `-f examples/values-kind-dev.yaml` to trim control-plane replicas to 1 on smaller local nodes. With Helm v3, pass `--wait-for-jobs` alongside `--wait` so Helm waits for the bootstrap and bucket-init Jobs to finish.

## GitOps and Extensibility

- **Values starter:** [`charts/substrate/values-example.yaml`](charts/substrate/values-example.yaml) (ships inside the packaged `.tgz`; copy the sections you need into a small `values-<env>.yaml` override file).
- **Production examples:** [`examples/values-production-gcs.yaml`](examples/values-production-gcs.yaml) and [`examples/values-production-s3.yaml`](examples/values-production-s3.yaml).
- **Argo CD (single environment):** [`examples/argocd-application.yaml`](examples/argocd-application.yaml)
- **Argo CD (multi-environment `ApplicationSet`):** [`examples/argocd-applicationset/`](examples/argocd-applicationset/)
- **Flux:** [`examples/flux-helmrelease.yaml`](examples/flux-helmrelease.yaml)
- **Parent-chart extensibility:** [`examples/vendor-parent-chart/`](examples/vendor-parent-chart/)

## Repository Layout

```text
charts/substrate/              Single flat production Helm chart (templates, files, tests, README, CHANGELOG)
examples/substrate-dev/        Unpublished example wrapper chart adding throwaway PostgreSQL and RustFS
examples/                      Production GCS/S3 values, kind dev override, Argo CD, Flux, vendor parent chart
tests/render_test.py           Python render, validation, and bootstrap crypto schema tests
hack/test.sh                   Fast offline verification (helm lint, helm-unittest, render tests)
hack/kind-config.yaml          Kubernetes v1.37 kind config with required feature gates
hack/kind-test.sh              End-to-end install, upgrade, and uninstall test on a dedicated kind cluster
```

## Testing

Run the fast offline suite (requires `helm`, `python3` with `pyyaml`, and either native `helm-unittest` or `docker`):

```bash
bash hack/test.sh
```

Run the live end-to-end `kind` verification (creates and tears down a dedicated `substrate-helm-test` cluster on Kubernetes `v1.37.0`; requires `kind >= v0.33.0`, `kubectl`, `helm`, and `docker`):

```bash
bash hack/kind-test.sh
```

## License

Apache License 2.0. See [`LICENSE`](LICENSE).
