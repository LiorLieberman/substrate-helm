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
HELM_UNITTEST_IMAGE="${HELM_UNITTEST_IMAGE:-helmunittest/helm-unittest:3.19.0-1.0.3}"

echo "==> Running helm lint (dev mode)"
helm lint "${CHART}" --set dev.enabled=true

echo "==> Running helm lint (production GCS + envoy)"
helm lint "${CHART}" \
  --set ateApi.snapshotLocation=gs://ate-snapshots/ \
  --set objectStorePlugin.transferServiceAccount=sa@proj.iam.gserviceaccount.com \
  --set atenetDataPlane=envoy

echo "==> Running helm lint (production GCS + agentgateway)"
helm lint "${CHART}" \
  --set ateApi.snapshotLocation=gs://ate-snapshots/ \
  --set objectStorePlugin.transferServiceAccount=sa@proj.iam.gserviceaccount.com \
  --set atenetDataPlane=agentgateway

echo "==> Running helm-unittest"
if helm plugin list 2>/dev/null | awk 'NR>1 {print $1}' | grep -qx unittest; then
  helm unittest "${CHART}"
elif command -v docker >/dev/null 2>&1; then
  # Copy to a scratch directory so helm-unittest can create temporary snapshot dirs without dirtying git.
  SCRATCH_BASE="${SUBSTRATE_TEST_TMPDIR:-${XDG_CACHE_HOME:-${HOME}/.cache}/substrate-helm-test}"
  if [[ "${SCRATCH_BASE}" == /google/src/cloud* ]]; then
    echo "error: refusing to create scratch directory inside CitC (${SCRATCH_BASE})" >&2
    exit 1
  fi
  mkdir -p "${SCRATCH_BASE}"
  HU_TMP="$(mktemp -d "${SCRATCH_BASE}/helm-unittest.XXXXXX")"
  trap 'rm -rf "${HU_TMP}"' EXIT
  cp -a "${CHART}/." "${HU_TMP}/"
  docker run --rm --user "$(id -u):$(id -g)" -v "${HU_TMP}:/apps" "${HELM_UNITTEST_IMAGE}" /apps
else
  echo "error: neither 'helm unittest' plugin nor 'docker' is available" >&2
  exit 1
fi

echo "==> Running offline render, parent-chart, and bootstrap/SigV4 script tests"
PYTHONDONTWRITEBYTECODE=1 python3 -B "${ROOT}/tests/render_test.py"

echo "==> All offline tests passed"
