# Argo CD + Helm with Git Directory Generator

This example uses an Argo CD `ApplicationSet` with the Git directory generator to deploy one single-release Substrate `Application` per environment directory under `environments/`.

```text
examples/argocd-applicationset/
  applicationset.yaml
  environments/
    staging/
      values-staging.yaml
    production/
      values-production.yaml
```

Helm loads `charts/substrate/values.yaml` automatically; Argo CD layers only the matched `values-<env>.yaml` override file via multi-source `valueFiles` (no inline `valuesObject`).

To add a new environment, create `environments/<env>/values-<env>.yaml` with only the settings that differ from `values.yaml` (and register a matching `<env>` cluster in Argo CD, or adjust `destination`).

```bash
kubectl apply -f examples/argocd-applicationset/applicationset.yaml
```
