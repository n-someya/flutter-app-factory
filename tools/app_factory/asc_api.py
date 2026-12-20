"""App Store Connect API v1 client with stdlib + OpenSSL ES256 JWT signing."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Optional, Sequence
import urllib.error
import urllib.parse
import urllib.request

from .models import StepStatus


ASC_API_BASE = "https://api.appstoreconnect.apple.com"

HttpRequester = Callable[
    [str, str, Mapping[str, str], Optional[Mapping[str, Any]]],
    tuple[int, dict[str, Any]],
]
BinaryRunner = Callable[[Sequence[str], bytes], tuple[int, bytes, bytes]]


class AscApiError(RuntimeError):
    """Raised when an App Store Connect API or JWT signing operation fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        body: Optional[Any] = None,
    ) -> None:
        self.status_code = status_code
        self.body = body
        super().__init__(message)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _read_der_length(buf: bytes, offset: int) -> tuple[int, int]:
    if offset >= len(buf):
        raise ValueError("Truncated DER length")
    first = buf[offset]
    offset += 1
    if first < 0x80:
        return first, offset
    num_bytes = first & 0x7F
    if num_bytes == 0 or offset + num_bytes > len(buf):
        raise ValueError("Invalid DER length encoding")
    length = int.from_bytes(buf[offset : offset + num_bytes], "big")
    return length, offset + num_bytes


def der_ecdsa_sig_to_p1363(der: bytes, part_size: int = 32) -> bytes:
    """Convert an ASN.1 DER ECDSA signature into fixed-width IEEE P1363 (r || s)."""
    if not der or der[0] != 0x30:
        raise ValueError("DER signature must start with SEQUENCE (0x30)")
    seq_len, offset = _read_der_length(der, 1)
    if offset + seq_len != len(der):
        raise ValueError("DER SEQUENCE length does not match signature bytes")

    parts: list[bytes] = []
    for _ in range(2):
        if offset >= len(der) or der[offset] != 0x02:
            raise ValueError("Expected ASN.1 INTEGER (0x02) in ECDSA signature")
        int_len, offset = _read_der_length(der, offset + 1)
        if int_len <= 0 or offset + int_len > len(der):
            raise ValueError("Invalid ASN.1 INTEGER length")
        raw_int = der[offset : offset + int_len]
        offset += int_len

        stripped = raw_int.lstrip(b"\x00")
        if len(stripped) > part_size:
            raise ValueError(
                f"ECDSA integer exceeds {part_size} bytes ({len(stripped)} bytes)"
            )
        parts.append(stripped.rjust(part_size, b"\x00"))

    if offset != len(der):
        raise ValueError("Trailing bytes after DER ECDSA signature")
    return parts[0] + parts[1]


def _default_binary_runner(cmd: Sequence[str], stdin_bytes: bytes) -> tuple[int, bytes, bytes]:
    completed = subprocess.run(
        list(cmd),
        input=stdin_bytes,
        capture_output=True,
        check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


def _normalize_pem(private_key_pem: str) -> str:
    cleaned = private_key_pem.strip()
    if "BEGIN " in cleaned and "PRIVATE KEY" in cleaned:
        return cleaned.replace("\\n", "\n") + "\n"
    try:
        decoded = base64.b64decode(cleaned, validate=True).decode("utf-8").strip()
    except Exception as exc:
        raise AscApiError("Private key is neither PEM text nor valid Base64 PEM") from exc
    if "PRIVATE KEY" not in decoded:
        raise AscApiError("Decoded Base64 private key does not contain PEM header")
    return decoded + "\n"


def generate_asc_jwt(
    key_id: str,
    issuer_id: str,
    private_key_pem: str,
    *,
    ttl_seconds: int = 1200,
    now: Optional[int] = None,
    binary_runner: Optional[BinaryRunner] = None,
) -> str:
    """Generate an App Store Connect ES256 JWT using stdlib + openssl."""
    if not key_id.strip() or not issuer_id.strip() or not private_key_pem.strip():
        raise AscApiError("key_id, issuer_id, and private_key_pem are required")
    if ttl_seconds <= 0 or ttl_seconds > 1200:
        raise AscApiError("ttl_seconds must be between 1 and 1200 for App Store Connect")

    iat = int(time.time()) if now is None else int(now)
    header = {"alg": "ES256", "kid": key_id.strip(), "typ": "JWT"}
    payload = {
        "iss": issuer_id.strip(),
        "iat": iat,
        "exp": iat + ttl_seconds,
        "aud": "appstoreconnect-v1",
    }

    header_b64 = _b64url_encode(
        json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_b64 = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}"

    pem_text = _normalize_pem(private_key_pem)
    runner = binary_runner or _default_binary_runner

    fd, key_file = tempfile.mkstemp(prefix=".asc_key_", suffix=".p8")
    key_path = Path(key_file)
    try:
        os.chmod(key_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(pem_text)

        rc, der_sig, stderr = runner(
            ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
            signing_input.encode("ascii"),
        )
    finally:
        try:
            key_path.unlink(missing_ok=True)
        except OSError:
            pass

    if rc != 0:
        err_msg = stderr.decode("utf-8", errors="replace").strip()
        raise AscApiError(f"openssl ES256 signing failed: {err_msg}")

    try:
        p1363_sig = der_ecdsa_sig_to_p1363(der_sig, part_size=32)
    except ValueError as exc:
        raise AscApiError(f"Failed to convert DER signature to P1363: {exc}") from exc

    sig_b64 = _b64url_encode(p1363_sig)
    return f"{signing_input}.{sig_b64}"


def _default_http_requester(
    method: str,
    url: str,
    headers: Mapping[str, str],
    payload: Optional[Mapping[str, Any]],
) -> tuple[int, dict[str, Any]]:
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url=url, data=body_bytes, method=method)
    for key, value in headers.items():
        req.add_header(key, value)
    if payload is not None:
        req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
            return resp.status, parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return exc.code, parsed
    except urllib.error.URLError as exc:
        raise AscApiError(f"Network error calling {url}: {exc.reason}") from exc


def _parse_iso_datetime(value: str) -> Optional[datetime]:
    if not value:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class AppStoreConnectClient:
    """Idempotent App Store Connect API v1 client."""

    def __init__(
        self,
        key_id: str,
        issuer_id: str,
        private_key_pem: str,
        *,
        base_url: str = ASC_API_BASE,
        http_requester: Optional[HttpRequester] = None,
        binary_runner: Optional[BinaryRunner] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._key_id = key_id
        self._issuer_id = issuer_id
        self._private_key_pem = private_key_pem
        self._base_url = base_url.rstrip("/")
        self._http = http_requester or _default_http_requester
        self._binary_runner = binary_runner
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def _headers(self) -> dict[str, str]:
        token = generate_asc_jwt(
            self._key_id,
            self._issuer_id,
            self._private_key_pem,
            binary_runner=self._binary_runner,
        )
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        status, data = self._http(method, url, self._headers(), payload)
        if status < 200 or status >= 300:
            raise AscApiError(
                f"ASC API {method} {path} returned HTTP {status}",
                status_code=status,
                body=data,
            )
        return data

    def ensure_bundle_id(
        self,
        bundle_id: str,
        name: str,
        *,
        platform: str = "IOS",
    ) -> tuple[StepStatus, dict[str, Any]]:
        """Reuse an existing Bundle ID or create one if missing."""
        query = urllib.parse.urlencode({"filter[identifier]": bundle_id})
        response = self._request("GET", f"/v1/bundleIds?{query}")
        for item in response.get("data", []):
            attrs = item.get("attributes", {})
            if attrs.get("identifier") == bundle_id:
                return StepStatus.REUSED, {
                    "id": item["id"],
                    "identifier": attrs.get("identifier", bundle_id),
                    "name": attrs.get("name", name),
                    "platform": attrs.get("platform", platform),
                }

        created = self._request(
            "POST",
            "/v1/bundleIds",
            payload={
                "data": {
                    "type": "bundleIds",
                    "attributes": {
                        "identifier": bundle_id,
                        "name": name,
                        "platform": platform,
                    },
                }
            },
        )
        item = created["data"]
        attrs = item.get("attributes", {})
        return StepStatus.CREATED, {
            "id": item["id"],
            "identifier": attrs.get("identifier", bundle_id),
            "name": attrs.get("name", name),
            "platform": attrs.get("platform", platform),
        }

    def find_distribution_certificate(self) -> dict[str, Any]:
        """Return the latest non-expired iOS/Apple Distribution certificate."""
        query = urllib.parse.urlencode(
            {"filter[certificateType]": "IOS_DISTRIBUTION,DISTRIBUTION"}
        )
        response = self._request("GET", f"/v1/certificates?{query}")
        now = self._now_fn()

        valid: list[tuple[datetime, dict[str, Any]]] = []
        for item in response.get("data", []):
            attrs = item.get("attributes", {})
            exp_raw = attrs.get("expirationDate", "")
            exp_dt = _parse_iso_datetime(exp_raw)
            if exp_dt is not None and exp_dt <= now:
                continue
            sort_key = exp_dt or datetime.max.replace(tzinfo=timezone.utc)
            valid.append(
                (
                    sort_key,
                    {
                        "id": item["id"],
                        "name": attrs.get("name", ""),
                        "certificateType": attrs.get("certificateType", ""),
                        "expirationDate": exp_raw,
                        "serialNumber": attrs.get("serialNumber", ""),
                    },
                )
            )

        if not valid:
            raise AscApiError(
                "No valid IOS_DISTRIBUTION or DISTRIBUTION certificate found. "
                "Create one in Apple Developer Portal before provisioning profiles."
            )

        valid.sort(key=lambda pair: pair[0], reverse=True)
        return valid[0][1]

    def ensure_appstore_profile(
        self,
        profile_name: str,
        bundle_id_resource_id: str,
        certificate_id: str,
    ) -> tuple[StepStatus, dict[str, Any]]:
        """Reuse an active IOS_APP_STORE profile linked to the cert, or create a new one."""
        query = urllib.parse.urlencode(
            {
                "filter[profileType]": "IOS_APP_STORE",
                "include": "bundleId,certificates",
            }
        )
        response = self._request("GET", f"/v1/profiles?{query}")

        fallback_match: Optional[dict[str, Any]] = None
        for item in response.get("data", []):
            attrs = item.get("attributes", {})
            if attrs.get("profileState") != "ACTIVE":
                continue

            rels = item.get("relationships", {})
            bundle_data = rels.get("bundleId", {}).get("data") or {}
            if bundle_data.get("id") != bundle_id_resource_id:
                continue

            cert_entries = rels.get("certificates", {}).get("data") or []
            cert_ids = {entry.get("id") for entry in cert_entries}
            if certificate_id not in cert_ids:
                continue

            result = {
                "id": item["id"],
                "name": attrs.get("name", ""),
                "uuid": attrs.get("uuid", ""),
                "profileState": attrs.get("profileState", ""),
                "profileContent": attrs.get("profileContent", ""),
            }
            if attrs.get("name") == profile_name:
                return StepStatus.REUSED, result
            if fallback_match is None:
                fallback_match = result

        if fallback_match is not None:
            return StepStatus.REUSED, fallback_match

        created = self._request(
            "POST",
            "/v1/profiles",
            payload={
                "data": {
                    "type": "profiles",
                    "attributes": {
                        "name": profile_name,
                        "profileType": "IOS_APP_STORE",
                    },
                    "relationships": {
                        "bundleId": {
                            "data": {"type": "bundleIds", "id": bundle_id_resource_id}
                        },
                        "certificates": {
                            "data": [{"type": "certificates", "id": certificate_id}]
                        },
                    },
                }
            },
        )
        item = created["data"]
        attrs = item.get("attributes", {})
        return StepStatus.CREATED, {
            "id": item["id"],
            "name": attrs.get("name", profile_name),
            "uuid": attrs.get("uuid", ""),
            "profileState": attrs.get("profileState", "ACTIVE"),
            "profileContent": attrs.get("profileContent", ""),
        }
