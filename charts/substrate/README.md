# substrate

**Preview:** Chart `1.1.0-preview.rc.3` (Substrate `v1.1.0-rc.3`) is an install-only preview of a single flat Helm chart for Agent Substrate. Upgrades across minor releases (1.1 to 1.2) are not yet supported. See `CHANGELOG.md` for release history and breaking value changes.

This chart installs the full Agent Substrate stack in one Helm release: CRDs, `podcertificate-controller` (in its companion namespace), `ate-api-server`, `ate-idp-server`, `ate-controller`, `atelet`, `atenet-router`, `atenet-egress`, `k8s-credential-provider`, NetworkPolicies, and an optional in-cluster bootstrap Job. It contains no subcharts, no Helm hooks, and no `lookup` calls, so it works identically with `helm install`, `helm template | kubectl apply`, Argo CD, and Flux.

## Kubernetes Prerequisites

The target cluster must enable:

- Feature gates: `ClusterTrustBundle=true`, `ClusterTrustBundleProjection=true`, `PodCertificateRequest=true`
- Runtime API: `certificates.k8s.io/v1beta1=true`

Verified on Kubernetes `v1.37.0` (`kindest/node:v1.37.0`; local `kind` testing with `hack/kind-config.yaml` and `hack/kind-test.sh` requires `kind >= v0.33.0`).

## Quickstart (Local / Kind)

> **Warning:** **NOT RECOMMENDED / NOT SUPPORTED for production.** This chart contains no bundled PostgreSQL or object store. For local clusters and CI, use the example wrapper chart in `examples/substrate-dev/` (commands below assume the repository root), which composes this chart with throwaway single-replica PostgreSQL and RustFS (static credentials `rustfsadmin`):

```bash
helm install substrate ./examples/substrate-dev \
  --dependency-update \
  --namespace ate-system --create-namespace \
  --wait --wait-for-jobs
```

No `ate-setup` or helper scripts are needed. Note that Helm v3 requires `--wait-for-jobs` alongside `--wait` so Helm waits for the `batch/v1` bootstrap and bucket-init Jobs to complete.

## Values Files Convention

| File | Purpose |
|---|---|
| `values.yaml` | The chart's defaults. Helm loads this automatically. Contains shared settings that work across environments, such as resource defaults, probe settings, and feature toggles. |
| `values-<env>.yaml` | A small override file for a specific environment, such as `values-staging.yaml` or `values-production.yaml`. Contains only what differs from the defaults, such as replica counts, hostnames, or references to environment-specific Secrets. |
| `values-example.yaml` | A commented reference for chart consumers (`charts/substrate/values-example.yaml`, included in the packaged `.tgz`; `helm show values` prints `values.yaml` only). Shows what users need to provide, which settings are optional, and how to configure common features. Helm loads it only if explicitly passed with `-f`. |

## Production Install

Provide an external PostgreSQL database and object store.

### Prerequisites Before Installing in Production

1. **PostgreSQL**: Prepare the database, schema (`postgres.schema`, default `substrate`), `ownerRole` (`substrate_owner`), `readWriteRole` (`substrate_readwrite`), and login memberships (`ate-api-server` runs `SET ROLE` on every connection). Create both connection string Secrets in the release namespace (`substrate-postgres-readwrite` with key `readWriteConnectionString`, and `substrate-postgres-owner` with key `ownerConnectionString`).
   - To verify an external database's TLS server certificate, create a `postgres-server-ca` Secret in the release namespace with key `server-ca.pem` (mounted at `/run/postgres-server-ca`) and add `sslmode=verify-ca&sslrootcert=/run/postgres-server-ca/server-ca.pem` to both connection strings.
   - Leave `postgres.clientCertificates.enabled: false` for password or cloud-IAM authentication; enable it only when your database authenticates clients using Substrate's projected pod certificates.
2. **Object store**: Configure either GCS (default backend) or S3. Note that `ateApi.snapshotLocation` uses the `gs://<bucket>/<prefix>` URI format for both backends.

### Google Cloud Storage (GCS)

```bash
helm install substrate ./charts/substrate \
  --namespace ate-system --create-namespace \
  --set ateApi.snapshotLocation=gs://my-substrate-snapshots/ \
  --set objectStorePlugin.transferServiceAccount=substrate-transfer@my-project.iam.gserviceaccount.com \
  --set ateApi.serviceAccount.annotations."iam\.gke\.io/gcp-service-account"=substrate-control@my-project.iam.gserviceaccount.com \
  --set atelet.serviceAccount.annotations."iam\.gke\.io/gcp-service-account"=substrate-node@my-project.iam.gserviceaccount.com \
  --wait --wait-for-jobs
```

See `examples/values-production-gcs.yaml` for a full values file.

### Amazon S3 (or S3-Compatible Storage)

Set `ATE_STORAGE_BACKEND=s3` directly in `objectStorePlugin.extraEnv` (not inside `credentialsSecret`) so the chart skips the GCS-only `transferServiceAccount` check at template time:

```yaml
ateApi:
  snapshotLocation: gs://my-substrate-snapshots/
objectStorePlugin:
  extraEnv:
    - name: ATE_STORAGE_BACKEND
      value: s3
    - name: AWS_REGION
      value: us-east-1
  credentialsSecret: substrate-s3-credentials # optional when using IRSA
```

See `examples/values-production-s3.yaml` for a full values file.

## Zero-CLI Bootstrap and Tradeoffs

By default (`bootstrap.enabled: true`), the chart deploys a plain `batch/v1` Job named with a deterministic hash of its inputs (no Helm hooks, no `lookup`). On a fresh install it performs the one-time setup that previously required `ate-setup`:

1. **Key pools (`bootstrap.createKeyPools: true`)**: Creates any missing CA and JWT Secrets using `GET` before `POST` (never modifying existing Secrets):
   - In `podcertificateController.namespace` (default `podcertificate-controller-system`): `service-dns-ca-pool`, `pod-identity-ca-pool`, `postgres-ca-pool` (Ed25519).
   - In `.Release.Namespace`: `actor-id-ca-pool` (ECDSA P-256), `actor-id-ca-certs` (derived from the cluster's `actor-id-ca-pool`), `egress-mitm-ca-pool` (ECDSA P-256), and `actor-id-jwt-pool` (`ES256` or `RS256`).
2. **API authentication config (`bootstrap.createAuthConfig: true`)**: If neither `ateApi.authentication.issuer` nor `ateApi.authentication.jwtProviders` is set, discovers the cluster's HTTPS OIDC issuer and creates `ConfigMap/ate-api-authentication` if missing. Setting either value explicitly renders `ConfigMap/ate-api-authentication` declaratively and turns off bootstrap auto-discovery.
3. **Default SandboxConfigs (`bootstrap.applySandboxConfigs: true`)**: Default `SandboxConfig` definitions (`gvisor-default`, and `microvm` when enabled) are rendered as JSON inside `ConfigMap/default-sandboxconfigs` (or `ConfigMap/<release>-default-sandboxconfigs` for non-`substrate` releases) rather than directly as custom resources, avoiding `no matches for kind "SandboxConfig"` on fresh installs. The bootstrap Job waits for `CRD/sandboxconfigs.ate.dev` to be established and creates (or server-side applies when `bootstrap.sandboxConfigMode=apply`) each default config.

### Opting Out (External Secret / Key Management)

- **Keep default SandboxConfig application, manage Secrets externally** (Vault, External Secrets Operator, or `ate-setup`):
  ```yaml
  bootstrap:
    createKeyPools: false
  ```
  This drops all Secret RBAC from the bootstrap Job.
- **Disable bootstrap completely**:
  ```yaml
  bootstrap:
    enabled: false
  ```
  This omits the bootstrap Job, ServiceAccount, and all bootstrap RBAC. `ConfigMap/default-sandboxconfigs` (prefixed `<release>-default-sandboxconfigs` for non-`substrate` releases) is still rendered when `sandboxConfigs.gvisor.enabled` or `sandboxConfigs.microvm.enabled` is true so you can apply its payloads externally.

### Explicit Tradeoffs

1. **Secret schema duplication until upstream publishes an `ate-setup` image**: Upstream `v1.1.0-rc.3` does not publish an `ate-setup` container image, and `ate-setup` expects a local git repo root. `files/bootstrap.py` implements the exact `localca.ConcretePool` and `localjwtauthority.ConcretePool` JSON schemas using Python 3 stdlib and OpenSSL 3. Once upstream publishes an `ate-setup` container image, the Job can swap to it without changing chart values. Note that `examples/substrate-dev` also reuses `bootstrap.image` (requiring `python3`) for its RustFS bucket-init Job.
2. **Namespace-scoped Secret `create` RBAC**: Kubernetes RBAC cannot restrict `create` by `resourceNames`. When `bootstrap.createKeyPools: true`, the bootstrap ServiceAccount holds namespace-scoped Secret `create` (with `get` restricted to the exact 7 Secret names) in `.Release.Namespace` and `podcertificateController.namespace`. Set `bootstrap.createKeyPools: false` or `bootstrap.enabled: false` if your cluster policy forbids in-cluster Secret creation.
3. **Create-if-missing without automatic key rotation**: Bootstrap skips any Secret that already exists and never rotates keys. CA and JWT key rotation remains an explicit operator workflow.
4. **Throwaway dev dependencies stay outside this chart**: `examples/substrate-dev/` wraps this chart with single-replica PostgreSQL and RustFS (static credentials `rustfsadmin`) for local testing and CI only; never use it in production.

## GitOps and Parent-Chart Composition

- **Argo CD / Flux**: Point a single Argo CD `Application` (or multi-environment `ApplicationSet` with the Git directory generator) or Flux `HelmRelease` at `charts/substrate`. `bootstrap.ttlSecondsAfterFinished` is omitted (`null`) by default so GitOps controllers do not recreate completed Jobs in a loop. See `examples/argocd-application.yaml`, `examples/argocd-applicationset/`, and `examples/flux-helmrelease.yaml`.
- **Streamed manifests**: `helm template substrate ./charts/substrate ... | kubectl apply -f -` works directly; the companion namespace renders first (`00-podcertificate-namespace.yaml`).
- **Parent-chart extensibility**: Add `substrate` as a single dependency in your parent `Chart.yaml`, nest all Substrate settings under `substrate:` in `values.yaml`, and place vendor-specific templates (such as `PodMonitoring`, Cloud SQL proxy, or custom `NetworkPolicy` objects) in your parent `templates/` directory. See `examples/vendor-parent-chart/`.

## Release Naming and Uninstall Policy

- Installing with release name `substrate` preserves upstream object names (`ate-api-server`, `atelet`, `api`, `idp`, etc.). Any other release name prefixes objects with `<release>-` (truncated to 63 characters), except intentionally unprefixed shared/singleton resources: CRDs, `sandboxconfig-assets`, `podcertificate-controller` (namespace, ServiceAccount, RBAC, and Deployment), `ate-api-authentication`, `ateApi.envVarsConfigMap`, and the 7 key-pool Secrets.
- CRDs (`sandboxconfigs.ate.dev`, `workerpools.ate.dev`) and the companion `podcertificate-controller-system` namespace carry `helm.sh/resource-policy: keep` so they survive `helm uninstall`.

## Migrating from the PR 4149 Three-Chart Layout

This chart consolidates `substrate-base`, `substrate-apiserver`, and `substrate-runtime` into one release. Value changes from PR 4149:

| PR 4149 Three Charts | Single `substrate` Chart |
|---|---|
| Three releases (`substrate-base`, `substrate-apiserver`, `substrate-runtime`) | One release (`substrate`); companion namespace managed via `podcertificateController.namespace` |
| `substrateReleaseName` | Removed — the single release name prefixes objects automatically when not `substrate` |
| `ateApiServerEnvVarsConfigMap` | Moved to `ateApi.envVarsConfigMap` (default `ate-api-server-envvars`) |
| `atenetDataPlane` required (no default) | Defaults to `envoy` (also supports `agentgateway`) |
| External `ate-setup` CLI required | `bootstrap.enabled` defaults to `true` for zero-CLI setup |
| Shared values duplicated across releases | Configured once (`global`, `image`, `preview`, `otel`, `objectStorePlugin`, `podLabels`, `podAnnotations`, `imagePullSecrets`) |

## Values Reference

See `values.yaml` for inline comments and default resource blocks.

### Global, Images, and Shared Metadata

| Key | Default | Description |
|---|---|---|
| `global.imageRegistry` | `""` | Mirror registry host or `host/path` prefix applied to all Substrate and third-party images while keeping repository paths intact. |
| `global.imagePullSecrets` | `[]` | Pull secrets merged with `imagePullSecrets` (must also exist in `podcertificateController.namespace` when distinct). |
| `global.imagePullPolicy` | `""` | Pull policy override (defaults to `IfNotPresent` when empty). |
| `image.registry` | `ghcr.io` | Registry host only (or `ko://` build path; no path prefix). |
| `image.repository` | `agent-substrate/substrate` | Repository path prefix for Substrate component images. |
| `image.tag` | `""` | Image tag; empty uses `Chart.appVersion` (`v1.1.0-rc.3`), `"<none>"` omits the tag for digest/ko builds. |
| `images.agentgateway` | pinned digest | Image reference for AgentGateway when `atenetDataPlane=agentgateway`. |
| `imagePullSecrets` | `[]` | Image pull secrets for all pods in this release. |
| `podLabels` | `{}` | Extra labels on every pod (cannot set `app`). |
| `podAnnotations` | `{}` | Extra annotations on every pod (overrides matching chart annotations). |
| `preview` | `[]` | Feature gates for Substrate components (for example `["ExternalVolumes"]` or `["ALL"]`). |
| `atenetDataPlane` | `envoy` | Gateway data plane: `envoy` or `agentgateway`. |
| `crds.install` | `true` | Render `SandboxConfig` and `WorkerPool` CRDs (with `helm.sh/resource-policy: keep`). |
| `networkPolicies.enabled` | `true` | Render NetworkPolicies across all components. |

### Telemetry and Object Store

| Key | Default | Description |
|---|---|---|
| `otel.endpoint` | `""` | OTLP collector endpoint; empty disables OTLP export cleanly. |
| `otel.traces.enabled` | `true` | Export traces when `otel.endpoint` is set. |
| `otel.traces.samplingRatio` | `0.01` | Parent-based trace sampling ratio. |
| `otel.metrics.enabled` | `true` | Export OTLP metrics when `otel.endpoint` is set, or expose Prometheus (`OTEL_METRICS_EXPORTER=prometheus`) when `otel.endpoint` is empty; `false` sets `OTEL_METRICS_EXPORTER=none`. |
| `otel.logs.enabled` | `true` | Export OTLP actor lifecycle events when `otel.endpoint` is set. |
| `objectStorePlugin.image` | `""` | Custom object-store plugin image; empty uses the in-tree `objectstore-plugin`. |
| `objectStorePlugin.credentialsSecret` | `""` | Secret injected as environment variables into the object-store sidecar. |
| `objectStorePlugin.extraEnv` | `[]` | Environment variables for the object-store sidecar (`ATE_STORAGE_BACKEND` selects `gcs` or `s3`). |
| `objectStorePlugin.transferServiceAccount` | `""` | Required for GCS unless `objectStorePlugin.control.args` is set; unused by S3. |
| `objectStorePlugin.extraVolumes` | `[]` | Extra volumes added to `ate-api-server` and `atelet` pods for the object-store sidecar. |
| `objectStorePlugin.extraVolumeMounts` | `[]` | Extra volume mounts for the object-store sidecar container. |
| `objectStorePlugin.control.{args,startupProbe,resources}` | `[]`, `{}`, `{}` | Overrides for the `ate-api-server` object-store sidecar. |
| `objectStorePlugin.node.{args,startupProbe,resources}` | `[]`, `{}`, requests `50m`/`128Mi` | Overrides for the `atelet` object-store sidecar. |

### PostgreSQL and Certificate Controller

| Key | Default | Description |
|---|---|---|
| `postgres.clientCertificates.enabled` | `false` | Project mTLS client certificates into `ate-api-server`. |
| `postgres.readWriteConnectionStringSecretRef` | `substrate-postgres-readwrite` / `readWriteConnectionString` | Secret name and key for the runtime PostgreSQL connection string. |
| `postgres.ownerConnectionStringSecretRef` | `substrate-postgres-owner` / `ownerConnectionString` | Secret name and key for the schema-owner PostgreSQL connection string. |
| `postgres.readWriteRole` | `substrate_readwrite` | PostgreSQL role assumed by runtime connections. |
| `postgres.ownerRole` | `substrate_owner` | PostgreSQL role assumed by owner/migration connections. |
| `postgres.schema` | `substrate` | PostgreSQL schema name. |
| `podcertificateController.enabled` | `true` | Deploy `podcertificate-controller` and its companion namespace. |
| `podcertificateController.namespace` | `podcertificate-controller-system` | Namespace for `podcertificate-controller` and its CA pool Secrets. |
| `podcertificateController.createNamespace` | `true` | Render the companion Namespace when distinct from `.Release.Namespace` (kept on uninstall). |
| `podcertificateController.replicas` | `1` | Controller replicas. |
| `podcertificateController.workersPerSigner` | `1` | Concurrent signing workers per signer. |
| `podcertificateController.nodeSelector` | `{kubernetes.io/os: linux}` | Node selector for `podcertificate-controller`. |
| `podcertificateController.postgresClientNamespace` | `""` | Defaults to `.Release.Namespace`. |
| `podcertificateController.postgresClientServiceAccount` | `""` | Defaults to this release's `ate-api-server` ServiceAccount. |
| `podcertificateController.postgresClients` | `[]` | Additional `namespace/service-account=user[,user]` entries authorized for PostgreSQL certs. |

### Control Plane, Node Agent, and Gateways

| Key | Default | Description |
|---|---|---|
| `ateApi.enabled` | `true` | Deploy `ate-api-server` and its ConfigMaps/RBAC. |
| `ateApi.replicas` | `2` | API server replicas. |
| `ateApi.snapshotLocation` | `""` | Required in production unless `PerTemplateSnapshotLocation` preview is enabled (`gs://<bucket>/<prefix>`). |
| `ateApi.logLevel` | `info` | Log level (`debug`, `info`, `warn`, `error`). |
| `ateApi.authorization.bootstrapOwners` | `[]` | Bootstrap owner identities; empty defaults to this release's `ate-client` ServiceAccount. |
| `ateApi.authentication.issuer` | `""` | Single HTTPS OIDC issuer (mutually exclusive with `jwtProviders`). Renders `ate-api-authentication` declaratively. |
| `ateApi.authentication.jwtProviders` | `[]` | Full list of `apiconfig.AuthenticationConfig` JWT providers (mutually exclusive with `issuer`). |
| `ateApi.actorJWTIssuer` | `""` | Actor JWT issuer URL; empty defaults to this release's `idp` Service URL. |
| `ateApi.defaultEgressGatewayAddress` | `""` | Empty defaults to this release's `atenet-egress` Service when enabled, or disables default TCP egress when off. |
| `ateApi.ingressRouterSPIFFEIDs` | `null` | Keep `null` to authorize this release's router; set `[]` to authorize none. |
| `ateApi.egressGatewaySPIFFEIDs` | `null` | Keep `null` to authorize this release's egress gateway; set `[]` to authorize none. |
| `ateApi.envVarsConfigMap` | `ate-api-server-envvars` | Non-empty, unprefixed name of the API server env-vars ConfigMap. |
| `ateApi.extraArgs` | `[]` | Extra CLI arguments appended to `ate-api-server`. |
| `ateIdpServer.{enabled,replicas}` | `true`, `2` | Actor JWT discovery (`ate-idp-server`) Deployment. |
| `ateClient.enabled` | `true` | Create the default `ate-client` ServiceAccount. |
| `ateController.{enabled,replicas}` | `true`, `1` | Cluster controller (`ate-controller`) Deployment. |
| `atelet.enabled` | `true` | Node agent (`atelet`) DaemonSet. |
| `atelet.imageCredentialProvider*` | `""` / `[]` | Optional kubelet-style image credential provider config (host path or inline YAML), binary dir, and host files. |
| `atelet.{extraArgs,extraEnv}` | `[]`, `[]` | Extra CLI arguments and environment variables appended to `atelet`. |
| `atenetRouter.{enabled,replicas}` | `true`, `1` | Ingress router Deployment (`envoy` or `agentgateway`). |
| `atenetRouter.ingressAllowedSPIFFEIDs` | `[]` | Client SPIFFE IDs permitted to reach actors (empty denies external ingress). |
| `atenetRouter.requestParking.budget` | `"5s"` | Maximum time to park requests while a suspended actor resumes (`<=15s` recommended with Envoy). |
| `atenetRouter.requestTimeout` | `"60s"` | AgentGateway-only ingress request timeout. |
| `atenetRouter.atenet.resources` | requests `50m`/`128Mi` | Resources for the Envoy-mode `atenet` control sidecar on the router. |
| `atenetEgress.{enabled,replicas}` | `true`, `1` | Egress gateway Deployment (`envoy` or `agentgateway`). |
| `atenetEgress.extraCredentialProviders` | `[]` | Additional `{name, address, cacheTtl}` egress credential providers (`cacheTtl` is AgentGateway-only). |
| `atenetEgress.upstreamCABundle.{configMap,key}` | `""`, `ca.crt` | Optional ConfigMap in `.Release.Namespace` replacing default upstream HTTPS roots. |
| `atenetEgress.logLevel` | `info` | AgentGateway-only `RUST_LOG` filter. |
| `atenetEgress.{atenet,sdsmint}.resources` | see `values.yaml` | Resources for Envoy-mode `atenet` and `sdsmint` sidecars on egress. |
| `credentialProvider.{enabled,replicas,namespacePolicies}` | `true`, `1`, `[]` | Bundled `k8s.io` egress credential provider Deployment and policies. |

### SandboxConfigs and Bootstrap

| Key | Default | Description |
|---|---|---|
| `sandboxConfigs.validation.enabled` | `true` | Install ValidatingAdmissionPolicy for `SandboxConfig`. |
| `sandboxConfigs.gvisor.enabled` | `true` | Include `gvisor-default` (`v9`) in `default-sandboxconfigs`. |
| `sandboxConfigs.microvm.{enabled,assetBucket}` | `false`, `""` | Include `microvm` in `default-sandboxconfigs` (`assetBucket` must be `s3://...` or `gs://...` when enabled). |
| `bootstrap.enabled` | `true` | Run the in-cluster zero-CLI bootstrap Job. |
| `bootstrap.createKeyPools` | `true` | Create missing CA and JWT Secrets (never rotates existing keys). |
| `bootstrap.createAuthConfig` | `true` | Auto-discover OIDC issuer when `ateApi.authentication` is unset. |
| `bootstrap.applySandboxConfigs` | `true` | Apply default `SandboxConfig` payloads once the CRD is established. |
| `bootstrap.sandboxConfigMode` | `createIfMissing` | `createIfMissing` preserves operator edits; `apply` uses server-side apply. |
| `bootstrap.actorJWTAlgorithm` | `ES256` | Key algorithm for `actor-id-jwt-pool`: `ES256` or `RS256`. |
| `bootstrap.caValidityDays` | `365` | Self-signed CA certificate validity period in days. |
| `bootstrap.ttlSecondsAfterFinished` | `null` | Omitted by default for GitOps stability; set an integer TTL to auto-clean completed Jobs. |
| `bootstrap.backoffLimit` | `6` | Retry limit for the bootstrap Job. |
| `bootstrap.image` | pinned `python:3.12-slim` | Image used by the bootstrap Job. |

Each workload component also exposes `serviceAccount.{annotations,labels}`, `podLabels`, `nodeSelector`, and `resources` in `values.yaml` (`ateClient` exposes only `serviceAccount`; `bootstrap` omits `serviceAccount` and `podLabels`).
