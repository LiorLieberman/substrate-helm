#!/usr/bin/env python3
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

"""Offline black-box render, contract, and script verification for charts/substrate."""

import atexit
import base64
import hashlib
import hmac
import http.client
import http.server
import importlib.util
import io
import json
import os
import pathlib
import re
import runpy
import shutil
import ssl
import subprocess
import sys

sys.dont_write_bytecode = True

import tarfile
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CHART_DIR = REPO_ROOT / "charts" / "substrate"
EXAMPLES_DIR = REPO_ROOT / "examples"
DEV_CHART_DIR = EXAMPLES_DIR / "substrate-dev"
_BUILT_DEV_CHART_CACHE: dict[str, pathlib.Path] = {}

PROD_GCS_VALUES = {
    "ateApi": {"snapshotLocation": "gs://ate-snapshots/"},
    "objectStorePlugin": {
        "transferServiceAccount": "sa@proj.iam.gserviceaccount.com",
    },
}


def get_scratch_root() -> pathlib.Path:
    """Return a writable temp parent outside the repo, CitC, and /tmp."""
    override = os.environ.get("SUBSTRATE_TEST_TMPDIR")
    if override:
        root = pathlib.Path(override).expanduser().resolve()
    else:
        cache_base = os.environ.get(
            "XDG_CACHE_HOME", str(pathlib.Path.home() / ".cache")
        )
        root = (pathlib.Path(cache_base) / "substrate-helm-test").resolve()

    root_str = str(root)
    if root_str.startswith("/google/src/cloud"):
        raise RuntimeError(f"Refusing to use CitC path for scratch data: {root}")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_temp_dir(prefix: str) -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix=prefix, dir=str(get_scratch_root()))


def _deep_merge(base: dict, override: dict) -> dict:
    merged = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def get_built_dev_chart() -> pathlib.Path:
    """Build examples/substrate-dev dependencies once in scratch so the repo stays clean."""
    cached = _BUILT_DEV_CHART_CACHE.get("path")
    if cached is not None and cached.is_dir():
        return cached
    tmpdir = _make_temp_dir("substrate-dev-built-")
    atexit.register(tmpdir.cleanup)
    tmp_root = pathlib.Path(tmpdir.name)
    shutil.copytree(CHART_DIR, tmp_root / "charts" / "substrate")
    dev_dst = tmp_root / "examples" / "substrate-dev"
    shutil.copytree(
        DEV_CHART_DIR,
        dev_dst,
        ignore=shutil.ignore_patterns("charts", "Chart.lock"),
    )
    proc = subprocess.run(
        ["helm", "dependency", "build", str(dev_dst)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"helm dependency build failed for substrate-dev:\n{proc.stderr}")
    _BUILT_DEV_CHART_CACHE["path"] = dev_dst
    return dev_dst


def helm_template(
    values=None,
    release: str = "substrate",
    namespace: str = "ate-system",
    value_files=None,
    expect_fail: bool = False,
    chart_dir=None,
):
    """Render a Helm chart with helm template and parse all YAML documents."""
    target_chart = pathlib.Path(chart_dir) if chart_dir is not None else CHART_DIR
    with _make_temp_dir("render-") as tmpdir:
        cmd = [
            "helm",
            "template",
            release,
            str(target_chart),
            "--namespace",
            namespace,
        ]
        for vf in value_files or []:
            cmd.extend(["-f", str(vf)])
        if values is not None:
            values_path = pathlib.Path(tmpdir) / "values.yaml"
            values_path.write_text(yaml.safe_dump(values), encoding="utf-8")
            cmd.extend(["-f", str(values_path)])

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if expect_fail:
            if proc.returncode == 0:
                raise AssertionError(
                    f"Expected helm template to fail, but it succeeded.\nCommand: {cmd}"
                )
            return [], proc.stdout, proc.stderr

        if proc.returncode != 0:
            raise AssertionError(
                f"helm template failed (rc={proc.returncode}):\n{proc.stderr}\nCommand: {cmd}"
            )
        docs = [doc for doc in yaml.safe_load_all(proc.stdout) if doc]
        return docs, proc.stdout, proc.stderr


def find_docs(docs, kind=None, name=None, namespace=None):
    matches = []
    for doc in docs:
        if kind and doc.get("kind") != kind:
            continue
        meta = doc.get("metadata") or {}
        if name and meta.get("name") != name:
            continue
        if namespace and meta.get("namespace") != namespace:
            continue
        matches.append(doc)
    return matches


def decode_secret_key(secret_doc, key: str) -> str:
    string_data = secret_doc.get("stringData") or {}
    if key in string_data:
        return str(string_data[key])
    data = secret_doc.get("data") or {}
    if key in data:
        return base64.b64decode(data[key]).decode("utf-8")
    raise KeyError(
        f"Key {key!r} not found in Secret {(secret_doc.get('metadata') or {}).get('name')}"
    )


def all_pod_templates(docs):
    for doc in docs:
        kind = doc.get("kind")
        spec = doc.get("spec") or {}
        if kind in ("Deployment", "DaemonSet", "StatefulSet", "Job"):
            yield doc, (spec.get("template") or {})


def all_containers(pod_spec):
    for key in ("initContainers", "containers"):
        for container in pod_spec.get(key) or []:
            yield key, container


def env_map(container):
    return {
        entry["name"]: entry.get("value")
        for entry in (container.get("env") or [])
        if "value" in entry
    }


def _strip_helm_comments(text: str) -> str:
    return re.sub(r"\{\{-?\s*/\*.*?\*/\s*-?\}\}", "", text, flags=re.DOTALL)


class TestGlobalChartInvariants(unittest.TestCase):
    def test_zero_lookup_calls_in_templates(self):
        paths = [
            *(CHART_DIR / "templates").rglob("*"),
            *(CHART_DIR / "files").rglob("*.tpl"),
            *(DEV_CHART_DIR / "templates").rglob("*"),
        ]
        for path in sorted(paths):
                if not path.is_file():
                    continue
                stripped = _strip_helm_comments(path.read_text(encoding="utf-8"))
                actions = re.findall(r"\{\{.*?\}\}", stripped, flags=re.DOTALL)
                for action in actions:
                    self.assertNotRegex(
                        action,
                        r"\blookup\b",
                        f"Template {path.name} must not use Helm lookup(): {action}",
                    )

    def test_zero_sandboxconfig_cr_and_zero_hooks_across_profiles(self):
        dev_chart = get_built_dev_chart()
        profiles = [
            ("dev-envoy", dev_chart, None),
            ("dev-agw", dev_chart, {"core": {"atenetDataPlane": "agentgateway"}}),
            ("prod-gcs-envoy", CHART_DIR, PROD_GCS_VALUES),
            (
                "prod-gcs-agw",
                CHART_DIR,
                {**PROD_GCS_VALUES, "atenetDataPlane": "agentgateway"},
            ),
            (
                "prod-s3-microvm",
                CHART_DIR,
                {
                    "ateApi": {"snapshotLocation": "gs://ate-snapshots/"},
                    "objectStorePlugin": {
                        "extraEnv": [{"name": "ATE_STORAGE_BACKEND", "value": "s3"}]
                    },
                    "sandboxConfigs": {
                        "microvm": {
                            "enabled": True,
                            "assetBucket": "s3://example-microvm-assets",
                        }
                    },
                },
            ),
        ]
        for label, target_chart, values in profiles:
            with self.subTest(profile=label):
                docs, _, _ = helm_template(
                    values=values, release="custom", namespace="ns1", chart_dir=target_chart
                )
                for doc in docs:
                    self.assertNotEqual(
                        doc.get("kind"),
                        "SandboxConfig",
                        f"Chart must not render direct SandboxConfig CRs ({label})",
                    )
                    annotations = (doc.get("metadata") or {}).get("annotations") or {}
                    for ann_key in annotations:
                        self.assertFalse(
                            ann_key.startswith("helm.sh/hook"),
                            f"Found forbidden Helm hook {ann_key} on {doc.get('kind')} ({label})",
                        )
                    if doc.get("kind") in ("Role", "ClusterRole"):
                        rules = doc.get("rules") or []
                        self.assertGreater(
                            len(rules),
                            0,
                            f"Rendered empty {doc.get('kind')} {(doc.get('metadata') or {}).get('name')}",
                        )

    def test_crds_resource_policy_and_toggle(self):
        docs, _, _ = helm_template(values=PROD_GCS_VALUES)
        crds = find_docs(docs, kind="CustomResourceDefinition")
        crd_names = {c["metadata"]["name"] for c in crds}
        self.assertEqual(crd_names, {"sandboxconfigs.ate.dev", "workerpools.ate.dev"})
        for crd in crds:
            self.assertEqual(
                (crd["metadata"].get("annotations") or {}).get("helm.sh/resource-policy"),
                "keep",
            )

        docs_no_crds, _, _ = helm_template(
            values=_deep_merge(PROD_GCS_VALUES, {"crds": {"install": False}})
        )
        self.assertEqual(find_docs(docs_no_crds, kind="CustomResourceDefinition"), [])


class TestCompanionNamespaceAndOrdering(unittest.TestCase):
    def test_companion_namespace_renders_before_dependent_resources(self):
        docs, _, _ = helm_template(
            values=PROD_GCS_VALUES, release="custom", namespace="ate-ns"
        )
        podcert_ns = "podcertificate-controller-system"
        ns_index = None
        first_consumer_index = None

        for idx, doc in enumerate(docs):
            kind = doc.get("kind")
            meta = doc.get("metadata") or {}
            if kind == "Namespace" and meta.get("name") == podcert_ns:
                ns_index = idx
                self.assertEqual(
                    (meta.get("annotations") or {}).get("helm.sh/resource-policy"),
                    "keep",
                )
            elif meta.get("namespace") == podcert_ns and first_consumer_index is None:
                first_consumer_index = idx

        self.assertIsNotNone(ns_index, "Companion Namespace was not rendered")
        self.assertIsNotNone(first_consumer_index, "Expected resources in companion namespace")
        self.assertLess(
            ns_index,
            first_consumer_index,
            "Companion Namespace must sort ahead of bootstrap and podcertificate-controller for kubectl apply",
        )

        pcc_deploys = find_docs(
            docs, kind="Deployment", name="podcertificate-controller", namespace=podcert_ns
        )
        self.assertEqual(len(pcc_deploys), 1)
        args = pcc_deploys[0]["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertIn("--postgres-client-namespace=ate-ns", args)
        self.assertIn("--postgres-client-service-account=custom-ate-api-server", args)

    def test_companion_namespace_omission_conditions(self):
        same_ns_docs, _, _ = helm_template(
            values=_deep_merge(
                PROD_GCS_VALUES,
                {"podcertificateController": {"namespace": "ate-system"}},
            ),
            namespace="ate-system",
        )
        self.assertEqual(find_docs(same_ns_docs, kind="Namespace"), [])

        no_create_docs, _, _ = helm_template(
            values=_deep_merge(
                PROD_GCS_VALUES,
                {"podcertificateController": {"createNamespace": False}},
            )
        )
        self.assertEqual(find_docs(no_create_docs, kind="Namespace"), [])

        disabled_docs, _, _ = helm_template(
            values=_deep_merge(
                PROD_GCS_VALUES,
                {"podcertificateController": {"enabled": False}},
            )
        )
        self.assertEqual(find_docs(disabled_docs, kind="Namespace"), [])
        self.assertEqual(
            find_docs(disabled_docs, namespace="podcertificate-controller-system"), []
        )


class TestProductionFailClosed(unittest.TestCase):
    def test_all_fail_closed_validations(self):
        cases = [
            (
                "missing snapshotLocation",
                {
                    "objectStorePlugin": {
                        "transferServiceAccount": "sa@proj.iam.gserviceaccount.com"
                    }
                },
                "ateApi.snapshotLocation is required",
            ),
            (
                "GCS missing transferServiceAccount",
                {"ateApi": {"snapshotLocation": "gs://snapshots/"}},
                "objectStorePlugin.transferServiceAccount is required on GCS",
            ),
            (
                "missing postgres rw secret name",
                {
                    **PROD_GCS_VALUES,
                    "postgres": {"readWriteConnectionStringSecretRef": {"name": ""}},
                },
                "postgres.readWriteConnectionStringSecretRef.name is required",
            ),
            (
                "missing postgres owner secret name",
                {
                    **PROD_GCS_VALUES,
                    "postgres": {"ownerConnectionStringSecretRef": {"name": ""}},
                },
                "postgres.ownerConnectionStringSecretRef.name is required",
            ),
            (
                "invalid atenetDataPlane",
                {**PROD_GCS_VALUES, "atenetDataPlane": "nginx"},
                "atenetDataPlane is required: set envoy or agentgateway",
            ),
            (
                "image.registry carrying path",
                {**PROD_GCS_VALUES, "image": {"registry": "ghcr.io/agent-substrate"}},
                "carries a path",
            ),
            (
                "podLabels.app rejected",
                {**PROD_GCS_VALUES, "podLabels": {"app": "bad"}},
                "podLabels must not set app",
            ),
            (
                "serviceAccount.labels collision",
                {
                    **PROD_GCS_VALUES,
                    "ateController": {"serviceAccount": {"labels": {"apps": "other"}}},
                },
                "ateController.serviceAccount.labels must not set apps",
            ),
            (
                "extraCredentialProviders reserved k8s.io",
                {
                    **PROD_GCS_VALUES,
                    "atenetEgress": {
                        "extraCredentialProviders": [
                            {"name": "k8s.io", "address": "a.b.svc:50051"}
                        ]
                    },
                },
                "k8s.io is the bundled provider",
            ),
            (
                "extraCredentialProviders cacheTtl on envoy",
                {
                    **PROD_GCS_VALUES,
                    "atenetDataPlane": "envoy",
                    "atenetEgress": {
                        "extraCredentialProviders": [
                            {
                                "name": "vault.example",
                                "address": "vault.svc:50051",
                                "cacheTtl": "30s",
                            }
                        ]
                    },
                },
                "only atenetDataPlane=agentgateway supports",
            ),
            (
                "atelet credential provider mutual exclusion",
                {
                    **PROD_GCS_VALUES,
                    "atelet": {
                        "imageCredentialProviderConfig": "/etc/cfg.yaml",
                        "imageCredentialProviderConfigYAML": "providers: []",
                        "imageCredentialProviderBinDir": "/usr/local/bin",
                    },
                },
                "set only one of atelet.imageCredentialProviderConfig and atelet.imageCredentialProviderConfigYAML",
            ),
            (
                "microvm invalid assetBucket",
                {
                    **PROD_GCS_VALUES,
                    "sandboxConfigs": {
                        "microvm": {"enabled": True, "assetBucket": "not-a-uri"}
                    },
                },
                "sandboxConfigs.microvm.assetBucket must be s3://<bucket> or gs://<bucket>",
            ),
            (
                "invalid ateApi.logLevel",
                {**PROD_GCS_VALUES, "ateApi": {**PROD_GCS_VALUES["ateApi"], "logLevel": "trace"}},
                "ateApi.logLevel must be debug, info, warn, or error",
            ),
            (
                "authentication issuer and jwtProviders mutual exclusion",
                {
                    **PROD_GCS_VALUES,
                    "ateApi": {
                        **PROD_GCS_VALUES["ateApi"],
                        "authentication": {
                            "issuer": "https://kubernetes.default.svc",
                            "jwtProviders": [
                                {
                                    "name": "corp",
                                    "issuer": "https://idp.example.com",
                                    "audiences": ["api.ate-system.svc"],
                                }
                            ],
                        },
                    },
                },
                "ateApi.authentication.issuer and ateApi.authentication.jwtProviders are mutually exclusive",
            ),
            (
                "authentication non-HTTPS issuer",
                {
                    **PROD_GCS_VALUES,
                    "ateApi": {
                        **PROD_GCS_VALUES["ateApi"],
                        "authentication": {"issuer": "http://kubernetes.default.svc"},
                    },
                },
                "ateApi.authentication.issuer must be an HTTPS URL without query or fragment",
            ),
            (
                "authentication issuer with fragment",
                {
                    **PROD_GCS_VALUES,
                    "ateApi": {
                        **PROD_GCS_VALUES["ateApi"],
                        "authentication": {"issuer": "https://idp.example.com#frag"},
                    },
                },
                "ateApi.authentication.issuer must be an HTTPS URL without query or fragment",
            ),
            (
                "authentication duplicate provider name",
                {
                    **PROD_GCS_VALUES,
                    "ateApi": {
                        **PROD_GCS_VALUES["ateApi"],
                        "authentication": {
                            "jwtProviders": [
                                {
                                    "name": "dup",
                                    "issuer": "https://a.example.com",
                                    "audiences": ["aud1"],
                                },
                                {
                                    "name": "dup",
                                    "issuer": "https://b.example.com",
                                    "audiences": ["aud1"],
                                },
                            ]
                        },
                    },
                },
                'ateApi.authentication.jwtProviders: duplicate name "dup"',
            ),
            (
                "authentication empty audience",
                {
                    **PROD_GCS_VALUES,
                    "ateApi": {
                        **PROD_GCS_VALUES["ateApi"],
                        "authentication": {
                            "jwtProviders": [
                                {
                                    "name": "corp",
                                    "issuer": "https://a.example.com",
                                    "audiences": [""],
                                }
                            ]
                        },
                    },
                },
                "ateApi.authentication.jwtProviders[0].audiences must not contain an empty audience",
            ),
        ]

        for label, values, expected_substring in cases:
            with self.subTest(case=label):
                self.assertTrue(expected_substring, f"Case {label!r} must assert an error substring")
                _, _, stderr = helm_template(values=values, expect_fail=True)
                self.assertIn(expected_substring, stderr)


class TestPositiveRenderingAndToggles(unittest.TestCase):
    def test_global_image_registry_rewrites_every_image(self):
        mirror = "mirror.corp.example"
        for data_plane in ("envoy", "agentgateway"):
            with self.subTest(data_plane=data_plane):
                docs, _, _ = helm_template(
                    chart_dir=get_built_dev_chart(),
                    values={
                        "global": {
                            "imageRegistry": mirror,
                            "imagePullSecrets": [{"name": "global-pull"}],
                        },
                        "core": {
                            "imagePullSecrets": [{"name": "chart-pull"}, {"name": "global-pull"}],
                            "atenetDataPlane": data_plane,
                            "objectStorePlugin": {
                                "image": "example.com/custom/objstore:v2",
                                "control": {"args": ["control"]},
                                "node": {"args": ["node"]},
                            },
                        },
                    },
                )
                seen_images = []
                for doc, tpl in all_pod_templates(docs):
                    pod_spec = tpl.get("spec") or {}
                    pull_secrets = [
                        s["name"] for s in (pod_spec.get("imagePullSecrets") or [])
                    ]
                    self.assertEqual(
                        pull_secrets,
                        ["chart-pull", "global-pull"],
                        f"Missing deduplicated imagePullSecrets on {doc.get('kind')}/{(doc.get('metadata') or {}).get('name')}",
                    )
                    for _, container in all_containers(pod_spec):
                        img = container["image"]
                        seen_images.append(img)
                        self.assertTrue(
                            img.startswith(f"{mirror}/"),
                            f"Image not rewritten to {mirror}: {img} on {doc.get('kind')}/{(doc.get('metadata') or {}).get('name')}",
                        )
                self.assertGreaterEqual(len(seen_images), 10)
                self.assertIn(f"{mirror}/custom/objstore:v2", seen_images)

    def test_network_policies_disabled_renders_zero_policies(self):
        docs, _, _ = helm_template(
            chart_dir=get_built_dev_chart(),
            values={"core": {"networkPolicies": {"enabled": False}}},
        )
        self.assertEqual(find_docs(docs, kind="NetworkPolicy"), [])

    def test_ate_api_disabled_omits_resources_and_validations(self):
        docs, _, _ = helm_template(
            values={
                "ateApi": {"enabled": False, "snapshotLocation": ""},
                "objectStorePlugin": {"transferServiceAccount": ""},
                "postgres": {
                    "readWriteConnectionStringSecretRef": {"name": ""},
                    "ownerConnectionStringSecretRef": {"name": ""},
                },
            }
        )
        self.assertEqual(find_docs(docs, kind="Deployment", name="ate-api-server"), [])
        self.assertEqual(find_docs(docs, kind="ConfigMap", name="ate-api-config"), [])
        self.assertEqual(
            find_docs(docs, kind="ConfigMap", name="ate-api-authentication"), []
        )
        self.assertEqual(
            find_docs(docs, kind="ConfigMap", name="ate-api-server-envvars"), []
        )
        self.assertEqual(
            find_docs(docs, kind="NetworkPolicy", name="ate-api-server"), []
        )
        self.assertEqual(find_docs(docs, kind="NetworkPolicy", name="postgres"), [])
        bootstrap_jobs = find_docs(docs, kind="Job")
        self.assertEqual(len(bootstrap_jobs), 1)
        b_env = env_map(bootstrap_jobs[0]["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(b_env.get("BOOTSTRAP_CREATE_AUTH_CONFIG"), "false")

    def test_disabled_gateways_clear_spiffe_and_default_egress(self):
        docs, _, _ = helm_template(
            values={
                **PROD_GCS_VALUES,
                "atenetDataPlane": "",
                "atenetRouter": {"enabled": False},
                "atenetEgress": {"enabled": False},
            }
        )
        api_deploy = find_docs(docs, kind="Deployment", name="ate-api-server")[0]
        args = api_deploy["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertIn("--ingress-router-spiffe-id=", args)
        self.assertIn("--egress-gateway-spiffe-id=", args)
        self.assertIn("--default-egress-gateway-address=", args)


class TestBootstrapJobContracts(unittest.TestCase):
    def test_job_name_deterministic_hash_and_length_limit(self):
        long_release = "r" * 52
        docs_a, _, _ = helm_template(
            values=PROD_GCS_VALUES, release=long_release
        )
        docs_b, _, _ = helm_template(
            values=PROD_GCS_VALUES, release=long_release
        )
        docs_c, _, _ = helm_template(
            values={
                **PROD_GCS_VALUES,
                "bootstrap": {"actorJWTAlgorithm": "RS256"},
            },
            release=long_release,
        )

        def get_bootstrap_job(docs):
            jobs = find_docs(docs, kind="Job")
            self.assertEqual(len(jobs), 1)
            return jobs[0]

        name_a = get_bootstrap_job(docs_a)["metadata"]["name"]
        name_b = get_bootstrap_job(docs_b)["metadata"]["name"]
        name_c = get_bootstrap_job(docs_c)["metadata"]["name"]
        self.assertEqual(name_a, name_b)
        self.assertNotEqual(name_a, name_c)
        self.assertLessEqual(len(name_a), 63)
        self.assertRegex(name_a, r"-[0-9a-f]{8}$")

    def test_least_privilege_rbac_and_no_dangling_sandboxconfig_mount(self):
        docs_no_keys, _, _ = helm_template(
            values={
                **PROD_GCS_VALUES,
                "bootstrap": {
                    "createKeyPools": False,
                    "createAuthConfig": False,
                    "applySandboxConfigs": True,
                },
            }
        )
        bootstrap_roles = [
            r
            for r in find_docs(docs_no_keys, kind="Role")
            if "bootstrap" in r["metadata"]["name"]
        ]
        self.assertEqual(bootstrap_roles, [])

        docs_no_sc, _, _ = helm_template(
            values={
                **PROD_GCS_VALUES,
                "sandboxConfigs": {"gvisor": {"enabled": False}, "microvm": {"enabled": False}},
            }
        )
        bootstrap_crs = [
            cr
            for cr in find_docs(docs_no_sc, kind="ClusterRole")
            if "bootstrap" in cr["metadata"]["name"]
        ]
        self.assertEqual(bootstrap_crs, [])
        bootstrap_job = find_docs(docs_no_sc, kind="Job")[0]
        volumes = bootstrap_job["spec"]["template"]["spec"].get("volumes") or []
        for vol in volumes:
            cm = (vol.get("configMap") or {}).get("name", "")
            self.assertNotIn("default-sandboxconfigs", cm)

    def test_default_sandboxconfigs_json_payloads(self):
        docs, _, _ = helm_template(
            values=_deep_merge(
                PROD_GCS_VALUES,
                {
                    "sandboxConfigs": {
                        "gvisor": {"enabled": True},
                        "microvm": {"enabled": True, "assetBucket": "s3://my-assets"},
                    },
                },
            )
        )
        cm = find_docs(docs, kind="ConfigMap", name="default-sandboxconfigs")[0]
        gvisor = json.loads(cm["data"]["gvisor-default.json"])
        self.assertEqual(gvisor["kind"], "SandboxConfig")
        self.assertEqual(gvisor["metadata"]["name"], "gvisor-default")
        self.assertEqual(gvisor["spec"]["defaultVersion"], "v9")
        versions = {v["name"]: v["state"] for v in gvisor["spec"]["versions"]}
        self.assertEqual(versions.get("v6"), "Disabled")
        self.assertEqual(versions.get("v7"), "Disabled")
        self.assertEqual(versions.get("v9"), "Enabled")

        microvm = json.loads(cm["data"]["microvm.json"])
        self.assertEqual(microvm["kind"], "SandboxConfig")
        self.assertEqual(microvm["metadata"]["name"], "microvm")
        self.assertEqual(microvm["spec"]["sandboxClass"], "microvm")
        amd64_url = microvm["spec"]["versions"][0]["assets"]["amd64"]["cloud-hypervisor"]["url"]
        self.assertTrue(amd64_url.startswith("s3://my-assets/"))


class TestDevModeContracts(unittest.TestCase):
    def test_dev_postgres_and_rustfs_invariants(self):
        docs_prod, _, _ = helm_template(values=PROD_GCS_VALUES)
        self.assertEqual(find_docs(docs_prod, kind="StatefulSet"), [])
        self.assertEqual(find_docs(docs_prod, kind="PersistentVolumeClaim"), [])

        docs_dev, _, _ = helm_template(
            chart_dir=get_built_dev_chart(),
            values={
                "devPostgres": {"database": "devdb"},
                "devRustfs": {"bucket": "dev-snaps"},
                "core": {
                    "postgres": {
                        "readWriteConnectionStringSecretRef": {
                            "name": "custom-rw",
                            "key": "rwDsn",
                        },
                        "ownerConnectionStringSecretRef": {
                            "name": "custom-owner",
                            "key": "ownerDsn",
                        },
                    },
                },
            },
            release="demo",
            namespace="demo-ns",
        )

        sts = find_docs(docs_dev, kind="StatefulSet", name="demo-postgres")[0]
        pod_spec = sts["spec"]["template"]["spec"]
        self.assertEqual(pod_spec["securityContext"]["fsGroup"], 70)
        self.assertEqual(
            pod_spec["securityContext"]["fsGroupChangePolicy"], "OnRootMismatch"
        )
        pg_container = [c for c in pod_spec["containers"] if c["name"] == "postgres"][0]
        self.assertNotIn("runAsUser", pg_container.get("securityContext") or {})
        post_start_cmd = " ".join(
            pg_container["lifecycle"]["postStart"]["exec"]["command"]
        )
        self.assertIn("nc -z", post_start_cmd)
        self.assertIn("SELECT 1", post_start_cmd)

        reloader = [
            c for c in pod_spec["initContainers"] if c["name"] == "tls-reloader"
        ][0]
        self.assertEqual(reloader["securityContext"]["runAsUser"], 70)

        init_modes = []
        servicedns_mode = None
        for vol in pod_spec["volumes"]:
            if vol.get("name") == "servicedns":
                servicedns_mode = (vol.get("projected") or {}).get("defaultMode")
            for item in (vol.get("configMap") or {}).get("items") or []:
                if item.get("key") == "01-substrate-setup.sh":
                    init_modes.append(item.get("mode"))
        self.assertEqual(servicedns_mode, 0o600)
        self.assertIn(0o755, init_modes)

        rw_secret = find_docs(docs_dev, kind="Secret", name="custom-rw")[0]
        owner_secret = find_docs(docs_dev, kind="Secret", name="custom-owner")[0]
        self.assertIn(
            "demo-postgres.demo-ns.svc:5432/devdb",
            decode_secret_key(rw_secret, "rwDsn"),
        )
        self.assertIn(
            "demo-postgres.demo-ns.svc:5432/devdb",
            decode_secret_key(owner_secret, "ownerDsn"),
        )

        rustfs_svc = find_docs(docs_dev, kind="Service", name="rustfs")
        self.assertEqual(len(rustfs_svc), 1)
        rustfs_deploy = find_docs(docs_dev, kind="Deployment", name="demo-rustfs")[0]
        r_container = rustfs_deploy["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("tcpSocket", r_container.get("readinessProbe") or {})
        r_envs = {e["name"]: e for e in r_container["env"]}
        self.assertEqual(
            r_envs["RUSTFS_ACCESS_KEY"]["valueFrom"]["secretKeyRef"]["name"],
            "rustfs-credentials",
        )
        self.assertEqual(
            r_envs["RUSTFS_SECRET_KEY"]["valueFrom"]["secretKeyRef"]["name"],
            "rustfs-credentials",
        )


class TestExamplesAndVendorParentChart(unittest.TestCase):
    def test_example_value_files_render_cleanly(self):
        dev_chart = get_built_dev_chart()
        cases = [
            (CHART_DIR, CHART_DIR / "values-example.yaml"),
            (dev_chart, EXAMPLES_DIR / "values-kind-dev.yaml"),
            (CHART_DIR, EXAMPLES_DIR / "values-production-gcs.yaml"),
            (CHART_DIR, EXAMPLES_DIR / "values-production-s3.yaml"),
            (CHART_DIR, EXAMPLES_DIR / "argocd-applicationset" / "environments" / "staging" / "values-staging.yaml"),
            (CHART_DIR, EXAMPLES_DIR / "argocd-applicationset" / "environments" / "production" / "values-production.yaml"),
        ]
        for target_chart, path in cases:
            with self.subTest(example=str(path.relative_to(REPO_ROOT))):
                self.assertTrue(path.is_file(), f"Missing example file: {path}")
                docs, _, _ = helm_template(value_files=[path], chart_dir=target_chart)
                self.assertGreater(len(docs), 0)
                self.assertEqual(find_docs(docs, kind="SandboxConfig"), [])

        dev_meta = yaml.safe_load((DEV_CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
        self.assertEqual(dev_meta["dependencies"][0]["name"], "substrate")
        self.assertEqual(dev_meta["dependencies"][0]["alias"], "core")

    def test_gitops_example_manifests_parse(self):
        argo_docs = [
            d for d in yaml.safe_load_all((EXAMPLES_DIR / "argocd-application.yaml").read_text()) if d
        ]
        self.assertIn("Application", {d.get("kind") for d in argo_docs})
        app_sources = argo_docs[0]["spec"]["sources"]
        app_helm = app_sources[0]["helm"]
        self.assertIn("valueFiles", app_helm)
        self.assertNotIn("valuesObject", app_helm)

        appset_dir = EXAMPLES_DIR / "argocd-applicationset"
        appset_docs = [
            d for d in yaml.safe_load_all((appset_dir / "applicationset.yaml").read_text()) if d
        ]
        self.assertEqual([d.get("kind") for d in appset_docs], ["ApplicationSet"])
        appset = appset_docs[0]
        self.assertTrue(appset["spec"].get("goTemplate"))
        self.assertIn("directories", appset["spec"]["generators"][0]["git"])
        tpl_helm = appset["spec"]["template"]["spec"]["sources"][0]["helm"]
        self.assertEqual(
            tpl_helm.get("valueFiles"),
            ["$values/{{.path.path}}/values-{{.path.basename}}.yaml"],
        )
        self.assertNotIn("valuesObject", tpl_helm)

        env_dirs = sorted(p for p in (appset_dir / "environments").iterdir() if p.is_dir())
        self.assertGreaterEqual(len(env_dirs), 2)
        for env_dir in env_dirs:
            self.assertTrue((env_dir / f"values-{env_dir.name}.yaml").is_file())

        flux_docs = [
            d for d in yaml.safe_load_all((EXAMPLES_DIR / "flux-helmrelease.yaml").read_text()) if d
        ]
        helm_releases = [d for d in flux_docs if d.get("kind") == "HelmRelease"]
        self.assertEqual(len(helm_releases), 1)
        flux_values = helm_releases[0]["spec"]["values"]
        rendered_flux, _, _ = helm_template(values=flux_values, chart_dir=CHART_DIR)
        self.assertGreater(len(rendered_flux), 0)
        self.assertEqual(find_docs(rendered_flux, kind="SandboxConfig"), [])

    def test_example_keys_exist_in_chart_values(self):
        # Free-form map keys whose nested entries are arbitrary user-defined labels/annotations/limits.
        free_form_leaves = {"annotations", "labels", "podLabels", "podAnnotations", "nodeSelector"}
        chart_schema = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
        dev_schema = _deep_merge(
            {"core": chart_schema},
            yaml.safe_load((DEV_CHART_DIR / "values.yaml").read_text(encoding="utf-8")),
        )
        vendor_raw = yaml.safe_load((EXAMPLES_DIR / "vendor-parent-chart" / "values.yaml").read_text(encoding="utf-8"))
        vendor_schema = {"substrate": chart_schema, "monitoring": vendor_raw["monitoring"]}

        def assert_keys_known(data, schema, prefix, source):
            if not isinstance(data, dict) or not isinstance(schema, dict):
                return
            for key, val in data.items():
                path = f"{prefix}.{key}" if prefix else key
                self.assertIn(key, schema, f"Unknown key {path!r} in {source}")
                if key in free_form_leaves:
                    continue
                if isinstance(val, dict):
                    self.assertIsInstance(schema[key], dict, f"Expected map at {path!r} in {source}")
                    assert_keys_known(val, schema[key], path, source)

        def uncomment_yaml(text):
            yaml_line = re.compile(r"^(\s*)#( ?)(\s*(?:[a-z][a-zA-Z0-9_./-]*:(?:\s|$)|-\s).*)$")
            out = []
            for line in text.splitlines():
                m = yaml_line.match(line)
                out.append(f"{m.group(1)}{m.group(3)}" if m else line)
            return yaml.safe_load("\n".join(out)) or {}

        checks = [
            (CHART_DIR / "values-example.yaml", chart_schema),
            (EXAMPLES_DIR / "values-kind-dev.yaml", dev_schema),
            (EXAMPLES_DIR / "values-production-gcs.yaml", chart_schema),
            (EXAMPLES_DIR / "values-production-s3.yaml", chart_schema),
            (EXAMPLES_DIR / "argocd-applicationset" / "environments" / "staging" / "values-staging.yaml", chart_schema),
            (EXAMPLES_DIR / "argocd-applicationset" / "environments" / "production" / "values-production.yaml", chart_schema),
            (EXAMPLES_DIR / "vendor-parent-chart" / "values.yaml", vendor_schema),
        ]
        for path, schema in checks:
            rel = str(path.relative_to(REPO_ROOT))
            with self.subTest(example=rel):
                raw = path.read_text(encoding="utf-8")
                assert_keys_known(yaml.safe_load(raw) or {}, schema, "", rel)
                uncommented = uncomment_yaml(raw)
                assert_keys_known(uncommented, schema, "", f"{rel} (uncommented)")
                if path == CHART_DIR / "values-example.yaml":
                    # Guard against uncomment_yaml silently skipping the commented-only blocks.
                    for expected_top in ("global", "postgres", "otel", "bootstrap", "sandboxConfigs"):
                        self.assertIn(expected_top, uncommented)

        flux_docs = [
            d for d in yaml.safe_load_all((EXAMPLES_DIR / "flux-helmrelease.yaml").read_text()) if d
        ]
        flux_values = [d for d in flux_docs if d.get("kind") == "HelmRelease"][0]["spec"]["values"]
        assert_keys_known(flux_values, chart_schema, "", "examples/flux-helmrelease.yaml")

    def test_validation_and_gating_edge_cases(self):
        # S3: caValidityDays rejects floats/booleans when createKeyPools is true, and is ignored when false.
        for bad_days in (1.5, True, "abc", 0, -1):
            _, _, stderr = helm_template(
                values=_deep_merge(PROD_GCS_VALUES, {"bootstrap": {"caValidityDays": bad_days}}),
                expect_fail=True,
            )
            self.assertIn("bootstrap.caValidityDays must be a positive integer", stderr)

        docs_no_kp, _, _ = helm_template(
            values=_deep_merge(PROD_GCS_VALUES, {"bootstrap": {"createKeyPools": False, "caValidityDays": "abc"}}),
        )
        job = [d for d in docs_no_kp if d.get("kind") == "Job"][0]
        env_names = {e["name"] for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertNotIn("BOOTSTRAP_CA_VALIDITY_DAYS", env_names)
        self.assertNotIn("PODCERT_NAMESPACE", env_names)

        # S9b: backslash in microvm.assetBucket is rejected before fromYaml.
        _, _, stderr = helm_template(
            values=_deep_merge(
                PROD_GCS_VALUES,
                {"sandboxConfigs": {"microvm": {"enabled": True, "assetBucket": "gs://my\\nbucket"}}},
            ),
            expect_fail=True,
        )
        self.assertIn("sandboxConfigs.microvm.assetBucket", stderr)

        # S9c: null ingressAllowedSPIFFEIDs renders [] instead of invalid CEL null.
        docs_agw, _, _ = helm_template(
            values=_deep_merge(
                PROD_GCS_VALUES,
                {"atenetDataPlane": "agentgateway", "atenetRouter": {"ingressAllowedSPIFFEIDs": None}},
            ),
        )
        router_cm = find_docs(docs_agw, kind="ConfigMap", name="atenet-router-agentgateway-config")[0]
        self.assertIn("source.spiffeId in []", router_cm["data"]["config.yaml"])

        # S9d: https:// prefix is rejected in image.registry (only ko:// is allowed).
        _, _, stderr = helm_template(
            values=_deep_merge(PROD_GCS_VALUES, {"image": {"registry": "https://ghcr.io"}}),
            expect_fail=True,
        )
        self.assertIn("image.registry", stderr)

    def test_vendor_parent_chart_builds_and_renders_in_scratch(self):
        parent_src = EXAMPLES_DIR / "vendor-parent-chart"
        self.assertTrue(parent_src.is_dir(), f"Missing {parent_src}")
        with _make_temp_dir("vendor-parent-") as tmpdir:
            tmp_root = pathlib.Path(tmpdir)
            # Mirror repo layout so repository: file://../../charts/substrate resolves offline.
            shutil.copytree(CHART_DIR, tmp_root / "charts" / "substrate")
            parent_dst = tmp_root / "examples" / "vendor-parent-chart"
            shutil.copytree(parent_src, parent_dst)

            dep_proc = subprocess.run(
                ["helm", "dependency", "build", str(parent_dst)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                dep_proc.returncode,
                0,
                f"helm dependency build failed:\n{dep_proc.stderr}",
            )

            tpl_proc = subprocess.run(
                [
                    "helm",
                    "template",
                    "vendor-platform",
                    str(parent_dst),
                    "--namespace",
                    "ate-system",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                tpl_proc.returncode,
                0,
                f"Parent chart helm template failed:\n{tpl_proc.stderr}",
            )
            docs = [d for d in yaml.safe_load_all(tpl_proc.stdout) if d]
            kinds = {d.get("kind") for d in docs}
            self.assertIn("PodMonitoring", kinds)
            self.assertIn("Deployment", kinds)
            self.assertNotIn("SandboxConfig", kinds)


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes, headers=None):
        self.status = status
        self.code = status
        self._body = body
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeKubeAPI:
    """In-memory Kubernetes API responder for black-box bootstrap.py execution."""

    def __init__(self, oidc_issuer=None, oidc_status=200, conflict_on_post=False):
        self.secrets = {}
        self.configmaps = {}
        self.sandboxconfigs = {}
        self.oidc_issuer = oidc_issuer
        self.oidc_status = oidc_status
        self.conflict_on_post = conflict_on_post
        self.requests = []

    def handle(self, method: str, url: str, body: bytes = None, headers=None):
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        self.requests.append((method.upper(), path, parsed.query))
        method = method.upper()

        if path == "/.well-known/openid-configuration":
            if self.oidc_status != 200 or self.oidc_issuer is None:
                return self._error(url, self.oidc_status or 404, b'{"error":"not found"}')
            payload = json.dumps({"issuer": self.oidc_issuer}).encode("utf-8")
            return _FakeHTTPResponse(200, payload)

        # CRD check
        if path == "/apis/apiextensions.k8s.io/v1/customresourcedefinitions/sandboxconfigs.ate.dev":
            crd = {
                "apiVersion": "apiextensions.k8s.io/v1",
                "kind": "CustomResourceDefinition",
                "metadata": {"name": "sandboxconfigs.ate.dev"},
                "status": {
                    "conditions": [{"type": "Established", "status": "True"}]
                },
            }
            return _FakeHTTPResponse(200, json.dumps(crd).encode("utf-8"))

        # Secrets GET/POST
        m_sec_get = re.match(r"^/api/v1/namespaces/([^/]+)/secrets/([^/]+)$", path)
        if m_sec_get and method == "GET":
            key = (m_sec_get.group(1), m_sec_get.group(2))
            if key not in self.secrets:
                return self._error(url, 404, b'{"reason":"NotFound"}')
            return _FakeHTTPResponse(200, json.dumps(self.secrets[key]).encode("utf-8"))

        m_sec_post = re.match(r"^/api/v1/namespaces/([^/]+)/secrets$", path)
        if m_sec_post and method == "POST":
            ns = m_sec_post.group(1)
            obj = json.loads(body.decode("utf-8"))
            name = obj["metadata"]["name"]
            # Normalize stringData into base64 data the way kube-apiserver does on GET.
            stored = json.loads(json.dumps(obj))
            data = dict(stored.get("data") or {})
            for k, v in (stored.pop("stringData", None) or {}).items():
                data[k] = base64.b64encode(v.encode("utf-8")).decode("ascii")
            stored["data"] = data
            if self.conflict_on_post:
                # Simulate a concurrent creator winning the race right before our POST.
                self.secrets.setdefault((ns, name), stored)
                return self._error(url, 409, b'{"reason":"AlreadyExists"}')
            self.secrets[(ns, name)] = stored
            return _FakeHTTPResponse(201, json.dumps(stored).encode("utf-8"))

        # ConfigMaps GET/POST
        m_cm_get = re.match(r"^/api/v1/namespaces/([^/]+)/configmaps/([^/]+)$", path)
        if m_cm_get and method == "GET":
            key = (m_cm_get.group(1), m_cm_get.group(2))
            if key not in self.configmaps:
                return self._error(url, 404, b'{"reason":"NotFound"}')
            return _FakeHTTPResponse(200, json.dumps(self.configmaps[key]).encode("utf-8"))

        m_cm_post = re.match(r"^/api/v1/namespaces/([^/]+)/configmaps$", path)
        if m_cm_post and method == "POST":
            ns = m_cm_post.group(1)
            obj = json.loads(body.decode("utf-8"))
            name = obj["metadata"]["name"]
            if self.conflict_on_post:
                return self._error(url, 409, b'{"reason":"AlreadyExists"}')
            self.configmaps[(ns, name)] = obj
            return _FakeHTTPResponse(201, json.dumps(obj).encode("utf-8"))

        # SandboxConfigs LIST/GET/POST/PATCH
        if path == "/apis/ate.dev/v1/sandboxconfigs" and method == "GET":
            items = list(self.sandboxconfigs.values())
            return _FakeHTTPResponse(
                200, json.dumps({"apiVersion": "ate.dev/v1", "kind": "SandboxConfigList", "items": items}).encode("utf-8")
            )

        if path == "/apis/ate.dev/v1/sandboxconfigs" and method == "POST":
            obj = json.loads(body.decode("utf-8"))
            name = obj["metadata"]["name"]
            if self.conflict_on_post:
                return self._error(url, 409, b'{"reason":"AlreadyExists"}')
            self.sandboxconfigs[name] = obj
            return _FakeHTTPResponse(201, json.dumps(obj).encode("utf-8"))

        m_sc = re.match(r"^/apis/ate\.dev/v1/sandboxconfigs/([^/]+)$", path)
        if m_sc:
            name = m_sc.group(1)
            if method == "GET":
                if name not in self.sandboxconfigs:
                    return self._error(url, 404, b'{"reason":"NotFound"}')
                return _FakeHTTPResponse(
                    200, json.dumps(self.sandboxconfigs[name]).encode("utf-8")
                )
            if method == "PATCH":
                obj = json.loads(body.decode("utf-8"))
                self.sandboxconfigs[name] = obj
                return _FakeHTTPResponse(200, json.dumps(obj).encode("utf-8"))

        return self._error(url, 404, f"Unhandled fake kube API: {method} {path}".encode("utf-8"))

    @staticmethod
    def _error(url: str, status: int, body: bytes):
        raise urllib.error.HTTPError(
            url, status, f"HTTP {status}", {}, io.BytesIO(body)
        )


def _build_fake_jwt(issuer: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode("ascii")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"iss": issuer}).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    return f"{header}.{payload}.sig"


def _run_bootstrap(
    fake_api: _FakeKubeAPI,
    values: dict,
    sa_jwt_issuer: str = "https://kubernetes.default.svc",
):
    """Execute charts/substrate/files/bootstrap.py with rendered Job env against _FakeKubeAPI."""
    docs, _, _ = helm_template(values=values)
    job = [j for j in find_docs(docs, kind="Job") if "bootstrap-" in j["metadata"]["name"]][0]
    container = job["spec"]["template"]["spec"]["containers"][0]
    job_env = env_map(container)
    cm_list = find_docs(docs, kind="ConfigMap", name="default-sandboxconfigs")

    script_path = CHART_DIR / "files" / "bootstrap.py"
    with _make_temp_dir("bootstrap-run-") as tmpdir:
        tmp = pathlib.Path(tmpdir)
        sa_dir = tmp / "sa"
        sa_dir.mkdir()
        (sa_dir / "token").write_text(_build_fake_jwt(sa_jwt_issuer), encoding="utf-8")
        (sa_dir / "ca.crt").write_text("dummy-ca", encoding="utf-8")
        (sa_dir / "namespace").write_text("ate-system", encoding="utf-8")

        sc_dir = tmp / "sandboxconfigs"
        sc_dir.mkdir()
        if cm_list:
            for fname, content in (cm_list[0].get("data") or {}).items():
                (sc_dir / fname).write_text(content, encoding="utf-8")

        work_tmp = tmp / "worktmp"
        work_tmp.mkdir()

        def remap_path(p):
            if not isinstance(p, (str, bytes, os.PathLike)):
                return p
            s = os.fspath(p)
            if isinstance(s, bytes):
                return p
            if s.startswith("/var/run/secrets/kubernetes.io/serviceaccount"):
                return str(sa_dir) + s[len("/var/run/secrets/kubernetes.io/serviceaccount") :]
            if s.startswith("/etc/substrate-sandboxconfigs"):
                return str(sc_dir) + s[len("/etc/substrate-sandboxconfigs") :]
            return p

        real_open = open
        real_io_open = io.open
        real_listdir = os.listdir
        real_scandir = os.scandir
        real_stat = os.stat

        def patched_open(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                file = remap_path(file)
            return real_open(file, *args, **kwargs)

        def patched_io_open(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                file = remap_path(file)
            return real_io_open(file, *args, **kwargs)

        def patched_listdir(path="."):
            return real_listdir(remap_path(path))

        def patched_scandir(path="."):
            return real_scandir(remap_path(path))

        def patched_stat(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)):
                path = remap_path(path)
            return real_stat(path, *args, **kwargs)

        def patched_urlopen(req, *args, **kwargs):
            if isinstance(req, str):
                return fake_api.handle("GET", req)
            method = req.get_method() if hasattr(req, "get_method") else "GET"
            data = req.data if hasattr(req, "data") else None
            headers = dict(req.header_items()) if hasattr(req, "header_items") else {}
            return fake_api.handle(method, req.full_url, body=data, headers=headers)

        def patched_opener_open(self_opener, req, *args, **kwargs):
            return patched_urlopen(req, *args, **kwargs)

        env_updates = {
            **job_env,
            "HOME": str(work_tmp),
            "TMPDIR": str(work_tmp),
            "KUBERNETES_SERVICE_HOST": "kubernetes.default.svc",
            "KUBERNETES_SERVICE_PORT": "443",
        }
        prev_tempdir = tempfile.tempdir
        tempfile.tempdir = str(work_tmp)
        try:
            with (
                mock.patch.dict(os.environ, env_updates, clear=False),
                mock.patch("builtins.open", side_effect=patched_open),
                mock.patch("io.open", side_effect=patched_io_open),
                mock.patch("os.listdir", side_effect=patched_listdir),
                mock.patch("os.scandir", side_effect=patched_scandir),
                mock.patch("os.stat", side_effect=patched_stat),
                mock.patch("ssl.create_default_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)),
                mock.patch("urllib.request.urlopen", side_effect=patched_urlopen),
                mock.patch("urllib.request.OpenerDirector.open", new=patched_opener_open),
            ):
                try:
                    runpy.run_path(str(script_path), run_name="__main__")
                except SystemExit as exc:
                    if exc.code not in (0, None):
                        raise AssertionError(f"bootstrap.py exited with {exc.code}") from exc
        finally:
            tempfile.tempdir = prev_tempdir


def _openssl(args, stdin_bytes: bytes) -> bytes:
    proc = subprocess.run(
        ["openssl", *args],
        input=stdin_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"openssl {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace')}"
        )
    return proc.stdout


class TestBootstrapScriptCryptoAndBehavior(unittest.TestCase):
    def _verify_ca_pool_secret(self, secret_doc, expected_alg_marker: str):
        self.assertEqual(secret_doc.get("type"), "kubernetes.io/tls")
        pool = json.loads(decode_secret_key(secret_doc, "pool"))
        self.assertEqual(len(pool["CAs"]), 1)
        ca = pool["CAs"][0]
        self.assertEqual(pool["ActiveForSigning"], ca["ID"])

        key_der = base64.b64decode(ca["SigningKeyPKCS8"])
        cert_der = base64.b64decode(ca["RootCertificateDER"])
        tls_crt_pem = decode_secret_key(secret_doc, "tls.crt").encode("utf-8")
        tls_key_pem = decode_secret_key(secret_doc, "tls.key").encode("utf-8")

        # Validate PKCS#8 private key algorithm via OpenSSL 3.
        key_text = _openssl(
            ["pkey", "-inform", "DER", "-text", "-noout"], key_der
        ).decode("utf-8")
        self.assertIn(expected_alg_marker, key_text)

        # Validate tls.key PEM matches SigningKeyPKCS8 DER.
        pem_key_der = _openssl(["pkey", "-outform", "DER"], tls_key_pem)
        self.assertEqual(pem_key_der, key_der)

        # Validate X.509 CA certificate constraints and key usage.
        cert_text = _openssl(
            ["x509", "-inform", "DER", "-text", "-noout"], cert_der
        ).decode("utf-8")
        self.assertIn("CA:TRUE", cert_text)
        self.assertIn("Certificate Sign", cert_text)
        self.assertIn("Digital Signature", cert_text)

        # Validate tls.crt PEM matches RootCertificateDER and cert public key matches private key.
        pem_cert_der = _openssl(["x509", "-outform", "DER"], tls_crt_pem)
        self.assertEqual(pem_cert_der, cert_der)

        key_spki = _openssl(["pkey", "-inform", "DER", "-pubout", "-outform", "DER"], key_der)
        cert_spki = _openssl(["x509", "-inform", "DER", "-pubkey", "-noout"], cert_der)
        cert_spki_der = _openssl(["pkey", "-pubin", "-outform", "DER"], cert_spki)
        self.assertEqual(key_spki, cert_spki_der)

    def _verify_jwt_pool_secret(self, secret_doc, expected_alg: str):
        self.assertEqual(secret_doc.get("type"), "Opaque")
        pool = json.loads(decode_secret_key(secret_doc, "pool"))
        self.assertEqual(len(pool["Authorities"]), 1)
        auth = pool["Authorities"][0]
        self.assertEqual(auth["Algorithm"], expected_alg)
        self.assertEqual(pool["ActiveForSigning"], auth["ID"])

        key_der = base64.b64decode(auth["SigningKeyPKCS8"])
        spki_der = _openssl(
            ["pkey", "-inform", "DER", "-pubout", "-outform", "DER"], key_der
        )
        expected_id = (
            base64.urlsafe_b64encode(hashlib.sha256(spki_der).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        self.assertEqual(auth["ID"], expected_id)

        key_text = _openssl(
            ["pkey", "-inform", "DER", "-text", "-noout"], key_der
        ).decode("utf-8")
        if expected_alg == "ES256":
            self.assertIn("prime256v1", key_text)
        elif expected_alg == "RS256":
            self.assertIn("4096 bit", key_text)

    def test_full_bootstrap_crypto_schemas_and_idempotency(self):
        fake = _FakeKubeAPI(oidc_issuer="https://kubernetes.default.svc")
        _run_bootstrap(fake, values=PROD_GCS_VALUES)

        pcc_ns = "podcertificate-controller-system"
        for name in ("service-dns-ca-pool", "pod-identity-ca-pool", "postgres-ca-pool"):
            self._verify_ca_pool_secret(fake.secrets[(pcc_ns, name)], "ED25519")

        for name in ("actor-id-ca-pool", "egress-mitm-ca-pool"):
            self._verify_ca_pool_secret(fake.secrets[("ate-system", name)], "prime256v1")

        # Verify actor-id-ca-certs matches actor-id-ca-pool root cert.
        ca_certs_secret = fake.secrets[("ate-system", "actor-id-ca-certs")]
        self.assertEqual(ca_certs_secret.get("type"), "Opaque")
        ca_crt_pem = decode_secret_key(ca_certs_secret, "ca.crt")
        actor_pool = json.loads(
            decode_secret_key(fake.secrets[("ate-system", "actor-id-ca-pool")], "pool")
        )
        actor_der = base64.b64decode(actor_pool["CAs"][0]["RootCertificateDER"])
        self.assertEqual(
            _openssl(["x509", "-outform", "DER"], ca_crt_pem.encode("utf-8")),
            actor_der,
        )

        # Verify ES256 JWT pool.
        self._verify_jwt_pool_secret(
            fake.secrets[("ate-system", "actor-id-jwt-pool")], "ES256"
        )

        # Verify auth ConfigMap includes in-cluster CA/token files for kubernetes.default.svc.
        authn_cm = fake.configmaps[("ate-system", "ate-api-authentication")]
        authn = yaml.safe_load(authn_cm["data"]["authentication.yaml"])
        provider = authn["jwtProviders"][0]
        self.assertEqual(provider["issuer"], "https://kubernetes.default.svc")
        self.assertEqual(provider["audiences"], ["api.ate-system.svc"])
        self.assertEqual(
            provider["certificateAuthorityFile"],
            "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
        )
        self.assertEqual(
            provider["discoveryTokenFile"],
            "/var/run/secrets/kubernetes.io/serviceaccount/token",
        )

        # Verify gvisor-default SandboxConfig created.
        self.assertIn("gvisor-default", fake.sandboxconfigs)
        self.assertEqual(
            fake.sandboxconfigs["gvisor-default"]["spec"]["defaultVersion"], "v9"
        )

        # Re-run: idempotency means zero POST/PATCH mutations and identical secrets.
        def snapshot_secrets(store):
            return json.dumps(
                {f"{ns}/{name}": val for (ns, name), val in store.items()},
                sort_keys=True,
            )

        before_secrets = snapshot_secrets(fake.secrets)
        fake.requests.clear()
        _run_bootstrap(fake, values=PROD_GCS_VALUES)
        writes = [r for r in fake.requests if r[0] in ("POST", "PUT", "PATCH")]
        self.assertEqual(writes, [], f"Idempotent rerun performed writes: {writes}")
        self.assertEqual(snapshot_secrets(fake.secrets), before_secrets)

    def test_rs256_jwt_pool_and_read_after_ensure_actor_ca_certs(self):
        fake = _FakeKubeAPI(oidc_issuer="https://container.googleapis.com/v1/projects/p/locations/us/clusters/c")
        # Run once to generate a valid CA, then build a 2-CA pre-existing actor-id-ca-pool.
        seed_api = _FakeKubeAPI(oidc_issuer="https://kubernetes.default.svc")
        _run_bootstrap(seed_api, values=PROD_GCS_VALUES)
        ca1 = json.loads(
            decode_secret_key(seed_api.secrets[("ate-system", "actor-id-ca-pool")], "pool")
        )["CAs"][0]
        ca2 = json.loads(
            decode_secret_key(seed_api.secrets[("ate-system", "egress-mitm-ca-pool")], "pool")
        )["CAs"][0]
        ca2["ID"] = "2"
        combined_pool = json.dumps({"CAs": [ca1, ca2], "ActiveForSigning": "1"})
        fake.secrets[("ate-system", "actor-id-ca-pool")] = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "kubernetes.io/tls",
            "metadata": {"name": "actor-id-ca-pool", "namespace": "ate-system"},
            "data": {"pool": base64.b64encode(combined_pool.encode("utf-8")).decode("ascii")},
        }

        _run_bootstrap(
            fake,
            values=_deep_merge(
                PROD_GCS_VALUES,
                {"bootstrap": {"actorJWTAlgorithm": "RS256", "sandboxConfigMode": "apply"}},
            ),
        )

        # Verify RS256 JWT pool.
        self._verify_jwt_pool_secret(
            fake.secrets[("ate-system", "actor-id-jwt-pool")], "RS256"
        )
        # Verify actor-id-ca-certs contains BOTH CAs read back from pre-existing actor-id-ca-pool.
        ca_crt_pem = decode_secret_key(
            fake.secrets[("ate-system", "actor-id-ca-certs")], "ca.crt"
        )
        self.assertEqual(ca_crt_pem.count("-----BEGIN CERTIFICATE-----"), 2)

        # External OIDC issuer must omit in-cluster CA/token fields.
        authn = yaml.safe_load(
            fake.configmaps[("ate-system", "ate-api-authentication")]["data"][
                "authentication.yaml"
            ]
        )
        provider = authn["jwtProviders"][0]
        self.assertEqual(
            provider["issuer"],
            "https://container.googleapis.com/v1/projects/p/locations/us/clusters/c",
        )
        self.assertNotIn("certificateAuthorityFile", provider)
        self.assertNotIn("discoveryTokenFile", provider)

        # sandboxConfigMode=apply must issue server-side apply PATCH.
        patches = [
            r for r in fake.requests if r[0] == "PATCH" and "sandboxconfigs/gvisor-default" in r[1]
        ]
        self.assertEqual(len(patches), 1)
        self.assertIn("fieldManager=substrate-bootstrap", patches[0][2])

    def test_oidc_issuer_validation_and_fallbacks(self):
        # Legacy non-HTTPS discovery issuer falls back to valid HTTPS SA JWT issuer.
        fake_jwt = _FakeKubeAPI(oidc_issuer="kubernetes/serviceaccount")
        _run_bootstrap(
            fake_jwt,
            values=_deep_merge(
                PROD_GCS_VALUES,
                {"bootstrap": {"createKeyPools": False, "applySandboxConfigs": False}},
            ),
            sa_jwt_issuer="https://oidc.eks.us-west-2.amazonaws.com/id/1234",
        )
        provider = yaml.safe_load(
            fake_jwt.configmaps[("ate-system", "ate-api-authentication")]["data"][
                "authentication.yaml"
            ]
        )["jwtProviders"][0]
        self.assertEqual(
            provider["issuer"], "https://oidc.eks.us-west-2.amazonaws.com/id/1234"
        )
        self.assertNotIn("certificateAuthorityFile", provider)

        # Invalid discovery + invalid JWT issuer falls back to https://kubernetes.default.svc.
        fake_default = _FakeKubeAPI(oidc_issuer="https://bad.example?query=1")
        _run_bootstrap(
            fake_default,
            values=_deep_merge(
                PROD_GCS_VALUES,
                {"bootstrap": {"createKeyPools": False, "applySandboxConfigs": False}},
            ),
            sa_jwt_issuer="http://insecure.local",
        )
        provider2 = yaml.safe_load(
            fake_default.configmaps[("ate-system", "ate-api-authentication")]["data"][
                "authentication.yaml"
            ]
        )["jwtProviders"][0]
        self.assertEqual(provider2["issuer"], "https://kubernetes.default.svc")
        self.assertIn("certificateAuthorityFile", provider2)

    def test_conflict_409_treated_as_success(self):
        fake = _FakeKubeAPI(
            oidc_issuer="https://kubernetes.default.svc",
            conflict_on_post=True,
        )
        _run_bootstrap(fake, values=PROD_GCS_VALUES)
        self.assertIn(("ate-system", "actor-id-ca-certs"), fake.secrets)


def _compute_sigv4(
    method: str,
    path: str,
    host_header: str,
    amz_date: str,
    region: str,
    access_key: str,
    secret_key: str,
    signed_headers: list,
    req_headers: dict,
    payload_hash: str,
) -> str:
    date_stamp = amz_date[:8]
    canonical_headers = "".join(
        f"{h}:{req_headers[h].strip()}\n" for h in signed_headers
    )
    signed_headers_str = ";".join(signed_headers)
    canonical_request = "\n".join(
        [
            method,
            path,
            "",
            canonical_headers,
            signed_headers_str,
            payload_hash,
        ]
    )
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, "s3")
    k_signing = _sign(k_service, "aws4_request")
    return hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


class TestRustfsInitSigV4(unittest.TestCase):
    def _run_against_mock_s3(self, status_code: int):
        docs, _, _ = helm_template(chart_dir=get_built_dev_chart())
        job = [
            j
            for j in find_docs(docs, kind="Job")
            if "rustfs-bucket-init" in j["metadata"]["name"]
        ][0]
        container = job["spec"]["template"]["spec"]["containers"][0]
        job_env = env_map(container)
        captured = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(404)
                self.end_headers()

            def do_PUT(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                captured.append(
                    {
                        "method": "PUT",
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                self.send_response(status_code)
                self.end_headers()
                if status_code == 409:
                    self.wfile.write(b"<Error><Code>BucketAlreadyOwnedByYou</Code></Error>")

            def log_message(self, format, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env_updates = dict(job_env)
            # Point every URL/endpoint env var at the local test server while keeping port explicit.
            for k, v in list(env_updates.items()):
                if isinstance(v, str) and "9000" in v:
                    env_updates[k] = re.sub(r"https?://[^/]+", f"http://127.0.0.1:{port}", v)
            env_updates.setdefault("AWS_ENDPOINT_URL", f"http://127.0.0.1:{port}")
            env_updates["AWS_ACCESS_KEY_ID"] = "rustfsadmin"
            env_updates["AWS_SECRET_ACCESS_KEY"] = "rustfsadmin"
            env_updates.setdefault("AWS_REGION", "us-east-1")

            script_path = DEV_CHART_DIR / "files" / "rustfs-init.py"
            with mock.patch.dict(os.environ, env_updates, clear=False):
                try:
                    runpy.run_path(str(script_path), run_name="__main__")
                except SystemExit as exc:
                    if exc.code not in (0, None):
                        raise AssertionError(f"rustfs-init.py exited with {exc.code}") from exc
        finally:
            server.shutdown()
            server.server_close()

        self.assertGreaterEqual(len(captured), 1)
        req = captured[0]
        self.assertEqual(req["path"], "/ate-snapshots")
        hdrs = req["headers"]
        self.assertEqual(hdrs.get("host"), f"127.0.0.1:{port}")
        auth = hdrs.get("authorization", "")
        m = re.match(
            r"^AWS4-HMAC-SHA256 Credential=rustfsadmin/\d{8}/([^/]+)/s3/aws4_request,\s*"
            r"SignedHeaders=([^,]+),\s*Signature=([0-9a-f]{64})$",
            auth,
        )
        self.assertIsNotNone(m, f"Malformed SigV4 Authorization header: {auth}")
        region = m.group(1)
        signed_headers = m.group(2).split(";")
        signature = m.group(3)
        self.assertIn("host", signed_headers)
        self.assertIn("x-amz-date", signed_headers)
        payload_hash = hdrs.get(
            "x-amz-content-sha256", hashlib.sha256(req["body"]).hexdigest()
        )
        expected_sig = _compute_sigv4(
            method="PUT",
            path=req["path"],
            host_header=hdrs["host"],
            amz_date=hdrs["x-amz-date"],
            region=region,
            access_key="rustfsadmin",
            secret_key="rustfsadmin",
            signed_headers=signed_headers,
            req_headers=hdrs,
            payload_hash=payload_hash,
        )
        self.assertEqual(
            signature,
            expected_sig,
            "SigV4 signature mismatch (ensure canonical host includes explicit port)",
        )

    def test_sigv4_bucket_create_200_and_409(self):
        self._run_against_mock_s3(200)
        self._run_against_mock_s3(409)


class TestRepairRegressions(unittest.TestCase):
    RFC1123_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

    @staticmethod
    def _job_by_app(docs, app_label: str):
        matches = [
            j
            for j in find_docs(docs, kind="Job")
            if (j["spec"]["template"]["metadata"].get("labels") or {}).get("app") == app_label
        ]
        if len(matches) != 1:
            raise AssertionError(f"Expected 1 Job with app={app_label!r}, found {len(matches)}")
        return matches[0]

    def test_f1_immutable_job_hashes_and_rfc1123_names(self):
        dev_chart = get_built_dev_chart()
        base_docs, _, _ = helm_template(chart_dir=dev_chart)
        base_bootstrap = self._job_by_app(base_docs, "substrate-bootstrap")["metadata"]["name"]
        base_rustfs = self._job_by_app(base_docs, "rustfs-bucket-init")["metadata"]["name"]

        # Mutable ttlSecondsAfterFinished must NOT rotate the bootstrap Job name.
        ttl_docs, _, _ = helm_template(
            chart_dir=dev_chart,
            values={"core": {"bootstrap": {"ttlSecondsAfterFinished": 300}}},
        )
        self.assertEqual(
            self._job_by_app(ttl_docs, "substrate-bootstrap")["metadata"]["name"],
            base_bootstrap,
        )

        # Immutable Job fields must rotate the bootstrap Job name.
        bootstrap_mutations = [
            ("podLabels", {"core": {"podLabels": {"env": "ci"}}}),
            ("podAnnotations", {"core": {"podAnnotations": {"owner": "platform"}}}),
            ("global.imageRegistry", {"global": {"imageRegistry": "mirror.example"}}),
            ("global.imagePullPolicy", {"global": {"imagePullPolicy": "Always"}}),
            ("imagePullSecrets", {"core": {"imagePullSecrets": [{"name": "regcred"}]}}),
            ("bootstrap.image", {"core": {"bootstrap": {"image": "docker.io/library/python:3.12-alpine"}}}),
            ("bootstrap.resources", {"core": {"bootstrap": {"resources": {"requests": {"cpu": "100m"}}}}}),
            ("bootstrap.nodeSelector", {"core": {"bootstrap": {"nodeSelector": {"pool": "ops"}}}}),
            ("bootstrap.backoffLimit", {"core": {"bootstrap": {"backoffLimit": 3}}}),
        ]
        for label, patch in bootstrap_mutations:
            with self.subTest(job="bootstrap", field=label):
                docs, _, _ = helm_template(chart_dir=dev_chart, values=patch)
                rotated = self._job_by_app(docs, "substrate-bootstrap")["metadata"]["name"]
                self.assertNotEqual(rotated, base_bootstrap, f"{label} must rotate bootstrap Job name")
                self.assertLessEqual(len(rotated), 63)
                self.assertRegex(rotated, self.RFC1123_LABEL_RE)

        # Immutable Job fields must rotate the rustfs-bucket-init Job name.
        rustfs_mutations = [
            ("podLabels", {"core": {"podLabels": {"env": "ci"}}}),
            ("podAnnotations", {"core": {"podAnnotations": {"owner": "platform"}}}),
            ("global.imageRegistry", {"global": {"imageRegistry": "mirror.example"}}),
            ("global.imagePullPolicy", {"global": {"imagePullPolicy": "Always"}}),
            ("imagePullSecrets", {"core": {"imagePullSecrets": [{"name": "regcred"}]}}),
            ("bootstrap.image", {"core": {"bootstrap": {"image": "docker.io/library/python:3.12-alpine"}}}),
            ("bootstrap.resources", {"core": {"bootstrap": {"resources": {"requests": {"cpu": "100m"}}}}}),
            ("devRustfs.nodeSelector", {"devRustfs": {"nodeSelector": {"pool": "storage"}}}),
        ]
        for label, patch in rustfs_mutations:
            with self.subTest(job="rustfs-bucket-init", field=label):
                docs, _, _ = helm_template(chart_dir=dev_chart, values=patch)
                rotated = self._job_by_app(docs, "rustfs-bucket-init")["metadata"]["name"]
                self.assertNotEqual(rotated, base_rustfs, f"{label} must rotate rustfs-bucket-init Job name")
                self.assertLessEqual(len(rotated), 63)
                self.assertRegex(rotated, self.RFC1123_LABEL_RE)

        # Verify 53-char release names and trailing-hyphen truncation boundaries stay valid RFC 1123.
        edge_releases = [
            "a" * 53,
            "a" * 52 + "b",
            "a" * 51 + "-b",
            "a" * 50 + "--b",
            "a" * 44 + "-x-" + "a" * 6,
        ]
        for rel in edge_releases:
            with self.subTest(release=rel):
                docs, _, _ = helm_template(chart_dir=dev_chart, release=rel)
                for app_label in ("substrate-bootstrap", "rustfs-bucket-init"):
                    jname = self._job_by_app(docs, app_label)["metadata"]["name"]
                    self.assertLessEqual(len(jname), 63)
                    self.assertRegex(jname, self.RFC1123_LABEL_RE)
                    self.assertNotIn("--", jname[-11:])

    def test_f2_long_release_same_namespace_zero_resource_collisions(self):
        dev_chart = get_built_dev_chart()
        for length in (52, 53):
            rel = "r" * length
            with self.subTest(release_length=length):
                docs, _, _ = helm_template(
                    chart_dir=dev_chart,
                    values={
                        "core": {"podcertificateController": {"namespace": "ate-system"}},
                    },
                    release=rel,
                    namespace="ate-system",
                )
                seen = {}
                for doc in docs:
                    meta = doc.get("metadata") or {}
                    key = (doc.get("kind"), meta.get("namespace", ""), meta.get("name"))
                    self.assertNotIn(
                        key,
                        seen,
                        f"Duplicate resource {key} for release length {length}",
                    )
                    seen[key] = True

                # Both release-namespace and podcert-namespace bootstrap Roles must be distinct objects.
                ns_roles = find_docs(docs, kind="Role", namespace="ate-system")
                actor_roles = [
                    r["metadata"]["name"]
                    for r in ns_roles
                    if any("actor-id-ca-pool" in (rule.get("resourceNames") or []) for rule in (r.get("rules") or []))
                ]
                podcert_roles = [
                    r["metadata"]["name"]
                    for r in ns_roles
                    if any("service-dns-ca-pool" in (rule.get("resourceNames") or []) for rule in (r.get("rules") or []))
                ]
                self.assertEqual(len(actor_roles), 1)
                self.assertEqual(len(podcert_roles), 1)
                self.assertNotEqual(actor_roles[0], podcert_roles[0])

    def test_f3_helm_package_excludes_bytecode_and_tests(self):
        with _make_temp_dir("helm-package-") as tmpdir:
            tmp_root = pathlib.Path(tmpdir)
            chart_copy = tmp_root / "substrate"
            shutil.copytree(CHART_DIR, chart_copy)
            # Plant dummy Python bytecode inside the scratch copy to prove .helmignore strips it.
            pycache = chart_copy / "files" / "__pycache__"
            pycache.mkdir(parents=True, exist_ok=True)
            (pycache / "bootstrap.cpython-312.pyc").write_bytes(b"pyc")
            (chart_copy / "files" / "stale.pyo").write_bytes(b"pyo")

            out_dir = tmp_root / "out"
            out_dir.mkdir()
            proc = subprocess.run(
                ["helm", "package", str(chart_copy), "-d", str(out_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"helm package failed:\n{proc.stderr}")
            tarballs = list(out_dir.glob("*.tgz"))
            self.assertEqual(len(tarballs), 1)
            with tarfile.open(tarballs[0], "r:gz") as tf:
                names = tf.getnames()
            for member in names:
                self.assertNotIn("__pycache__", member)
                self.assertFalse(
                    member.endswith((".pyc", ".pyo", ".pyd")),
                    f"Packaged chart unexpectedly contains bytecode: {member}",
                )
                self.assertFalse(
                    member.startswith("substrate/tests/"),
                    f"Packaged chart unexpectedly contains test suite: {member}",
                )
                for forbidden in ("dev-postgres", "dev-rustfs", "postgres-setup.sql", "rustfs-init.py"):
                    self.assertNotIn(
                        forbidden,
                        member,
                        f"Packaged production chart must not contain dev asset: {member}",
                    )
            prod_values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
            self.assertNotIn("dev", prod_values)

    def test_f4_dev_postgres_identifier_validation_and_pg_hba_quoting(self):
        dev_chart = get_built_dev_chart()
        bad_cases = [
            ("devPostgres.database", {"devPostgres": {"database": "db$(id)"}}, "devPostgres.database must be a valid PostgreSQL identifier"),
            ("core.postgres.schema", {"core": {"postgres": {"schema": "sub$(id)"}}}, "core.postgres.schema must be a valid PostgreSQL identifier"),
            ("core.postgres.ownerRole", {"core": {"postgres": {"ownerRole": "role;drop"}}}, "core.postgres.ownerRole must be a valid PostgreSQL identifier"),
            ("core.postgres.readWriteRole", {"core": {"postgres": {"readWriteRole": "123bad"}}}, "core.postgres.readWriteRole must be a valid PostgreSQL identifier"),
        ]
        for label, vals, expected in bad_cases:
            with self.subTest(case=label):
                _, _, stderr = helm_template(chart_dir=dev_chart, values=vals, expect_fail=True)
                self.assertIn(expected, stderr)

        for db_name in ("atepg", "all"):
            with self.subTest(database=db_name):
                docs, _, _ = helm_template(
                    chart_dir=dev_chart,
                    values={"devPostgres": {"database": db_name}},
                )
                cm = find_docs(docs, kind="ConfigMap", name="postgres-config")[0]
                self.assertIn(
                    f'hostssl "{db_name}" substrate_owner_user,substrate_readwrite_user all cert',
                    cm["data"]["pg_hba.conf"],
                )

    def test_f5_duplicate_postgres_secret_key_rejected_and_shared_secret_supported(self):
        dev_chart = get_built_dev_chart()
        _, _, stderr = helm_template(
            chart_dir=dev_chart,
            values={
                "core": {
                    "postgres": {
                        "readWriteConnectionStringSecretRef": {"name": "pg-dsn", "key": "dsn"},
                        "ownerConnectionStringSecretRef": {"name": "pg-dsn", "key": "dsn"},
                    },
                },
            },
            expect_fail=True,
        )
        self.assertIn("cannot share both name", stderr)

        docs, _, _ = helm_template(
            chart_dir=dev_chart,
            values={
                "core": {
                    "postgres": {
                        "readWriteConnectionStringSecretRef": {"name": "pg-dsn", "key": "rw"},
                        "ownerConnectionStringSecretRef": {"name": "pg-dsn", "key": "owner"},
                    },
                },
            },
        )
        merged = find_docs(docs, kind="Secret", name="pg-dsn")
        self.assertEqual(len(merged), 1)
        self.assertIn("substrate_readwrite_user@", decode_secret_key(merged[0], "rw"))
        self.assertIn("substrate_owner_user@", decode_secret_key(merged[0], "owner"))

    def test_f6_bootstrap_null_and_nondict_json_resilience(self):
        script_path = CHART_DIR / "files" / "bootstrap.py"
        spec = importlib.util.spec_from_file_location("substrate_bootstrap_mod", str(script_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # wait_for_sandboxconfig_crd must handle {"status": null} and {"status": {"conditions": null}}.
        responses = iter(
            [
                (200, b'{"status": null}'),
                (200, b'{"status": {"conditions": null}}'),
                (200, b'{"status": {"conditions": [{"type": "Established", "status": "True"}]}}'),
                (200, b'{"items": []}'),
            ]
        )

        class FakeCRDClient:
            def request(self, method, path, body=None, content_type="application/json"):
                return next(responses)

        with mock.patch.object(mod.time, "sleep", return_value=None):
            mod.wait_for_sandboxconfig_crd(FakeCRDClient(), timeout_seconds=10)

        # ensure_actor_id_ca_certs must handle {"data": null} with RuntimeError (not AttributeError).
        class FakeNullDataClient:
            def request(self, method, path, body=None, content_type="application/json"):
                if path.endswith("/actor-id-ca-certs"):
                    return 404, b'{"reason":"NotFound"}'
                if path.endswith("/actor-id-ca-pool"):
                    return 200, b'{"data": null}'
                raise AssertionError(f"Unexpected path {path}")

        with self.assertRaisesRegex(RuntimeError, "has no 'pool' key"):
            mod.ensure_actor_id_ca_certs(FakeNullDataClient(), "ate-system")

        # extract_jwt_issuer must return None on non-dict JSON payloads ([], null, 42).
        for raw_payload in ("[]", "null", "42"):
            seg = base64.urlsafe_b64encode(raw_payload.encode("utf-8")).rstrip(b"=").decode("ascii")
            self.assertIsNone(mod.extract_jwt_issuer(f"e30.{seg}.sig"))

        # derive_ca_certs_pem must raise ValueError on non-dict pool / entry / non-string DER.
        for bad_pool in (
            b"[]",
            b"null",
            b'{"CAs": [42]}',
            b'{"CAs": [{"RootCertificateDER": 123}]}',
        ):
            with self.subTest(bad_pool=bad_pool):
                with self.assertRaises(ValueError):
                    mod.derive_ca_certs_pem(bad_pool)

    def test_f7_global_image_registry_trailing_slash_normalized(self):
        for raw_mirror, expected_prefix in (
            ("mirror.internal/", "mirror.internal/"),
            ("us-docker.pkg.dev/proj/repo/", "us-docker.pkg.dev/proj/repo/"),
        ):
            with self.subTest(mirror=raw_mirror):
                docs, _, _ = helm_template(
                    chart_dir=get_built_dev_chart(),
                    values={
                        "global": {"imageRegistry": raw_mirror},
                        "core": {
                            "atenetDataPlane": "agentgateway",
                            "objectStorePlugin": {
                                "image": "example.com/custom/plugin:v1",
                                "control": {"args": ["control"]},
                                "node": {"args": ["node"]},
                            },
                        },
                    },
                )
                checked = 0
                for _, tpl in all_pod_templates(docs):
                    for _, container in all_containers(tpl.get("spec") or {}):
                        img = container["image"]
                        checked += 1
                        self.assertTrue(img.startswith(expected_prefix), f"Unexpected image {img}")
                        self.assertNotIn("//", img, f"Double slash in image ref: {img}")
                self.assertGreaterEqual(checked, 10)

        _, _, stderr = helm_template(
            values={**PROD_GCS_VALUES, "image": {"registry": "ghcr.io/org/"}},
            expect_fail=True,
        )
        self.assertIn("carries a path", stderr)

    def test_f8_missing_template_validations(self):
        dev_chart = get_built_dev_chart()
        cases = [
            ("empty devRustfs.bucket", dev_chart, {"devRustfs": {"bucket": ""}}, "devRustfs.bucket must be a valid S3 bucket name"),
            ("slash devRustfs.bucket", dev_chart, {"devRustfs": {"bucket": "bad/bucket"}}, "devRustfs.bucket must be a valid S3 bucket name"),
            ("space devRustfs.bucket", dev_chart, {"devRustfs": {"bucket": "bad bucket"}}, "devRustfs.bucket must be a valid S3 bucket name"),
            ("empty ateApi.envVarsConfigMap", CHART_DIR, {**PROD_GCS_VALUES, "ateApi": {**PROD_GCS_VALUES["ateApi"], "envVarsConfigMap": ""}}, "ateApi.envVarsConfigMap is required"),
            ("whitespace ateApi.envVarsConfigMap", CHART_DIR, {**PROD_GCS_VALUES, "ateApi": {**PROD_GCS_VALUES["ateApi"], "envVarsConfigMap": "   "}}, "ateApi.envVarsConfigMap is required"),
            ("microvm bucket with space", CHART_DIR, {**PROD_GCS_VALUES, "sandboxConfigs": {"microvm": {"enabled": True, "assetBucket": "gs://bad bucket"}}}, "sandboxConfigs.microvm.assetBucket must be s3://<bucket> or gs://<bucket>"),
            ("microvm bucket with double quote", CHART_DIR, {**PROD_GCS_VALUES, "sandboxConfigs": {"microvm": {"enabled": True, "assetBucket": 'gs://bad"bucket'}}}, "sandboxConfigs.microvm.assetBucket must be s3://<bucket> or gs://<bucket>"),
            ("microvm bucket with single quote", CHART_DIR, {**PROD_GCS_VALUES, "sandboxConfigs": {"microvm": {"enabled": True, "assetBucket": "s3://bad'bucket"}}}, "sandboxConfigs.microvm.assetBucket must be s3://<bucket> or gs://<bucket>"),
        ]
        for label, target_chart, vals, expected in cases:
            with self.subTest(case=label):
                _, _, stderr = helm_template(chart_dir=target_chart, values=vals, expect_fail=True)
                self.assertIn(expected, stderr)

    def test_notes_omits_default_sandboxconfigs_when_all_disabled(self):
        # Render templates/NOTES.txt through Helm's tpl engine inside a scratch wrapper chart.
        with _make_temp_dir("notes-render-") as tmpdir:
            wrap = pathlib.Path(tmpdir) / "notes-wrapper"
            (wrap / "templates").mkdir(parents=True)
            shutil.copy2(CHART_DIR / "Chart.yaml", wrap / "Chart.yaml")
            shutil.copy2(CHART_DIR / "values.yaml", wrap / "values.yaml")
            shutil.copy2(CHART_DIR / "templates" / "_helpers.tpl", wrap / "templates" / "_helpers.tpl")
            shutil.copy2(CHART_DIR / "templates" / "NOTES.txt", wrap / "NOTES.txt")
            (wrap / "templates" / "notes.yaml").write_text(
                'notes: |\n{{- tpl (.Files.Get "NOTES.txt") . | nindent 2 }}\n',
                encoding="utf-8",
            )

            def render_notes(extra_args):
                proc = subprocess.run(
                    ["helm", "template", "substrate", str(wrap), "--namespace", "ate-system", *extra_args],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return yaml.safe_load(proc.stdout)["notes"]

            with_sc = render_notes(["--set", "bootstrap.enabled=false"])
            self.assertIn("default-sandboxconfigs", with_sc)

            without_sc = render_notes(
                [
                    "--set", "bootstrap.enabled=false",
                    "--set", "sandboxConfigs.gvisor.enabled=false",
                    "--set", "sandboxConfigs.microvm.enabled=false",
                ]
            )
            self.assertNotIn("default-sandboxconfigs", without_sc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
