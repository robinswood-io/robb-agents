"""Adaptateurs souverains PG19 (``orion.campaign_state_touches``) et lecture email Orion.

Zéro ``sqlite3``, zéro ``Any``, zéro ``# type: ignore``.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Protocol

from lib.rbw_pg_state_store import (
    InMemoryPgStateStore,
    PgStateStoreProtocol,
    open_state_store,
)
from lib.rbw_sovereign_crypto import JsonDict, normalize_iso, now_iso
from lib.rbw_sovereign_data_client import RbwSovereignDataClient

__all__ = [
    "CampaignStateStore",
    "EmailReadClientProtocol",
    "artifact_to_gmail_message",
    "email_sha256",
    "find_gmail_artifact_by_id",
    "list_gmail_artifacts_since",
    "open_campaign_store",
    "search_gmail_artifacts",
]


class EmailReadClientProtocol(Protocol):
    def list_email_artifacts(
        self,
        provider_slug: str | None = None,
        since_iso: str | None = None,
        limit: int = 100,
    ) -> list[JsonDict]: ...

    def search_artifacts(
        self,
        query: str,
        source_kinds: list[str] | tuple[str, ...] | None = None,
        limit: int = 50,
        include_cold_archive: bool = False,
    ) -> JsonDict: ...


def email_sha256(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def _parse_metadata(raw: object) -> JsonDict:
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return {str(k): v for k, v in parsed.items()}
    return {}


def _internal_date_ms(artifact: Mapping[str, object], meta: Mapping[str, object]) -> str:
    raw_ms = meta.get("internalDate") or meta.get("internal_date") or artifact.get("internalDate")
    if isinstance(raw_ms, (int, float)):
        return str(int(raw_ms))
    if isinstance(raw_ms, str) and raw_ms.isdigit():
        return raw_ms
    ts_raw = artifact.get("source_updated_at") or artifact.get("sourceUpdatedAt") or meta.get("sentAt")
    if isinstance(ts_raw, str) and ts_raw.strip():
        try:
            dt = datetime.fromisoformat(normalize_iso(ts_raw))
            return str(int(dt.astimezone(UTC).timestamp() * 1000))
        except ValueError:
            pass
    return str(int(datetime.now(UTC).timestamp() * 1000))


def _headers_from_meta(artifact: Mapping[str, object], meta: Mapping[str, object]) -> list[dict[str, str]]:
    existing = meta.get("headers")
    if isinstance(existing, list):
        out: list[dict[str, str]] = []
        for item in existing:
            if isinstance(item, dict) and "name" in item and "value" in item:
                out.append({"name": str(item["name"]), "value": str(item["value"])})
        if out:
            return out
    headers: list[dict[str, str]] = []
    mapping_pairs = (
        ("From", meta.get("from") or meta.get("sender") or artifact.get("owner_actor_email") or artifact.get("ownerActorEmail")),
        ("To", meta.get("to") or meta.get("recipient")),
        ("Cc", meta.get("cc")),
        ("Bcc", meta.get("bcc")),
        ("Subject", meta.get("subject") or artifact.get("title")),
        ("Message-ID", meta.get("messageId") or meta.get("message_id") or meta.get("rfc822MessageId")),
        ("X-RBW-Operation", meta.get("operation") or meta.get("xRbwOperation")),
        ("X-RBW-Campaign", meta.get("campaign") or meta.get("xRbwCampaign")),
        ("Reply-To", meta.get("replyTo") or meta.get("reply_to")),
        ("X-RBW-Sender-Strategy", meta.get("senderStrategy") or meta.get("xRbwSenderStrategy")),
        ("Auto-Submitted", meta.get("autoSubmitted") or meta.get("auto_submitted")),
    )
    for name, val in mapping_pairs:
        if isinstance(val, str) and val.strip():
            headers.append({"name": name, "value": val.strip()})
        elif isinstance(val, list) and val:
            headers.append({"name": name, "value": ", ".join(str(x) for x in val if str(x).strip())})
    return headers


def artifact_to_gmail_message(artifact: Mapping[str, object]) -> JsonDict:
    """Convertit un artefact email souverain PG19/Orion en enveloppe Gmail compatible."""
    meta = _parse_metadata(artifact.get("metadata_json") if "metadata_json" in artifact else artifact.get("metadata"))
    ext_id = str(artifact.get("external_id") or artifact.get("externalId") or artifact.get("id") or "")
    thread_id = str(artifact.get("parent_external_id") or artifact.get("parentExternalId") or meta.get("threadId") or ext_id)
    raw_labels = meta.get("labelIds") or meta.get("labels")
    labels = [str(x) for x in raw_labels if str(x).strip()] if isinstance(raw_labels, list) else []
    direction = str(meta.get("direction") or meta.get("folder") or "").lower()
    if not labels and direction in {"sent", "outbound", "envoyes", "envoyés"}:
        labels = ["SENT"]
    body_text = str(artifact.get("full_text") or artifact.get("fullText") or artifact.get("snippet") or "")
    encoded_body = base64.urlsafe_b64encode(body_text.encode("utf-8")).decode("ascii")
    return {
        "id": ext_id,
        "threadId": thread_id,
        "labelIds": labels,
        "internalDate": _internal_date_ms(artifact, meta),
        "snippet": str(artifact.get("snippet") or body_text[:200]),
        "payload": {
            "mimeType": "text/plain",
            "headers": _headers_from_meta(artifact, meta),
            "body": {"data": encoded_body},
        },
        "_sovereignSource": True,
    }


def list_gmail_artifacts_since(
    client: EmailReadClientProtocol,
    *,
    since_iso: str | None = None,
    limit: int = 500,
) -> list[JsonDict]:
    artifacts = client.list_email_artifacts(provider_slug="gmail", since_iso=since_iso, limit=limit)
    return [artifact_to_gmail_message(row) for row in artifacts]


def search_gmail_artifacts(
    client: EmailReadClientProtocol,
    query: str,
    *,
    limit: int = 50,
) -> list[JsonDict]:
    res = client.search_artifacts(query, source_kinds=["gmail", "m365_mail"], limit=limit)
    raw_hits = res.get("hits") if isinstance(res.get("hits"), list) else res.get("results")
    if not isinstance(raw_hits, list):
        return []
    return [artifact_to_gmail_message(hit) for hit in raw_hits if isinstance(hit, dict)]


def find_gmail_artifact_by_id(client: EmailReadClientProtocol, message_id: str) -> JsonDict | None:
    hits = search_gmail_artifacts(client, message_id, limit=10)
    for msg in hits:
        if msg.get("id") == message_id:
            return msg
    return None


class CampaignStateStore:
    """Façade typée au-dessus de ``orion.campaign_state_touches``."""

    def __init__(self, backend: PgStateStoreProtocol, *, campaign: str, namespace: str) -> None:
        self._backend = backend
        self.campaign = campaign
        self.namespace = namespace

    @property
    def backend(self) -> PgStateStoreProtocol:
        return self._backend

    def close(self) -> None:
        self._backend.close()

    def _rec_id(self, kind: str, key: str) -> str:
        return f"{self.namespace}:{kind}:{key}"

    def put_item(
        self,
        kind: str,
        key: str,
        data: Mapping[str, object],
        *,
        state: str = "active",
        campaign: str | None = None,
        recipient_email: str | None = None,
        updated_at: str | None = None,
    ) -> None:
        payload: JsonDict = {"kind": kind, **dict(data)}
        self._backend.upsert_campaign_record(
            record_id=self._rec_id(kind, key),
            campaign=campaign or self.campaign,
            state=state,
            payload=payload,
            recipient_email=recipient_email,
            updated_at=updated_at or now_iso(),
        )

    def put_item_if_absent(
        self,
        kind: str,
        key: str,
        data: Mapping[str, object],
        *,
        state: str = "active",
        campaign: str | None = None,
        recipient_email: str | None = None,
    ) -> bool:
        if self._backend.get_campaign_record(self._rec_id(kind, key)) is not None:
            return False
        self.put_item(kind, key, data, state=state, campaign=campaign, recipient_email=recipient_email)
        return True

    def get_item(self, kind: str, key: str) -> JsonDict | None:
        row = self._backend.get_campaign_record(self._rec_id(kind, key))
        if row is None:
            return None
        payload = row.get("payload_json")
        return {str(k): v for k, v in payload.items()} if isinstance(payload, dict) else None

    def list_items(self, kind: str, *, campaign: str | None = None, state: str | None = None) -> list[JsonDict]:
        rows = self._backend.list_campaign_records(campaign=campaign, record_kind=kind, state=state)
        prefix = f"{self.namespace}:{kind}:"
        out: list[JsonDict] = []
        for row in rows:
            if not str(row.get("id", "")).startswith(prefix):
                continue
            payload = row.get("payload_json")
            if isinstance(payload, dict):
                out.append({str(k): v for k, v in payload.items()})
        return out

    def delete_item(self, kind: str, key: str) -> bool:
        return self._backend.delete_campaign_record(self._rec_id(kind, key))

    def get_metadata(self, key: str) -> str | None:
        item = self.get_item("metadata", key)
        if item is None:
            return None
        val = item.get("value")
        return str(val) if val is not None else None

    def set_metadata(self, key: str, value: str) -> None:
        self.put_item("metadata", key, {"key": key, "value": value}, state="active")

    def enqueue_event(
        self,
        *,
        event_type: str,
        subject_id: str,
        dedupe_key: str,
        entity_key: str,
        sanitized_payload: Mapping[str, object],
    ) -> JsonDict:
        return self._backend.enqueue_streamhouse_event(
            stream="campaign_state",
            event_type=event_type,
            subject_id=subject_id,
            dedupe_key=dedupe_key,
            scope_key=f"campaign:{self.campaign}",
            entity_key=entity_key,
            sanitized_payload=sanitized_payload,
        )


def open_campaign_store(
    *,
    campaign: str,
    namespace: str,
    store: PgStateStoreProtocol | CampaignStateStore | None = None,
    allow_memory_mode: bool = True,
) -> CampaignStateStore:
    if isinstance(store, CampaignStateStore):
        return store
    if store is not None:
        return CampaignStateStore(store, campaign=campaign, namespace=namespace)
    backend = open_state_store(allow_memory_mode=allow_memory_mode)
    return CampaignStateStore(backend, campaign=campaign, namespace=namespace)


def default_sovereign_client(client: EmailReadClientProtocol | None = None) -> EmailReadClientProtocol:
    return client if client is not None else RbwSovereignDataClient()


def memory_campaign_store(campaign: str, namespace: str) -> CampaignStateStore:
    return CampaignStateStore(InMemoryPgStateStore(), campaign=campaign, namespace=namespace)
