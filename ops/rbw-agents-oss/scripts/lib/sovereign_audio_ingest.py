"""Ingestion souveraine des audios et transcriptions (SeaweedFS S3 + PG19 + Outbox DuckLake).

Permet de découpler ``drive_audio_transcription_autopilot*.py`` de ``manifest.json`` :
- ``manifest.json`` devient un miroir optionnel uniquement si ``RBW_LEGACY_MANIFEST_MIRROR=1``.
- Les audios clients non-OCRisables sont archivés dans ``rbw-files-raw`` via SigV4.
- Les transcriptions structurées sont upsertées dans ``search.enterprise_artifacts``
  (``source_kind='plaud'``) et émises dans ``orion.orion_streamhouse_outbox`` -> DuckLake
  ``plaud_transcripts``.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import urllib.error
import urllib.request
from pathlib import Path

from lib.rbw_sovereign_data_client import (
    JsonDict,
    RbwSovereignDataClient,
    SovereignDataError,
)

DEFAULT_ASR_WORKER_URL = "http://127.0.0.1:9519"


def legacy_manifest_mirror_enabled() -> bool:
    return os.environ.get("RBW_LEGACY_MANIFEST_MIRROR", "0").strip().lower() in {"1", "true", "yes"}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65_536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def transcribe_via_orion_asr_worker(
    audio_path: Path,
    *,
    language: str = "fr",
    endpoint: str | None = None,
    timeout_seconds: float = 300.0,
) -> JsonDict | None:
    """Appelle ``orion-asr-worker`` (``:9519/transcribe``) si disponible."""
    base_url = (endpoint or os.environ.get("ORION_ASR_WORKER_URL") or DEFAULT_ASR_WORKER_URL).rstrip("/")
    token = os.environ.get("ORION_ASR_WORKER_TOKEN", "").strip()
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["X-Orion-Asr-Token"] = token
    payload = json.dumps({
        "audioPath": str(audio_path),
        "language": language,
    }).encode("utf-8")
    req = urllib.request.Request(f"{base_url}/transcribe", data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            raw = resp.read().decode("utf-8")
            parsed: object = json.loads(raw) if raw else {}
            if isinstance(parsed, dict) and parsed.get("ok") is True:
                return {str(k): v for k, v in parsed.items()}
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None
    return None


def persist_audio_and_transcript(
    *,
    external_id: str,
    title: str,
    provider_slug: str = "plaud",
    audio_path: Path | None = None,
    transcript_text: str = "",
    summary_text: str = "",
    organization_hint: str = "unknown",
    source_updated_at: str | None = None,
    is_client_related: bool = True,
    is_probative_worm: bool = False,
    metadata: dict[str, object] | None = None,
    client: RbwSovereignDataClient | None = None,
) -> JsonDict:
    """Persiste audio client non-OCRisable + transcription structurée dans le Streamhouse."""
    sovereign = client or RbwSovereignDataClient()
    receipt: JsonDict = {
        "status": "skipped",
        "externalId": external_id,
        "providerSlug": provider_slug,
        "s3Bucket": None,
        "s3Key": None,
        "blobSha256": None,
        "artifactId": None,
        "outboxEventId": None,
        "legacyManifestMirror": legacy_manifest_mirror_enabled(),
        "errors": [],
    }
    errors: list[str] = []

    blob_meta: dict[str, object] | None = None
    target_bucket = sovereign.should_persist_binary_s3(
        is_client_related=is_client_related,
        extracted_text_len=0,
        is_probative_worm=is_probative_worm,
    )
    if target_bucket and audio_path is not None and audio_path.exists():
        try:
            raw_bytes = audio_path.read_bytes()
            sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
            suffix = audio_path.suffix.lower() or ".bin"
            s3_key = f"audio/{provider_slug}/{sha256_hex[:2]}/{sha256_hex}{suffix}"
            mime_type = mimetypes.guess_type(audio_path.name)[0] or "audio/mp4"
            put_res = sovereign.put_s3_object(
                target_bucket,
                s3_key,
                raw_bytes,
                content_type=mime_type,
                metadata={
                    "provider": provider_slug,
                    "external-id": external_id[:120],
                    "org-hint": organization_hint[:80],
                },
            )
            receipt["s3Bucket"] = put_res.get("s3Bucket")
            receipt["s3Key"] = put_res.get("s3Key")
            receipt["blobSha256"] = put_res.get("sha256")
            blob_meta = put_res
        except SovereignDataError as exc:
            errors.append(f"s3:{exc.code}:{exc.detail[:180]}")
        except OSError as exc:
            errors.append(f"s3_io:{exc}")
    elif audio_path is not None and audio_path.exists():
        receipt["blobSha256"] = _sha256_file(audio_path)

    merged_meta: dict[str, object] = dict(metadata or {})
    merged_meta["organizationHint"] = organization_hint
    merged_meta["isClientRelated"] = is_client_related
    merged_meta["audioFileName"] = audio_path.name if audio_path is not None else None
    merged_meta["hasAudioBlob"] = blob_meta is not None
    if summary_text:
        merged_meta["summaryLength"] = len(summary_text)

    artifact_payload: dict[str, object] = {
        "source_kind": "plaud",
        "provider_slug": provider_slug,
        "external_id": external_id,
        "title": title,
        "snippet": (summary_text or transcript_text)[:2000],
        "full_text": transcript_text if transcript_text else None,
        "blob_sha256": receipt.get("blobSha256") if blob_meta is not None else None,
        "blob": blob_meta,
        "acl_visibility": "tenant_scoped",
        "source_updated_at": source_updated_at,
        "metadata_json": merged_meta,
    }
    try:
        upsert_res = sovereign.upsert_artifact_and_outbox(artifact_payload, emit_outbox=True)
        receipt["artifactId"] = upsert_res.get("artifactId")
        receipt["outboxEventId"] = upsert_res.get("outboxEventId")
        receipt["status"] = "persisted" if not errors else "partial"
    except SovereignDataError as exc:
        errors.append(f"pg:{exc.code}:{exc.detail[:180]}")
        receipt["status"] = "s3_only" if blob_meta is not None else "deferred_unavailable"

    receipt["errors"] = errors
    return receipt
