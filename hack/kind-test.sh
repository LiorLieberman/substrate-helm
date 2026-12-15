#!/usr/bin/env bash
# Copyright 2026 The Agent Substrate Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CHART="${ROOT}/charts/substrate"
DEV_CHART_SRC="${ROOT}/examples/substrate-dev"
KIND_CONFIG="${ROOT}/hack/kind-config.yaml"

KIND_BIN="${KIND_BIN:-kind}"
CLUSTER_NAME="${KIND_CLUSTER_NAME:-substrate-helm-test}"
RELEASE_NAME="${HELM_RELEASE_NAME:-substrate}"
NAMESPACE="${HELM_NAMESPACE:-ate-system}"
PODCERT_NS="${PODCERT_NAMESPACE:-podcertificate-controller-system}"
KEEP_CLUSTER="${KEEP_CLUSTER:-0}"

if [[ "${CLUSTER_NAME}" == "tcp-demo" ]]; then
  echo "error: refusing to use protected cluster name 'tcp-demo'" >&2
  exit 1
fi

SCRATCH_BASE="${SUBSTRATE_TEST_TMPDIR:-${XDG_CACHE_HOME:-${HOME}/.cache}/substrate-helm-test}"
if [[ "${SCRATCH_BASE}" == /google/src/cloud* ]]; then
  echo "error: refusing to create scratch directory inside CitC (${SCRATCH_BASE})" >&2
  exit 1
fi
mkdir -p "${SCRATCH_BASE}"
SCRATCH_DIR="$(mktemp -d "${SCRATCH_BASE}/kind-e2e.XXXXXX")"
export KUBECONFIG="${SCRATCH_DIR}/kubeconfig"

PF_PIDS=()
HAS_TCP_DEMO=0
if "${KIND_BIN}" get clusters 2>/dev/null | grep -qx "tcp-demo"; then
  HAS_TCP_DEMO=1
fi

stop_port_forwards() {
  for pid in "${PF_PIDS[@]:-}"; do
    if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
      kill "${pid}" 2>/dev/null || true
      wait "${pid}" 2>/dev/null || true
    fi
  done
  PF_PIDS=()
}

dump_diagnostics() {
  if [[ ! -f "${KUBECONFIG}" ]]; then
    return
  fi
  echo "=== Cluster diagnostics ===" >&2
  kubectl get pods,jobs,pvc,secrets,cm -n "${PODCERT_NS}" -o wide >&2 || true
  kubectl get pods,jobs,pvc,secrets,cm -n "${NAMESPACE}" -o wide >&2 || true
  kubectl get clustertrustbundles,sandboxconfigs >&2 || true
  kubectl get events -A --sort-by=.lastTimestamp | tail -n 40 >&2 || true
  for ns in "${PODCERT_NS}" "${NAMESPACE}"; do
    for pod in $(kubectl get pods -n "${ns}" -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true); do
      phase="$(kubectl get pod -n "${ns}" "${pod}" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
      ready="$(kubectl get pod -n "${ns}" "${pod}" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null || true)"
      if [[ "${phase}" != "Succeeded" && "${ready}" != "True" ]]; then
        echo "--- Logs for ${ns}/${pod} (phase=${phase} ready=${ready}) ---" >&2
        kubectl describe pod -n "${ns}" "${pod}" | tail -n 40 >&2 || true
        kubectl logs -n "${ns}" "${pod}" --all-containers --tail=50 >&2 || true
      fi
    done
  done
}

cleanup() {
  local rc=$?
  stop_port_forwards
  if [[ "${rc}" -ne 0 ]]; then
    dump_diagnostics
  fi
  if [[ "${KEEP_CLUSTER}" != "1" ]]; then
    echo "==> Tearing down kind cluster '${CLUSTER_NAME}'"
    "${KIND_BIN}" delete cluster --name "${CLUSTER_NAME}" >/dev/null 2>&1 || true
  else
    echo "==> KEEP_CLUSTER=1 set; leaving cluster '${CLUSTER_NAME}' running (KUBECONFIG=${KUBECONFIG})"
  fi
  if [[ "${HAS_TCP_DEMO}" == "1" ]]; then
    if "${KIND_BIN}" get clusters 2>/dev/null | grep -qx "tcp-demo"; then
      echo "==> Verified existing kind cluster 'tcp-demo' is untouched"
    else
      echo "error: expected existing kind cluster 'tcp-demo' to remain intact" >&2
      rc=1
    fi
  fi
  if [[ "${KEEP_CLUSTER}" != "1" ]]; then
    rm -rf "${SCRATCH_DIR}"
  fi
  exit "${rc}"
}
trap cleanup EXIT

free_local_port() {
  python3 - <<'EOF'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
EOF
}

secret_checksums() {
  python3 - "${PODCERT_NS}" "${NAMESPACE}" <<'EOF'
import hashlib, json, subprocess, sys

podcert_ns, ns = sys.argv[1], sys.argv[2]
targets = [
    (podcert_ns, "service-dns-ca-pool"),
    (podcert_ns, "pod-identity-ca-pool"),
    (podcert_ns, "postgres-ca-pool"),
    (ns, "actor-id-ca-pool"),
    (ns, "actor-id-ca-certs"),
    (ns, "egress-mitm-ca-pool"),
    (ns, "actor-id-jwt-pool"),
]
out = {}
for target_ns, name in targets:
    raw = subprocess.check_output(
        ["kubectl", "get", "secret", "-n", target_ns, name, "-o", "json"],
        text=True,
    )
    obj = json.loads(raw)
    canonical = json.dumps(obj.get("data") or {}, sort_keys=True).encode("utf-8")
    out[f"{target_ns}/{name}"] = hashlib.sha256(canonical).hexdigest()
print(json.dumps(out, sort_keys=True))
EOF
}

assert_all_workloads_ready() {
  local expected_dp="$1"
  python3 - "${PODCERT_NS}" "${NAMESPACE}" "${expected_dp}" <<'EOF'
import json, subprocess, sys

podcert_ns, ns, expected_dp = sys.argv[1], sys.argv[2], sys.argv[3]

def get_json(*args):
    return json.loads(subprocess.check_output(["kubectl", "get", *args, "-o", "json"], text=True))

for check_ns in (podcert_ns, ns):
    pods = get_json("pods", "-n", check_ns)["items"]
    for pod in pods:
        name = pod["metadata"]["name"]
        # Skip old ReplicaSet pods still draining after a rolling upgrade.
        if pod["metadata"].get("deletionTimestamp"):
            continue
        phase = pod.get("status", {}).get("phase")
        owners = [o.get("kind") for o in (pod["metadata"].get("ownerReferences") or [])]
        if "Job" in owners:
            assert phase == "Succeeded", f"Job pod {check_ns}/{name} has phase {phase}"
            continue
        assert phase == "Running", f"Pod {check_ns}/{name} is not Running (phase={phase})"
        conds = {c["type"]: c["status"] for c in (pod.get("status", {}).get("conditions") or [])}
        assert conds.get("Ready") == "True", f"Pod {check_ns}/{name} is not Ready"

def ready_count(check_ns, selector):
    pods = [
        p
        for p in get_json("pods", "-n", check_ns, "-l", selector)["items"]
        if not p["metadata"].get("deletionTimestamp")
    ]
    ready = 0
    for p in pods:
        conds = {c["type"]: c["status"] for c in (p.get("status", {}).get("conditions") or [])}
        if conds.get("Ready") == "True":
            ready += 1
    return ready, pods

expected = [
    (podcert_ns, "app=podcertificate-controller", 1),
    (ns, "app=postgres", 1),
    (ns, "app=rustfs", 1),
    (ns, "app=ate-api-server", 2),
    (ns, "app=ate-idp-server", 2),
    (ns, "app=ate-controller", 1),
    (ns, "app=atelet", 1),
    (ns, "app=atenet-router", 1),
    (ns, "app=atenet-egress", 1),
    (ns, "app=k8s-credential-provider", 1),
]
for check_ns, sel, minimum in expected:
    count, pods = ready_count(check_ns, sel)
    assert count >= minimum, f"Expected >= {minimum} Ready pods for {check_ns} {sel}, got {count}"
    if expected_dp == "agentgateway" and sel in ("app=atenet-router", "app=atenet-egress"):
        container_names = [c["name"] for c in pods[0]["spec"]["containers"]]
        assert "agentgateway" in container_names, f"{sel} containers {container_names} missing agentgateway"
    print(f"  OK {check_ns}/{sel}: {count} Ready")

print(f"All expected workloads Ready (dataPlane={expected_dp})")
EOF
}

assert_jobs_complete() {
  python3 - "${NAMESPACE}" <<'EOF'
import json, subprocess, sys

ns = sys.argv[1]
jobs = json.loads(
    subprocess.check_output(["kubectl", "get", "jobs", "-n", ns, "-o", "json"], text=True)
)["items"]
by_prefix = {"bootstrap-": [], "rustfs-bucket-init-": []}
for job in jobs:
    name = job["metadata"]["name"]
    for prefix in by_prefix:
        if name.startswith(prefix):
            by_prefix[prefix].append(job)

for prefix, matched in by_prefix.items():
    assert matched, f"No Job found matching prefix {prefix!r} in {ns}"
    for job in matched:
        name = job["metadata"]["name"]
        status = job.get("status") or {}
        conds = {c["type"]: c["status"] for c in (status.get("conditions") or [])}
        assert status.get("succeeded", 0) >= 1 and conds.get("Complete") == "True", (
            f"Job {name} is not Complete: {status}"
        )
        print(f"Job {name}: Complete (succeeded={status.get('succeeded')})")
EOF
}

KIND_VERSION_OUT="$("${KIND_BIN}" version)"
echo "==> Using kind binary: ${KIND_BIN} (${KIND_VERSION_OUT})"
python3 - "${KIND_VERSION_OUT}" <<'EOF'
import re, sys
m = re.search(r"kind v(\d+)\.(\d+)\.(\d+)", sys.argv[1])
if m and (int(m.group(1)), int(m.group(2))) < (0, 33):
    sys.stderr.write(
        f"error: kind {m.group(0)} is too old for Kubernetes v1.37 (kubeadm.k8s.io/v1beta4 requires kind >= v0.33.0)\n"
    )
    sys.exit(1)
EOF
echo "==> Creating fresh kind cluster '${CLUSTER_NAME}'"
"${KIND_BIN}" delete cluster --name "${CLUSTER_NAME}" >/dev/null 2>&1 || true
"${KIND_BIN}" create cluster \
  --name "${CLUSTER_NAME}" \
  --config "${KIND_CONFIG}" \
  --kubeconfig "${KUBECONFIG}" \
  --wait 120s

# Match upstream kind node setup for gVisor loopback pod networking.
for node in $("${KIND_BIN}" get nodes --name "${CLUSTER_NAME}"); do
  docker exec "${node}" sysctl -w net.ipv4.conf.all.proxy_arp=1 >/dev/null
  docker exec "${node}" sysctl -e -w net.ipv6.conf.all.proxy_ndp=1 >/dev/null
done

# Mirror charts/substrate and examples/substrate-dev into scratch so dependency build does not dirty git.
mkdir -p "${SCRATCH_DIR}/repo/charts" "${SCRATCH_DIR}/repo/examples"
cp -a "${CHART}" "${SCRATCH_DIR}/repo/charts/substrate"
cp -a "${DEV_CHART_SRC}" "${SCRATCH_DIR}/repo/examples/substrate-dev"
rm -rf "${SCRATCH_DIR}/repo/examples/substrate-dev/charts" "${SCRATCH_DIR}/repo/examples/substrate-dev/Chart.lock"
DEV_CHART="${SCRATCH_DIR}/repo/examples/substrate-dev"
echo "==> Building examples/substrate-dev dependencies in scratch"
helm dependency build "${DEV_CHART}" >/dev/null

echo "==> [1/3] Fresh zero-CLI helm install via examples/substrate-dev (Envoy)"
helm install "${RELEASE_NAME}" "${DEV_CHART}" \
  -n "${NAMESPACE}" --create-namespace \
  --wait --wait-for-jobs --timeout 5m

echo "==> Verifying Jobs completed and all workloads are Ready"
assert_jobs_complete
assert_all_workloads_ready envoy

echo "==> Verifying all 7 key-pool Secrets, auth ConfigMap, 4 ClusterTrustBundles, and SandboxConfig/gvisor-default"
for sec in service-dns-ca-pool pod-identity-ca-pool postgres-ca-pool; do
  kubectl get secret -n "${PODCERT_NS}" "${sec}" >/dev/null
done
for sec in actor-id-ca-pool actor-id-ca-certs egress-mitm-ca-pool actor-id-jwt-pool; do
  kubectl get secret -n "${NAMESPACE}" "${sec}" >/dev/null
done
kubectl get configmap -n "${NAMESPACE}" ate-api-authentication -o jsonpath='{.data.authentication\.yaml}' | grep -q "jwtProviders:"

for ctb in \
  "servicedns.podcert.ate.dev:identity:primary-bundle" \
  "podidentity.podcert.ate.dev:identity:primary-bundle" \
  "postgres.podcert.ate.dev:identity:primary-bundle" \
  "egress-mitm.ate.dev:mitm:primary-bundle"; do
  bundle="$(kubectl get clustertrustbundle "${ctb}" -o jsonpath='{.spec.trustBundle}')"
  if [[ -z "${bundle}" ]]; then
    echo "error: ClusterTrustBundle ${ctb} has empty trustBundle" >&2
    exit 1
  fi
done

sc_version="$(kubectl get sandboxconfig gvisor-default -o jsonpath='{.spec.defaultVersion}')"
if [[ "${sc_version}" != "v9" ]]; then
  echo "error: expected SandboxConfig/gvisor-default defaultVersion=v9, got '${sc_version}'" >&2
  exit 1
fi

echo "==> Verifying live TLS-trusted ate-idp-server JWKS and ate-api-server /readyz"
kubectl get clustertrustbundle "servicedns.podcert.ate.dev:identity:primary-bundle" \
  -o jsonpath='{.spec.trustBundle}' > "${SCRATCH_DIR}/servicedns-ca.pem"

IDP_PORT="$(free_local_port)"
kubectl port-forward -n "${NAMESPACE}" svc/idp "${IDP_PORT}:443" >"${SCRATCH_DIR}/pf-idp.log" 2>&1 &
PF_PIDS+=("$!")

API_PORT="$(free_local_port)"
kubectl port-forward -n "${NAMESPACE}" deployment/ate-api-server "${API_PORT}:9091" >"${SCRATCH_DIR}/pf-api.log" 2>&1 &
PF_PIDS+=("$!")

for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${API_PORT}/readyz" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

api_status="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:${API_PORT}/readyz")"
if [[ "${api_status}" != "200" ]]; then
  echo "error: expected ate-api-server /readyz HTTP 200, got ${api_status}" >&2
  exit 1
fi
echo "ate-api-server /readyz returned HTTP 200"

idp_host="idp.${NAMESPACE}.svc"
for _ in $(seq 1 30); do
  if curl -fsS --cacert "${SCRATCH_DIR}/servicedns-ca.pem" \
    --resolve "${idp_host}:${IDP_PORT}:127.0.0.1" \
    "https://${idp_host}:${IDP_PORT}/.well-known/openid-configuration" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
oidc_json="$(curl -fsS --cacert "${SCRATCH_DIR}/servicedns-ca.pem" \
  --resolve "${idp_host}:${IDP_PORT}:127.0.0.1" \
  "https://${idp_host}:${IDP_PORT}/.well-known/openid-configuration")"
jwks_json="$(curl -fsS --cacert "${SCRATCH_DIR}/servicedns-ca.pem" \
  --resolve "${idp_host}:${IDP_PORT}:127.0.0.1" \
  "https://${idp_host}:${IDP_PORT}/openid/v1/jwks")"

python3 - "${NAMESPACE}" "${oidc_json}" "${jwks_json}" <<'EOF'
import base64, json, subprocess, sys

ns, oidc_raw, jwks_raw = sys.argv[1], sys.argv[2], sys.argv[3]
oidc = json.loads(oidc_raw)
jwks = json.loads(jwks_raw)
assert oidc["issuer"] == f"https://idp.{ns}.svc", f"Unexpected issuer: {oidc}"
assert oidc["jwks_uri"] == f"https://idp.{ns}.svc/openid/v1/jwks", f"Unexpected jwks_uri: {oidc}"

pool_b64 = subprocess.check_output(
    ["kubectl", "get", "secret", "-n", ns, "actor-id-jwt-pool", "-o", "jsonpath={.data.pool}"],
    text=True,
)
pool = json.loads(base64.b64decode(pool_b64).decode("utf-8"))
active_kid = pool["ActiveForSigning"]
keys = jwks.get("keys") or []
matched = [k for k in keys if k.get("kid") == active_kid and k.get("alg") == "ES256"]
assert matched, f"Expected ES256 key with kid={active_kid} in JWKS: {jwks}"
print(f"Verified TLS-trusted ate-idp-server JWKS (kid={active_kid}, alg=ES256)")
EOF
stop_port_forwards

echo "==> [2/3] Verifying idempotent upgrade (zero key rotation) and AgentGateway switch"
CHECKSUMS_BEFORE="$(secret_checksums)"
SC_UID_BEFORE="$(kubectl get sandboxconfig gvisor-default -o jsonpath='{.metadata.uid}')"

helm upgrade "${RELEASE_NAME}" "${DEV_CHART}" \
  -n "${NAMESPACE}" \
  --set core.ateApi.logLevel=debug \
  --wait --wait-for-jobs --timeout 5m

CHECKSUMS_AFTER_DEBUG="$(secret_checksums)"
SC_UID_AFTER_DEBUG="$(kubectl get sandboxconfig gvisor-default -o jsonpath='{.metadata.uid}')"
if [[ "${CHECKSUMS_BEFORE}" != "${CHECKSUMS_AFTER_DEBUG}" ]]; then
  echo "error: key-pool Secret checksums changed after helm upgrade!" >&2
  echo "before: ${CHECKSUMS_BEFORE}" >&2
  echo "after:  ${CHECKSUMS_AFTER_DEBUG}" >&2
  exit 1
fi
if [[ "${SC_UID_BEFORE}" != "${SC_UID_AFTER_DEBUG}" ]]; then
  echo "error: SandboxConfig/gvisor-default UID changed across upgrade!" >&2
  exit 1
fi
echo "Verified zero key rotation and preserved SandboxConfig UID after upgrade"

helm upgrade "${RELEASE_NAME}" "${DEV_CHART}" \
  -n "${NAMESPACE}" \
  --set core.atenetDataPlane=agentgateway \
  --wait --wait-for-jobs --timeout 5m

assert_all_workloads_ready agentgateway
CHECKSUMS_AFTER_AGW="$(secret_checksums)"
if [[ "${CHECKSUMS_BEFORE}" != "${CHECKSUMS_AFTER_AGW}" ]]; then
  echo "error: key-pool Secret checksums changed after AgentGateway upgrade!" >&2
  exit 1
fi

echo "==> [3/3] Verifying helm uninstall resource-policy survival"
helm uninstall "${RELEASE_NAME}" -n "${NAMESPACE}"

kubectl get crd sandboxconfigs.ate.dev >/dev/null
kubectl get crd workerpools.ate.dev >/dev/null
kubectl get sandboxconfig gvisor-default >/dev/null
kubectl get namespace "${PODCERT_NS}" >/dev/null
for sec in service-dns-ca-pool pod-identity-ca-pool postgres-ca-pool; do
  kubectl get secret -n "${PODCERT_NS}" "${sec}" >/dev/null
done
echo "Verified CRDs, SandboxConfig/gvisor-default, ${PODCERT_NS}, and CA Secrets survived uninstall"

echo "==> Live kind E2E test passed!"
