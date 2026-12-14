"""Verified, rotated DuckDB snapshots with an optional S3-compatible offsite copy.

PDS:
* Prevention - snapshots are written to a temp name and only renamed into
  place after the row counts match the live database.
* Detection  - every run records ``last_backup_at`` / ``last_backup_error``
  (and the offsite result) in ``_cmc_meta``, surfaced on /health and /stats.
* Self-healing - the scheduler runs a backup at startup when one is overdue,
  so sleeps/redeploys never skip the schedule; offsite uploads retry with
  bounded backoff.

Offsite is enabled when ``BACKUP_S3_BUCKET`` + credentials are set
(Railway Buckets, Tigris, R2, S3...). Signing is plain SigV4 via httpx so no
boto3 dependency is needed.
"""

from __future__ import annotations

import datetime as _dt
import glob
import gzip
import hashlib
import hmac
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote

import httpx

logger = logging.getLogger("cmc-backup")

PREFIX = "cmc-snapshot-"


@dataclass
class S3Target:
    endpoint: str
    bucket: str
    access_key: str
    secret_key: str
    region: str = "auto"
    url_style: str = "virtual-host"
    prefix: str = "cmc/"

    @classmethod
    def from_env(cls) -> Optional["S3Target"]:
        bucket = os.getenv("BACKUP_S3_BUCKET", "").strip()
        key = os.getenv("BACKUP_S3_ACCESS_KEY_ID", "").strip()
        secret = os.getenv("BACKUP_S3_SECRET_ACCESS_KEY", "").strip()
        endpoint = os.getenv("BACKUP_S3_ENDPOINT", "").strip().rstrip("/")
        if not (bucket and key and secret and endpoint):
            return None
        return cls(
            endpoint=endpoint, bucket=bucket, access_key=key, secret_key=secret,
            region=os.getenv("BACKUP_S3_REGION", "auto").strip() or "auto",
            url_style=os.getenv("BACKUP_S3_URL_STYLE", "virtual-host").strip(),
            prefix=os.getenv("BACKUP_S3_PREFIX", "cmc/"),
        )

    def _url_host_path(self, key: str) -> tuple[str, str, str]:
        scheme, rest = self.endpoint.split("://", 1)
        host = rest.split("/", 1)[0]
        path_key = "/" + quote(key, safe="/-_.~")
        if self.url_style == "path":
            path = f"/{self.bucket}{path_key}"
        else:
            host = f"{self.bucket}.{host}"
            path = path_key
        return f"{scheme}://{host}{path}", host, path

    def _signed_headers(self, method: str, host: str, path: str, query: str,
                        payload_hash: str, now: _dt.datetime) -> dict:
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        day = now.strftime("%Y%m%d")
        canonical_headers = (f"host:{host}\nx-amz-content-sha256:{payload_hash}\n"
                             f"x-amz-date:{amz_date}\n")
        signed = "host;x-amz-content-sha256;x-amz-date"
        canonical = "\n".join([method, path, query, canonical_headers, signed, payload_hash])
        scope = f"{day}/{self.region}/s3/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                             hashlib.sha256(canonical.encode()).hexdigest()])

        def _h(k: bytes, m: str) -> bytes:
            return hmac.new(k, m.encode(), hashlib.sha256).digest()

        k = _h(_h(_h(_h(("AWS4" + self.secret_key).encode(), day), self.region), "s3"),
               "aws4_request")
        sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
        return {
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": (f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
                              f"SignedHeaders={signed}, Signature={sig}"),
        }

    def request(self, method: str, key: str, body: bytes = b"", timeout: float = 60.0,
                query: str = "") -> httpx.Response:
        url, host, path = self._url_host_path(key)
        payload_hash = hashlib.sha256(body).hexdigest()
        headers = self._signed_headers(method, host, path, query, payload_hash,
                                       _dt.datetime.now(_dt.timezone.utc))
        if query:
            url = f"{url}?{query}"
        return httpx.request(method, url, content=body, headers=headers, timeout=timeout)

    def put(self, key: str, body: bytes, retries: int = 3) -> None:
        last: Optional[Exception] = None
        for attempt in range(retries):
            try:
                resp = self.request("PUT", key, body)
                if resp.status_code in (200, 201, 204):
                    return
                last = RuntimeError(f"S3 PUT {resp.status_code}: {resp.text[:200]}")
            except httpx.HTTPError as exc:
                last = exc
            time.sleep(min(2 ** attempt, 8))
        raise RuntimeError(f"offsite upload failed after {retries} attempts: {last}")

    def get(self, key: str) -> bytes:
        resp = self.request("GET", key)
        if resp.status_code != 200:
            raise RuntimeError(f"S3 GET {resp.status_code}: {resp.text[:200]}")
        return resp.content

    def delete(self, key: str) -> None:
        self.request("DELETE", key)


def backup_dir_for(db_path: str) -> str:
    configured = os.getenv("BACKUP_DIR", "").strip()
    return configured or os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")


def list_snapshots(directory: str) -> list[str]:
    return sorted(glob.glob(os.path.join(directory, f"{PREFIX}*.duckdb.gz")))


def run_backup(core, keep: int = 7, s3: Optional[S3Target] = None) -> dict:
    """Snapshot -> verify -> gzip -> rotate -> (optional) offsite upload."""
    directory = backup_dir_for(core.db_path)
    os.makedirs(directory, exist_ok=True)
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    raw = os.path.join(directory, f".tmp-{stamp}.duckdb")
    final = os.path.join(directory, f"{PREFIX}{stamp}.duckdb.gz")
    for stale in glob.glob(os.path.join(directory, ".tmp-*")):
        with _suppress():
            os.remove(stale)
    try:
        info = core.snapshot_to(raw)
        with open(raw, "rb") as src, gzip.open(final + ".part", "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        os.replace(final + ".part", final)
    finally:
        for leftover in (raw, raw + ".wal", final + ".part"):
            with _suppress():
                os.remove(leftover)
    snaps = list_snapshots(directory)
    for old in snaps[:-keep] if keep > 0 else []:
        with _suppress():
            os.remove(old)
    result = {
        "file": os.path.basename(final),
        "bytes": os.path.getsize(final),
        "counts": info["counts"],
        "local_kept": min(len(snaps), keep) if keep > 0 else len(snaps),
        "offsite": None,
    }
    if s3 is not None:
        with open(final, "rb") as fh:
            body = fh.read()
        key = f"{s3.prefix}{os.path.basename(final)}"
        s3.put(key, body)
        s3.put(f"{s3.prefix}latest.json", json.dumps(result | {"key": key}).encode())
        result["offsite"] = {"bucket": s3.bucket, "key": key}
    return result


def restore_snapshot(snapshot_gz: str, dest_path: str) -> str:
    """Decompress a snapshot to ``dest_path`` (which must not exist)."""
    if os.path.exists(dest_path):
        raise FileExistsError(dest_path)
    with gzip.open(snapshot_gz, "rb") as src, open(dest_path, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return dest_path


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return exc[0] is not None and issubclass(exc[0], OSError)
