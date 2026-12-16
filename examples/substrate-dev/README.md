# substrate-dev (Example Only)

Example wrapper chart that composes [`charts/substrate`](../../charts/substrate) (under dependency alias `core`) with throwaway single-replica PostgreSQL and RustFS manifests so the released `substrate` chart stays strictly production-only.

> **Warning:** **NOT RECOMMENDED / NOT SUPPORTED for production.** `devPostgres` and `devRustfs` run single-replica instances with static dev credentials (`rustfsadmin`) for local clusters and CI only.

## Install (Local / Kind)

```bash
helm install substrate ./examples/substrate-dev \
  --dependency-update \
  --namespace ate-system --create-namespace \
  --wait --wait-for-jobs
```

With Helm v3, pass `--wait-for-jobs` alongside `--wait` so Helm waits for the `batch/v1` bootstrap and bucket-init Jobs to finish.

To trim control-plane replicas to 1 on a smaller single-node `kind` cluster, pass [`examples/values-kind-dev.yaml`](../values-kind-dev.yaml):

```bash
helm install substrate ./examples/substrate-dev \
  --dependency-update \
  --namespace ate-system --create-namespace \
  -f examples/values-kind-dev.yaml \
  --wait --wait-for-jobs
```

## Customizing `substrate` Settings

Because `Chart.yaml` sets `alias: core` on the `substrate` dependency, pass chart overrides under `core.*` (for example `--set core.atenetDataPlane=agentgateway` or `--set core.ateApi.logLevel=debug`).
