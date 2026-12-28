"""Client Python souverain (PG19 + Orion :4103 + SeaweedFS S3 SigV4 + Outbox Streamhouse).

Configuration strictement via variables d'environnement :
``ORION_ENTERPRISE_API_URL``, ``ORION_ENTERPRISE_API_TOKEN``/``ORION_MCP_TOKEN``,
``RBW_CORE_DATABASE_URL``/``ORION_DATABASE_URL``,
``S3_ENDPOINT``/``RBW_STREAMHOUSE_S3_ENDPOINT``,
``S3_ACCESS_KEY_ID``/``RBW_STREAMHOUSE_S3_ACCESS_KEY_ID``,
``S3_SECRET_ACCESS_KEY``/``RBW_STREAMHOUSE_S3_SECRET_ACCESS_KEY``,
``S3_REGION``/``RBW_STREAMHOUSE_S3_REGION``,
``RBW_S3_FILES_BUCKET`` (``rbw-files-raw``), ``RBW_S3_WORM_BUCKET`` (``rbw-worm-evidence``).
"""

from __future__ import annotations

import importlib
import json
import re
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Protocol, Self, runtime_checkable

from lib.rbw_sovereign_crypto import (
    HttpResponseData,
    HttpTransport,
    JsonDict,
    JsonList,
    SovereignDataError,
    default_http_transport,
    env_first,
    normalize_iso,
    parse_json_object,
    parse_mcp_body,
    sanitize_outbox_payload,
    scrub_text,
    sha256_hex,
    sign_s3_sigv4,
)

__all__ = [
    "HttpResponseData",
    "JsonDict",
    "JsonList",
    "RbwSovereignDataClient",
    "SovereignDataError",
]

DEFAULT_ORION_API_URL = "http://127.0.0.1:4103"
DEFAULT_S3_REGION = "eu-west-3"
DEFAULT_FILES_BUCKET = "rbw-files-raw"
DEFAULT_WORM_BUCKET = "rbw-worm-evidence"
DEFAULT_TENANT_ID = "robinswood"

VALID_SOURCE_KINDS = frozenset({
    "drive",
    "m365_file",
    "gmail",
    "m365_mail",
    "attachment",
    "plaud",
    "orion_chat",
    "work_doc",
    "worm_doc",
    "memory_doc",
})
VALID_ACL_VISIBILITIES = frozenset({
    "org_shared",
    "tenant_scoped",
    "personal_vault",
    "restricted",
})


class _CursorProtocol(Protocol):
    def execute(self, query: str, params: Sequence[object] | None = None) -> object: ...
    def fetchone(self) -> tuple[object, ...] | None: ...
    def fetchall(self) -> list[tuple[object, ...]]: ...
    @property
    def description(self) -> Sequence[object] | None: ...
    def __enter__(self) -> Self: ...
    def __exit__(self, exc_type: object, exc: object, tb: object) -> object: ...


class _ConnectionProtocol(Protocol):
    def cursor(self) -> _CursorProtocol: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(self, exc_type: object, exc: object, tb: object) -> object: ...


@runtime_checkable
class _PsycopgModuleProtocol(Protocol):
    def connect(self, conninfo: str, autocommit: bool = False) -> _ConnectionProtocol: ...


def _load_psycopg() -> _PsycopgModuleProtocol | None:
    try:
        mod = importlib.import_module("psycopg")
    except ModuleNotFoundError:
        return None
    return mod if isinstance(mod, _PsycopgModuleProtocol) else None


def _rows_from_cursor(cur: _CursorProtocol) -> JsonList:
    desc = cur.description
    if not desc:
        return []
    col_names: list[str] = []
    for col in desc:
        name = getattr(col, "name", None)
        if isinstance(name, str):
            col_names.append(name)
        elif isinstance(col, (tuple, list)) and col:
            col_names.append(str(col[0]))
        else:
            col_names.append(str(col))
    rows: JsonList = []
    for raw_row in cur.fetchall():
        entry: JsonDict = {}
        for idx, col_name in enumerate(col_names):
            val = raw_row[idx] if idx < len(raw_row) else None
            entry[col_name] = val.isoformat() if isinstance(val, datetime) else val
        rows.append(entry)
    return rows


class RbwSovereignDataClient:
    """Façade souveraine unique vers PG19, Orion ``:4103``, SeaweedFS S3 et Outbox."""

    def __init__(
        self,
        *,
        api_url: str | None = None,
        api_token: str | None = None,
        database_url: str | None = None,
        s3_endpoint: str | None = None,
        s3_access_key_id: str | None = None,
        s3_secret_access_key: str | None = None,
        s3_region: str | None = None,
        files_bucket: str | None = None,
        worm_bucket: str | None = None,
        tenant_id: str | None = None,
        timeout_seconds: float = 15.0,
        http_transport: HttpTransport | None = None,
        pg_connector: Callable[[str], _ConnectionProtocol] | None = None,
    ) -> None:
        self.api_url = (
            api_url if api_url is not None else env_first("ORION_ENTERPRISE_API_URL", default=DEFAULT_ORION_API_URL)
        ).rstrip("/")
        self.api_token = (
            api_token if api_token is not None else env_first("ORION_ENTERPRISE_API_TOKEN", "ORION_MCP_TOKEN")
        )
        self.database_url = (
            database_url if database_url is not None else env_first("RBW_CORE_DATABASE_URL", "ORION_DATABASE_URL")
        )
        self.s3_endpoint = (
            s3_endpoint if s3_endpoint is not None else env_first("S3_ENDPOINT", "RBW_STREAMHOUSE_S3_ENDPOINT")
        ).rstrip("/")
        self.s3_access_key_id = (
            s3_access_key_id
            if s3_access_key_id is not None
            else env_first("S3_ACCESS_KEY_ID", "RBW_STREAMHOUSE_S3_ACCESS_KEY_ID")
        )
        self.s3_secret_access_key = (
            s3_secret_access_key
            if s3_secret_access_key is not None
            else env_first("S3_SECRET_ACCESS_KEY", "RBW_STREAMHOUSE_S3_SECRET_ACCESS_KEY")
        )
        self.s3_region = (
            s3_region
            if s3_region is not None
            else env_first("S3_REGION", "RBW_STREAMHOUSE_S3_REGION", default=DEFAULT_S3_REGION)
        )
        self.files_bucket = (
            files_bucket if files_bucket is not None else env_first("RBW_S3_FILES_BUCKET", default=DEFAULT_FILES_BUCKET)
        )
        self.worm_bucket = (
            worm_bucket if worm_bucket is not None else env_first("RBW_S3_WORM_BUCKET", default=DEFAULT_WORM_BUCKET)
        )
        self.tenant_id = (
            tenant_id if tenant_id is not None else env_first("RBW_TENANT_ID", default=DEFAULT_TENANT_ID)
        ).lower()
        self.timeout_seconds = timeout_seconds
        self._http: HttpTransport = http_transport or default_http_transport
        self._pg_connector = pg_connector

    def _api_headers(self, *, accept: str = "application/json") -> dict[str, str]:
        headers = {
            "Accept": accept,
            "Content-Type": "application/json",
            "User-Agent": "rbw-sovereign-data-client/1.0",
        }
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        return headers

    def _open_pg(self) -> _ConnectionProtocol | None:
        if self._pg_connector is not None:
            return self._pg_connector(self.database_url)
        if not self.database_url:
            return None
        psycopg_mod = _load_psycopg()
        return psycopg_mod.connect(self.database_url, autocommit=False) if psycopg_mod is not None else None

    def should_persist_binary_s3(
        self,
        is_client_related: bool,
        extracted_text_len: int,
        is_probative_worm: bool,
        min_text_chars: int = 40,
    ) -> str | None:
        """Politique PJ OCR-first identique à Orion."""
        if is_probative_worm:
            return self.worm_bucket
        if is_client_related and extracted_text_len < min_text_chars:
            return self.files_bucket
        return None

    def put_s3_object(
        self,
        bucket: str,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, str] | None = None,
    ) -> JsonDict:
        """Upload SigV4 vers SeaweedFS (``S3_ENDPOINT``)."""
        if not self.s3_endpoint or not self.s3_access_key_id or not self.s3_secret_access_key:
            raise SovereignDataError(
                "missing_streamhouse_s3_config",
                "S3_ENDPOINT / S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY requis",
            )
        clean_bucket = bucket.strip()
        clean_key = key.strip()
        if not clean_bucket or "/" in clean_bucket or ".." in clean_bucket:
            raise SovereignDataError("unsafe_s3_bucket", clean_bucket)
        if not clean_key or clean_key.startswith("/") or ".." in clean_key.split("/"):
            raise SovereignDataError("unsafe_s3_key", clean_key)

        target_url = f"{self.s3_endpoint}/{clean_bucket}/{clean_key}"
        raw_headers: dict[str, str] = {
            "Content-Type": content_type.strip() or "application/octet-stream",
            "Content-Length": str(len(data)),
        }
        if metadata:
            for meta_key, meta_val in metadata.items():
                safe_key = re.sub(r"[^a-z0-9\-]", "-", str(meta_key).strip().lower()).strip("-")
                if safe_key:
                    raw_headers[f"x-amz-meta-{safe_key}"] = scrub_text(str(meta_val))[:256]

        signed = sign_s3_sigv4(
            method="PUT",
            url=urllib.parse.urlsplit(target_url),
            headers=raw_headers,
            body=data,
            region=self.s3_region,
            access_key_id=self.s3_access_key_id,
            secret_access_key=self.s3_secret_access_key,
        )
        resp = self._http("PUT", target_url, data, signed, self.timeout_seconds)
        if resp.status < 200 or resp.status >= 300:
            raise SovereignDataError("s3_put_failed", resp.body.decode("utf-8", errors="replace")[:300], resp.status)
        return {
            "ok": True,
            "s3Bucket": clean_bucket,
            "s3Key": clean_key,
            "sha256": sha256_hex(data),
            "byteSize": len(data),
            "contentType": raw_headers["Content-Type"],
            "isWorm": clean_bucket == self.worm_bucket,
            "etag": resp.headers.get("etag", "").strip('"'),
        }

    def search_artifacts(
        self,
        query: str,
        source_kinds: Sequence[str] | None = None,
        limit: int = 50,
        include_cold_archive: bool = False,
    ) -> JsonDict:
        """Recherche via ``POST /v1/enterprise/search`` ou MCP JSON-RPC ``orion_enterprise_search``."""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise SovereignDataError("invalid_query", "query non vide requise")
        payload: JsonDict = {
            "query": cleaned_query[:400],
            "limit": max(1, min(int(limit), 50)),
            "includeColdArchive": bool(include_cold_archive),
        }
        if source_kinds:
            payload["sourceKinds"] = [str(k).strip() for k in source_kinds if str(k).strip()][:12]

        rest_resp = self._http(
            "POST",
            f"{self.api_url}/v1/enterprise/search",
            json.dumps(payload).encode("utf-8"),
            self._api_headers(),
            self.timeout_seconds,
        )
        if 200 <= rest_resp.status < 300:
            return parse_json_object(rest_resp.body, "enterprise_search_rest")
        if rest_resp.status not in {404, 405, 501}:
            raise SovereignDataError(
                "enterprise_search_http_error",
                rest_resp.body.decode("utf-8", errors="replace")[:300],
                rest_resp.status,
            )

        mcp_payload: JsonDict = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "orion_enterprise_search", "arguments": payload},
        }
        mcp_resp = self._http(
            "POST",
            f"{self.api_url}/mcp",
            json.dumps(mcp_payload).encode("utf-8"),
            self._api_headers(accept="application/json, text/event-stream"),
            self.timeout_seconds,
        )
        if mcp_resp.status < 200 or mcp_resp.status >= 300:
            raise SovereignDataError(
                "enterprise_search_mcp_error",
                mcp_resp.body.decode("utf-8", errors="replace")[:300],
                mcp_resp.status,
            )
        envelope = parse_mcp_body(mcp_resp.body, mcp_resp.headers.get("content-type", ""))
        if envelope.get("error"):
            raise SovereignDataError("enterprise_search_mcp_rpc_error", json.dumps(envelope["error"])[:300])
        result = envelope.get("result")
        if isinstance(result, dict):
            if result.get("isError") is True:
                raise SovereignDataError("enterprise_search_tool_error", json.dumps(result)[:300])
            content = result.get("content")
            if isinstance(content, list) and content and isinstance(content[0], dict):
                text = content[0].get("text")
                if isinstance(text, str):
                    return parse_json_object(text.encode("utf-8"), "enterprise_search_tool_text")
        return envelope

    def list_email_artifacts(
        self,
        provider_slug: str | None = None,
        since_iso: str | None = None,
        limit: int = 100,
    ) -> JsonList:
        """Lit les emails en PG19 (``search.enterprise_artifacts``) ou fallback API ``:4103``."""
        bounded_limit = max(1, min(int(limit), 500))
        conn = self._open_pg()
        if conn is not None:
            clauses = [
                "tenant_id = %s",
                "source_kind IN ('gmail', 'm365_mail')",
                "acl_visibility <> 'personal_vault'",
            ]
            params: list[object] = [self.tenant_id]
            if provider_slug and provider_slug.strip():
                clauses.append("provider_slug = %s")
                params.append(provider_slug.strip().lower())
            if since_iso and since_iso.strip():
                clauses.append("source_updated_at >= %s::timestamptz")
                params.append(normalize_iso(since_iso))
            params.append(bounded_limit)
            sql = (
                "SELECT id::text, tenant_id, source_kind, provider_slug, external_id, "
                "parent_external_id, title, snippet, full_text, blob_sha256, "
                "acl_visibility, owner_actor_email, metadata_json, source_updated_at, indexed_at "
                "FROM search.enterprise_artifacts "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY source_updated_at DESC NULLS LAST, indexed_at DESC LIMIT %s"
            )
            with conn, conn.cursor() as cur:
                cur.execute(sql, params)
                return _rows_from_cursor(cur)

        query_term = f"provider:{provider_slug.strip().lower()}" if provider_slug and provider_slug.strip() else "email"
        result = self.search_artifacts(query_term, source_kinds=["gmail", "m365_mail"], limit=min(bounded_limit, 50))
        raw_hits = result.get("hits") if isinstance(result.get("hits"), list) else result.get("results")
        if not isinstance(raw_hits, list):
            return []
        rows: JsonList = []
        since_norm = normalize_iso(since_iso) if since_iso else None
        for hit in raw_hits:
            if not isinstance(hit, dict):
                continue
            item: JsonDict = {str(k): v for k, v in hit.items()}
            prov = str(item.get("provider_slug") or item.get("providerSlug") or "").lower()
            if provider_slug and prov != provider_slug.strip().lower():
                continue
            if since_norm:
                ts = str(item.get("source_updated_at") or item.get("sourceUpdatedAt") or "")
                if ts and normalize_iso(ts) < since_norm:
                    continue
            rows.append(item)
        return rows[:bounded_limit]

    def enqueue_streamhouse_event(
        self,
        stream: str,
        event_type: str,
        subject_id: str,
        dedupe_key: str,
        scope_key: str,
        entity_key: str,
        sanitized_payload: Mapping[str, object],
        *,
        is_vault: bool = False,
    ) -> JsonDict:
        """Insère un événement assaini dans ``orion.orion_streamhouse_outbox``."""
        clean_dedupe = dedupe_key.strip()[:200]
        if not clean_dedupe:
            raise SovereignDataError("invalid_dedupe_key", "dedupe_key requis")
        event_id = f"evt_{sha256_hex(clean_dedupe.encode('utf-8'))[:32]}"
        safe_payload = sanitize_outbox_payload(sanitized_payload, is_vault=is_vault)
        payload_json = json.dumps(safe_payload, ensure_ascii=False, sort_keys=True)
        payload_sha = sha256_hex(payload_json.encode("utf-8"))

        conn = self._open_pg()
        if conn is None:
            raise SovereignDataError("database_unavailable", "RBW_CORE_DATABASE_URL/ORION_DATABASE_URL + psycopg requis")
        with conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO orion.orion_streamhouse_outbox ("
                "event_id, stream, event_type, subject_id, dedupe_key, scope_key, entity_key, "
                "request_json, payload_sha256, status"
                ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'pending') "
                "ON CONFLICT (dedupe_key) DO NOTHING",
                (
                    event_id,
                    stream.strip()[:120],
                    event_type.strip()[:120],
                    subject_id.strip()[:160],
                    clean_dedupe,
                    scope_key.strip()[:120],
                    entity_key.strip()[:120],
                    payload_json,
                    payload_sha,
                ),
            )
            conn.commit()
        return {"eventId": event_id, "dedupeKey": clean_dedupe, "payloadSha256": payload_sha}

    def upsert_artifact_and_outbox(self, artifact: Mapping[str, object], emit_outbox: bool = True) -> JsonDict:
        """Upsert ``search.enterprise_artifacts`` et ``orion.orion_streamhouse_outbox`` sans PII vault."""
        source_kind = str(artifact.get("source_kind") or artifact.get("sourceKind") or "").strip()
        if source_kind not in VALID_SOURCE_KINDS:
            raise SovereignDataError("invalid_source_kind", f"source_kind invalide: {source_kind}")
        acl = str(artifact.get("acl_visibility") or artifact.get("aclVisibility") or "tenant_scoped").strip()
        if acl not in VALID_ACL_VISIBILITIES:
            raise SovereignDataError("invalid_acl_visibility", f"acl_visibility invalide: {acl}")
        tenant_id = str(artifact.get("tenant_id") or artifact.get("tenantId") or self.tenant_id).strip().lower()
        provider_slug = str(artifact.get("provider_slug") or artifact.get("providerSlug") or "oss").strip().lower()
        external_id = str(artifact.get("external_id") or artifact.get("externalId") or "").strip()
        if not external_id:
            raise SovereignDataError("invalid_external_id", "external_id requis")

        is_vault = acl == "personal_vault"
        owner_raw = artifact.get("owner_actor_email") or artifact.get("ownerActorEmail")
        owner_email = str(owner_raw).strip().lower() if owner_raw else None
        if is_vault and not owner_email:
            raise SovereignDataError("personal_vault_requires_owner", "owner_actor_email requis pour personal_vault")

        cleaned_title = scrub_text(str(artifact.get("title") or external_id).strip())[:400]
        raw_snippet = scrub_text(str(artifact.get("snippet") or "").strip())[:2000]
        raw_ft = artifact.get("full_text") if "full_text" in artifact else artifact.get("fullText")
        raw_full_text = scrub_text(raw_ft.strip()) if isinstance(raw_ft, str) else ""
        blob_sha_raw = artifact.get("blob_sha256") or artifact.get("blobSha256")
        blob_sha256 = str(blob_sha_raw).strip().lower() if blob_sha_raw else None
        parent_raw = artifact.get("parent_external_id") or artifact.get("parentExternalId")
        parent_id = str(parent_raw).strip() if parent_raw else None
        allowed_raw = artifact.get("allowed_actors") or artifact.get("allowedActors") or []
        allowed_actors = (
            sorted({str(a).strip().lower() for a in allowed_raw if str(a).strip()})
            if isinstance(allowed_raw, list)
            else []
        )
        raw_meta = artifact.get("metadata_json") if "metadata_json" in artifact else artifact.get("metadata")
        meta: JsonDict = {str(k): v for k, v in raw_meta.items()} if isinstance(raw_meta, dict) else {}
        meta.update({"untrustedExternalContent": True, "hasFullText": bool(raw_full_text), "fullTextLength": len(raw_full_text)})
        if is_vault:
            meta["encryptedVault"] = True
        updated_iso = normalize_iso(str(artifact.get("source_updated_at") or artifact.get("sourceUpdatedAt") or "") or None)

        conn = self._open_pg()
        if conn is None:
            raise SovereignDataError("database_unavailable", "RBW_CORE_DATABASE_URL/ORION_DATABASE_URL + psycopg requis")

        blob_info = artifact.get("blob")
        outbox_event_id: str | None = None
        with conn, conn.cursor() as cur:
            if isinstance(blob_info, dict) and blob_sha256:
                cur.execute(
                    "INSERT INTO search.blob_objects "
                    "(sha256, s3_bucket, s3_key, mime_type, byte_size, is_worm, is_encrypted) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (sha256) DO NOTHING",
                    (
                        blob_sha256,
                        str(blob_info.get("s3Bucket") or blob_info.get("s3_bucket") or self.files_bucket),
                        str(blob_info.get("s3Key") or blob_info.get("s3_key") or f"blobs/{blob_sha256[:2]}/{blob_sha256}"),
                        str(blob_info.get("mimeType") or blob_info.get("mime_type") or "application/octet-stream"),
                        max(0, int(blob_info.get("byteSize") or blob_info.get("byte_size") or 0)),
                        bool(blob_info.get("isWorm") or blob_info.get("is_worm") or False),
                        bool(is_vault or blob_info.get("isEncrypted") or False),
                    ),
                )
            cur.execute(
                "INSERT INTO search.enterprise_artifacts "
                "(tenant_id, source_kind, provider_slug, external_id, parent_external_id, title, snippet, full_text, "
                "blob_sha256, acl_visibility, owner_actor_email, allowed_actors, metadata_json, source_updated_at, indexed_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::text[], %s::jsonb, %s::timestamptz, now()) "
                "ON CONFLICT (tenant_id, provider_slug, source_kind, external_id) DO UPDATE SET "
                "parent_external_id = COALESCE(EXCLUDED.parent_external_id, search.enterprise_artifacts.parent_external_id), "
                "title = EXCLUDED.title, snippet = EXCLUDED.snippet, full_text = EXCLUDED.full_text, "
                "blob_sha256 = COALESCE(EXCLUDED.blob_sha256, search.enterprise_artifacts.blob_sha256), "
                "acl_visibility = EXCLUDED.acl_visibility, owner_actor_email = EXCLUDED.owner_actor_email, "
                "allowed_actors = EXCLUDED.allowed_actors, metadata_json = EXCLUDED.metadata_json, "
                "source_updated_at = EXCLUDED.source_updated_at, indexed_at = now() RETURNING id::text",
                (
                    tenant_id,
                    source_kind,
                    provider_slug,
                    external_id,
                    parent_id,
                    f"[personal_vault:{source_kind}]" if is_vault else cleaned_title,
                    "[personal_vault]" if is_vault else raw_snippet,
                    None if is_vault else (raw_full_text or None),
                    blob_sha256,
                    acl,
                    owner_email,
                    allowed_actors,
                    json.dumps(meta, ensure_ascii=False),
                    updated_iso,
                ),
            )
            row = cur.fetchone()
            artifact_id = str(row[0]) if row and row[0] is not None else None
            if not artifact_id:
                raise SovereignDataError("artifact_upsert_missing_id", f"{provider_slug}:{external_id}")
            if emit_outbox:
                dedupe_key = f"ent-search:{sha256_hex(f'{tenant_id}:{provider_slug}:{source_kind}:{external_id}:{updated_iso}:{len(raw_full_text)}'.encode())[:48]}"
                outbox_event_id = f"evt_{sha256_hex(dedupe_key.encode('utf-8'))[:32]}"
                raw_outbox: JsonDict = {
                    "artifactId": artifact_id,
                    "tenantId": tenant_id,
                    "sourceKind": source_kind,
                    "providerSlug": provider_slug,
                    "externalId": external_id,
                    "title": "[personal_vault]" if is_vault else cleaned_title,
                    "snippet": "[personal_vault]" if is_vault else raw_snippet[:500],
                    "aclVisibility": acl,
                    "blobSha256": blob_sha256,
                    "charCount": len(raw_full_text),
                    "sourceUpdatedAt": updated_iso,
                    "isEncrypted": is_vault,
                }
                if source_kind == "plaud" and not is_vault and raw_full_text:
                    raw_outbox["transcriptPreview"] = raw_full_text[:8000]
                if isinstance(blob_info, dict):
                    for key_name in ("s3Bucket", "s3Key"):
                        val = blob_info.get(key_name)
                        if isinstance(val, str):
                            raw_outbox[key_name] = val
                outbox_json = json.dumps(sanitize_outbox_payload(raw_outbox, is_vault=is_vault), ensure_ascii=False, sort_keys=True)
                cur.execute(
                    "INSERT INTO orion.orion_streamhouse_outbox "
                    "(event_id, stream, event_type, subject_id, dedupe_key, scope_key, entity_key, "
                    "request_json, payload_sha256, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'pending') "
                    "ON CONFLICT (dedupe_key) DO NOTHING",
                    (
                        outbox_event_id,
                        "enterprise_search",
                        f"artifact.{source_kind}.indexed",
                        artifact_id,
                        dedupe_key,
                        f"tenant:{tenant_id}",
                        f"{provider_slug}:{source_kind}",
                        outbox_json,
                        sha256_hex(outbox_json.encode("utf-8")),
                    ),
                )
            conn.commit()
        return {"status": "upserted", "artifactId": artifact_id, "outboxEventId": outbox_event_id, "blobSha256": blob_sha256, "isVault": is_vault}
