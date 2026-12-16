# Changelog

All notable changes to the `substrate` Helm chart (values, breaking changes, templates, RBAC, and CRDs) are documented in this file.

- Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) — group entries under `Breaking Changes`, `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`, and `Security`.
- Versioning: [Semantic Versioning](https://semver.org/) — `MAJOR` for incompatible changes, `MINOR` for backwards-compatible additions, `PATCH` for backwards-compatible fixes.
- Include short before/after `values.yaml` snippets for every breaking change, and a copy-pastable snippet for notable new or required values (see `values-example.yaml` for the full starter).

## [Unreleased]

<!--
### Breaking Changes

#### <Short title>

`<old.value.path>` is no longer supported. Replace:

```yaml
oldKey: value
```

with:

```yaml
newKey:
  field: value
```
-->

## [1.1.0-preview.rc.3] - 2026-12-16

Initial install-only preview targeting Agent Substrate `v1.1.0-rc.3` (upgrades across minor releases are not yet supported).

### Added

- Single flat `substrate` chart with no subcharts, no Helm hooks, and no `lookup` calls (works with `helm install`, `helm template | kubectl apply`, Argo CD, and Flux).
- Bundled `SandboxConfig` and `WorkerPool` CRDs (annotated with `helm.sh/resource-policy: keep`, toggleable via `crds.install`), `podcertificate-controller` in its companion `podcertificate-controller-system` namespace, `ate-api-server`, `ate-idp-server`, `ate-client`, `ate-controller`, `atelet`, Envoy and AgentGateway gateways (`atenetDataPlane`), `k8s-credential-provider`, and `NetworkPolicy` resources.
- Optional in-cluster, hash-named bootstrap Job (`bootstrap.enabled: true`) that creates missing CA/JWT key-pool Secrets without rotating existing keys, optional `ConfigMap/ate-api-authentication`, and default `SandboxConfig`s rendered inside `ConfigMap/default-sandboxconfigs` (`gvisor-default`, plus optional `microvm`). It does not touch PostgreSQL.
- Commented `values-example.yaml` starter packaged inside the chart `.tgz` alongside `values.yaml` (shared defaults).
- Minimal required values for a production GCS install (with PostgreSQL connection Secrets pre-created):

```yaml
ateApi:
  snapshotLocation: gs://my-substrate-snapshots/
objectStorePlugin:
  transferServiceAccount: substrate-transfer@my-project.iam.gserviceaccount.com
```
