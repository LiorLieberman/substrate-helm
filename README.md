# substrate-helm

Single flat Helm chart (`charts/substrate`) for deploying [Agent Substrate](https://github.com/agent-substrate/substrate) (`v1.1.0-rc.3`) without running external setup CLIs.

Instead of splitting Substrate across three separate Helm releases (`substrate-base`, `substrate-apiserver`, and `substrate-runtime`), this repository packages the full stack into one flat chart with no subcharts, no Helm hooks, and no `lookup` calls. Operators can point `helm`, Argo CD, or Flux at one chart, supply values, and bring up a working cluster directly.

> **Preview:** Chart `1.1.0-preview.rc.3` (Substrate `v1.1.0-rc.3`) is an install-only preview. Upgrades across minor releases (1.1 to 1.2) are not yet supported.

## Kubernetes Prerequisites

The cluster must have:

- Feature gates: `ClusterTrustBundle=true`, `ClusterTrustBundleProjection=true`, `PodCertificateRequest=true`
- Runtime API: `certificates.k8s.io/v1beta1=true`

Verified on Kubernetes `v1.37.0` (`kindest/node:v1.37.0`; local `kind` testing with `hack/kind-config.yaml` and `hack/kind-test.sh` requires `kind >= v0.33.0`).

## Quickstart (Local / Kind)

> **Warning:** **NOT RECOMMENDED / NOT SUPPORTED for production.** [`examples/substrate-dev/`](examples/substrate-dev/) is a thin example wrapper chart that depends on `charts/substrate` (via `alias: core`) and adds single-replica throwaway PostgreSQL and RustFS instances with static credentials (`rustfsadmin`). Keeping them in `examples/substrate-dev/` leaves the released `charts/substrate` chart strictly production-only.

```bash
helm install substrate ./examples/substrate-dev \
  --dependency-update \
  --namespace ate-system --create-namespace \
  --wait --wait-for-jobs
```

With Helm v3, pass `--wait-for-jobs` alongside `--wait` so Helm waits for the `batch/v1` bootstrap and bucket-init Jobs to finish.

Pass `examples/values-kind-dev.yaml` to trim control-plane replicas to 1 on smaller local nodes:

```bash
helm install substrate ./examples/substrate-dev \
  --dependency-update \
  --namespace ate-system --create-namespace \
  -f examples/values-kind-dev.yaml \
  --wait --wait-for-jobs
```

## Values Files Convention

| File | Purpose |
|---|---|
| `values.yaml` | The chart's defaults. Helm loads this automatically. Contains shared settings that work across environments, such as resource defaults, probe settings, and feature toggles. |
| `values-<env>.yaml` | A small override file for a specific environment, such as `values-staging.yaml` or `values-production.yaml`. Contains only what differs from the defaults, such as replica counts, hostnames, or references to environment-specific Secrets. |
| `values-example.yaml` | A commented reference for chart consumers ([`charts/substrate/values-example.yaml`](charts/substrate/values-example.yaml)). Shows what users need to provide, which settings are optional, and how to configure common features. Helm loads it only if explicitly passed with `-f`. |

## Production Install

Pre-create your external PostgreSQL connection Secrets (`substrate-postgres-readwrite` and `substrate-postgres-owner`) in the release namespace, and pass values for your object store:

```bash
# Google Cloud Storage (GKE Workload Identity)
helm install substrate ./charts/substrate \
  --namespace ate-system --create-namespace \
  -f examples/values-production-gcs.yaml \
  --wait --wait-for-jobs

# Amazon S3 / S3-compatible storage
helm install substrate ./charts/substrate \
  --namespace ate-system --create-namespace \
  -f examples/values-production-s3.yaml \
  --wait --wait-for-jobs
```

See [`charts/substrate/README.md`](charts/substrate/README.md) for PostgreSQL preparation details, `postgres-server-ca` TLS verification, and the full values reference.

## GitOps (Argo CD and Flux)

Point a single GitOps resource directly at `charts/substrate`—no App-of-Apps wrapper, sync-wave hacks, or multi-release `dependsOn` chains are needed. Both Argo CD examples layer `values-<env>.yaml` files via multi-source `valueFiles` rather than inline `valuesObject`:

- Argo CD (single environment): [`examples/argocd-application.yaml`](examples/argocd-application.yaml)
- Argo CD (multi-environment `ApplicationSet` with Git directory generator): [`examples/argocd-applicationset/`](examples/argocd-applicationset/)
- Flux: [`examples/flux-helmrelease.yaml`](examples/flux-helmrelease.yaml)

Because the chart uses plain Kubernetes resources (no Helm hooks, no `lookup`) and omits `ttlSecondsAfterFinished` on Jobs by default, Argo CD and Flux reconcile cleanly without recreate loops.

## Parent-Chart Extensibility

Vendors and platform teams can wrap `charts/substrate` as a single dependency in a parent chart, keep all Substrate values under one `substrate:` key, and add custom templates (such as `PodMonitoring`, Cloud SQL proxy, or extra `NetworkPolicy` objects) without helper name collisions.

See [`examples/vendor-parent-chart/`](examples/vendor-parent-chart/) for a working example.

## Zero-CLI Bootstrap and Tradeoffs

By default (`bootstrap.enabled: true`), the chart includes a deterministic hash-named `batch/v1` Job that handles one-time cluster setup in-cluster so operators do not need to run `ate-setup`:

- Creates any missing CA pool Secrets (`service-dns-ca-pool`, `pod-identity-ca-pool`, `postgres-ca-pool` in `podcertificateController.namespace`; `actor-id-ca-pool`, `actor-id-ca-certs`, `egress-mitm-ca-pool` in `.Release.Namespace`) and `actor-id-jwt-pool`.
- Auto-discovers the cluster HTTPS OIDC issuer to create `ConfigMap/ate-api-authentication` if neither `ateApi.authentication.issuer` nor `ateApi.authentication.jwtProviders` is set explicitly.
- Waits for `CRD/sandboxconfigs.ate.dev` to be established and applies the default `SandboxConfig` payloads rendered in `ConfigMap/<fullname>-default-sandboxconfigs` (`gvisor-default`, plus `microvm` if enabled).

Operators using Vault, External Secrets Operator, or `ate-setup` can opt out cleanly:

- `--set bootstrap.createKeyPools=false` removes all Secret RBAC while keeping default `SandboxConfig` application.
- `--set bootstrap.enabled=false` omits the bootstrap Job, ServiceAccount, and all bootstrap RBAC completely.

### Tradeoffs Flagged Explicitly

1. **Duplicating `ate-setup` Secret schemas until upstream publishes an image**: Upstream `v1.1.0-rc.3` does not publish an `ate-setup` container image (and `ate-setup` currently checks for a repo root). `charts/substrate/files/bootstrap.py` implements the exact `localca.ConcretePool` and `localjwtauthority.ConcretePool` schemas using Python 3 stdlib and OpenSSL 3. Once upstream publishes an `ate-setup` image, the Job can switch to it without changing user values.
2. **Namespace-scoped Secret `create` RBAC**: Kubernetes RBAC cannot limit `create` by `resourceNames`. When `bootstrap.createKeyPools: true`, the bootstrap ServiceAccount gets namespace-scoped Secret `create` (with `get` scoped to the exact 7 Secret names) in `.Release.Namespace` and `podcertificateController.namespace`. Disable `bootstrap.createKeyPools` or `bootstrap.enabled` if your policy forbids in-cluster Secret creation.
3. **No automatic key rotation**: Bootstrap checks `GET` before `POST` and never overwrites existing Secrets. Key rotation remains an explicit operator operation.
4. **Throwaway-only dev wrapper chart**: [`examples/substrate-dev/`](examples/substrate-dev/) runs single-replica PostgreSQL and RustFS with static credentials (`rustfsadmin`) for local testing and CI only; never use it in production.

## Migrating from Upstream PR 4149 (Three Charts)

- `substrate-base`, `substrate-apiserver`, and `substrate-runtime` are merged into one `substrate` chart.
- `ateApiServerEnvVarsConfigMap` moved to `ateApi.envVarsConfigMap`.
- `substrateReleaseName` was removed (non-`substrate` release names prefix all resources automatically).
- `atenetDataPlane` now defaults to `envoy` (still supports `agentgateway`).
- `bootstrap.enabled` now defaults to `true` for zero-CLI installs.

## Repository Layout

```text
charts/substrate/              Single flat production Helm chart (templates, files, tests, README)
examples/substrate-dev/        Example-only wrapper chart adding throwaway PostgreSQL and RustFS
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
