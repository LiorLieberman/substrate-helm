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

"""Idempotently create the dev RustFS S3 bucket using Python stdlib AWS SigV4."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def build_sigv4_headers(
    method: str,
    endpoint_url: str,
    path: str,
    region: str,
    access_key: str,
    secret_key: str,
    payload: bytes = b"",
    now: datetime.datetime | None = None,
) -> tuple[str, dict[str, str]]:
    """Return the full request URL and AWS SigV4 headers for an S3 path-style call."""
    parsed = urllib.parse.urlsplit(endpoint_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid endpoint URL: {endpoint_url!r}")

    # Keep the explicit port (for example :9000) in canonical host to match the wire Host header.
    host = parsed.netloc
    clean_path = path if path.startswith("/") else f"/{path}"
    canonical_uri = urllib.parse.quote(clean_path, safe="/-_.~")

    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    else:
        now = now.astimezone(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    payload_hash = hashlib.sha256(payload).hexdigest()
    canonical_headers = (
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _hmac_sha256(f"AWS4{secret_key}".encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers = {
        "Host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    return f"{parsed.scheme}://{host}{canonical_uri}", headers


def is_bucket_exists_conflict(status: int, body: bytes) -> bool:
    """Return True when a 409 PUT response indicates the bucket already exists."""
    if status != 409:
        return False
    if not body.strip():
        return True
    return b"BucketAlreadyOwnedByYou" in body or b"BucketAlreadyExists" in body


def _send_s3_request(
    opener: urllib.request.OpenerDirector,
    method: str,
    endpoint_url: str,
    path: str,
    region: str,
    access_key: str,
    secret_key: str,
    timeout: float = 10.0,
) -> tuple[int, bytes]:
    payload = b""
    url, headers = build_sigv4_headers(
        method=method,
        endpoint_url=endpoint_url,
        path=path,
        region=region,
        access_key=access_key,
        secret_key=secret_key,
        payload=payload,
    )
    # Pass b"" on PUT so urllib sends Content-Length: 0 for S3 servers.
    req = urllib.request.Request(
        url,
        data=payload if method.upper() == "PUT" else None,
        headers=headers,
        method=method.upper(),
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def ensure_bucket(
    endpoint_url: str,
    bucket: str,
    region: str,
    access_key: str,
    secret_key: str,
    attempts: int = 60,
    delay_seconds: float = 2.0,
) -> None:
    """Retry until RustFS is reachable and ensure the target S3 bucket exists."""
    if not bucket or "/" in bucket:
        raise ValueError(f"invalid bucket name: {bucket!r}")

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    bucket_path = f"/{bucket}"

    for attempt in range(1, attempts + 1):
        try:
            status, body = _send_s3_request(
                opener, "HEAD", endpoint_url, bucket_path, region, access_key, secret_key
            )
            if status == 200:
                print(f"bucket {bucket} already exists", flush=True)
                return
            if status == 404:
                put_status, put_body = _send_s3_request(
                    opener, "PUT", endpoint_url, bucket_path, region, access_key, secret_key
                )
                if put_status in (200, 204):
                    print(f"bucket {bucket} created", flush=True)
                    return
                if is_bucket_exists_conflict(put_status, put_body):
                    print(f"bucket {bucket} already exists", flush=True)
                    return
                print(
                    f"PUT {bucket_path} returned {put_status}: {put_body.decode('utf-8', 'replace')} "
                    f"({attempt}/{attempts})",
                    flush=True,
                )
            else:
                print(
                    f"HEAD {bucket_path} returned {status}: {body.decode('utf-8', 'replace')} "
                    f"({attempt}/{attempts})",
                    flush=True,
                )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"waiting for rustfs ({attempt}/{attempts}): {exc}", flush=True)

        if attempt < attempts:
            time.sleep(delay_seconds)

    raise RuntimeError(f"timed out waiting for rustfs to create bucket {bucket!r}")


def main() -> int:
    ensure_bucket(
        endpoint_url=os.environ["AWS_ENDPOINT_URL"],
        bucket=os.environ["RUSTFS_BUCKET"],
        region=os.environ.get("AWS_REGION", "us-east-1"),
        access_key=os.environ["AWS_ACCESS_KEY_ID"],
        secret_key=os.environ["AWS_SECRET_ACCESS_KEY"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
