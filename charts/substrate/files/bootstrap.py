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

"""In-cluster bootstrap for Substrate key pools, API auth config, and default SandboxConfigs."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
SA_CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
IN_CLUSTER_ISSUERS = (
    "https://kubernetes.default.svc",
    "https://kubernetes.default.svc.cluster.local",
)
RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}


def _run_openssl(args: list[str]) -> None:
    proc = subprocess.run(
        ["openssl", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"openssl {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )


def _encode_pem(block_type: str, der_bytes: bytes) -> bytes:
    b64 = base64.b64encode(der_bytes).decode("ascii")
    lines = [b64[i : i + 64] for i in range(0, len(b64), 64)]
    text = f"-----BEGIN {block_type}-----\n" + "\n".join(lines) + f"\n-----END {block_type}-----\n"
    return text.encode("ascii")


def compute_spki_thumbprint(spki_der: bytes) -> str:
    """Return the unpadded base64url SHA-256 digest of a PKIX SPKI DER public key."""
    digest = hashlib.sha256(spki_der).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def generate_ca_pool_secret_data(
    key_type: str,
    validity_days: int = 365,
    ca_id: str = "1",
    tmp_dir: str | None = None,
) -> dict[str, bytes]:
    """Generate a single-CA localca pool and its matching tls.crt/tls.key PEM files."""
    if key_type not in ("ed25519", "ecdsa-p256"):
        raise ValueError(f"unsupported CA key type: {key_type!r}")
    if validity_days < 1:
        raise ValueError(f"validity_days must be >= 1, got {validity_days}")

    with tempfile.TemporaryDirectory(dir=tmp_dir) as work_dir:
        work = Path(work_dir)
        raw_key = work / "raw.key"
        key_pem_path = work / "tls.key"
        key_der_path = work / "key.der"
        cert_pem_path = work / "tls.crt"
        cert_der_path = work / "cert.der"
        cnf_path = work / "ca.cnf"

        if key_type == "ed25519":
            _run_openssl(["genpkey", "-algorithm", "ED25519", "-out", str(raw_key)])
        else:
            _run_openssl(
                [
                    "genpkey",
                    "-algorithm",
                    "EC",
                    "-pkeyopt",
                    "ec_paramgen_curve:prime256v1",
                    "-out",
                    str(raw_key),
                ]
            )

        _run_openssl(["pkcs8", "-topk8", "-nocrypt", "-in", str(raw_key), "-out", str(key_pem_path)])
        _run_openssl(
            [
                "pkcs8",
                "-topk8",
                "-nocrypt",
                "-in",
                str(raw_key),
                "-outform",
                "DER",
                "-out",
                str(key_der_path),
            ]
        )

        # Random CN avoids subject collisions when Go inspects self-signed CA certs.
        cn = secrets.token_hex(16)
        cnf_path.write_text(
            "\n".join(
                [
                    "[req]",
                    "distinguished_name = dn",
                    "x509_extensions = v3_ca",
                    "prompt = no",
                    "",
                    "[dn]",
                    f"CN = {cn}",
                    "",
                    "[v3_ca]",
                    "basicConstraints = critical,CA:TRUE",
                    "keyUsage = critical,digitalSignature,keyCertSign",
                    "subjectKeyIdentifier = hash",
                    "",
                ]
            ),
            encoding="ascii",
        )

        req_args = [
            "req",
            "-new",
            "-x509",
            "-key",
            str(key_pem_path),
            "-days",
            str(validity_days),
            "-config",
            str(cnf_path),
            "-out",
            str(cert_pem_path),
        ]
        # OpenSSL 3 rejects an explicit digest flag when signing with Ed25519.
        if key_type == "ecdsa-p256":
            req_args.insert(3, "-sha256")
        _run_openssl(req_args)

        _run_openssl(
            ["x509", "-in", str(cert_pem_path), "-outform", "DER", "-out", str(cert_der_path)]
        )

        key_der = key_der_path.read_bytes()
        cert_der = cert_der_path.read_bytes()
        key_pem = key_pem_path.read_bytes()
        cert_pem = cert_pem_path.read_bytes()

    pool_obj = {
        "CAs": [
            {
                "ID": ca_id,
                "SigningKeyPKCS8": base64.b64encode(key_der).decode("ascii"),
                "RootCertificateDER": base64.b64encode(cert_der).decode("ascii"),
            }
        ],
        "ActiveForSigning": ca_id,
    }
    pool_bytes = json.dumps(pool_obj, separators=(",", ":")).encode("utf-8")
    return {
        "pool": pool_bytes,
        "tls.crt": cert_pem,
        "tls.key": key_pem,
    }


def derive_ca_certs_pem(pool_json_bytes: bytes) -> bytes:
    """Extract concatenated root CA PEM certificates from a serialized localca pool."""
    pool = json.loads(pool_json_bytes.decode("utf-8"))
    if not isinstance(pool, dict):
        raise ValueError("CA pool JSON must be a JSON object")
    cas = pool.get("CAs")
    if not isinstance(cas, list) or len(cas) == 0:
        raise ValueError("CA pool JSON contains no CAs")

    pem_parts: list[bytes] = []
    for idx, entry in enumerate(cas):
        if not isinstance(entry, dict):
            raise ValueError(f"CA entry {idx} must be a JSON object")
        root_b64 = entry.get("RootCertificateDER")
        if not isinstance(root_b64, str) or not root_b64:
            raise ValueError(f"CA entry {idx} is missing RootCertificateDER")
        der_bytes = base64.b64decode(root_b64, validate=True)
        if not der_bytes:
            raise ValueError(f"CA entry {idx} has empty RootCertificateDER")
        pem_parts.append(_encode_pem("CERTIFICATE", der_bytes))
    return b"".join(pem_parts)


def generate_jwt_pool_secret_data(
    algorithm: str = "ES256",
    tmp_dir: str | None = None,
) -> dict[str, bytes]:
    """Generate a single-authority localjwtauthority pool for ES256 or RS256."""
    if algorithm not in ("ES256", "RS256"):
        raise ValueError(f"unsupported JWT algorithm: {algorithm!r} (want ES256 or RS256)")

    with tempfile.TemporaryDirectory(dir=tmp_dir) as work_dir:
        work = Path(work_dir)
        raw_key = work / "raw.key"
        key_der_path = work / "key.der"
        pub_der_path = work / "pub.der"

        if algorithm == "ES256":
            _run_openssl(
                [
                    "genpkey",
                    "-algorithm",
                    "EC",
                    "-pkeyopt",
                    "ec_paramgen_curve:prime256v1",
                    "-out",
                    str(raw_key),
                ]
            )
        else:
            _run_openssl(
                [
                    "genpkey",
                    "-algorithm",
                    "RSA",
                    "-pkeyopt",
                    "rsa_keygen_bits:4096",
                    "-out",
                    str(raw_key),
                ]
            )

        _run_openssl(
            [
                "pkcs8",
                "-topk8",
                "-nocrypt",
                "-in",
                str(raw_key),
                "-outform",
                "DER",
                "-out",
                str(key_der_path),
            ]
        )
        _run_openssl(
            ["pkey", "-in", str(raw_key), "-pubout", "-outform", "DER", "-out", str(pub_der_path)]
        )

        key_der = key_der_path.read_bytes()
        pub_der = pub_der_path.read_bytes()

    key_id = compute_spki_thumbprint(pub_der)
    pool_obj = {
        "Authorities": [
            {
                "ID": key_id,
                "Algorithm": algorithm,
                "SigningKeyPKCS8": base64.b64encode(key_der).decode("ascii"),
            }
        ],
        "ActiveForSigning": key_id,
    }
    pool_bytes = json.dumps(pool_obj, separators=(",", ":")).encode("utf-8")
    return {"pool": pool_bytes}


def is_valid_https_issuer(issuer: str) -> bool:
    """Validate that an OIDC issuer is an HTTPS URL with a host and no query or fragment."""
    if not isinstance(issuer, str) or not issuer:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 for ch in issuer):
        return False
    if "?" in issuer or "#" in issuer:
        return False
    try:
        parsed = urllib.parse.urlsplit(issuer)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    if not parsed.netloc or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return parsed.query == "" and parsed.fragment == ""


def extract_jwt_issuer(token: str) -> str | None:
    """Decode the unverified iss claim from a compact JWT."""
    parts = token.strip().split(".")
    if len(parts) < 2:
        return None
    segment = parts[1]
    padded = segment + "=" * (-len(segment) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    issuer = payload.get("iss")
    return issuer if isinstance(issuer, str) else None


def discover_oidc_issuer(
    fetch_openid_config,
    token_path: str = SA_TOKEN_PATH,
) -> str:
    """Discover a valid HTTPS cluster issuer, falling back to token iss then kubernetes.default.svc."""
    try:
        doc = fetch_openid_config()
    except Exception as exc:  # noqa: BLE001 - fall through to token and default issuer
        print(f"openid discovery failed, falling back to service account token: {exc}", flush=True)
        doc = None

    if isinstance(doc, dict):
        candidate = doc.get("issuer")
        if isinstance(candidate, str) and is_valid_https_issuer(candidate):
            return candidate
        if candidate:
            print(f"ignoring non-HTTPS discovered issuer {candidate!r}", flush=True)

    try:
        token = Path(token_path).read_text(encoding="utf-8")
        candidate = extract_jwt_issuer(token)
        if candidate and is_valid_https_issuer(candidate):
            return candidate
        if candidate:
            print(f"ignoring non-HTTPS service account token issuer {candidate!r}", flush=True)
    except OSError as exc:
        print(f"could not read service account token at {token_path}: {exc}", flush=True)

    return IN_CLUSTER_ISSUERS[0]


def render_authentication_yaml(issuer: str, api_service_host: str) -> str:
    """Render ate-api-server authentication.yaml for the discovered Kubernetes issuer."""
    if not is_valid_https_issuer(issuer):
        raise ValueError(f"invalid HTTPS issuer: {issuer!r}")
    if not api_service_host:
        raise ValueError("api_service_host must be non-empty")

    lines = [
        "jwtProviders:",
        "- name: kubernetes",
        f"  issuer: {json.dumps(issuer)}",
        "  audiences:",
        f"  - {json.dumps(api_service_host)}",
    ]
    if issuer in IN_CLUSTER_ISSUERS:
        lines.extend(
            [
                f"  certificateAuthorityFile: {SA_CA_PATH}",
                f"  discoveryTokenFile: {SA_TOKEN_PATH}",
            ]
        )
    return "\n".join(lines) + "\n"


class KubeClient:
    """Minimal in-cluster Kubernetes REST client using Python stdlib only."""

    def __init__(
        self,
        base_url: str | None = None,
        token_path: str = SA_TOKEN_PATH,
        ca_path: str = SA_CA_PATH,
        timeout: float = 15.0,
        max_attempts: int = 8,
    ) -> None:
        if base_url is None:
            host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
            port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
            if host:
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                base_url = f"https://{host}:{port}"
            else:
                base_url = "https://kubernetes.default.svc"
        self.base_url = base_url.rstrip("/")
        self.token = Path(token_path).read_text(encoding="utf-8").strip()
        self.ssl_context = ssl.create_default_context(cafile=ca_path)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self.ssl_context),
        )
        self.timeout = timeout
        self.max_attempts = max_attempts

    def request(
        self,
        method: str,
        path: str,
        body: bytes | dict | None = None,
        content_type: str = "application/json",
    ) -> tuple[int, bytes]:
        url = f"{self.base_url}{path}"
        data: bytes | None
        if isinstance(body, dict):
            data = json.dumps(body).encode("utf-8")
        else:
            data = body

        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = content_type

        delay = 1.0
        for attempt in range(1, self.max_attempts + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self.opener.open(req, timeout=self.timeout) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as err:
                resp_body = err.read()
                if err.code in RETRYABLE_HTTP_STATUSES and attempt < self.max_attempts:
                    print(
                        f"transient HTTP {err.code} on {method} {path}, retrying ({attempt}/{self.max_attempts})",
                        flush=True,
                    )
                    time.sleep(delay)
                    delay = min(delay * 2.0, 5.0)
                    continue
                return err.code, resp_body
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < self.max_attempts:
                    print(
                        f"transient error on {method} {path}: {exc}, retrying ({attempt}/{self.max_attempts})",
                        flush=True,
                    )
                    time.sleep(delay)
                    delay = min(delay * 2.0, 5.0)
                    continue
                raise RuntimeError(f"request {method} {path} failed: {exc}") from exc

        raise RuntimeError(f"request {method} {path} exhausted retries")


def ensure_secret(
    client: KubeClient,
    namespace: str,
    name: str,
    secret_type: str,
    build_data,
) -> None:
    """Create a Secret only if missing; never overwrite or rotate an existing one."""
    get_path = f"/api/v1/namespaces/{namespace}/secrets/{name}"
    status, body = client.request("GET", get_path)
    if status == 200:
        print(f"secret {namespace}/{name} already exists; keeping it", flush=True)
        return
    if status != 404:
        raise RuntimeError(f"GET {get_path} failed ({status}): {body.decode('utf-8', 'replace')}")

    raw_data = build_data()
    payload = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace},
        "type": secret_type,
        "data": {k: base64.b64encode(v).decode("ascii") for k, v in raw_data.items()},
    }
    post_path = f"/api/v1/namespaces/{namespace}/secrets"
    status, body = client.request("POST", post_path, payload)
    if status in (200, 201):
        print(f"created secret {namespace}/{name}", flush=True)
        return
    if status == 409:
        print(f"secret {namespace}/{name} created concurrently; keeping existing", flush=True)
        return
    raise RuntimeError(f"POST {post_path} ({name}) failed ({status}): {body.decode('utf-8', 'replace')}")


def ensure_actor_id_ca_certs(client: KubeClient, namespace: str) -> None:
    """Derive actor-id-ca-certs from the live actor-id-ca-pool Secret if missing."""
    get_certs_path = f"/api/v1/namespaces/{namespace}/secrets/actor-id-ca-certs"
    status, body = client.request("GET", get_certs_path)
    if status == 200:
        print(f"secret {namespace}/actor-id-ca-certs already exists; keeping it", flush=True)
        return
    if status != 404:
        raise RuntimeError(
            f"GET {get_certs_path} failed ({status}): {body.decode('utf-8', 'replace')}"
        )

    # Read back actor-id-ca-pool from the API server so trust matches pre-existing
    # pools and any concurrent 409 winner.
    pool_path = f"/api/v1/namespaces/{namespace}/secrets/actor-id-ca-pool"
    status, body = client.request("GET", pool_path)
    if status != 200:
        raise RuntimeError(
            f"GET {pool_path} failed ({status}): {body.decode('utf-8', 'replace')}"
        )
    pool_secret = json.loads(body.decode("utf-8"))
    if not isinstance(pool_secret, dict):
        raise RuntimeError(f"secret {namespace}/actor-id-ca-pool response is not a JSON object")
    secret_data = pool_secret.get("data") or {}
    encoded_pool = secret_data.get("pool") if isinstance(secret_data, dict) else None
    if not isinstance(encoded_pool, str) or not encoded_pool:
        raise RuntimeError(f"secret {namespace}/actor-id-ca-pool has no 'pool' key")
    ca_pem = derive_ca_certs_pem(base64.b64decode(encoded_pool))

    payload = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "actor-id-ca-certs", "namespace": namespace},
        "type": "Opaque",
        "data": {"ca.crt": base64.b64encode(ca_pem).decode("ascii")},
    }
    post_path = f"/api/v1/namespaces/{namespace}/secrets"
    status, body = client.request("POST", post_path, payload)
    if status in (200, 201):
        print(f"created secret {namespace}/actor-id-ca-certs", flush=True)
        return
    if status == 409:
        print(f"secret {namespace}/actor-id-ca-certs created concurrently; keeping existing", flush=True)
        return
    raise RuntimeError(
        f"POST {post_path} (actor-id-ca-certs) failed ({status}): {body.decode('utf-8', 'replace')}"
    )


def ensure_auth_config(client: KubeClient, namespace: str, api_service_host: str) -> None:
    """Create ate-api-authentication ConfigMap with discovered OIDC issuer if missing."""
    get_path = f"/api/v1/namespaces/{namespace}/configmaps/ate-api-authentication"
    status, body = client.request("GET", get_path)
    if status == 200:
        print(f"configmap {namespace}/ate-api-authentication already exists; keeping it", flush=True)
        return
    if status != 404:
        raise RuntimeError(f"GET {get_path} failed ({status}): {body.decode('utf-8', 'replace')}")

    def _fetch_openid() -> dict | None:
        st, raw = client.request("GET", "/.well-known/openid-configuration")
        if st != 200:
            raise RuntimeError(f"HTTP {st}")
        return json.loads(raw.decode("utf-8"))

    issuer = discover_oidc_issuer(_fetch_openid)
    authn_yaml = render_authentication_yaml(issuer, api_service_host)
    payload = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "ate-api-authentication", "namespace": namespace},
        "data": {"authentication.yaml": authn_yaml},
    }
    post_path = f"/api/v1/namespaces/{namespace}/configmaps"
    status, body = client.request("POST", post_path, payload)
    if status in (200, 201):
        print(f"created configmap {namespace}/ate-api-authentication (issuer={issuer})", flush=True)
        return
    if status == 409:
        print(
            f"configmap {namespace}/ate-api-authentication created concurrently; keeping existing",
            flush=True,
        )
        return
    raise RuntimeError(
        f"POST {post_path} (ate-api-authentication) failed ({status}): {body.decode('utf-8', 'replace')}"
    )


def wait_for_sandboxconfig_crd(client: KubeClient, timeout_seconds: int = 180) -> None:
    """Wait until sandboxconfigs.ate.dev is Established and serving requests."""
    deadline = time.monotonic() + timeout_seconds
    crd_path = "/apis/apiextensions.k8s.io/v1/customresourcedefinitions/sandboxconfigs.ate.dev"
    list_path = "/apis/ate.dev/v1/sandboxconfigs?limit=1"

    while True:
        status, body = client.request("GET", crd_path)
        established = False
        if status == 200:
            crd = json.loads(body.decode("utf-8"))
            if isinstance(crd, dict):
                crd_status = crd.get("status") or {}
                conditions = crd_status.get("conditions") if isinstance(crd_status, dict) else None
                for cond in conditions or []:
                    if isinstance(cond, dict) and cond.get("type") == "Established" and cond.get("status") == "True":
                        established = True
                        break
        if established:
            list_status, _ = client.request("GET", list_path)
            if list_status == 200:
                print("CRD sandboxconfigs.ate.dev is established and ready", flush=True)
                return

        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"timed out after {timeout_seconds}s waiting for CRD sandboxconfigs.ate.dev"
            )
        print("waiting for CRD sandboxconfigs.ate.dev to become established...", flush=True)
        time.sleep(2)


def apply_default_sandboxconfigs(client: KubeClient, configs_dir: str, mode: str) -> None:
    """Create or server-side apply default SandboxConfig JSON files from configs_dir."""
    if mode not in ("createIfMissing", "apply"):
        raise ValueError(f"unsupported sandboxConfigMode: {mode!r}")

    wait_for_sandboxconfig_crd(
        client,
        timeout_seconds=int(os.environ.get("BOOTSTRAP_CRD_WAIT_TIMEOUT_SECONDS", "180")),
    )

    root = Path(configs_dir)
    if not root.is_dir():
        raise RuntimeError(f"sandbox configs directory not found: {configs_dir}")

    # Skip kubelet's hidden ..data symlinks inside ConfigMap volume mounts.
    files = sorted(
        p for p in root.iterdir() if not p.name.startswith(".") and p.name.endswith(".json") and p.is_file()
    )
    if not files:
        print(f"no default SandboxConfig files found in {configs_dir}", flush=True)
        return

    for path in files:
        doc = json.loads(path.read_text(encoding="utf-8"))
        metadata = doc.get("metadata") if isinstance(doc, dict) else None
        name = metadata.get("name") if isinstance(metadata, dict) else None
        if not isinstance(name, str) or not name:
            raise ValueError(f"SandboxConfig file {path} is missing metadata.name")
        item_path = f"/apis/ate.dev/v1/sandboxconfigs/{name}"
        if mode == "createIfMissing":
            status, body = client.request("GET", item_path)
            if status == 200:
                print(f"SandboxConfig/{name} already exists; keeping it", flush=True)
                continue
            if status != 404:
                raise RuntimeError(
                    f"GET {item_path} failed ({status}): {body.decode('utf-8', 'replace')}"
                )
            status, body = client.request("POST", "/apis/ate.dev/v1/sandboxconfigs", doc)
            if status in (200, 201):
                print(f"created SandboxConfig/{name}", flush=True)
            elif status == 409:
                print(f"SandboxConfig/{name} created concurrently; keeping existing", flush=True)
            else:
                raise RuntimeError(
                    f"POST SandboxConfig/{name} failed ({status}): {body.decode('utf-8', 'replace')}"
                )
        else:
            patch_path = f"{item_path}?fieldManager=substrate-bootstrap&force=true"
            status, body = client.request(
                "PATCH",
                patch_path,
                doc,
                content_type="application/apply-patch+yaml",
            )
            if status in (200, 201):
                print(f"applied SandboxConfig/{name}", flush=True)
            else:
                raise RuntimeError(
                    f"PATCH {patch_path} failed ({status}): {body.decode('utf-8', 'replace')}"
                )


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


def main() -> int:
    release_ns = os.environ["RELEASE_NAMESPACE"]
    podcert_ns = os.environ.get("PODCERT_NAMESPACE", "podcertificate-controller-system")
    do_key_pools = _env_bool("BOOTSTRAP_CREATE_KEY_POOLS", False)
    do_podcert_cas = _env_bool("BOOTSTRAP_CREATE_PODCERT_CAS", False)
    do_auth_config = _env_bool("BOOTSTRAP_CREATE_AUTH_CONFIG", False)
    do_sandbox_configs = _env_bool("BOOTSTRAP_APPLY_SANDBOX_CONFIGS", False)
    sandbox_config_mode = os.environ.get("BOOTSTRAP_SANDBOX_CONFIG_MODE", "createIfMissing")
    jwt_algorithm = os.environ.get("BOOTSTRAP_ACTOR_JWT_ALGORITHM", "ES256")
    ca_validity_days = int(os.environ.get("BOOTSTRAP_CA_VALIDITY_DAYS", "365"))
    api_service_host = os.environ.get("BOOTSTRAP_API_SERVICE_HOST", "")
    configs_dir = os.environ.get("BOOTSTRAP_SANDBOX_CONFIGS_DIR", "/etc/substrate-sandboxconfigs")

    client = KubeClient()

    if do_podcert_cas:
        for secret_name in ("service-dns-ca-pool", "pod-identity-ca-pool", "postgres-ca-pool"):
            ensure_secret(
                client,
                podcert_ns,
                secret_name,
                "kubernetes.io/tls",
                lambda: generate_ca_pool_secret_data("ed25519", validity_days=ca_validity_days),
            )

    if do_key_pools:
        ensure_secret(
            client,
            release_ns,
            "actor-id-ca-pool",
            "kubernetes.io/tls",
            lambda: generate_ca_pool_secret_data("ecdsa-p256", validity_days=ca_validity_days),
        )
        ensure_actor_id_ca_certs(client, release_ns)
        ensure_secret(
            client,
            release_ns,
            "egress-mitm-ca-pool",
            "kubernetes.io/tls",
            lambda: generate_ca_pool_secret_data("ecdsa-p256", validity_days=ca_validity_days),
        )
        ensure_secret(
            client,
            release_ns,
            "actor-id-jwt-pool",
            "Opaque",
            lambda: generate_jwt_pool_secret_data(jwt_algorithm),
        )

    if do_auth_config:
        ensure_auth_config(client, release_ns, api_service_host)

    if do_sandbox_configs:
        apply_default_sandboxconfigs(client, configs_dir, sandbox_config_mode)

    print("substrate bootstrap completed successfully", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
