#!/usr/bin/env python3
"""Wrapper for Drive audio transcription with Plaud -> Drive Audio pre-sync.

This file intentionally wraps the previous drive_audio_transcription_autopilot.py
implementation (kept by oss_write_file as a .bak backup) so the existing
systemd/Temporal schedule continues to run, while each tick first copies new
Plaud recordings into the Robinswood shared-drive Transcription/Audio folder.

Runtime design:
- Plaud sync is best-effort and fail-open: Plaud auth/network errors are written
  to a report but never block the existing Drive transcription autopilot.
- Plaud auth uses the official Plaud CLI token format at /home/craft/.plaud/tokens.json.
- Audio is uploaded only once per Plaud file ID, tracked in an idempotent manifest.
- Plaud source recordings are preserved by default after verified Drive upload.
  Trash requires RBW_PLAUD_DELETE_AFTER_UPLOAD=true; permanent deletion requires
  a second explicit opt-in. Deletion failures never block Drive transcription.
"""

from __future__ import annotations

import glob
import importlib.machinery
import importlib.util
import json
import mimetypes
import os
import re
import sys
import time
import fcntl
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

WRAPPER_MARKER = "RBW_PLAUD_DRIVE_AUDIO_SYNC_WRAPPER_V1"
THIS_FILE = Path(__file__).resolve()
OSS_ROOT = Path(os.environ.get("RBW_OSS_ROOT", "/srv/rbw-agents-oss"))
sys.path.insert(0, str(OSS_ROOT / "packages"))
from rbw_agent_runtime.systems_of_record import stable_envelope_digest

OPS_ROOT = Path(os.environ.get("RBW_OPS_ROOT", "/home/craft/.craft-agent/workspaces/my-workspace-2/campaigns/ops"))
PLA_ROOT = Path(os.environ.get("RBW_PLAUD_SYNC_STATE_DIR", str(OPS_ROOT / "plaud-drive-audio-sync")))
PLA_DOWNLOADS = PLA_ROOT / "downloads"
PLA_MANIFEST = PLA_ROOT / "manifest.json"
PLA_LOCK = PLA_ROOT / "worker.lock"
PLA_LAST_JSON = OPS_ROOT / "plaud-drive-audio-sync-last.json"
PLA_LAST_MD = OPS_ROOT / "plaud-drive-audio-sync-last.md"
PLA_ROOT.mkdir(parents=True, exist_ok=True)
PLA_DOWNLOADS.mkdir(parents=True, exist_ok=True)

PLAUD_API_BASE = os.environ.get("PLAUD_API_BASE", "https://platform.plaud.ai/developer/api").rstrip("/")
PLAUD_REFRESH_URL = os.environ.get("PLAUD_REFRESH_URL", "https://platform.plaud.ai/developer/api/oauth/third-party/access-token/refresh")
# Source preservation is the default. Moving a Plaud recording to trash is
# allowed only through the explicit runtime opt-in below; Drive upload success
# alone never constitutes deletion authorization.
PLAUD_DELETE_AFTER_UPLOAD = os.environ.get("RBW_PLAUD_DELETE_AFTER_UPLOAD", "0") in {"1", "true", "True", "yes", "YES"}
PLAUD_DELETE_MAX_ATTEMPTS = int(os.environ.get("RBW_PLAUD_DELETE_MAX_ATTEMPTS", "3"))
PLAUD_WEB_API_BASE = os.environ.get("PLAUD_WEB_API_BASE", "https://api-euc1.plaud.ai").rstrip("/")
PLAUD_WEB_TOKEN_FILE = Path(os.environ.get("PLAUD_WEB_TOKEN_FILE", "/srv/rbw-agents-oss/secrets/plaud-web-token.txt"))
PLAUD_PERMANENT_DELETE_AFTER_UPLOAD = os.environ.get("RBW_PLAUD_PERMANENT_DELETE_AFTER_UPLOAD", "0") in {"1", "true", "True", "yes", "YES"}
DEFAULT_PLAUD_TOKEN_PATHS = [
    os.environ.get("PLAUD_TOKEN_FILE"),
    "/srv/rbw-agents-oss/secrets/plaud-tokens.json",
    str(Path.home() / ".plaud/tokens.json"),
    "/home/craft/.plaud/tokens.json",
    "/root/.plaud/tokens.json",
]
AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus", ".wma", ".webm", ".mp4", ".mkv", ".mov"}
CONTENT_TYPE_EXT = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/flac": ".flac",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "application/octet-stream": ".m4a",
}


from lib.sovereign_audio_ingest import legacy_manifest_mirror_enabled, persist_audio_and_transcript

def _write_manifest_mirror(path: Path, payload: dict[str, object]) -> None:
    if legacy_manifest_mirror_enabled():
        write_json(path, payload)


def _record_sovereign_plaud(record: dict[str, object], local_audio: Path | None) -> dict[str, object]:
    return persist_audio_and_transcript(
        external_id=str(record.get("id") or ""),
        title=str(record.get("plaud_name") or record.get("drive_name") or "plaud-audio"),
        provider_slug="plaud",
        audio_path=local_audio,
        organization_hint="unknown",
        source_updated_at=str(record.get("created_at") or "") or None,
        is_client_related=True,
        metadata={"driveId": record.get("drive_id"), "driveUrl": record.get("drive_url"), "duration": record.get("duration")},
    )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def safe_name(text: str, limit: int = 160) -> str:
    text = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", str(text or "")).strip()
    text = re.sub(r"\s+", " ", text)
    return (text[:limit].rstrip() or "audio")


def short_dt(value: str | None) -> str:
    if not value:
        return datetime.now().strftime("%Y-%m-%d %Hh%M")
    try:
        normalized = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        return dt.strftime("%Y-%m-%d %Hh%M")
    except Exception:
        return safe_name(value, 16)


def original_candidates() -> list[Path]:
    patterns = ["/srv/rbw-agents-oss/scripts/drive_audio_transcription_autopilot.original.py", str(THIS_FILE) + ".bak", str(THIS_FILE) + ".bak-*", str(THIS_FILE.with_suffix(THIS_FILE.suffix + ".bak"))]
    out: list[Path] = []
    for pat in patterns:
        for p in glob.glob(pat):
            pp = Path(p)
            if pp.resolve() != THIS_FILE and pp.exists() and pp not in out:
                out.append(pp)
    return sorted(out, key=lambda p: p.stat().st_mtime, reverse=True)


def load_original_module():
    errors: list[str] = []
    for candidate in original_candidates():
        try:
            text = candidate.read_text(encoding="utf-8", errors="ignore")[:5000]
            if WRAPPER_MARKER in text:
                errors.append(f"{candidate}: skipped wrapper backup")
                continue
            loader = importlib.machinery.SourceFileLoader("rbw_original_drive_audio_transcription_autopilot", str(candidate))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            if spec is None:
                errors.append(f"{candidate}: no import spec")
                continue
            mod = importlib.util.module_from_spec(spec)
            sys.modules[loader.name] = mod
            loader.exec_module(mod)
            return mod, candidate
        except Exception as exc:
            errors.append(f"{candidate}: {type(exc).__name__}: {exc}")
    raise RuntimeError("Original drive_audio_transcription_autopilot backup not found/importable. " + "; ".join(errors))


class PlaudAuthRequired(RuntimeError):
    pass


class PlaudClient:
    def __init__(self) -> None:
        self.token_path = self._find_token_path()
        self._token: dict[str, Any] | None = None

    def _find_token_path(self) -> Path:
        for raw in DEFAULT_PLAUD_TOKEN_PATHS:
            if not raw:
                continue
            path = Path(raw).expanduser()
            if path.exists():
                return path
        return Path(os.environ.get("PLAUD_TOKEN_FILE") or "/home/craft/.plaud/tokens.json")

    def load_token(self) -> dict[str, Any]:
        if not self.token_path.exists():
            raise PlaudAuthRequired(f"Plaud token missing at {self.token_path}")
        token = read_json(self.token_path, {})
        if not token.get("access_token") and not token.get("refresh_token"):
            raise PlaudAuthRequired(f"Plaud token file has no access/refresh token: {self.token_path}")
        self._token = token
        return token

    def save_token(self, token: dict[str, Any]) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.token_path, token)
        try:
            os.chmod(self.token_path, 0o600)
        except Exception:
            pass
        self._token = token

    def access_token(self) -> str:
        token = self._token or self.load_token()
        expires_at = token.get("expires_at")
        # Plaud CLI stores expires_at as epoch milliseconds.
        if expires_at and isinstance(expires_at, (int, float)) and time.time() * 1000 > float(expires_at) - 60_000:
            token = self.refresh(token)
        access = token.get("access_token")
        if not access:
            raise PlaudAuthRequired("Plaud access token absent; run plaud login")
        return str(access)

    def refresh(self, token: dict[str, Any]) -> dict[str, Any]:
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise PlaudAuthRequired("Plaud refresh token absent; run plaud login")
        res = requests.post(
            PLAUD_REFRESH_URL,
            data={"refresh_token": refresh_token},
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            timeout=30,
        )
        if res.status_code in (401, 403):
            raise PlaudAuthRequired(f"Plaud refresh rejected ({res.status_code}); run plaud login")
        res.raise_for_status()
        data = res.json()
        updated = {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token") or refresh_token,
            "token_type": data.get("token_type") or "Bearer",
            "expires_at": int(time.time() * 1000 + int(data.get("expires_in") or 3600) * 1000),
        }
        self.save_token(updated)
        return updated

    def response(self, path: str, *, method: str = "GET", json_body: Any | None = None, retry: bool = True, timeout: int = 60) -> requests.Response:
        url = f"{PLAUD_API_BASE}{path}"
        headers = {"Authorization": f"Bearer {self.access_token()}", "Accept": "application/json"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        res = requests.request(method, url, headers=headers, json=json_body, timeout=timeout)
        if res.status_code == 401 and retry:
            self.refresh(self._token or self.load_token())
            return self.response(path, method=method, json_body=json_body, retry=False, timeout=timeout)
        if res.status_code in (401, 403):
            raise PlaudAuthRequired(f"Plaud API rejected token ({res.status_code}); run plaud login")
        return res

    def request(self, path: str, *, retry: bool = True) -> Any:
        res = self.response(path, retry=retry)
        res.raise_for_status()
        return res.json()

    def current_user(self) -> Any:
        return self.request("/open/third-party/users/current")

    def list_files(self, page: int, page_size: int) -> dict[str, Any]:
        return self.request(f"/open/third-party/files/?page={page}&page_size={page_size}")

    def get_file(self, file_id: str) -> dict[str, Any]:
        return self.request(f"/open/third-party/files/{file_id}")

    def web_bearer_token(self) -> str | None:
        token = os.environ.get("PLAUD_WEB_BEARER_TOKEN")
        if token:
            return token.removeprefix("Bearer ").strip()
        try:
            if PLAUD_WEB_TOKEN_FILE.exists():
                raw = PLAUD_WEB_TOKEN_FILE.read_text(encoding="utf-8").strip()
                if not raw:
                    return None
                try:
                    data = json.loads(raw)
                    raw = data.get("access_token") or data.get("token") or data.get("bearer") or raw
                except Exception:
                    pass
                return str(raw).removeprefix("Bearer ").strip()
        except Exception:
            return None
        return None

    def web_response(self, path: str, *, method: str = "GET", json_body: Any | None = None, retry: bool = True, timeout: int = 30) -> requests.Response | None:
        token = self.web_bearer_token()
        if not token:
            return None
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"}
        return requests.request(method, f"{PLAUD_WEB_API_BASE}{path}", headers=headers, json=json_body, timeout=timeout)

    def delete_file_after_upload(self, file_id: str) -> dict[str, Any]:
        """Explicitly opted-in Plaud deletion after verified Drive upload.

        This method is never called unless RBW_PLAUD_DELETE_AFTER_UPLOAD=true.
        The default preserves the source recording even after a verified Drive
        upload. Permanent deletion needs the separate permanent-delete opt-in.

        Preferred path: Plaud web/app API with a mutation-capable web token:
        POST /file/trash/ with [file_id]. Optional permanent deletion is gated
        behind RBW_PLAUD_PERMANENT_DELETE_AFTER_UPLOAD=1 and uses DELETE /file/.

        Fallback path: official Plaud third-party OAuth API candidates. The
        official CLI OAuth token currently lists/downloads files but refuses
        file mutation; unsupported responses are reported explicitly.
        """
        attempts: list[dict[str, Any]] = []
        web_token = self.web_bearer_token()
        if web_token:
            try:
                trash = self.web_response("/file/trash/", method="POST", json_body=[file_id], timeout=30)
                if trash is not None:
                    attempts.append({"api": "web", "method": "POST", "path": "/file/trash/", "status_code": trash.status_code, "body_preview": (trash.text or "")[:500]})
                    if 200 <= trash.status_code < 300:
                        if PLAUD_PERMANENT_DELETE_AFTER_UPLOAD:
                            perm = self.web_response("/file/", method="DELETE", json_body=[file_id], timeout=30)
                            attempts.append({"api": "web", "method": "DELETE", "path": "/file/", "status_code": None if perm is None else perm.status_code, "body_preview": "" if perm is None else (perm.text or "")[:500]})
                            if perm is not None and 200 <= perm.status_code < 300:
                                return {"status": "deleted", "mode": "permanent", "deleted_at": now_iso(), "method": "DELETE", "path": "/file/", "attempts": attempts}
                            return {"status": "trashed_permanent_failed", "mode": "trash", "deleted_at": now_iso(), "message": "Moved to Plaud trash, but permanent delete failed/refused.", "attempts": attempts}
                        return {"status": "deleted", "mode": "trash", "deleted_at": now_iso(), "method": "POST", "path": "/file/trash/", "attempts": attempts}
            except Exception as exc:
                attempts.append({"api": "web", "method": "POST", "path": "/file/trash/", "error": type(exc).__name__, "message": str(exc)[:500]})
        else:
            attempts.append({"api": "web", "status": "missing_token", "token_file": str(PLAUD_WEB_TOKEN_FILE)})

        candidates = [
            ("DELETE", f"/open/third-party/files/{file_id}", None),
            ("POST", f"/open/third-party/files/{file_id}/delete", None),
            ("POST", f"/open/third-party/files/{file_id}/trash", None),
            ("PATCH", f"/open/third-party/files/{file_id}", {"is_trash": True}),
        ]
        for method, path, body in candidates:
            try:
                res = self.response(path, method=method, json_body=body, timeout=30)
                body_text = (res.text or "")[:500]
                attempts.append({"method": method, "path": path.replace(file_id, "<file_id>"), "status_code": res.status_code, "body_preview": body_text})
                if res.status_code in (200, 202, 204):
                    payload = None
                    try:
                        payload = res.json() if body_text else None
                    except Exception:
                        payload = None
                    return {"status": "deleted", "deleted_at": now_iso(), "method": method, "path": path.replace(file_id, "<file_id>"), "response": payload}
            except PlaudAuthRequired:
                raise
            except Exception as exc:
                attempts.append({"method": method, "path": path.replace(file_id, "<file_id>"), "error": type(exc).__name__, "message": str(exc)[:500]})
        status_codes = {a.get("status_code") for a in attempts if a.get("status_code") is not None}
        if status_codes and status_codes.issubset({404, 405}):
            return {
                "status": "unsupported",
                "attempted_at": now_iso(),
                "message": "Plaud web token is missing/invalid or Plaud official third-party API refused file deletion/trash mutation for OAuth CLI tokens.",
                "attempts": attempts,
            }
        return {"status": "failed", "attempted_at": now_iso(), "attempts": attempts}


def acquire_plaud_lock():
    fh = PLA_LOCK.open("a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid(), "locked_at": now_iso()}, ensure_ascii=False) + "\n")
        fh.flush()
        return fh
    except BlockingIOError:
        fh.close()
        return None


def extension_from_response(resp: requests.Response, fallback_name: str) -> str:
    suffix = Path(fallback_name or "").suffix.lower()
    if suffix in AUDIO_EXTENSIONS:
        return suffix
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype in CONTENT_TYPE_EXT:
        return CONTENT_TYPE_EXT[ctype]
    guessed = mimetypes.guess_extension(ctype or "")
    if guessed and guessed.lower() in AUDIO_EXTENSIONS:
        return guessed.lower()
    parsed_suffix = Path(urlparse(resp.url).path).suffix.lower()
    if parsed_suffix in AUDIO_EXTENSIONS:
        return parsed_suffix
    return ".m4a"


def download_presigned(url: str, dest_base: Path, fallback_name: str) -> Path:
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            with requests.get(url, stream=True, timeout=600) as resp:
                resp.raise_for_status()
                ext = extension_from_response(resp, fallback_name)
                dest = dest_base.with_suffix(ext)
                tmp = dest.with_suffix(dest.suffix + ".tmp")
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_content(1024 * 1024):
                        if chunk:
                            fh.write(chunk)
                os.replace(tmp, dest)
                return dest
        except Exception as exc:
            last_error = exc
            time.sleep(min(2 ** attempt, 12))
    raise RuntimeError(f"Plaud audio download failed: {last_error}")


def drive_audio_filename(file: dict[str, Any], details: dict[str, Any], ext: str) -> str:
    created = short_dt(details.get("start_at") or details.get("created_at") or file.get("created_at"))
    name = safe_name(details.get("name") or file.get("name") or "Plaud Recording", 90)
    fid = safe_name(details.get("id") or file.get("id") or "unknown", 48)
    return safe_name(f"Plaud - {created} - {name} - {fid[:12]}{ext}", 180)


def list_recent_plaud_files(client: PlaudClient, pages: int, page_size: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for page in range(1, pages + 1):
        payload = client.list_files(page, page_size)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not rows:
            break
        out.extend(rows)
        if len(rows) < page_size:
            break
    return out


def apply_noop_sor_materiality(report: dict[str, Any]) -> bool:
    no_business_record = bool(
        report.get("status") == "ok"
        and not (report.get("processed") or [])
        and not (report.get("errors") or [])
        and not (report.get("delete_results") or [])
        and report.get("delete_after_upload_enabled") is False
    )
    if not no_business_record:
        return False
    source_digest = stable_envelope_digest(report)
    report["systemsOfRecord"] = {
        "materiality": {
            "businessActivityRequired": False,
            "sourceDigest": source_digest,
            "reviewDecision": "not_required_current_snapshot",
            "reviewedBy": "plaud-drive-audio-sync-deterministic-noop-v1",
            "reviewedAt": report.get("generated_at") or now_iso(),
            "reason": "Exact Plaud sync snapshot has zero uploads, errors, or deletion attempts while source preservation is enabled.",
        }
    }
    return True


def write_plaud_report(report: dict[str, Any]) -> None:
    apply_noop_sor_materiality(report)
    write_json(PLA_LAST_JSON, report)
    lines = [
        "# Plaud → Drive Audio sync",
        "",
        f"- Generated: `{report.get('generated_at')}`",
        f"- Status: **{report.get('status')}**",
        f"- Processed: **{len(report.get('processed') or [])}**",
        f"- Skipped: **{len(report.get('skipped') or [])}**",
        f"- Errors: **{len(report.get('errors') or [])}**",
        "",
    ]
    if report.get("auth_command"):
        lines += ["## Auth required", "", "Run once on the OSS server as the `craft` user, then authenticate with Apple in the browser:", "", "```bash", report["auth_command"], "```", ""]
    if report.get("processed"):
        lines += ["## Uploaded recordings", ""]
        for item in report["processed"][:20]:
            delete_info = item.get("plaud_delete") or {}
            delete_status = delete_info.get("status") or "not_attempted"
            lines.append(f"- {item.get('plaud_name')} → {item.get('drive_name')} ({item.get('drive_url') or item.get('drive_id')}) — Plaud delete: `{delete_status}`")
        lines.append("")
    if report.get("delete_results"):
        lines += ["## Plaud deletion results", ""]
        for item in report["delete_results"][:20]:
            lines.append(f"- `{item.get('id')}` {item.get('name')}: **{(item.get('result') or {}).get('status')}**")
        lines.append("")
    if report.get("errors"):
        lines += ["## Errors", ""]
        for err in report["errors"][:20]:
            lines.append(f"- `{err.get('code')}` {err.get('message')}")
        lines.append("")
    PLA_LAST_MD.write_text("\n".join(lines), encoding="utf-8")


def sync_plaud_to_drive(original: Any) -> dict[str, Any]:
    if os.environ.get("RBW_PLAUD_SYNC_ENABLED", "1") in {"0", "false", "False", "no"}:
        report = {"generated_at": now_iso(), "status": "disabled", "processed": [], "skipped": [], "errors": []}
        write_plaud_report(report)
        return report

    lock_fh = acquire_plaud_lock()
    if lock_fh is None:
        report = {"generated_at": now_iso(), "status": "skipped_already_running", "processed": [], "skipped": [], "errors": []}
        write_plaud_report(report)
        return report

    try:
        manifest = read_json(PLA_MANIFEST, {"processed": {}, "seen": {}})
        manifest.setdefault("processed", {})
        manifest.setdefault("seen", {})
        limit = int(os.environ.get("RBW_PLAUD_SYNC_LIMIT", "10"))
        pages = int(os.environ.get("RBW_PLAUD_SYNC_PAGES", "5"))
        page_size = int(os.environ.get("RBW_PLAUD_SYNC_PAGE_SIZE", "100"))
        page_size = max(10, min(page_size, 100))
        source_folder_id = os.environ.get("RBW_PLAUD_SYNC_DRIVE_AUDIO_FOLDER_ID") or getattr(original, "DEFAULT_SOURCE_FOLDER_ID")
        client = PlaudClient()
        drive = original.Drive()
        user = None
        try:
            user = client.current_user()
        except Exception:
            # Listing will surface a precise auth/network error; user info is diagnostic only.
            user = None
        files = list_recent_plaud_files(client, pages, page_size)
        processed: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        delete_results: list[dict[str, Any]] = []

        for file in files:
            if len(processed) >= limit:
                break
            file_id = str(file.get("id") or "")
            if not file_id:
                skipped.append({"reason": "missing_file_id", "file": file})
                continue
            if file_id in manifest["processed"]:
                prior = manifest["processed"].get(file_id) or {}
                prior_delete = prior.get("plaud_delete") or {}
                prior_attempts = int(prior.get("plaud_delete_attempts") or 0)
                if (
                    PLAUD_DELETE_AFTER_UPLOAD
                    and prior.get("delete_after_upload_enabled")
                    and prior_delete.get("status") not in {"deleted", "unsupported"}
                    and prior_attempts < PLAUD_DELETE_MAX_ATTEMPTS
                ):
                    delete_result = client.delete_file_after_upload(file_id)
                    prior["plaud_delete"] = delete_result
                    prior["plaud_delete_attempts"] = prior_attempts + 1
                    prior["plaud_delete_last_attempt_at"] = now_iso()
                    manifest["processed"][file_id] = prior
                    delete_results.append({"id": file_id, "name": prior.get("plaud_name"), "result": delete_result, "retry": True})
                    _write_manifest_mirror(PLA_MANIFEST, manifest)
                    skipped.append({"id": file_id, "reason": "already_processed_delete_retry", "plaud_delete": delete_result})
                    if delete_result.get("status") not in {"deleted"}:
                        errors.append({"id": file_id, "name": prior.get("plaud_name"), "code": "PlaudDeleteAfterUploadNotCompleted", "message": delete_result.get("message") or delete_result.get("status")})
                else:
                    skipped.append({"id": file_id, "reason": "already_processed"})
                continue
            try:
                details = client.get_file(file_id)
                url = details.get("presigned_url")
                manifest["seen"][file_id] = {
                    "last_seen_at": now_iso(),
                    "name": details.get("name") or file.get("name"),
                    "created_at": details.get("created_at") or file.get("created_at"),
                    "audio_available": bool(url),
                }
                if not url:
                    skipped.append({"id": file_id, "name": details.get("name") or file.get("name"), "reason": "audio_not_available"})
                    continue
                base = PLA_DOWNLOADS / safe_name(f"{short_dt(details.get('created_at') or file.get('created_at'))}-{file_id}", 120)
                local_audio = download_presigned(url, base, details.get("name") or file.get("name") or "plaud.m4a")
                drive_name = drive_audio_filename(file, details, local_audio.suffix.lower())
                existing = drive.find_child(source_folder_id, drive_name)
                if existing:
                    upload = existing
                    upload["alreadyExisted"] = True
                else:
                    upload = drive.upload(local_audio, source_folder_id, name=drive_name)
                    upload["alreadyExisted"] = False
                record = {
                    "id": file_id,
                    "processed_at": now_iso(),
                    "plaud_name": details.get("name") or file.get("name"),
                    "created_at": details.get("created_at") or file.get("created_at"),
                    "start_at": details.get("start_at"),
                    "duration": details.get("duration") or file.get("duration"),
                    "serial_number": details.get("serial_number") or file.get("serial_number"),
                    "drive_id": upload.get("id"),
                    "drive_name": upload.get("name") or drive_name,
                    "drive_url": upload.get("webViewLink"),
                    "drive_audio_folder_id": source_folder_id,
                    "already_existed": bool(upload.get("alreadyExisted")),
                    "local_size": local_audio.stat().st_size if local_audio.exists() else None,
                    "delete_after_upload_enabled": bool(PLAUD_DELETE_AFTER_UPLOAD),
                }
                if PLAUD_DELETE_AFTER_UPLOAD and record.get("drive_id"):
                    delete_result = client.delete_file_after_upload(file_id)
                    record["plaud_delete"] = delete_result
                    record["plaud_delete_attempts"] = 1
                    record["plaud_delete_last_attempt_at"] = now_iso()
                    delete_results.append({"id": file_id, "name": record.get("plaud_name"), "result": delete_result, "retry": False})
                    if delete_result.get("status") not in {"deleted"}:
                        errors.append({"id": file_id, "name": record.get("plaud_name"), "code": "PlaudDeleteAfterUploadNotCompleted", "message": delete_result.get("message") or delete_result.get("status")})
                elif not PLAUD_DELETE_AFTER_UPLOAD:
                    record["plaud_delete"] = {"status": "disabled"}
                record["sovereign_ingest"] = _record_sovereign_plaud(record, local_audio)
                manifest["processed"][file_id] = record
                processed.append(record)
                _write_manifest_mirror(PLA_MANIFEST, manifest)
            except Exception as exc:
                errors.append({"id": file_id, "name": file.get("name"), "code": type(exc).__name__, "message": str(exc)[:1000]})

        status = "ok" if not errors else ("partial" if processed else "error")
        report = {
            "generated_at": now_iso(),
            "status": status,
            "plaud_user": user,
            "drive_audio_folder_id": source_folder_id,
            "scanned": len(files),
            "processed": processed,
            "skipped": skipped[:100],
            "delete_after_upload_enabled": bool(PLAUD_DELETE_AFTER_UPLOAD),
            "delete_results": delete_results,
            "errors": errors,
            "manifest_path": str(PLA_MANIFEST),
            "token_path": str(client.token_path),
        }
        _write_manifest_mirror(PLA_MANIFEST, manifest)
        write_plaud_report(report)
        return report
    except PlaudAuthRequired as exc:
        report = {
            "generated_at": now_iso(),
            "status": "needs_auth",
            "processed": [],
            "skipped": [],
            "errors": [{"code": "PlaudAuthRequired", "message": str(exc)}],
            "auth_command": "sudo -u craft -H npx -y @plaud-ai/cli@latest login",
            "auth_note": "If authenticating from a local browser, forward localhost:8199 to the OSS server before opening the Plaud OAuth URL.",
        }
        write_plaud_report(report)
        return report
    except Exception as exc:
        report = {
            "generated_at": now_iso(),
            "status": "error",
            "processed": [],
            "skipped": [],
            "errors": [{"code": type(exc).__name__, "message": str(exc)[:1200]}],
        }
        write_plaud_report(report)
        return report
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()
        except Exception:
            pass


def main() -> None:
    original, backup_path = load_original_module()
    # Longest/specific customer routing must win before the generic CERFrance
    # network mapping. Keep the verified GIE PNS Sellsy client as the target for
    # CERFrance PNS / PNS transcription opportunities.
    original.ORG_HINTS = {"cerfrance pns": "GIE PNS", **dict(getattr(original, "ORG_HINTS", {}))}
    original.ORG_HINTS["pns"] = "GIE PNS"
    _orig_write_json = getattr(original, "write_json", None)
    _orig_manifest = getattr(original, "MANIFEST", None)
    if callable(_orig_write_json) and _orig_manifest is not None:
        def _guarded_write_json(path: Path, payload: object) -> None:
            if Path(path) == Path(_orig_manifest) and not legacy_manifest_mirror_enabled():
                return
            _orig_write_json(path, payload)
        original.write_json = _guarded_write_json
    try:
        sync_plaud_to_drive(original)
    except Exception as exc:
        # Absolute fail-open guard: never break the pre-existing transcription
        # worker because Plaud sync had an unexpected bug.
        write_plaud_report({
            "generated_at": now_iso(),
            "status": "error_fail_open",
            "processed": [],
            "skipped": [],
            "errors": [{"code": type(exc).__name__, "message": str(exc)[:1200]}],
            "backup_path": str(backup_path),
        })
    original.main()


if __name__ == "__main__":
    main()
