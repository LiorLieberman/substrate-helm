{{/*
Copyright 2026 The Agent Substrate Authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/}}

{{/*
Object name for a Substrate component. Keeps upstream names when the release is
named "substrate", and prefixes with the release name otherwise.
*/}}
{{- define "substrate.fullname" -}}
{{- $name := index . 0 -}}
{{- $ctx := index . 1 -}}
{{- if eq $ctx.Release.Name "substrate" -}}
{{- $name -}}
{{- else -}}
{{- printf "%s-%s" $ctx.Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{/*
Image reference for an in-tree Substrate component binary. Rejects paths inside
image.registry so global.imageRegistry can redirect all images cleanly.
*/}}
{{- define "substrate.componentImage" -}}
{{- $name := index . 0 -}}
{{- $ctx := index . 1 -}}
{{- $imageRegistry := $ctx.Values.image.registry | default "" | trimSuffix "/" -}}
{{- if and (contains "/" $imageRegistry) (not (contains "://" $imageRegistry)) -}}
{{- fail (printf "image.registry (%q) carries a path. It is now the registry host only: keep the path in image.repository, e.g. registry: ghcr.io, repository: agent-substrate/substrate." $ctx.Values.image.registry) -}}
{{- end -}}
{{- $globalRegistry := (($ctx.Values.global | default dict).imageRegistry) | default "" | trimSuffix "/" -}}
{{- $registryHost := default $imageRegistry $globalRegistry -}}
{{- $prefix := $registryHost -}}
{{- if $ctx.Values.image.repository -}}
{{- $prefix = printf "%s/%s" $registryHost $ctx.Values.image.repository -}}
{{- end -}}
{{- $tag := $ctx.Values.image.tag | default $ctx.Chart.AppVersion -}}
{{- if ne $tag "<none>" -}}
{{- printf "%s/%s:%s" $prefix $name $tag -}}
{{- else -}}
{{- printf "%s/%s" $prefix $name -}}
{{- end -}}
{{- end -}}

{{/*
Rewrites a full image reference onto global.imageRegistry while preserving its
repository path, using containerd's "." or ":" first-segment registry rule.
*/}}
{{- define "substrate.thirdPartyImage" -}}
{{- $ref := index . 0 -}}
{{- $ctx := index . 1 -}}
{{- $mirror := (($ctx.Values.global | default dict).imageRegistry) | default "" | trimSuffix "/" -}}
{{- if not $mirror -}}
{{- $ref -}}
{{- else -}}
{{- $parts := splitList "/" $ref -}}
{{- $first := first $parts -}}
{{- if and (gt (len $parts) 1) (or (contains "." $first) (contains ":" $first)) -}}
{{- printf "%s/%s" $mirror (join "/" (rest $parts)) -}}
{{- else -}}
{{- printf "%s/%s" $mirror $ref -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Pod imagePullSecrets block: union of chart-level and global.imagePullSecrets.
*/}}
{{- define "substrate.imagePullSecrets" -}}
{{- $merged := concat (.Values.imagePullSecrets | default list) ((.Values.global | default dict).imagePullSecrets | default list) | uniq -}}
{{- if $merged -}}
imagePullSecrets:
{{- toYaml $merged | nindent 0 }}
{{- end -}}
{{- end -}}

{{/*
Shared imagePullPolicy fallback so pods do not drift from global.imagePullPolicy.
*/}}
{{- define "substrate.imagePullPolicy" -}}
{{- ((.Values.global | default dict).imagePullPolicy) | default "IfNotPresent" -}}
{{- end -}}

{{/*
Pod labels: component labels win over top-level podLabels, and neither may set
"app" because workload selectors depend on it.
*/}}
{{- define "substrate.podLabels" -}}
{{- $app := index . 0 -}}
{{- $ctx := index . 2 -}}
{{- $labels := merge (deepCopy (index . 1 | default dict)) (deepCopy ($ctx.Values.podLabels | default dict)) -}}
{{- if hasKey $labels "app" -}}
{{- fail "podLabels must not set app: the workloads select their pods by it" -}}
{{- end -}}
{{- toYaml (merge (dict "app" $app) $labels) -}}
{{- end -}}

{{/*
Pod annotations: top-level podAnnotations overwrite matching chart annotations.
*/}}
{{- define "substrate.podAnnotations" -}}
{{- $ctx := index . 1 -}}
{{- with mergeOverwrite (deepCopy (index . 0 | default dict)) (deepCopy ($ctx.Values.podAnnotations | default dict)) -}}
{{- toYaml . -}}
{{- end -}}
{{- end -}}

{{/*
ServiceAccount labels and annotations for a component. Fails if user labels
collide with chart-managed labels.
*/}}
{{- define "substrate.serviceAccountMetadata" -}}
{{- $component := index . 0 -}}
{{- $chartLabels := index . 1 | default dict -}}
{{- $ctx := index . 2 -}}
{{- $compCfg := index $ctx.Values $component | default dict -}}
{{- $sa := $compCfg.serviceAccount | default dict -}}
{{- $userLabels := $sa.labels | default dict -}}
{{- range $key, $_ := $chartLabels -}}
{{- if hasKey $userLabels $key -}}
{{- fail (printf "%s.serviceAccount.labels must not set %s: the chart sets it" $component $key) -}}
{{- end -}}
{{- end -}}
{{- with merge (dict) $chartLabels $userLabels }}
labels:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $sa.annotations }}
annotations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
OTLP endpoint for a single signal (traces, metrics, or logs), or empty if off.
*/}}
{{- define "substrate.otel.signalEndpoint" -}}
{{- $signal := index . 0 -}}
{{- $ctx := index . 1 -}}
{{- $cfg := index $ctx.Values.otel $signal -}}
{{- if $cfg.enabled -}}
{{- $ctx.Values.otel.endpoint -}}
{{- end -}}
{{- end -}}

{{/*
Pod identity environment variables placed before OTEL_RESOURCE_ATTRIBUTES so
Kubernetes expands the $(POD_*) references in order.
*/}}
{{- define "substrate.otel.resourceEnv" -}}
- name: POD_NAME
  valueFrom:
    fieldRef:
      fieldPath: metadata.name
- name: POD_NAMESPACE
  valueFrom:
    fieldRef:
      fieldPath: metadata.namespace
- name: POD_UID
  valueFrom:
    fieldRef:
      fieldPath: metadata.uid
- name: OTEL_RESOURCE_ATTRIBUTES
  value: k8s.namespace.name=$(POD_NAMESPACE),k8s.pod.name=$(POD_NAME),k8s.pod.uid=$(POD_UID),service.instance.id=$(POD_UID)
{{- end -}}

{{/*
OTEL_* environment entries for Go components. Sets exporters to none/prometheus
when no endpoint resolves so the SDK does not retry localhost:4317.
*/}}
{{- define "substrate.otel.env" -}}
{{- $otel := .Values.otel -}}
{{- if $otel.endpoint }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ $otel.endpoint | quote }}
{{- end }}
{{- range $signal := list "traces" "metrics" "logs" }}
{{- $cfg := index $otel $signal }}
{{- if not (include "substrate.otel.signalEndpoint" (list $signal $)) }}
- name: OTEL_{{ upper $signal }}_EXPORTER
  value: {{ ternary "prometheus" "none" (and $cfg.enabled (eq $signal "metrics")) }}
{{- end }}
{{- end }}
{{- if include "substrate.otel.signalEndpoint" (list "logs" .) }}
- name: OTEL_LOGS_EXPORTER
  value: otlp
{{- end }}
{{- if include "substrate.otel.signalEndpoint" (list "traces" .) }}
- name: OTEL_TRACES_SAMPLER
  value: parentbased_traceidratio
- name: OTEL_TRACES_SAMPLER_ARG
  value: {{ $otel.traces.samplingRatio | quote }}
{{- end }}
{{- end -}}

{{/*
Actor JWT issuer URL, defaulting to this release's in-cluster IdP Service.
*/}}
{{- define "substrate.actorJWTIssuer" -}}
{{- .Values.ateApi.actorJWTIssuer | default (printf "https://%s.%s.svc" (include "substrate.fullname" (list "idp" .)) .Release.Namespace) -}}
{{- end -}}

{{/*
In-cluster DNS host of the API server headless Service.
*/}}
{{- define "substrate.apiServiceHost" -}}
{{- printf "%s.%s.svc" (include "substrate.fullname" (list "api" .)) .Release.Namespace -}}
{{- end -}}

{{/*
Validates and returns the gateway data plane (envoy or agentgateway).
*/}}
{{- define "substrate.atenetDataPlane" -}}
{{- if not (has .Values.atenetDataPlane (list "envoy" "agentgateway")) -}}
{{- fail "atenetDataPlane is required: set envoy or agentgateway" -}}
{{- end -}}
{{- .Values.atenetDataPlane -}}
{{- end -}}

{{/*
JSON array of SPIFFE IDs authorized for a gateway role. When unset, authorizes
this release's gateway if enabled; passes [""] to disable the role cleanly.
*/}}
{{- define "substrate.gatewaySPIFFEIDs" -}}
{{- $ids := index . 0 -}}
{{- $name := index . 1 -}}
{{- $enabled := index . 2 -}}
{{- $ctx := index . 3 -}}
{{- if kindIs "invalid" $ids -}}
{{- if $enabled -}}
{{- $ids = list (printf "spiffe://cluster.local/ns/%s/sa/%s" $ctx.Release.Namespace (include "substrate.fullname" (list $name $ctx))) -}}
{{- else -}}
{{- $ids = list "" -}}
{{- end -}}
{{- else if not $ids -}}
{{- $ids = list "" -}}
{{- end -}}
{{- toJson $ids -}}
{{- end -}}

{{/*
Validated JSON array of egress credential providers ({name, address, cacheTtl}),
starting with the bundled k8s.io provider when credentialProvider.enabled.
*/}}
{{- define "substrate.credentialProviderList" -}}
{{- $providers := list -}}
{{- if .Values.credentialProvider.enabled -}}
{{- $providers = append $providers (dict "name" "k8s.io" "address" (printf "%s.%s.svc:50051" (include "substrate.fullname" (list "k8s-credential-provider" .)) .Release.Namespace)) -}}
{{- end -}}
{{- $seen := dict -}}
{{- range .Values.atenetEgress.extraCredentialProviders -}}
{{- if not .name -}}
{{- fail "atenetEgress.extraCredentialProviders: each provider needs a name" -}}
{{- end -}}
{{- $unknown := omit . "name" "address" "cacheTtl" -}}
{{- if $unknown -}}
{{- fail (printf "atenetEgress.extraCredentialProviders: %s has unknown keys %s; allowed keys are name, address and cacheTtl" .name (keys $unknown | sortAlpha | join ", ")) -}}
{{- end -}}
{{- if eq .name "k8s.io" -}}
{{- fail "atenetEgress.extraCredentialProviders: k8s.io is the bundled provider; set credentialProvider.enabled instead" -}}
{{- end -}}
{{- if hasKey $seen .name -}}
{{- fail (printf "atenetEgress.extraCredentialProviders: duplicate name %q" .name) -}}
{{- end -}}
{{- if not (regexMatch "^[^:]+:[0-9]+$" (.address | default "")) -}}
{{- fail (printf "atenetEgress.extraCredentialProviders: %s needs an address as host:port" .name) -}}
{{- end -}}
{{- if and (hasKey . "cacheTtl") (not (regexMatch "^([0-9]+(ns|us|ms|s|m|h))+$" (toString .cacheTtl))) -}}
{{- fail (printf "atenetEgress.extraCredentialProviders: %s needs cacheTtl in whole ns, us, ms, s, m or h, like 30s or 0s" .name) -}}
{{- end -}}
{{- $_ := set $seen .name true -}}
{{- if and (hasKey . "cacheTtl") (ne $.Values.atenetDataPlane "agentgateway") -}}
{{- fail (printf "atenetEgress.extraCredentialProviders: %s sets cacheTtl, which only atenetDataPlane=agentgateway supports" .name) -}}
{{- end -}}
{{- $providers = append $providers (pick . "name" "address" "cacheTtl") -}}
{{- end -}}
{{- toJson $providers -}}
{{- end -}}

{{/*
AgentGateway credentialProviders block; omitted when empty so injection fails closed.
*/}}
{{- define "substrate.credentialProviders" -}}
{{- $providers := include "substrate.credentialProviderList" . | fromJsonArray -}}
{{- if $providers -}}
credentialProviders:
{{- range $providers }}
- uriAuthority: {{ .name | quote }}
  {{- if hasKey . "cacheTtl" }}
  cacheTtl: {{ .cacheTtl | quote }}
  {{- end }}
  target:
    host: {{ .address | quote }}
    policies:
      backendTLS:
        # Provider serving certificate matches the host without its port.
        hostname: {{ regexReplaceAll ":[^:]*$" .address "" | quote }}
        cert: /run/podidentity.podcert.ate.dev/credential-bundle.pem
        key: /run/podidentity.podcert.ate.dev/credential-bundle.pem
        root: /run/servicedns-ca/trust-bundle.pem
{{- end }}
{{- end }}
{{- end -}}

{{- define "substrate.devPostgresEnabled" -}}
{{- if and .Values.dev.enabled .Values.dev.postgres.enabled -}}true{{- end -}}
{{- end -}}

{{- define "substrate.devRustfsEnabled" -}}
{{- if and .Values.dev.enabled .Values.dev.rustfs.enabled -}}true{{- end -}}
{{- end -}}

{{- define "substrate.effectivePostgresClientCertificatesEnabled" -}}
{{- if or .Values.postgres.clientCertificates.enabled (include "substrate.devPostgresEnabled" .) -}}true{{- end -}}
{{- end -}}

{{- define "substrate.effectiveSnapshotLocation" -}}
{{- if .Values.ateApi.snapshotLocation -}}
{{- .Values.ateApi.snapshotLocation -}}
{{- else if include "substrate.devRustfsEnabled" . -}}
{{- printf "gs://%s/" .Values.dev.rustfs.bucket -}}
{{- end -}}
{{- end -}}

{{- define "substrate.effectiveObjectStoreCredentialsSecret" -}}
{{- if .Values.objectStorePlugin.credentialsSecret -}}
{{- .Values.objectStorePlugin.credentialsSecret -}}
{{- else if include "substrate.devRustfsEnabled" . -}}
{{- include "substrate.fullname" (list "rustfs-credentials" .) -}}
{{- end -}}
{{- end -}}

{{/*
Effective object-store environment list: explicit objectStorePlugin.extraEnv if
set, otherwise the dev RustFS S3 variables when dev RustFS is enabled.
*/}}
{{- define "substrate.effectiveObjectStoreExtraEnv" -}}
{{- if .Values.objectStorePlugin.extraEnv -}}
{{- toYaml .Values.objectStorePlugin.extraEnv -}}
{{- else if include "substrate.devRustfsEnabled" . -}}
- name: ATE_STORAGE_BACKEND
  value: "s3"
- name: AWS_REGION
  value: "us-east-1"
- name: AWS_ENDPOINT_URL
  value: {{ printf "http://%s.%s.svc:9000" (include "substrate.fullname" (list "rustfs" .)) .Release.Namespace | quote }}
- name: AWS_S3_USE_PATH_STYLE
  value: "true"
{{- end -}}
{{- end -}}

{{- define "substrate.renderAuthConfig" -}}
{{- if or .Values.ateApi.authentication.issuer (gt (len (.Values.ateApi.authentication.jwtProviders | default list)) 0) -}}true{{- end -}}
{{- end -}}

{{- define "substrate.hasDefaultSandboxConfigs" -}}
{{- if or .Values.sandboxConfigs.gvisor.enabled .Values.sandboxConfigs.microvm.enabled -}}true{{- end -}}
{{- end -}}

{{- define "substrate.podcertNamespace" -}}
{{- .Values.podcertificateController.namespace | default "podcertificate-controller-system" -}}
{{- end -}}
