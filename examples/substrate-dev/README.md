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

If you install with a release name other than `substrate` (say `demo`), also point the object-store sidecar at the prefixed RustFS Service and Secret:

```bash
--set core.objectStorePlugin.credentialsSecret=demo-rustfs-credentials \
--set 'core.objectStorePlugin.extraEnv[0].name=ATE_STORAGE_BACKEND' \
--set 'core.objectStorePlugin.extraEnv[0].value=s3' \
--set 'core.objectStorePlugin.extraEnv[1].name=AWS_REGION' \
--set 'core.objectStorePlugin.extraEnv[1].value=us-east-1' \
--set 'core.objectStorePlugin.extraEnv[2].name=AWS_ENDPOINT_URL' \
--set 'core.objectStorePlugin.extraEnv[2].value=http://demo-rustfs:9000' \
--set 'core.objectStorePlugin.extraEnv[3].name=AWS_S3_USE_PATH_STYLE' \
--set-string 'core.objectStorePlugin.extraEnv[3].value=true'
```
