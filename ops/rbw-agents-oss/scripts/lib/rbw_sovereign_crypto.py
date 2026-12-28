"""Utilitaires stdlib pour le client souverain (SigV4 SeaweedFS, HTTP, MCP SSE, assainissement)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

JsonDict = dict[str, object]
JsonList = list[JsonDict]

SENSITIVE_PAYLOAD_KEYS = frozenset({
    "fulltext",
    "full_text",
    "body",
    "bodytext",
    "body_text",
    "html",
    "raw",
    "rawmime",
    "raw_mime",
    "secret",
    "token",
    "password",
    "apikey",
    "api_key",
    "authorization",
    "access_token",
    "refresh_token",
})
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:sk|ghp|xox[baprs]|ya29)[-_a-zA-Z0-9]{16,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    re.compile(r"AKIA[0-9A-Z]{16}"),
)
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_VAULT_REDACTED_KEYS = frozenset({
    "title",
    "subject",
    "snippet",
    "sender",
    "from",
    "to",
    "cc",
    "recipients",
    "transcriptpreview",
    "transcript_preview",
    "summary",
})


class SovereignDataError(RuntimeError):
    """Erreur réseau, configuration ou contrat sur la couche souveraine de données."""

    def __init__(self, code: str, detail: str, status: int = 0) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = status


@dataclass(frozen=True)
class HttpResponseData:
    status: int
    body: bytes
    headers: Mapping[str, str]


HttpTransport = Callable[[str, str, bytes | None, Mapping[str, str], float], HttpResponseData]


def env_first(*names: str, default: str = "") -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return default


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def normalize_iso(value: str | None) -> str:
    if not value:
        return now_iso()
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return now_iso()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def scrub_text(text: str) -> str:
    cleaned = text
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def sanitize_outbox_payload(
    payload: Mapping[str, object],
    *,
    is_vault: bool = False,
) -> JsonDict:
    """Assainit un payload avant écriture dans ``orion.orion_streamhouse_outbox``."""
    sanitized: JsonDict = {}
    for raw_key, value in payload.items():
        key = str(raw_key)
        lower_key = key.lower()
        if lower_key in SENSITIVE_PAYLOAD_KEYS:
            continue
        if is_vault and lower_key in _VAULT_REDACTED_KEYS:
            sanitized[key] = "[personal_vault]"
            continue
        if isinstance(value, str):
            sanitized[key] = (
                "[personal_vault]"
                if is_vault and _EMAIL_RE.match(value.strip())
                else scrub_text(value)[:8000]
            )
        elif isinstance(value, (int, float, bool)) or value is None:
            sanitized[key] = value
        elif isinstance(value, list):
            sanitized[key] = [
                scrub_text(item)[:500] if isinstance(item, str) else item
                for item in value[:100]
                if isinstance(item, (str, int, float, bool)) or item is None
            ]
        elif isinstance(value, dict):
            nested: dict[str, object] = {str(k): v for k, v in value.items()}
            sanitized[key] = sanitize_outbox_payload(nested, is_vault=is_vault)
        else:
            sanitized[key] = scrub_text(str(value))[:500]
    if is_vault:
        sanitized["isEncrypted"] = True
    return sanitized


def default_http_transport(
    method: str,
    url: str,
    body: bytes | None,
    headers: Mapping[str, str],
    timeout_seconds: float,
) -> HttpResponseData:
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read()
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            return HttpResponseData(status=status, body=raw, headers=resp_headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read() if exc.fp is not None else b""
        resp_headers = {str(k).lower(): str(v) for k, v in exc.headers.items()} if exc.headers else {}
        return HttpResponseData(status=int(exc.code), body=raw, headers=resp_headers)
    except urllib.error.URLError as exc:
        raise SovereignDataError("http_unreachable", str(exc.reason), status=0) from exc


def parse_json_object(raw: bytes, context: str) -> JsonDict:
    if not raw:
        return {}
    try:
        decoded: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SovereignDataError("invalid_json", f"{context}: {exc}") from exc
    if isinstance(decoded, dict):
        return {str(k): v for k, v in decoded.items()}
    raise SovereignDataError("invalid_json_shape", f"{context}: objet JSON attendu")


def parse_mcp_body(raw: bytes, content_type: str) -> JsonDict:
    if "text/event-stream" in content_type.lower():
        text = raw.decode("utf-8", errors="replace")
        for line in reversed(text.splitlines()):
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    return parse_json_object(payload.encode("utf-8"), "mcp_sse")
        raise SovereignDataError("mcp_empty_sse", "Aucune trame data JSON dans la réponse SSE")
    return parse_json_object(raw, "mcp_json")


def _encode_rfc3986(value: str) -> str:
    return urllib.parse.quote(value, safe="-_.~")


def _canonicalize_s3_path(path: str) -> str:
    segments = [_encode_rfc3986(urllib.parse.unquote(seg)) for seg in path.split("/")]
    joined = "/".join(segments)
    return joined if joined.startswith("/") else f"/{joined}"


def sign_s3_sigv4(
    *,
    method: str,
    url: urllib.parse.SplitResult,
    headers: Mapping[str, str],
    body: bytes,
    region: str,
    access_key_id: str,
    secret_access_key: str,
    timestamp: datetime | None = None,
) -> dict[str, str]:
    now = (timestamp or datetime.now(UTC)).astimezone(UTC)
    date_stamp = now.strftime("%Y%m%d")
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    payload_hash = sha256_hex(body)

    merged: dict[str, str] = {
        key.lower(): re.sub(r"\s+", " ", val.strip()) for key, val in headers.items()
    }
    merged["host"] = url.netloc
    merged["x-amz-content-sha256"] = payload_hash
    merged["x-amz-date"] = amz_date

    sorted_keys = sorted(merged.keys())
    canonical_headers = "".join(f"{k}:{merged[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)
    canonical_request = "\n".join([
        method.upper(),
        _canonicalize_s3_path(url.path),
        url.query,
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        sha256_hex(canonical_request.encode("utf-8")),
    ])
    k_date = hmac_sha256(f"AWS4{secret_access_key}".encode(), date_stamp)
    k_region = hmac_sha256(k_date, region)
    k_service = hmac_sha256(k_region, "s3")
    k_signing = hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    signed: dict[str, str] = {k: merged[k] for k in sorted_keys}
    signed["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return signed
