#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "requests",
#   "faster-whisper>=1.1.1",
#   "rich",
# ]
# ///
"""OSS/Robinswood Drive audio transcription autopilot.

Polls a Google Drive drop folder, downloads new audio files, transcribes them
on OSS server infrastructure with a Linux-compatible Whisper backend
(faster-whisper/CTranslate2 by default), then stores the raw transcription and a
detailed meeting report in the Robinswood shared Drive and, when the destination
is unambiguous, creates a Sellsy opportunity note.

Architecture note: this is an OSS/server workflow. It must not silently fall
back to Thibault's desktop Mac. Apple MLX is not available on the current Linux
x86_64 OSS host, so option 2 uses faster-whisper server-side instead.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import mimetypes
import os
import platform
import re
import sys
import time
import fcntl
import hashlib
import math
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

from lib.sovereign_audio_ingest import legacy_manifest_mirror_enabled, persist_audio_and_transcript


def _write_manifest_mirror(path: Path, payload: dict[str, object]) -> None:
    if legacy_manifest_mirror_enabled():
        write_json(path, payload)

AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus", ".wma", ".webm", ".mp4", ".mkv", ".mov"}
_default_state_dir = Path.home() / ".craft-agent/workspaces/my-workspace-2/campaigns/ops/transcription-drive-audio"
# On the OSS Linux host Temporal may run as ubuntu/root, but business state is
# canonically under /home/craft. Keep local macOS state under Thibault's home.
if platform.system() != "Darwin":
    _default_state_dir = Path("/home/craft/.craft-agent/workspaces/my-workspace-2/campaigns/ops/transcription-drive-audio")
ROOT = Path(os.environ.get("RBW_TRANSCRIPTION_STATE_DIR", str(_default_state_dir))).expanduser()
ROOT.mkdir(parents=True, exist_ok=True)
DOWNLOADS = ROOT / "downloads"
ARTIFACTS = ROOT / "artifacts"
DOWNLOADS.mkdir(parents=True, exist_ok=True)
ARTIFACTS.mkdir(parents=True, exist_ok=True)
MANIFEST = ROOT / "manifest.json"
VOICE_PROFILES = ROOT / "speaker_voice_profiles.json"
LAST_JSON = ROOT / "drive-audio-transcription-last.json"
LAST_MD = ROOT / "drive-audio-transcription-last.md"
PROGRESS_JSON = ROOT / "drive-audio-transcription-progress.json"
OPTION_A_REGRESSION_LAST = ROOT / "option-a-voice-regression-last.json"
WORK_UNMATCHED_JSON = ROOT / "work-unmatched-classification-last.json"
WORK_UNMATCHED_MD = ROOT / "work-unmatched-classification-last.md"
LOCK_PATH = ROOT / "worker.lock"

# Drive targets:
# - source: Robinswood shared-drive root / Transcription / Audio
# - output: Robinswood shared-drive root / Transcription / Synthèse
DEFAULT_SOURCE_FOLDER_ID = os.environ.get("RBW_TRANSCRIPTION_SOURCE_FOLDER_ID", "1sQaLdY_fqw15fLlNMisu1rpy8bqQboJK")
DEFAULT_OUTPUT_PARENT_ID = os.environ.get("RBW_TRANSCRIPTION_OUTPUT_PARENT_ID", "1IEVSYkyOvpML1oUuPivQLFD0cjnAJte-")
DEFAULT_SHARED_DRIVE_ID = os.environ.get("RBW_TRANSCRIPTION_SHARED_DRIVE_ID", "0ANLi-pYxCEKOUk9PVA")

ORG_HINTS = {
    "atria": "Atria", "cerfrance": "CERFRANCE", "braches": "Mairie de Braches", "bioflex": "BioFlex",
    "jlm": "JLM", "saxium": "Saxium", "cjd": "CJD", "pns": "PNS", "youcom": "YOUCOM", "robinswood": "Robinswood",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, payload: Any) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def acquire_lock():
    """Prevent overlapping launchd/Temporal runs during long transcriptions."""
    fh = LOCK_PATH.open("a+")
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


def safe_name(text: str, limit: int = 130) -> str:
    text = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", text).strip()
    text = re.sub(r"\s+", " ", text)
    return (text[:limit].rstrip() or "audio")


def slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", text).strip("-_")[:140] or "audio"


def title_from_name(name: str) -> str:
    stem = Path(name).stem
    stem = re.sub(r"\d{4}[-_]\d{2}[-_]\d{2}([_ -]\d{2}[_ -]\d{2}([_ -]\d{2})?)?", "", stem)
    stem = stem.replace("_", " ").replace("-", " ")
    return safe_name(re.sub(r"\s+", " ", stem).strip().title() or "Réunion Audio", 90)


def infer_org(*chunks: str) -> str:
    hay = " ".join(chunks).lower()
    for k, v in ORG_HINTS.items():
        if k in hay:
            return v
    return "unknown"


def google_paths() -> tuple[Path, Path]:
    candidates = [
        (Path.home() / "Library/Application Support/google-mcp/credentials.json", Path.home() / "Library/Application Support/google-mcp/tokens.json"),
        (Path.home() / ".craft-agent/xdg-config/google-mcp/credentials.json", Path.home() / ".craft-agent/xdg-data/google-mcp/tokens.json"),
        (Path("/home/craft/.craft-agent/xdg-config/google-mcp/credentials.json"), Path("/home/craft/.craft-agent/xdg-data/google-mcp/tokens.json")),
    ]
    for c, t in candidates:
        if c.exists() and t.exists():
            return c, t
    raise RuntimeError("Google MCP credentials/tokens introuvables")


class Drive:
    def __init__(self) -> None:
        self.creds_path, self.tokens_path = google_paths()
        self._access: str | None = None

    def access(self) -> str:
        if self._access:
            return self._access
        c = read_json(self.creds_path, {})
        t = read_json(self.tokens_path, {})
        installed = c.get("installed") or c.get("web") or c
        refresh = t.get("refresh_token")
        if not refresh:
            raise RuntimeError("Refresh token Google absent")
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                r = requests.post(installed.get("token_uri") or "https://oauth2.googleapis.com/token", data={
                    "client_id": installed["client_id"], "client_secret": installed["client_secret"],
                    "refresh_token": refresh, "grant_type": "refresh_token",
                }, timeout=30)
                if r.status_code >= 500:
                    raise requests.HTTPError(f"Google token endpoint transient HTTP {r.status_code}", response=r)
                r.raise_for_status()
                self._access = r.json()["access_token"]
                return self._access
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(min(2 ** attempt, 8))
        raise RuntimeError(f"Google OAuth token refresh failed after retries: {last_error}")

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        timeout = kwargs.pop("timeout", 60)
        base_headers = kwargs.pop("headers", {}) or {}
        last_error: Exception | None = None
        for attempt in range(4):
            headers = dict(base_headers)
            headers["Authorization"] = f"Bearer {self.access()}"
            try:
                r = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
                if r.status_code == 401:
                    self._access = None
                    headers["Authorization"] = f"Bearer {self.access()}"
                    r = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
                if r.status_code >= 500:
                    raise requests.HTTPError(f"Google API transient HTTP {r.status_code}", response=r)
                r.raise_for_status()
                return r
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(min(2 ** attempt, 8))
        raise RuntimeError(f"Google API request failed after retries: {method} {url}: {last_error}")

    def list_children(self, folder_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = None
        while True:
            q = f"'{folder_id}' in parents and trashed=false"
            params = {
                "q": q, "pageSize": 100, "includeItemsFromAllDrives": "true", "supportsAllDrives": "true",
                "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum,size,parents,driveId,webViewLink)",
                "orderBy": "modifiedTime desc",
            }
            if page:
                params["pageToken"] = page
            data = self.request("GET", "https://www.googleapis.com/drive/v3/files", params=params).json()
            out.extend(data.get("files") or [])
            page = data.get("nextPageToken")
            if not page:
                return out

    def walk_audio(self, folder_id: str, recursive: bool = True) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        stack = [(folder_id, [])]
        while stack:
            fid, path = stack.pop()
            for f in self.list_children(fid):
                if f.get("mimeType") == "application/vnd.google-apps.folder":
                    if recursive:
                        stack.append((f["id"], path + [f.get("name", "")]))
                elif Path(f.get("name", "")).suffix.lower() in AUDIO_EXTENSIONS:
                    f["folder_path"] = path
                    found.append(f)
        return sorted(found, key=lambda x: x.get("modifiedTime", ""), reverse=True)

    def download(self, file_id: str, dest: Path, expected_size: int | None = None) -> None:
        """Download a Drive file robustly, resuming partial .tmp files.

        Google Drive media downloads can occasionally break mid-stream on large
        audio files. A single broken read must not fail the whole autonomous
        pipeline, so we resume with HTTP Range and verify the final size when
        Drive exposes it.
        """
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        media_url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
        last_error: Exception | None = None
        for attempt in range(8):
            offset = tmp.stat().st_size if tmp.exists() else 0
            if expected_size and offset >= expected_size:
                os.replace(tmp, dest)
                return
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            try:
                with self.request(
                    "GET",
                    media_url,
                    params={"alt": "media", "supportsAllDrives": "true"},
                    headers=headers,
                    stream=True,
                    timeout=600,
                ) as r:
                    mode = "ab" if offset and r.status_code == 206 else "wb"
                    # If the server ignored Range, restart the temp file cleanly.
                    with tmp.open(mode) as fh:
                        for chunk in r.iter_content(1024 * 1024):
                            if chunk:
                                fh.write(chunk)
                if expected_size and tmp.stat().st_size != expected_size:
                    raise RuntimeError(f"download_size_mismatch expected={expected_size} got={tmp.stat().st_size}")
                os.replace(tmp, dest)
                return
            except Exception as exc:
                last_error = exc
                time.sleep(min(2 ** attempt, 30))
        raise RuntimeError(f"Drive media download failed after retries for {file_id}: {last_error}")

    def create_folder(self, name: str, parent_id: str) -> dict[str, Any]:
        meta = {"name": safe_name(name), "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]}
        return self.request("POST", "https://www.googleapis.com/drive/v3/files", params={"supportsAllDrives": "true", "fields": "id,name,webViewLink"}, json=meta).json()

    def upload(self, path: Path, parent_id: str, name: str | None = None, google_doc: bool = False) -> dict[str, Any]:
        file_name = safe_name(name or path.name, 180)
        source_mime = mimetypes.guess_type(str(path))[0] or "text/plain"
        metadata: dict[str, Any] = {"name": file_name, "parents": [parent_id]}
        if google_doc:
            metadata["mimeType"] = "application/vnd.google-apps.document"
        boundary = "rbw-boundary-20260616"
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n" + json.dumps(metadata, ensure_ascii=False) +
            f"\r\n--{boundary}\r\nContent-Type: {source_mime}\r\n\r\n"
        ).encode("utf-8") + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
        headers = {"Content-Type": f"multipart/related; boundary={boundary}"}
        return self.request("POST", "https://www.googleapis.com/upload/drive/v3/files", params={"uploadType": "multipart", "supportsAllDrives": "true", "fields": "id,name,webViewLink,size"}, headers=headers, data=body, timeout=300).json()


    def find_child(self, parent_id: str, name: str) -> dict[str, Any] | None:
        safe_q = name.replace("'", "\\'")
        params = {
            "q": f"'{parent_id}' in parents and name = '{safe_q}' and trashed=false",
            "pageSize": 10,
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "fields": "files(id,name,mimeType,webViewLink,parents,createdTime,modifiedTime,size)",
        }
        files = self.request("GET", "https://www.googleapis.com/drive/v3/files", params=params).json().get("files") or []
        return files[0] if files else None

    def copy_file(self, file_id: str, parent_id: str, name: str) -> dict[str, Any]:
        existing = self.find_child(parent_id, name)
        if existing:
            existing["alreadyExisted"] = True
            return existing
        meta = {"name": safe_name(name, 180), "parents": [parent_id]}
        out = self.request(
            "POST",
            f"https://www.googleapis.com/drive/v3/files/{file_id}/copy",
            params={"supportsAllDrives": "true", "fields": "id,name,mimeType,webViewLink,parents,createdTime,modifiedTime,size"},
            json=meta,
            timeout=300,
        ).json()
        out["alreadyExisted"] = False
        return out


@dataclass
class TranscriptionResult:
    paragraphs: list[dict[str, Any]]
    language: str
    duration: float
    diarization_mode: str
    speaker_mapping_confidence: str = "unmapped"
    speaker_identity_details: list[dict[str, Any]] | None = None
    quality_notes: list[str] | None = None
    transcription_quality: dict[str, Any] | None = None


DEFAULT_SPEAKER_HINTS = [
    {"patterns": ["franck", "senechal", "sénéchal"], "speaker": "Franck Sénéchal", "org": "Atria"},
    {"patterns": ["claire"], "speaker": "Claire", "org": "Atria"},
    {"patterns": ["christophe"], "speaker": "Christophe", "org": "Atria"},
    {"patterns": ["thierry"], "speaker": "Thierry S", "org": "Atria"},
    {"patterns": ["thibault"], "speaker": "Thibault", "org": "Robinswood"},
    {"patterns": ["nour", "techmir", "tecmir", "kocgoz", "koz"], "speaker": "Nour Kocgoz", "org": "Techmir"},
]


def raw_mlx_capable() -> bool:
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def faster_whisper_available() -> bool:
    if platform.system() != "Linux":
        return False
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def server_engine_available() -> bool:
    # Guardrail: server-side only. The current supported server engine is
    # faster-whisper on Linux. Do not process on a desktop Mac.
    return faster_whisper_available()


def _norm_text(text: str) -> str:
    repl = str.maketrans({"é": "e", "è": "e", "ê": "e", "ë": "e", "à": "a", "â": "a", "î": "i", "ï": "i", "ô": "o", "ù": "u", "û": "u", "ç": "c"})
    return re.sub(r"\s+", " ", text.lower().translate(repl)).strip()


def _speaker_hint_from_title(title: str, org: str) -> dict[str, Any] | None:
    hay = _norm_text(f"{title} {org}")
    custom = read_json(ROOT / "speaker_hints.json", [])
    for hint in list(custom if isinstance(custom, list) else []) + DEFAULT_SPEAKER_HINTS:
        patterns = [_norm_text(str(x)) for x in hint.get("patterns", [])]
        if patterns and any(x in hay for x in patterns):
            return {"speaker": hint.get("speaker") or "Speaker confirmé", "org": hint.get("org") or org, "source": "filename_hint"}
    return None


def _load_profiles() -> dict[str, Any]:
    data = read_json(VOICE_PROFILES, {"version": 1, "profiles": []})
    if not isinstance(data, dict):
        data = {"version": 1, "profiles": []}
    data.setdefault("profiles", [])
    return data


def _save_profiles(data: dict[str, Any]) -> None:
    data["updated_at"] = now_iso()
    write_json(VOICE_PROFILES, data)


def _embedding_backend() -> str:
    return os.environ.get("RBW_TRANSCRIPTION_SPEAKER_EMBEDDING_BACKEND", "acoustic").strip().lower() or "acoustic"


_SPEAKER_EMBEDDING_EXTRACTOR: Any | None = None


def _speaker_embedding_model_path() -> str:
    return os.environ.get(
        "RBW_TRANSCRIPTION_SPEAKER_EMBEDDING_MODEL",
        "/srv/rbw-agents-oss/models/speaker/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx",
    )


def _sherpa_speaker_embedding(samples: Any, sr: int, start: float, end: float) -> list[float] | None:
    """Return a speaker embedding using sherpa-onnx if configured/available.

    This is a local CPU embedding backend; it does not send audio externally.
    It is used only when RBW_TRANSCRIPTION_SPEAKER_EMBEDDING_BACKEND=sherpa_onnx.
    """
    if _embedding_backend() not in {"sherpa", "sherpa_onnx", "onnx"}:
        return None
    try:
        import numpy as np
        import sherpa_onnx
        global _SPEAKER_EMBEDDING_EXTRACTOR
        if _SPEAKER_EMBEDDING_EXTRACTOR is None:
            model = _speaker_embedding_model_path()
            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=model, num_threads=int(os.environ.get("RBW_TRANSCRIPTION_SPEAKER_EMBEDDING_THREADS", "1")), debug=False, provider="cpu")
            if not cfg.validate():
                raise RuntimeError(f"Invalid sherpa speaker embedding config/model: {model}")
            _SPEAKER_EMBEDDING_EXTRACTOR = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        s = max(0, int(float(start) * sr)); e = min(len(samples), int(float(end) * sr))
        x = samples[s:e]
        if x.size < int(0.8 * sr):
            return None
        max_len = int(float(os.environ.get("RBW_TRANSCRIPTION_SPEAKER_EMBEDDING_MAX_SEGMENT_SECONDS", "30")) * sr)
        if x.size > max_len:
            mid = x.size // 2
            x = x[max(0, mid - max_len // 2): mid + max_len // 2]
        x = np.ascontiguousarray(x.astype("float32"))
        stream = _SPEAKER_EMBEDDING_EXTRACTOR.create_stream()
        stream.accept_waveform(sample_rate=sr, waveform=x)
        stream.input_finished()
        if not _SPEAKER_EMBEDDING_EXTRACTOR.is_ready(stream):
            return None
        emb = _SPEAKER_EMBEDDING_EXTRACTOR.compute(stream)
        return _l2([float(v) for v in emb])
    except Exception:
        # Fall back to the acoustic fingerprint path. The quality note is added
        # at the caller level through diarization_mode/details.
        return None


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) * float(x) for x in a)); nb = math.sqrt(sum(float(y) * float(y) for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _l2(v: list[float]) -> list[float]:
    n = math.sqrt(sum(float(x) * float(x) for x in v))
    return [float(x) / n for x in v] if n else v


def _extract_pcm(audio: Path, sample_rate: int = 16000) -> tuple[Any, int]:
    """Decode audio to mono PCM float32 using ffmpeg. Returns (numpy array, sr)."""
    import numpy as np
    max_seconds = int(os.environ.get("RBW_TRANSCRIPTION_ACOUSTIC_MAX_SECONDS", "10800"))
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(audio), "-t", str(max_seconds), "-ac", "1", "-ar", str(sample_rate),
        "-f", "s16le", "pipe:1",
    ]
    raw = subprocess.check_output(cmd, timeout=max(600, max_seconds // 2))
    samples = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
    return samples, sample_rate


def _feature_for_segment(samples: Any, sr: int, start: float, end: float) -> list[float] | None:
    import numpy as np
    s = max(0, int(float(start) * sr)); e = min(len(samples), int(float(end) * sr))
    x = samples[s:e]
    if x.size < int(0.45 * sr):
        return None
    speaker_embedding = _sherpa_speaker_embedding(samples, sr, start, end)
    if _embedding_backend() in {"sherpa", "sherpa_onnx", "onnx"}:
        return speaker_embedding
    if speaker_embedding:
        return speaker_embedding
    # Keep a deterministic middle excerpt for very long Whisper segments.
    max_len = int(24 * sr)
    if x.size > max_len:
        mid = x.size // 2
        x = x[max(0, mid - max_len // 2): mid + max_len // 2]
    frame = int(0.50 * sr)
    hop = frame
    feats = []
    for off in range(0, max(1, x.size - frame + 1), hop):
        chunk = x[off:off + frame]
        if chunk.size < frame // 2:
            continue
        rms = float(np.sqrt(np.mean(chunk ** 2)) + 1e-9)
        zcr = float(np.mean(np.abs(np.diff(np.signbit(chunk).astype("int8")))))
        win = np.hanning(chunk.size).astype("float32")
        spec = np.abs(np.fft.rfft(chunk * win)) + 1e-9
        freqs = np.fft.rfftfreq(chunk.size, d=1.0 / sr)
        total = float(spec.sum())
        centroid = float((freqs * spec).sum() / total) / (sr / 2)
        bandwidth = float(np.sqrt((((freqs / (sr / 2)) - centroid) ** 2 * spec).sum() / total))
        csum = np.cumsum(spec)
        rolloff = float(freqs[min(len(freqs) - 1, int(np.searchsorted(csum, total * 0.85)))]) / (sr / 2)
        # Coarse normalized spectral envelope: robust enough for lightweight speaker fingerprints.
        bands = []
        for lo, hi in [(80, 180), (180, 320), (320, 600), (600, 1000), (1000, 1800), (1800, 3000), (3000, 5200), (5200, 7600)]:
            mask = (freqs >= lo) & (freqs < hi)
            bands.append(float(spec[mask].sum() / total) if mask.any() else 0.0)
        feats.append([math.log(rms), zcr, centroid, bandwidth, rolloff] + bands)
    if not feats:
        return None
    arr = np.asarray(feats, dtype="float32")
    vec = np.concatenate([arr.mean(axis=0), arr.std(axis=0)]).astype("float32")
    return _l2([float(x) for x in vec.tolist()])


def _kmeans(features: list[list[float]], k: int) -> tuple[list[int], list[list[float]]]:
    import numpy as np
    arr = np.asarray(features, dtype="float32")
    if len(arr) <= k:
        labels = list(range(len(arr)))
        return labels, [_l2([float(x) for x in row]) for row in arr.tolist()]
    # Standardize per run so energy does not dominate.
    arr = (arr - arr.mean(axis=0)) / (arr.std(axis=0) + 1e-6)
    seeds = [int(round(i * (len(arr) - 1) / max(1, k - 1))) for i in range(k)]
    centers = arr[seeds].copy()
    labels = np.zeros(len(arr), dtype="int32")
    for _ in range(25):
        d = ((arr[:, None, :] - centers[None, :, :]) ** 2).sum(axis=2)
        new_labels = d.argmin(axis=1)
        if np.array_equal(labels, new_labels):
            break
        labels = new_labels
        for j in range(k):
            if (labels == j).any():
                centers[j] = arr[labels == j].mean(axis=0)
    raw_centers = []
    farr = np.asarray(features, dtype="float32")
    for j in range(k):
        if (labels == j).any():
            raw_centers.append(_l2([float(x) for x in farr[labels == j].mean(axis=0).tolist()]))
        else:
            raw_centers.append(_l2([float(x) for x in farr[j % len(farr)].tolist()]))
    return [int(x) for x in labels.tolist()], raw_centers


def _enroll_profile(speaker: str, org: str, centroid: list[float], source_title: str, source_file_id: str | None) -> dict[str, Any]:
    data = _load_profiles()
    profiles = data.setdefault("profiles", [])
    key = _norm_text(f"{org}:{speaker}")
    profile = None
    for p in profiles:
        if p.get("key") == key:
            profile = p; break
    backend = _embedding_backend()
    if profile is None:
        profile = {"key": key, "speaker": speaker, "org": org, "centroid": centroid, "samples_count": 0, "sources": [], "embedding_backend": backend}
        profiles.append(profile)
    old = profile.get("centroid") or centroid
    n = int(profile.get("samples_count") or 0)
    if len(old) != len(centroid) or profile.get("embedding_backend") != backend:
        old = centroid
        n = 0
        profile["sources"] = []
    blended = [(float(old[i]) * n + float(centroid[i])) / (n + 1) for i in range(len(centroid))]
    profile["centroid"] = _l2(blended)
    profile["embedding_backend"] = backend
    profile["samples_count"] = n + 1
    profile["last_enrolled_at"] = now_iso()
    profile.setdefault("sources", []).append({"title": source_title, "drive_file_id": source_file_id, "enrolled_at": now_iso()})
    profile["sources"] = profile["sources"][-12:]
    _save_profiles(data)
    return profile


def _match_profile(centroid: list[float], org: str) -> dict[str, Any] | None:
    threshold = float(os.environ.get("RBW_TRANSCRIPTION_VOICE_MATCH_THRESHOLD", "0.92"))
    allowlist_raw = os.environ.get("RBW_TRANSCRIPTION_VOICE_MATCH_SPEAKER_ALLOWLIST", "").strip()
    allowlist = {_norm_text(x) for x in re.split(r"[,;]", allowlist_raw) if x.strip()}
    profiles = _load_profiles().get("profiles") or []
    candidates = []
    for p in profiles:
        speaker = str(p.get("speaker") or "")
        if allowlist and _norm_text(speaker) not in allowlist:
            continue
        pc = p.get("centroid") or []
        if not pc:
            continue
        score = _cosine(centroid, pc)
        same_org = _norm_text(p.get("org") or "") == _norm_text(org or "")
        # Same-org profiles get a tiny tie-breaker, but the raw score must still
        # pass threshold. Cross-org target profiles such as Robinswood/Thibault
        # remain eligible when explicitly allowlisted.
        candidates.append((score + (0.02 if same_org else 0.0), score, p))
    if not candidates:
        return None
    _, raw_score, best = max(candidates, key=lambda x: x[0])
    if raw_score >= threshold:
        out = {"speaker": best.get("speaker"), "org": best.get("org"), "score": round(raw_score, 4), "source": "voice_profile"}
        if allowlist:
            out["allowlist"] = sorted(allowlist)
        return out
    return None


def _apply_lightweight_diarization(audio: Path, paragraphs: list[dict[str, Any]], title: str, org: str, source: dict[str, Any], num_speakers: int | None) -> tuple[str, str, list[dict[str, Any]], list[str]]:
    """Post-process Whisper segments with lightweight acoustic speaker grouping.

    This is deliberately conservative: it never invents people. It can label a
    single-speaker file from a filename hint, enroll that voice profile, and on
    future files map acoustic clusters only when the similarity threshold passes.
    """
    if not paragraphs:
        return "server_faster_whisper_no_segments", "no_segments", [], ["Aucun segment Whisper exploitable."]
    hint = _speaker_hint_from_title(title, org)
    enable = os.environ.get("RBW_TRANSCRIPTION_ENABLE_ACOUSTIC_DIARIZATION", "1").lower() in {"1", "true", "yes"}
    details: list[dict[str, Any]] = []
    notes = ["Transcription produite côté serveur OSS par faster-whisper/CTranslate2."]
    if not enable:
        if hint:
            for p in paragraphs:
                p["speaker"] = str(hint["speaker"])
            notes.append("Voix étiquetée depuis un indice explicite du nom de fichier ; à confirmer si doute.")
            return "server_faster_whisper_filename_speaker_hint", "filename_hint", [hint], notes
        notes.append("Diarisation acoustique OSS désactivée par configuration.")
        return "server_faster_whisper_no_diarization", "unmapped", [], notes
    try:
        samples, sr = _extract_pcm(audio)
        indexed: list[tuple[int, list[float]]] = []
        for i, p in enumerate(paragraphs):
            feat = _feature_for_segment(samples, sr, float(p.get("start") or 0), float(p.get("end") or 0))
            if feat:
                indexed.append((i, feat))
        if len(indexed) < 2:
            if hint:
                for p in paragraphs:
                    p["speaker"] = str(hint["speaker"])
                if indexed:
                    _enroll_profile(str(hint["speaker"]), str(hint.get("org") or org), indexed[0][1], title, source.get("id"))
                notes.append("Étiquetage mono-locuteur depuis nom de fichier ; empreinte vocale enrôlée si assez d'audio.")
                return "server_faster_whisper_voice_profile_single_speaker", "filename_hint_enrolled", [hint], notes
            notes.append("Pas assez de matière audio par segment pour diariser proprement.")
            return "server_faster_whisper_no_diarization", "insufficient_audio_features", [], notes
        # If filename gives a single explicit person, treat as a voice-enrolment sample.
        if hint and not num_speakers:
            centroid = _l2([sum(f[j] for _, f in indexed) / len(indexed) for j in range(len(indexed[0][1]))])
            profile = _enroll_profile(str(hint["speaker"]), str(hint.get("org") or org), centroid, title, source.get("id"))
            for p in paragraphs:
                p["speaker"] = str(hint["speaker"])
            details.append({"speaker": hint["speaker"], "source": "filename_hint_voice_enrolled", "profile_samples_count": profile.get("samples_count")})
            notes.append("Fichier interprété comme entretien mono-locuteur d'après le nom ; voix enrôlée dans les profils OSS pour reconnaissance future.")
            return "server_faster_whisper_voice_profile_single_speaker", "filename_hint_voice_enrolled", details, notes
        requested = int(num_speakers or os.environ.get("RBW_TRANSCRIPTION_DEFAULT_NUM_SPEAKERS", "0") or 0)
        if requested <= 0:
            requested = 2 if len(indexed) >= 8 and (float(paragraphs[-1].get("end") or 0) - float(paragraphs[0].get("start") or 0)) > 240 else 1
        if indexed:
            from collections import Counter
            dim_counts = Counter(len(f) for _, f in indexed)
            target_dim = dim_counts.most_common(1)[0][0]
            indexed = [(i, f) for i, f in indexed if len(f) == target_dim]
        k = max(1, min(requested, 6, len(indexed)))
        labels, centers = _kmeans([f for _, f in indexed], k)
        cluster_names: dict[int, str] = {}
        filename_hint = _speaker_hint_from_title(title, org)
        for cluster_id, center in enumerate(centers):
            match = _match_profile(center, org)
            # Conservative guardrail: if the filename explicitly suggests another
            # participant, do not override it with an existing voice profile.
            if filename_hint and match and str(match.get("speaker") or "") != str(filename_hint.get("speaker") or ""):
                match = None
            if match:
                cluster_names[cluster_id] = str(match["speaker"])
                details.append({"cluster": cluster_id + 1, **match})
            elif filename_hint and k == 1:
                cluster_names[cluster_id] = str(filename_hint["speaker"])
                details.append({"cluster": cluster_id + 1, "speaker": cluster_names[cluster_id], "source": "filename_hint_unenrolled"})
            else:
                cluster_names[cluster_id] = f"Speaker {cluster_id + 1}"
                details.append({"cluster": cluster_id + 1, "speaker": cluster_names[cluster_id], "source": "acoustic_cluster_unmapped"})
        if k == 2 and filename_hint:
            thibault_cluster = next((cid for cid, name in cluster_names.items() if "thibault" in name.lower()), None)
            if thibault_cluster is not None:
                other_cluster = 1 if thibault_cluster == 0 else 0
                if cluster_names[other_cluster].startswith("Speaker"):
                    cluster_names[other_cluster] = str(filename_hint["speaker"])
                    details.append({"cluster": other_cluster + 1, "speaker": cluster_names[other_cluster], "source": "filename_hint_two_speaker_dialogue"})
        for (idx, _), lab in zip(indexed, labels):
            paragraphs[idx]["speaker"] = cluster_names[int(lab)]
        # Propagate nearest known label to very short segments with no features.
        last = "Speaker 1"
        for p in paragraphs:
            if p.get("speaker") == "Speaker 1" and last != "Speaker 1":
                p["speaker"] = last
            else:
                last = str(p.get("speaker") or last)
        mapped = any(d.get("source") == "voice_profile" for d in details)
        if _embedding_backend() in {"sherpa", "sherpa_onnx", "onnx"}:
            notes.append("Diarisation OSS par clusters Whisper + embeddings speaker sherpa-onnx locaux ; utiliser comme pré-classement interne, pas comme preuve biométrique.")
        else:
            notes.append("Diarisation légère OSS par empreintes acoustiques locales ; utiliser comme pré-classement interne, pas comme preuve biométrique.")
        if mapped:
            notes.append("Au moins une voix a été reconnue via profil vocal OSS au-dessus du seuil configuré.")
        return "server_faster_whisper_lightweight_acoustic_diarization", "voice_profile_match" if mapped else "acoustic_clusters_unmapped", details, notes
    except Exception as exc:
        if hint:
            for p in paragraphs:
                p["speaker"] = str(hint["speaker"])
            notes.append(f"Diarisation acoustique indisponible ({type(exc).__name__}) ; repli sur indice explicite du nom de fichier.")
            return "server_faster_whisper_filename_speaker_hint", "filename_hint_after_acoustic_error", [hint], notes
        notes.append(f"Diarisation acoustique indisponible ({type(exc).__name__}: {str(exc)[:200]}).")
        return "server_faster_whisper_no_diarization", "acoustic_error", [], notes


def _env_enabled(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _run_option_a_voice(
    audio: Path,
    paragraphs: list[dict[str, Any]],
    job_dir: Path,
    title: str,
    *,
    force: bool = False,
) -> dict[str, Any] | None:
    """Run the bounded two-model Thibault recognition pass when enabled.

    This supplementary pass is fail-open for the transcription workflow: a
    speaker backend error is recorded but never loses the canonical transcript.
    It is local-only, non-generative and keeps unknown/review states explicit.
    """
    if not force and not _env_enabled("RBW_TRANSCRIPTION_OPTION_A_VOICE_ENABLED", False):
        return None
    profile_path = Path(os.environ.get(
        "RBW_TRANSCRIPTION_OPTION_A_PROFILE",
        "/srv/rbw-agents-oss/voice-profiles/thibault/v1/profile.json",
    ))
    models_dir = Path(os.environ.get(
        "RBW_TRANSCRIPTION_OPTION_A_MODELS_DIR",
        "/srv/rbw-agents-oss/models/speaker",
    ))
    try:
        from voice_identity import identify_audio
        def progress(event: dict[str, Any]) -> None:
            write_json(PROGRESS_JSON, {
                "generated_at": now_iso(),
                "status": "option_a_voice",
                "audio": str(audio),
                "title": title,
                "profile": str(profile_path),
                "profile_status": "draft",
                "internal_only": True,
                "allowed_for_cloning_or_synthesis": False,
                **event,
            })
        result = identify_audio(
            audio,
            paragraphs,
            profile_path,
            models_dir=models_dir,
            job_dir=job_dir,
            prefix=slug(title),
            emit_audio=_env_enabled("RBW_TRANSCRIPTION_OPTION_A_EXPORT_AUDIO", False),
            review_required=_env_enabled("RBW_TRANSCRIPTION_OPTION_A_REVIEW_REQUIRED", True),
            progress_callback=progress,
        )
        for paragraph in result.get("paragraphs") or []:
            if paragraph.get("speaker_identity_candidate") == "thibault_high_confidence":
                paragraph["speaker"] = "Thibault (probable)"
        result["status"] = "ok"
        return result
    except Exception as exc:
        return {
            "schema": "rbw.podcast.voice-result.v1",
            "status": "error_fail_open",
            "error": f"{type(exc).__name__}: {str(exc)[:500]}",
            "profile_status": "unknown",
            "classification_counts": {},
            "paragraphs": paragraphs,
            "artifacts": {},
            "review_required": True,
            "internal_only": True,
            "allowed_for_cloning_or_synthesis": False,
        }


def _run_option_a_regression_gate() -> dict[str, Any]:
    """Run the deterministic Option A suite at most once per configured period.

    A failed gate disables only the supplementary voice pass in this process;
    canonical transcription remains available through the existing fail-open path.
    """
    if not _env_enabled("RBW_TRANSCRIPTION_OPTION_A_VOICE_ENABLED", False):
        return {"status": "disabled", "voice_enabled_for_run": False}
    max_age_hours = float(os.environ.get("RBW_TRANSCRIPTION_OPTION_A_REGRESSION_MAX_AGE_HOURS", "24"))
    cached = read_json(OPTION_A_REGRESSION_LAST, {})
    if (
        OPTION_A_REGRESSION_LAST.exists()
        and cached.get("status") == "ok"
        and time.time() - OPTION_A_REGRESSION_LAST.stat().st_mtime < max_age_hours * 3600
    ):
        return {"status": "cached_ok", "voice_enabled_for_run": True, "tests": cached.get("tests"), "checked_at": cached.get("generated_at")}
    script = Path(os.environ.get("RBW_TRANSCRIPTION_OPTION_A_REGRESSION_SCRIPT", "/srv/rbw-agents-oss/scripts/option_a_voice_regression_tests.py"))
    payload: dict[str, Any]
    try:
        completed = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(script.parent),
            text=True,
            capture_output=True,
            timeout=int(os.environ.get("RBW_TRANSCRIPTION_OPTION_A_REGRESSION_TIMEOUT_SECONDS", "180")),
            check=False,
        )
        output = json.loads(completed.stdout) if completed.stdout.strip() else {}
        ok = completed.returncode == 0 and output.get("ok") is True and output.get("allowedForCloningOrSynthesis") is False
        payload = {
            "generated_at": now_iso(),
            "status": "ok" if ok else "error",
            "return_code": completed.returncode,
            "tests": output.get("tests"),
            "checks": output.get("checks") or [],
            "profile_version": output.get("profileVersion"),
            "contract_version": output.get("contractVersion"),
            "stderr": completed.stderr[-1000:],
            "voice_enabled_for_run": ok,
            "internal_only": True,
            "external_mutations": 0,
            "allowed_for_cloning_or_synthesis": False,
        }
    except Exception as exc:
        payload = {
            "generated_at": now_iso(),
            "status": "error",
            "error": f"{type(exc).__name__}: {str(exc)[:700]}",
            "voice_enabled_for_run": False,
            "internal_only": True,
            "external_mutations": 0,
            "allowed_for_cloning_or_synthesis": False,
        }
    write_json(OPTION_A_REGRESSION_LAST, payload)
    if payload.get("status") != "ok":
        os.environ["RBW_TRANSCRIPTION_OPTION_A_VOICE_ENABLED"] = "0"
    return payload


CJD_ABBREVIATION_GLOSSARY: list[dict[str, Any]] = [
    {"canonical": "CJD", "description": "Centre des Jeunes Dirigeants", "patterns": [r"\bC\s*[.\-]?\s*J\s*[.\-]?\s*D\b", r"\bC\s*[.\-]?\s*G\s*[.\-]?\s*D\b", r"\bCGD\b"]},
    {"canonical": "Centre des Jeunes Dirigeants", "patterns": [r"\bcentre\s+des\s+jeunes\s+dirigeants\b"]},
    {"canonical": "JD", "description": "Jeune Dirigeant / Jeunes Dirigeants", "patterns": [r"\bJ\s*[.\-]?\s*D\b"]},
    {"canonical": "RSE", "description": "Responsabilité sociétale des entreprises", "patterns": [r"\bR\s*[.\-]?\s*S\s*[.\-]?\s*E\b"]},
    {"canonical": "QVT", "description": "Qualité de vie au travail", "patterns": [r"\bQ\s*[.\-]?\s*V\s*[.\-]?\s*T\b"]},
    {"canonical": "RH", "description": "Ressources humaines", "patterns": [r"\bR\s*[.\-]?\s*H\b"]},
    {"canonical": "DRH", "description": "Direction des ressources humaines", "patterns": [r"\bD\s*[.\-]?\s*R\s*[.\-]?\s*H\b"]},
    {"canonical": "DAF", "description": "Direction administrative et financière", "patterns": [r"\bD\s*[.\-]?\s*A\s*[.\-]?\s*F\b"]},
    {"canonical": "DSI", "description": "Direction des systèmes d'information", "patterns": [r"\bD\s*[.\-]?\s*S\s*[.\-]?\s*I\b"]},
    {"canonical": "SI", "description": "Système d'information", "patterns": [r"\bS\s*[.\-]?\s*I\b"]},
    {"canonical": "IA", "description": "Intelligence artificielle", "patterns": [r"\bI\s*[.\-]?\s*A\b"]},
    {"canonical": "PME", "patterns": [r"\bP\s*[.\-]?\s*M\s*[.\-]?\s*E\b"]},
    {"canonical": "TPE", "patterns": [r"\bT\s*[.\-]?\s*P\s*[.\-]?\s*E\b"]},
    {"canonical": "ETI", "patterns": [r"\bE\s*[.\-]?\s*T\s*[.\-]?\s*I\b"]},
    {"canonical": "CA", "description": "Chiffre d'affaires / conseil d'administration selon contexte", "patterns": [r"\bC\s*[.\-]?\s*A\b"]},
    {"canonical": "CODIR", "patterns": [r"\bC\s*[.\-]?\s*O\s*[.\-]?\s*D\s*[.\-]?\s*I\s*[.\-]?\s*R\b"]},
    {"canonical": "COMEX", "patterns": [r"\bC\s*[.\-]?\s*O\s*[.\-]?\s*M\s*[.\-]?\s*E\s*[.\-]?\s*X\b"]},
    {"canonical": "CRM", "patterns": [r"\bC\s*[.\-]?\s*R\s*[.\-]?\s*M\b"]},
    {"canonical": "ERP", "patterns": [r"\bE\s*[.\-]?\s*R\s*[.\-]?\s*P\b"]},
    {"canonical": "KPI", "patterns": [r"\bK\s*[.\-]?\s*P\s*[.\-]?\s*I\b"]},
    {"canonical": "OKR", "patterns": [r"\bO\s*[.\-]?\s*K\s*[.\-]?\s*R\b"]},
    {"canonical": "ROI", "patterns": [r"\bR\s*[.\-]?\s*O\s*[.\-]?\s*I\b"]},
    {"canonical": "BFR", "patterns": [r"\bB\s*[.\-]?\s*F\s*[.\-]?\s*R\b"]},
    {"canonical": "P&L", "patterns": [r"\bP\s*(?:&|and|et)\s*L\b", r"\bP\s*[.\-]?\s*N\s*[.\-]?\s*L\b"]},
    {"canonical": "NPS", "patterns": [r"\bN\s*[.\-]?\s*P\s*[.\-]?\s*S\b"]},
    {"canonical": "REX", "description": "Retour d'expérience", "patterns": [r"\bR\s*[.\-]?\s*E\s*[.\-]?\s*X\b"]},
    {"canonical": "SWOT", "patterns": [r"\bS\s*[.\-]?\s*W\s*[.\-]?\s*O\s*[.\-]?\s*T\b"]},
    {"canonical": "RGPD", "patterns": [r"\bR\s*[.\-]?\s*G\s*[.\-]?\s*P\s*[.\-]?\s*D\b"]},
    {"canonical": "CSE", "patterns": [r"\bC\s*[.\-]?\s*S\s*[.\-]?\s*E\b"]},
]

CJD_ABBREVIATION_GLOSSARY_PATH = Path(os.environ.get("RBW_TRANSCRIPTION_CJD_GLOSSARY_PATH", "/srv/rbw-agents-oss/config/transcription-cjd-acronyms.json"))
_CJD_GLOSSARY_CACHE: list[dict[str, Any]] | None = None


def _spaced_acronym_pattern(token: str) -> str | None:
    letters = re.sub(r"[^A-Za-z0-9]", "", token or "")
    if not (2 <= len(letters) <= 8) or letters.upper() != letters:
        return None
    return r"\b" + r"\s*[.\-]?\s*".join(map(re.escape, letters)) + r"\b"


def _normalize_cjd_glossary_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    canonical = str(raw.get("canonical") or "").strip()
    if not canonical:
        return None
    patterns: list[str] = [str(x) for x in (raw.get("patterns") or []) if str(x).strip()]
    for token in [canonical] + [str(x).strip() for x in (raw.get("aliases") or []) if str(x).strip()]:
        pat = _spaced_acronym_pattern(token.upper())
        if pat and pat not in patterns:
            patterns.append(pat)
        # Keep exact all-caps alias normalization for common ASR outputs like CGD/PNL.
        if token.upper() == token and len(token) >= 2:
            exact = r"\b" + re.escape(token) + r"\b"
            if exact not in patterns:
                patterns.append(exact)
    out = dict(raw)
    out["canonical"] = canonical
    out["patterns"] = patterns
    return out


def _cjd_glossary_entries() -> list[dict[str, Any]]:
    global _CJD_GLOSSARY_CACHE
    if _CJD_GLOSSARY_CACHE is not None:
        return _CJD_GLOSSARY_CACHE
    merged: dict[str, dict[str, Any]] = {}
    for raw in CJD_ABBREVIATION_GLOSSARY:
        norm = _normalize_cjd_glossary_entry(raw)
        if norm:
            merged[norm["canonical"]] = norm
    try:
        if CJD_ABBREVIATION_GLOSSARY_PATH.exists():
            data = json.loads(CJD_ABBREVIATION_GLOSSARY_PATH.read_text(encoding="utf-8"))
            for raw in data.get("entries") or []:
                if not isinstance(raw, dict):
                    continue
                norm = _normalize_cjd_glossary_entry(raw)
                if not norm:
                    continue
                existing = merged.get(norm["canonical"], {"canonical": norm["canonical"], "patterns": []})
                existing.update({k: v for k, v in norm.items() if k != "patterns"})
                patterns = list(existing.get("patterns") or [])
                for pat in norm.get("patterns") or []:
                    if pat not in patterns:
                        patterns.append(pat)
                existing["patterns"] = patterns
                merged[norm["canonical"]] = existing
    except Exception as exc:
        # Keep transcription fail-open; expose the warning in the dictionary metadata.
        merged.setdefault("__CJD_GLOSSARY_LOAD_WARNING__", {"canonical": "__CJD_GLOSSARY_LOAD_WARNING__", "description": f"{type(exc).__name__}: {str(exc)[:200]}", "patterns": []})
    _CJD_GLOSSARY_CACHE = [v for k, v in merged.items() if k != "__CJD_GLOSSARY_LOAD_WARNING__"]
    if "__CJD_GLOSSARY_LOAD_WARNING__" in merged:
        _CJD_GLOSSARY_CACHE.append(merged["__CJD_GLOSSARY_LOAD_WARNING__"])
    return _CJD_GLOSSARY_CACHE


def _is_cjd_context(title: str = "", org: str = "", source: dict[str, Any] | None = None) -> bool:
    source = source or {}
    hay_parts = [title, org, str(source.get("name") or ""), " ".join(source.get("folder_path") or [])]
    return bool(re.search(r"\bcjd\b", " ".join(hay_parts), flags=re.IGNORECASE))


def _cjd_prompt_fragment() -> str:
    terms = ", ".join([str(x.get("canonical")) for x in _cjd_glossary_entries()[:36]])
    return (
        " Contexte CJD: préserver les sigles et abréviations tels quels, notamment "
        f"{terms}. CJD signifie Centre des Jeunes Dirigeants. "
        "Ne pas remplacer ces sigles par des mots phonétiques."
    )


def _contextual_hotwords(title: str, org: str, source: dict[str, Any] | None = None) -> str:
    if not _is_cjd_context(title, org, source):
        return ""
    # Keep the full CJD glossary for post-correction, but do not inject all
    # terms as Whisper hotwords: faster-whisper/CTranslate2 can exceed decoder
    # context limits when hotwords are too long. Prioritize high-value CJD terms
    # and cap both term count and character count.
    priority = [
        "CJD", "Centre des Jeunes Dirigeants", "JD", "JDE", "PDS", "RFS", "RFR", "RER", "PDR", "VPDS", "VPDR",
        "CND", "TDR", "PN", "VPN", "VPS", "VPR", "RF", "DEVP", "PLEN", "plénière", "BDS", "BDR", "BR",
        "RDS", "RDR", "RCS", "RCR", "RRS", "RRR", "RFN", "AFS", "AFR", "PFR", "COTECH", "COPROJ",
        "JDS", "JDR", "JDN", "REU", "WE", "HDF", "IDF", "AURA", "RSE", "QVCT", "IA", "CRM", "RGPD",
    ]
    seen: set[str] = set()
    terms: list[str] = []
    for term in priority + [str(x.get("canonical")) for x in _cjd_glossary_entries() if x.get("canonical")]:
        term = str(term or "").strip()
        if not term or term.startswith("__") or term in seen:
            continue
        seen.add(term); terms.append(term)
    max_terms = int(os.environ.get("RBW_TRANSCRIPTION_CJD_HOTWORDS_MAX_TERMS", "0"))
    max_chars = int(os.environ.get("RBW_TRANSCRIPTION_CJD_HOTWORDS_MAX_CHARS", "0"))
    out: list[str] = []
    total = 0
    for term in terms:
        add = len(term) + (2 if out else 0)
        if len(out) >= max_terms or total + add > max_chars:
            break
        out.append(term); total += add
    return ", ".join(out)


def _apply_cjd_abbreviation_glossary(paragraphs: list[dict[str, Any]], title: str, org: str, source: dict[str, Any] | None = None) -> dict[str, Any]:
    """Apply conservative CJD-specific abbreviation normalization.

    Trigger is filename/title/folder/org containing CJD. Replacements focus on
    separated-letter spellings and very common CJD confusion (CGD -> CJD). This
    avoids broad semantic rewriting while preserving expected acronyms in the
    raw transcript and downstream reports.
    """
    if not _is_cjd_context(title, org, source):
        return {"applied": False, "reason": "not_cjd_context", "replacement_count": 0, "terms": []}
    counts: dict[str, int] = {}
    entries = sorted(
        _cjd_glossary_entries(),
        key=lambda e: len(re.sub(r"[^A-Za-z0-9]", "", str(e.get("canonical") or ""))),
        reverse=True,
    )
    for p in paragraphs:
        text = str(p.get("text") or "")
        original = text
        for entry in entries:
            canonical = str(entry.get("canonical") or "").strip()
            if not canonical or canonical.startswith("__"):
                continue
            for pattern in entry.get("patterns") or []:
                canon_alnum = re.sub(r"[^A-Za-z0-9]", "", canonical)
                local_count = 0
                def _replace_match(m: re.Match) -> str:
                    nonlocal local_count
                    matched = m.group(0)
                    matched_alnum = re.sub(r"[^A-Za-z0-9]", "", matched)
                    canonical_is_acronym = bool(canon_alnum) and canon_alnum.upper() == canon_alnum
                    # Avoid corrupting normal French words/phrases. For acronym-style
                    # corrections, accept either an already-uppercase compact acronym
                    # ("RFS") or a true sequence of separated single letters
                    # ("R F S", "R-F-S", "R.F.S"). Do not rewrite lower-case words
                    # such as "si" or phrase fragments such as "pas s'ils" into SI/PASS.
                    if canonical_is_acronym and matched_alnum.upper() == canon_alnum:
                        has_separator = bool(re.search(r"\s|[.\-]", matched))
                        if has_separator:
                            tokens = [t for t in re.split(r"[\s.\-]+", matched.strip()) if t]
                            if not tokens or not all(len(re.sub(r"[^A-Za-z0-9]", "", t)) == 1 for t in tokens):
                                return matched
                        else:
                            is_upper_exact = matched == matched.upper()
                            allow_lower_exact = canon_alnum in {"CJD"}
                            if not is_upper_exact and not (allow_lower_exact and matched.lower() == canon_alnum.lower()):
                                return matched
                    replacement = canonical
                    if replacement != matched:
                        local_count += 1
                    return replacement
                updated = re.sub(pattern, _replace_match, text, flags=re.IGNORECASE)
                if local_count and updated != text:
                    counts[canonical] = counts.get(canonical, 0) + local_count
                text = updated
        if text != original:
            p["text"] = text
    return {
        "applied": True,
        "scope": "filename_or_context_contains_CJD",
        "replacement_count": sum(counts.values()),
        "terms": [{"term": k, "count": v} for k, v in sorted(counts.items())],
        "dictionary": [{"canonical": x.get("canonical"), "description": x.get("description", ""), "category": x.get("category", "")} for x in _cjd_glossary_entries() if not str(x.get("canonical")).startswith("__")],
    }


def transcribe_with_server_engine(audio: Path, language: str | None, num_speakers: int | None, title: str = "", org: str = "unknown", source: dict[str, Any] | None = None) -> TranscriptionResult:
    from faster_whisper import WhisperModel

    model_name = os.environ.get("RBW_TRANSCRIPTION_SERVER_MODEL", "medium")
    compute_type = os.environ.get("RBW_TRANSCRIPTION_COMPUTE_TYPE", "int8")
    cpu_threads = int(os.environ.get("RBW_TRANSCRIPTION_CPU_THREADS", "6"))
    workers = int(os.environ.get("RBW_TRANSCRIPTION_WORKERS", "1"))
    beam_size = int(os.environ.get("RBW_TRANSCRIPTION_BEAM_SIZE", "5"))
    best_of = int(os.environ.get("RBW_TRANSCRIPTION_BEST_OF", str(max(1, beam_size))))
    vad_filter = os.environ.get("RBW_TRANSCRIPTION_VAD_FILTER", "1").lower() in {"1", "true", "yes"}
    condition_on_previous_text = os.environ.get("RBW_TRANSCRIPTION_CONDITION_PREVIOUS", "0").lower() in {"1", "true", "yes"}
    initial_prompt = os.environ.get(
        "RBW_TRANSCRIPTION_INITIAL_PROMPT",
        "Transcription fidèle en français d'une réunion, conférence ou audit professionnel Robinswood. Conserver les termes métier, noms propres, sigles, acronymes, montants, questions/réponses et formulations exactes. Ne pas inventer de noms d'intervenants. Ne pas résumer. Ponctuer clairement sans corriger le sens.",
    ).strip()
    if _is_cjd_context(title, org, source):
        initial_prompt = (initial_prompt + _cjd_prompt_fragment()).strip()

    model = WhisperModel(model_name, device="cpu", compute_type=compute_type, cpu_threads=cpu_threads, num_workers=workers)
    transcribe_kwargs = {
        "language": language,
        "beam_size": beam_size,
        "best_of": best_of,
        "vad_filter": vad_filter,
        "condition_on_previous_text": condition_on_previous_text,
        "temperature": 0.0,
        "compression_ratio_threshold": 2.4,
        "log_prob_threshold": -1.0,
        "no_speech_threshold": 0.6,
    }
    if initial_prompt:
        transcribe_kwargs["initial_prompt"] = initial_prompt
    hotwords = _contextual_hotwords(title, org, source)
    if hotwords:
        try:
            import inspect
            if "hotwords" in inspect.signature(model.transcribe).parameters:
                transcribe_kwargs["hotwords"] = hotwords
        except Exception:
            pass
    if vad_filter:
        transcribe_kwargs["vad_parameters"] = {"min_silence_duration_ms": int(os.environ.get("RBW_TRANSCRIPTION_VAD_MIN_SILENCE_MS", "500"))}
    segments_iter, info = model.transcribe(str(audio), **transcribe_kwargs)
    paragraphs: list[dict[str, Any]] = []
    for seg in segments_iter:
        text = (seg.text or "").strip()
        if not text:
            continue
        paragraphs.append({
            "speaker": "Speaker 1",
            "start": float(seg.start),
            "end": float(seg.end),
            "text": text,
        })
        if len(paragraphs) == 1 or len(paragraphs) % 25 == 0:
            write_json(PROGRESS_JSON, {
                "generated_at": now_iso(),
                "status": "transcribing",
                "engine": "faster-whisper",
                "audio": str(audio),
                "segments_completed": len(paragraphs),
                "last_segment_end_seconds": float(seg.end),
                "last_segment_end_hhmmss": fmt_ts(float(seg.end)),
                "model": model_name,
                "compute_type": compute_type,
                "beam_size": beam_size,
                "best_of": best_of,
                "vad_filter": vad_filter,
                "condition_on_previous_text": condition_on_previous_text,
                "contextual_hotwords": bool(hotwords),
                "cjd_glossary_context": _is_cjd_context(title, org, source),
            })
    duration = float(getattr(info, "duration", 0.0) or (paragraphs[-1]["end"] if paragraphs else 0.0))
    detected_language = str(getattr(info, "language", None) or language or "unknown")
    glossary_result = _apply_cjd_abbreviation_glossary(paragraphs, title or audio.stem, org, source or {})
    mode, confidence, details, notes = _apply_lightweight_diarization(audio, paragraphs, title or audio.stem, org, source or {}, num_speakers)
    if glossary_result.get("applied"):
        notes.append(f"Dictionnaire d'abréviations CJD appliqué ({glossary_result.get('replacement_count', 0)} correction(s)).")
    transcription_quality = {
        "engine": "faster-whisper",
        "model": model_name,
        "compute_type": compute_type,
        "beam_size": beam_size,
        "best_of": best_of,
        "vad_filter": vad_filter,
        "condition_on_previous_text": condition_on_previous_text,
        "contextual_hotwords": bool(hotwords),
        "cjd_glossary": glossary_result,
    }
    return TranscriptionResult(paragraphs, detected_language, duration, mode, confidence, details, notes, transcription_quality)


def fmt_ts(seconds: float) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def extract_candidates(paragraphs: list[dict[str, Any]]) -> tuple[list[str], list[str], list[str]]:
    actions: list[str] = []; open_points: list[str] = []; sensitive: list[str] = []
    for p in paragraphs:
        text = re.sub(r"\s+", " ", str(p.get("text") or "").strip())
        low = text.lower()
        if not text:
            continue
        if any(k in low for k in ["il faut", "on doit", "je vais", "tu peux", "à faire", "envoyer", "transmettre", "valider", "préparer", "prochaine étape"]):
            if len(actions) < 12: actions.append(text)
        if any(k in low for k in ["à confirmer", "question", "voir si", "est-ce que", "on ne sait pas", "à valider", "point ouvert"]):
            if len(open_points) < 10: open_points.append(text)
        if any(k in low for k in ["confidentiel", "marge", "facturation", "salaire", "prime", "juridique", "sécurité", "responsabilité", "données"]):
            if len(sensitive) < 10: sensitive.append(text)
    return actions, open_points, sensitive


def extract_work_event_candidates(paragraphs: list[dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    """Extract conservative Work candidates from timestamped transcript paragraphs.

    These are candidates, not certified facts: Work stores decisions as
    proposed and data requests as draft until consultant validation.
    """
    out = {"decisions": [], "data_requests": []}
    decision_terms = ["on valide", "c'est validé", "décision", "on décide", "on a décidé", "accord pour", "go pour", "retenu"]
    data_terms = ["envoyer", "transmettre", "partager", "fournir", "export", "fichier", "document", "accès", "données", "source"]
    for p in paragraphs:
        text = re.sub(r"\s+", " ", str(p.get("text") or "").strip())
        if not text:
            continue
        low = text.lower()
        candidate = {
            "text": text[:2000],
            "timestamp": fmt_ts(float(p.get("start") or 0)),
            "speaker": str(p.get("speaker") or ""),
            "confidence": "heuristic",
        }
        if any(term in low for term in decision_terms) and len(out["decisions"]) < 8:
            out["decisions"].append(candidate)
        if any(term in low for term in data_terms) and any(term in low for term in ["export", "fichier", "document", "accès", "données", "source"]) and len(out["data_requests"]) < 10:
            out["data_requests"].append(candidate)
    return out


COMPOSE_ENV = Path("/srv/rbw-agents-oss/compose/.env")
LITELLM_URL = os.environ.get("RBW_TRANSCRIPTION_REPORT_LLM_URL", "http://127.0.0.1:14000/v1/chat/completions")
DEFAULT_REPORT_MODEL = os.environ.get("RBW_TRANSCRIPTION_REPORT_MODEL", "ovh/qwen3-coder-30b")


def load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _transcript_excerpt_for_report(paragraphs: list[dict[str, Any]], max_chars: int | None = None) -> str:
    max_chars = max_chars or int(os.environ.get("RBW_TRANSCRIPTION_REPORT_CONTEXT_CHARS", "24000"))
    lines = []
    for p in paragraphs:
        text = re.sub(r"\s+", " ", str(p.get("text") or "").strip())
        if not text:
            continue
        lines.append(f"[{fmt_ts(float(p.get('start') or 0))} -> {fmt_ts(float(p.get('end') or 0))}] {p.get('speaker') or 'Speaker ?'}: {text}")
    full = "\n".join(lines)
    if len(full) <= max_chars:
        return full
    # Preserve chronological signal instead of only the beginning: head/middle/end.
    part = max_chars // 3
    mid = len(full) // 2
    return (
        full[:part].rstrip()
        + "\n\n[... TRANSCRIPTION RÉDUITE POUR CONTEXTE LLM — PARTIE CENTRALE ...]\n\n"
        + full[max(0, mid - part // 2): mid + part // 2].strip()
        + "\n\n[... TRANSCRIPTION RÉDUITE POUR CONTEXTE LLM — FIN ...]\n\n"
        + full[-part:].lstrip()
    )


def _robinswood_report_prompt(title: str, org: str, source: dict[str, Any], result: TranscriptionResult, summary: dict[str, Any], transcript_excerpt: str) -> str:
    if _is_cjd_context(title, org, source):
        return f"""Tu rédiges un compte-rendu de réunion CJD à partir d'une transcription brute horodatée.

# Objectif
Produire un rapport rigoureux, synthétique et exploitable qui reprend point par point les sujets abordés, dans l'ordre du déroulé réel de la réunion.
Le rapport doit permettre à une personne absente de comprendre précisément ce qui a été dit, décidé, demandé, reporté ou laissé ouvert.

# Contexte
Titre: {title}
Organisation: {org}
Source Drive: {source.get('webViewLink')}
Durée: {fmt_ts(result.duration)}
Langue: {result.language}
Diarisation: {result.diarization_mode}
Confiance mapping speakers: {result.speaker_mapping_confidence}
Speakers détectés: {', '.join(summary.get('speakers') or [])}
Détails identité speakers: {json.dumps(summary.get('speaker_identity_details') or [], ensure_ascii=False)}

# Structure obligatoire

## 1. Synthèse courte
- 8 à 12 puces maximum.
- Uniquement les points réellement structurants de la réunion.
- Ne pas remplacer le déroulé détaillé.

## 2. Déroulé chronologique détaillé
Créer des sections chronologiques couvrant toute la réunion, dans l'ordre.
Pour chaque sujet ou séquence, indiquer:
- **Horodatage**: plage approximative, ex. `[12:20–15:05]`.
- **Sujet abordé**: titre court et factuel.
- **Points clés évoqués**: puces précises, fidèles à la transcription.
- **Décisions / arbitrages**: seulement si explicitement dits. Sinon écrire `Aucune décision explicite`.
- **Actions / suites à donner**: avec responsable et échéance uniquement si explicitement mentionnés; sinon `Non précisé`.
- **Points ouverts / à clarifier**: questions, incertitudes, éléments à confirmer.

Le déroulé est la partie principale du rapport. Il doit couvrir l'ensemble de la réunion, pas seulement les passages les plus faciles.

## 3. Décisions et arbitrages consolidés
Tableau: `Décision/arbitrage | Contexte | Qui | Échéance | Horodatage | Niveau de certitude`.
Si rien n'est explicite, écrire `Aucune décision explicite détectée`.

## 4. Actions et suivis consolidés
Tableau: `Action | Responsable | Destinataire/section | Échéance | Statut | Horodatage`.
Ne jamais inventer de responsable ni d'échéance.

## 5. Points clés par thème
Regrouper les thèmes transverses: formation, bureau/région, PDS/RFS/RFR, cotisation Oxygène, plénières, communication, sections, calendrier, budget, partenaires, points de vigilance.
Ne garder que les thèmes réellement présents.

## 6. Glossaire / sigles CJD rencontrés
Lister les sigles réellement utilisés dans la réunion et leur sens probable d'après le contexte. Signaler `à confirmer` quand l'expansion n'est pas certaine.

## 7. Points à vérifier avant diffusion
Lister les passages ambigus, noms propres incertains, chiffres/téléphones/codes sensibles, ou points à valider humainement.

# Règles strictes
- Ne pas inventer.
- Ne pas faire de commentaire générique.
- Ne pas transformer la réunion en rapport commercial Robinswood.
- Garder un ton sobre, factuel, clair.
- Toujours préférer `Non précisé` ou `À confirmer` à une extrapolation.
- Conserver les acronymes CJD normalisés: CJD, JD, PDS, RFS, RFR, RER, PDR, RRR, VP, CND, TDR, PLEN, JDN, etc.
- Si la transcription fournie au modèle est tronquée, le signaler explicitement en tête du rapport.

# Transcription / extrait horodaté
{transcript_excerpt}
"""
    return f"""Tu es consultant senior Robinswood. Tu transformes une transcription brute d'entretien/audit en compte-rendu interne de très haute qualité, exploitable pour préparer un audit IA/organisation.

# Contexte
Titre: {title}
Organisation: {org}
Source Drive: {source.get('webViewLink')}
Durée: {fmt_ts(result.duration)}
Langue: {result.language}
Diarisation: {result.diarization_mode}
Confiance mapping speakers: {result.speaker_mapping_confidence}
Speakers détectés: {', '.join(summary.get('speakers') or [])}
Détails identité speakers: {json.dumps(summary.get('speaker_identity_details') or [], ensure_ascii=False)}

# Standard attendu Robinswood
Produis un Markdown en français, précis, dense, sans remplissage et sans inventer.
Le document doit être utile à Thibault/Robinswood pour:
- comprendre le contexte métier réel;
- identifier les processus et irritants opérationnels;
- repérer les tâches répétitives/faible valeur;
- préparer les entretiens suivants et le rapport d'audit;
- formuler des pistes d'automatisation IA concrètes mais prudentes.

# Structure obligatoire
1. Métadonnées et avertissement qualité court.
2. Synthèse exécutive en 6 à 10 puces: ce qu'il faut retenir vraiment.
3. Contexte métier et organisationnel: acteurs, rôle du participant, périmètre évoqué.
4. Processus / flux de travail décrits: sous forme de liste structurée, avec déclencheurs, outils, entrées/sorties quand disponibles.
5. Irritants, risques, pertes de temps, tâches répétitives ou faible valeur: classés par impact.
6. Opportunités d'automatisation / IA: tableau Markdown avec colonnes: Opportunité, Processus concerné, Valeur attendue, Données nécessaires, Risques/conditions, Priorité.
7. Points factuels importants et verbatims utiles: uniquement des citations ou quasi-citations sourcées par timestamp.
8. Questions ouvertes / informations à demander au prochain entretien.
9. Actions recommandées pour Robinswood avant la suite de l'audit.
10. Annexe courte: signaux faibles, ambiguïtés, limites de transcription/diarisation.

# Règles strictes
- Ne pas inventer de faits, noms, outils, montants ou décisions.
- Si une information manque, écrire “Non déterminé dans cet entretien”.
- Les opportunités IA doivent rester liées à ce qui est observé dans la transcription.
- Ne pas faire un résumé générique; extraire les détails métier.
- Si la transcription est tronquée dans le prompt, signale que le CR est basé sur l'extrait fourni et doit être consolidé sur transcription complète.
- Style Robinswood: sobre, opérationnel, exigeant, pas de hype IA.

# Transcription / extrait horodaté
{transcript_excerpt}
"""


def call_litellm_report(title: str, org: str, source: dict[str, Any], result: TranscriptionResult, summary: dict[str, Any]) -> str | None:
    env = load_env_file(COMPOSE_ENV)
    key = os.environ.get("LITELLM_MASTER_KEY") or env.get("LITELLM_MASTER_KEY") or env.get("BLOG_LLM_TOKEN")
    if not key:
        return None
    transcript_excerpt = _transcript_excerpt_for_report(result.paragraphs)
    prompt = _robinswood_report_prompt(title, org, source, result, summary, transcript_excerpt)
    payload = {
        "model": os.environ.get("RBW_TRANSCRIPTION_REPORT_MODEL") or env.get("RBW_TRANSCRIPTION_REPORT_MODEL") or DEFAULT_REPORT_MODEL,
        "messages": [
            {"role": "system", "content": "Tu rédiges des comptes-rendus d'audit Robinswood de qualité cabinet conseil. Markdown uniquement. Tu n'inventes rien."},
            {"role": "user", "content": prompt},
        ],
        "temperature": float(os.environ.get("RBW_TRANSCRIPTION_REPORT_TEMPERATURE", "0.15")),
        "max_tokens": int(os.environ.get("RBW_TRANSCRIPTION_REPORT_MAX_TOKENS", "5200")),
    }
    try:
        r = requests.post(LITELLM_URL, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, json=payload, timeout=int(os.environ.get("RBW_TRANSCRIPTION_REPORT_TIMEOUT_SECONDS", "300")))
        r.raise_for_status()
        content = str(r.json()["choices"][0]["message"]["content"]).strip()
        if len(content) > 800 and "Synthèse" in content:
            return content
    except Exception as exc:
        summary.setdefault("report_generation_errors", []).append(f"litellm_report_failed: {type(exc).__name__}: {str(exc)[:240]}")
    return None


def build_heuristic_report(title: str, org: str, source: dict[str, Any], result: TranscriptionResult, summary: dict[str, Any], actions: list[str], open_points: list[str], sensitive: list[str]) -> str:
    def bullets(items: list[str], fallback: str, limit: int = 12) -> str:
        return "\n".join(f"- {x}" for x in items[:limit]) if items else f"- {fallback}"
    # Prefer timestamped, information-rich excerpts across the meeting.
    paras = [p for p in result.paragraphs if len(str(p.get("text") or "")) > 60]
    picks = []
    if paras:
        idxs = sorted(set([0, len(paras)//5, 2*len(paras)//5, 3*len(paras)//5, 4*len(paras)//5, len(paras)-1]))
        for i in idxs:
            p = paras[i]
            picks.append(f"[{fmt_ts(float(p.get('start') or 0))}] {p.get('speaker')}: {str(p.get('text') or '').strip()}")
    return (
        f"# Compte-rendu d’entretien — {title}\n\n"
        f"## 1. Métadonnées et qualité\n\n"
        f"- **Organisation :** {org}\n- **Source :** {source.get('webViewLink')}\n- **Durée :** {fmt_ts(result.duration)}\n- **Langue :** {result.language}\n- **Diarisation :** {result.diarization_mode}\n- **Confiance speakers :** {result.speaker_mapping_confidence}\n- **Speakers :** {', '.join(summary.get('speakers') or []) or 'Non déterminé'}\n\n"
        f"> Compte-rendu généré en fallback local structuré, sans LLM. À consolider manuellement pour livraison ou rapport d’audit.\n\n"
        f"## 2. Synthèse exécutive\n\n{bullets(picks, 'Non déterminé dans cet entretien.', 8)}\n\n"
        f"## 3. Processus / flux de travail évoqués\n\n- Non déterminé automatiquement avec certitude. Reprendre la transcription horodatée pour cartographie détaillée.\n\n"
        f"## 4. Irritants, risques et tâches faible valeur\n\n{bullets(sensitive, 'Aucun irritant ou point sensible détecté automatiquement.', 10)}\n\n"
        f"## 5. Opportunités d’automatisation / IA\n\n| Opportunité | Processus concerné | Valeur attendue | Données nécessaires | Risques/conditions | Priorité |\n|---|---|---|---|---|---|\n| À qualifier | Non déterminé automatiquement | Gain de temps potentiel | Transcription complète + validation métier | Ne pas extrapoler sans entretien complémentaire | À qualifier |\n\n"
        f"## 6. Décisions et actions candidates\n\n{bullets(actions, 'Aucune action détectée automatiquement.', 12)}\n\n"
        f"## 7. Questions ouvertes\n\n{bullets(open_points, 'Aucune question ouverte détectée automatiquement.', 12)}\n\n"
        f"## 8. Actions recommandées Robinswood\n\n- Relire la transcription complète.\n- Compléter la cartographie des processus avec le participant.\n- Valider les irritants et volumes avant toute proposition d’automatisation.\n\n"
        f"## 9. Annexe — limites\n\n- Les noms de speakers ne sont utilisés que si l’indice ou le profil vocal est suffisamment explicite.\n- Ce fallback ne remplace pas le compte-rendu LLM Robinswood-grade.\n"
    )


def write_artifacts(
    job_dir: Path,
    source: dict[str, Any],
    title: str,
    org: str,
    result: TranscriptionResult,
    option_a_voice: dict[str, Any] | None = None,
) -> dict[str, Path]:
    job_dir.mkdir(parents=True, exist_ok=True)
    speakers = sorted({str(p.get("speaker") or "?") for p in result.paragraphs})
    actions, open_points, sensitive = extract_candidates(result.paragraphs)
    work_event_candidates = extract_work_event_candidates(result.paragraphs)
    summary = {
        "title": title, "date": datetime.now().strftime("%d/%m/%Y"), "organization_hint": org,
        "source_drive_file_id": source.get("id"), "source_drive_url": source.get("webViewLink"),
        "language": result.language, "duration_seconds": round(result.duration, 2),
        "paragraphs": len(result.paragraphs), "speakers": speakers, "diarization_mode": result.diarization_mode,
        "speaker_mapping_confidence": result.speaker_mapping_confidence,
        "speaker_identity_details": result.speaker_identity_details or [],
        "option_a_voice": ({
            "status": option_a_voice.get("status"),
            "profile_version": option_a_voice.get("profile_version"),
            "profile_status": option_a_voice.get("profile_status"),
            "speaker_id": option_a_voice.get("speaker_id"),
            "classification_counts": option_a_voice.get("classification_counts") or {},
            "paragraph_classification_counts": option_a_voice.get("paragraph_classification_counts") or {},
            "review_required": option_a_voice.get("review_required", True),
            "error": option_a_voice.get("error"),
            "method": "CAMPPlus + ERes2Net probabilistic consensus",
            "attribution_is_factual": False,
            "internal_only": True,
            "allowed_for_cloning_or_synthesis": False,
        } if option_a_voice else None),
        "actions_candidates": actions, "open_points_candidates": open_points, "sensitive_points_candidates": sensitive,
        "decision_candidates": work_event_candidates.get("decisions", []),
        "data_request_candidates": work_event_candidates.get("data_requests", []),
        "quality_notes": result.quality_notes or ["Transcription produite côté serveur OSS par faster-whisper/CTranslate2."],
        "transcription_quality": result.transcription_quality or {},
        "contextual_glossary": ((result.transcription_quality or {}).get("cjd_glossary") if isinstance(result.transcription_quality, dict) else {}),
        "generated_at": now_iso(),
    }
    transcription = job_dir / f"{slug(title)}_transcription.txt"
    report = job_dir / f"{slug(title)}_compte-rendu.md"
    summary_path = job_dir / f"{slug(title)}_summary.json"
    lines = [f"{summary['date']} - {title}", "=" * 72, f"Organisation : {org}", f"Source Drive : {source.get('webViewLink')}", f"Durée : {fmt_ts(result.duration)} | Langue : {result.language} | Mode : {result.diarization_mode}", f"Speakers : {', '.join(speakers) if speakers else 'À identifier'}", ""]
    for p in result.paragraphs:
        lines.append(f"[{fmt_ts(float(p.get('start') or 0))} -> {fmt_ts(float(p.get('end') or 0))}] {p.get('speaker') or 'Speaker ?'}: {str(p.get('text') or '').strip()}")
    transcription.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report_md = call_litellm_report(title, org, source, result, summary)
    if report_md:
        summary["report_generation_mode"] = "litellm_robinswood_audit_v1"
    else:
        summary["report_generation_mode"] = "heuristic_robinswood_fallback_v2"
        report_md = build_heuristic_report(title, org, source, result, summary, actions, open_points, sensitive)
    report.write_text(report_md.strip() + "\n", encoding="utf-8")
    write_json(summary_path, summary)
    artifacts = {"transcription": transcription, "report": report, "summary": summary_path}
    if option_a_voice:
        for key, value in (option_a_voice.get("artifacts") or {}).items():
            path = Path(str(value))
            if path.exists():
                artifacts[key] = path
    return artifacts


def sellsy_paths() -> list[Path]:
    return [
        Path.home() / ".craft-agent/workspaces/my-workspace-2/sources/comptabilite/server.js",
        Path.home() / ".craft-agent/workspaces/my-workspace-2/sources/sellsy/server.js",
        Path("/home/craft/.craft-agent/workspaces/my-workspace-2/sources/sellsy/server.js"),
    ]


def parse_sellsy_credentials() -> tuple[str, str] | None:
    for p in sellsy_paths():
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8")
        cid = re.search(r"SELLSY_CLIENT_ID\s*=\s*['\"]([^'\"]+)", text)
        sec = re.search(r"SELLSY_CLIENT_SECRET\s*=\s*['\"]([^'\"]+)", text)
        if cid and sec:
            return cid.group(1), sec.group(1)
    return None


class Sellsy:
    def __init__(self) -> None:
        creds = parse_sellsy_credentials()
        if not creds:
            raise RuntimeError("Credentials Sellsy introuvables")
        self.client_id, self.client_secret = creds
        self.token = None
        self.expires = datetime.now()

    def access(self) -> str:
        if self.token and datetime.now() < self.expires - timedelta(minutes=1):
            return self.token
        r = requests.post("https://login.sellsy.com/oauth2/access-tokens", headers={"Content-Type": "application/x-www-form-urlencoded"}, data={"grant_type": "client_credentials", "client_id": self.client_id, "client_secret": self.client_secret}, timeout=30)
        r.raise_for_status(); data = r.json(); self.token = data["access_token"]; self.expires = datetime.now() + timedelta(seconds=int(data.get("expires_in", 3600))); return self.token

    def req(self, method: str, endpoint: str, body: dict[str, Any] | None = None) -> Any:
        r = requests.request(method, f"https://api.sellsy.com/v2{endpoint}", headers={"Authorization": f"Bearer {self.access()}", "Content-Type": "application/json"}, json=body, timeout=60)
        if not r.ok: raise RuntimeError(f"Sellsy {method} {endpoint} -> {r.status_code}: {r.text[:500]}")
        return r.json() if r.text.strip() else {}

    def search_company(self, name: str) -> dict[str, Any] | None:
        data = self.req("GET", "/search?" + urlencode({"q": name, "limit": 10}))
        for item in data.get("data", []):
            obj = item.get("object") or {}
            if obj.get("type") == "company": return {"id": obj.get("id"), "name": item.get("name")}
        return None

    def create_company(self, name: str, note: str) -> dict[str, Any]:
        return self.req("POST", "/companies", {"name": name, "type": "prospect", "note": note})

    def create_opportunity(self, name: str, company_id: int, note: str) -> dict[str, Any]:
        return self.req("POST", "/opportunities", {"name": name[:180], "pipeline": 48648, "step": 345681, "related": [{"type": "company", "id": int(company_id)}], "probability": 50, "note": note})


ATRIA_AUDIT_AUDIO_FOLDER_ID = os.environ.get("RBW_ATRIA_AUDIT_AUDIO_FOLDER_ID", "1GOTePpy3Yq34XysODu63DX47cmNjx7Kc")
ATRIA_AUDIT_TRANSCRIPTIONS_FOLDER_ID = os.environ.get("RBW_ATRIA_AUDIT_TRANSCRIPTIONS_FOLDER_ID", "1EgO6AzNuB7OTobwPgqJk62xY_qUWhHXu")
ATRIA_AUDIT_NOTES_FOLDER_ID = os.environ.get("RBW_ATRIA_AUDIT_NOTES_FOLDER_ID", "1KdGPVmzx3DgQuWWcvp5KSeRufyLRwiWn")


def _drive_id_from_url(url: str | None) -> str | None:
    if not url:
        return None
    m = re.search(r"/d/([A-Za-z0-9_-]+)", url) or re.search(r"/folders/([A-Za-z0-9_-]+)", url) or re.search(r"id=([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else None


def route_atria_audit_artifacts(drive: Drive, item: dict[str, Any]) -> dict[str, Any]:
    """Copy Atria audio/transcription/report/summary into Audit/Atria folders.

    Idempotent by target filename. This is a Drive-side filing step performed by
    the OSS worker; it does not retranscribe and does not delete/move source files.
    """
    name = str(item.get("name") or "")
    title = str(item.get("title") or title_from_name(name))
    org = str(item.get("organization_hint") or "")
    if "atria" not in f"{name} {title} {org}".lower():
        return {"status": "skipped_not_atria"}
    routed: dict[str, Any] = {"status": "ok", "routed_at": now_iso(), "items": []}
    source_id = item.get("drive_file_id")
    if source_id:
        copied = drive.copy_file(str(source_id), ATRIA_AUDIT_AUDIO_FOLDER_ID, name)
        routed["items"].append({"kind": "audio", "name": name, "id": copied.get("id"), "url": copied.get("webViewLink"), "alreadyExisted": copied.get("alreadyExisted")})
    tx_id = _drive_id_from_url(item.get("drive_transcription_url"))
    if tx_id:
        tx_name = f"{title} - transcription.txt"
        copied = drive.copy_file(tx_id, ATRIA_AUDIT_TRANSCRIPTIONS_FOLDER_ID, tx_name)
        routed["items"].append({"kind": "transcription", "name": tx_name, "id": copied.get("id"), "url": copied.get("webViewLink"), "alreadyExisted": copied.get("alreadyExisted")})
    report_id = _drive_id_from_url(item.get("drive_report_doc_url"))
    if report_id:
        report_name = f"{title} - Compte-rendu OSS"
        copied = drive.copy_file(report_id, ATRIA_AUDIT_NOTES_FOLDER_ID, report_name)
        routed["items"].append({"kind": "report", "name": report_name, "id": copied.get("id"), "url": copied.get("webViewLink"), "alreadyExisted": copied.get("alreadyExisted")})
    summary_id = _drive_id_from_url(item.get("drive_summary_url"))
    if summary_id:
        summary_name = f"{title} - synthèse.json"
        copied = drive.copy_file(summary_id, ATRIA_AUDIT_NOTES_FOLDER_ID, summary_name)
        routed["items"].append({"kind": "summary", "name": summary_name, "id": copied.get("id"), "url": copied.get("webViewLink"), "alreadyExisted": copied.get("alreadyExisted")})
    return routed


def repair_audit_routing(manifest: dict[str, Any], drive: Drive) -> dict[str, Any]:
    processed = manifest.get("processed") or {}
    repaired = []
    errors = []
    for key, item in processed.items():
        try:
            if "atria" not in f"{item.get('name','')} {item.get('title','')} {item.get('organization_hint','')}".lower():
                continue
            routing = route_atria_audit_artifacts(drive, item)
            item["audit_folder_routing"] = routing
            repaired.append({"key": key, "name": item.get("name"), "routing": routing})
        except Exception as exc:
            errors.append({"key": key, "name": item.get("name"), "error": str(exc)[:500]})
    _write_manifest_mirror(MANIFEST, manifest)
    return {"generated_at": now_iso(), "status": "ok" if not errors else "partial_error", "repaired_count": len(repaired), "repaired": repaired, "errors": errors}


def build_sellsy_note(title: str, summary: dict[str, Any], urls: dict[str, str]) -> str:
    def html_list(items, fallback):
        return "<ul>" + "".join(f"<li>{str(x)}</li>" for x in (items or [])[:8]) + (f"<li>{fallback}</li>" if not items else "") + "</ul>"
    return f"""
<h3>📄 Documents</h3><ul>
<li><a href="{urls.get('report','')}"><b>Compte-rendu complet (Google Doc)</b></a></li>
<li><a href="{urls.get('transcription','')}"><b>Transcription brute (Drive)</b></a> — {summary.get('paragraphs')} paragraphes</li>
<li><a href="{urls.get('summary','')}"><b>Résumé JSON technique</b></a></li>
</ul>
<h3>🧭 Résumé opérationnel</h3>
<p><b>Sujet principal :</b> {title}</p>
<p><b>Actions convenues / candidates :</b></p>{html_list(summary.get('actions_candidates'), 'À confirmer après relecture')}
<p><b>Points ouverts :</b></p>{html_list(summary.get('open_points_candidates'), 'À confirmer')}
<p><b>Points confidentiels / sensibles :</b></p>{html_list(summary.get('sensitive_points_candidates'), 'Aucun détecté automatiquement')}
<p><b>Statut :</b> Qualification / documentation automatique depuis audio Drive.</p>
<p><i>Qualité :</i> {summary.get('diarization_mode')} ; speakers non nommés tant que non confirmés.</p>
""".strip()


def work_api_paths() -> list[Path]:
    return [
        Path(os.environ.get("RBW_WORK_API_ENV_FILE", "")) if os.environ.get("RBW_WORK_API_ENV_FILE") else None,
        Path("/srv/rbw-agents-oss/secrets/work-api.env"),
        Path("/srv/rbw-agents-oss/config/secrets/work-api.env"),
    ]


def work_api_config() -> tuple[str | None, str]:
    base_url = os.environ.get("RBW_WORK_API_BASE_URL", "https://rbw.ovh/api/v1").rstrip("/")
    api_key = os.environ.get("RBW_WORK_API_KEY")
    if api_key:
        return api_key, base_url
    for maybe_path in work_api_paths():
        if not maybe_path:
            continue
        path = Path(maybe_path)
        env = load_env_file(path)
        if env.get("RBW_WORK_API_BASE_URL"):
            base_url = env["RBW_WORK_API_BASE_URL"].rstrip("/")
        if env.get("RBW_WORK_API_KEY"):
            return env["RBW_WORK_API_KEY"], base_url
    return None, base_url


def work_candidate_payload(items: Any) -> list[Any]:
    if not isinstance(items, list):
        return []
    return items[:25]


def sync_work_transcription(source_key: str, source: dict[str, Any], title: str, org: str, summary: dict[str, Any], urls: dict[str, str], *, force_rematch: bool = False) -> dict[str, Any]:
    if os.environ.get("RBW_TRANSCRIPTION_WORK_SYNC_ENABLED", "1") in {"0", "false", "False", "no"}:
        return {"status": "skipped_disabled"}
    api_key, base_url = work_api_config()
    if not api_key:
        return {"status": "skipped_missing_config", "baseUrl": base_url}
    payload = {
        "sourceKey": f"drive-audio:{source_key}",
        "sourceSystem": "oss-drive-audio-transcription",
        "sourceDriveFileId": source.get("id"),
        "title": title,
        "organizationHint": org,
        "sourceUrl": source.get("webViewLink"),
        "driveFolderUrl": urls.get("folder"),
        "driveTranscriptionUrl": urls.get("transcription"),
        "driveReportDocUrl": urls.get("report"),
        "driveSummaryUrl": urls.get("summary"),
        "language": summary.get("language"),
        "durationSeconds": summary.get("duration_seconds"),
        "diarizationMode": summary.get("diarization_mode"),
        "speakers": summary.get("speakers") or [],
        "speakerIdentityDetails": summary.get("speaker_identity_details") or [],
        "actionCandidates": work_candidate_payload(summary.get("actions_candidates")),
        "openPointCandidates": work_candidate_payload(summary.get("open_points_candidates")),
        "sensitivePointCandidates": work_candidate_payload(summary.get("sensitive_points_candidates")),
        "decisionCandidates": work_candidate_payload(summary.get("decision_candidates")),
        "dataRequestCandidates": work_candidate_payload(summary.get("data_request_candidates")),
        "rawSummary": summary,
    }
    if force_rematch:
        payload["forceRematch"] = True
    try:
        r = requests.post(
            f"{base_url}/conseil/transcription-ingestions",
            headers={"X-API-Key": api_key, "Content-Type": "application/json"},
            json=payload,
            timeout=int(os.environ.get("RBW_WORK_API_TIMEOUT_SECONDS", "60")),
        )
        body: Any
        try:
            body = r.json()
        except Exception:
            body = {"text": r.text[:500]}
        if r.status_code >= 400:
            return {"status": "error", "httpStatus": r.status_code, "error": body}
        ingestion = body.get("ingestion") or {}
        engagement = body.get("engagement") or {}
        meeting = body.get("meeting") or {}
        return {
            "status": body.get("status") or "ok",
            "httpStatus": r.status_code,
            "ingestionId": ingestion.get("id"),
            "ingestionMatchStatus": ingestion.get("matchStatus"),
            "engagementId": engagement.get("id") or ingestion.get("engagementId"),
            "meetingId": meeting.get("id") or ingestion.get("meetingId"),
            "createdCounts": ingestion.get("createdCounts"),
            "matchCandidates": body.get("matchCandidates") or [],
            "workProjectCandidates": body.get("workProjectCandidates") or [],
        }
    except Exception as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:500]}"}


def summary_from_processed_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": item.get("title") or title_from_name(item.get("name", "audio")),
        "organization_hint": item.get("organization_hint") or infer_org(item.get("name", ""), item.get("title", "")),
        "source_drive_file_id": item.get("drive_file_id"),
        "source_drive_url": item.get("source_url"),
        "language": item.get("language"),
        "duration_seconds": item.get("duration_seconds"),
        "diarization_mode": item.get("diarization_mode"),
        "speakers": item.get("speakers") or [],
        "speaker_identity_details": item.get("speaker_identity_details") or [],
        "actions_candidates": item.get("actions_candidates") or [],
        "open_points_candidates": item.get("open_points_candidates") or [],
        "sensitive_points_candidates": item.get("sensitive_points_candidates") or [],
        "decision_candidates": item.get("decision_candidates") or [],
        "data_request_candidates": item.get("data_request_candidates") or [],
        "legacy_manifest_item": True,
        "processed_at": item.get("processed_at"),
        "sellsy_sync_status": item.get("sellsy_sync_status"),
        "sellsy_company_id": item.get("sellsy_company_id"),
        "sellsy_opportunity_id": item.get("sellsy_opportunity_id"),
    }


def sync_existing_work_items(manifest: dict[str, Any], *, force: bool = False, limit: int = 50, retry_errors_only: bool = False) -> dict[str, Any]:
    processed = manifest.get("processed") or {}
    backfilled: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    max_recovery_attempts = int(os.environ.get("RBW_TRANSCRIPTION_WORK_SYNC_RECOVERY_MAX_ATTEMPTS", "2"))
    for key, item in list(processed.items()):
        existing_sync = item.get("work_sync") if isinstance(item.get("work_sync"), dict) else None
        existing_status = str((existing_sync or {}).get("status") or "")
        recovery_attempts = int(item.get("work_sync_recovery_attempts") or 0)
        if not force:
            if retry_errors_only and existing_status != "error":
                skipped.append({"key": key, "name": item.get("name"), "reason": "not_error_recovery_candidate", "status": existing_status or None})
                continue
            if existing_status and existing_status != "error":
                skipped.append({"key": key, "name": item.get("name"), "reason": "already_has_terminal_work_sync", "status": existing_status})
                continue
            if existing_status == "error" and recovery_attempts >= max_recovery_attempts:
                skipped.append({"key": key, "name": item.get("name"), "reason": "work_sync_recovery_attempt_limit", "status": existing_status, "attempts": recovery_attempts})
                continue
        if len(backfilled) >= limit:
            skipped.append({"key": key, "name": item.get("name"), "reason": "limit_reached"})
            continue
        try:
            title = item.get("title") or title_from_name(item.get("name", "audio"))
            org = item.get("organization_hint") or infer_org(item.get("name", ""), title)
            source = {"id": item.get("drive_file_id") or str(key).split("::", 1)[0], "webViewLink": item.get("source_url")}
            urls = {
                "folder": item.get("drive_folder_url") or "",
                "transcription": item.get("drive_transcription_url") or "",
                "report": item.get("drive_report_doc_url") or "",
                "summary": item.get("drive_summary_url") or "",
            }
            summary = summary_from_processed_item(item)
            result = sync_work_transcription(key, source, title, org, summary, urls, force_rematch=force)
            item["work_sync"] = result
            item["work_sync_backfilled_at"] = now_iso()
            if existing_status == "error":
                item["work_sync_recovery_attempts"] = recovery_attempts + 1
                item["work_sync_recovery_last_at"] = now_iso()
                if str(result.get("status") or "") != "error":
                    item["work_sync_recovered_at"] = now_iso()
            backfilled.append({
                "key": key,
                "name": item.get("name"),
                "title": title,
                "organization_hint": org,
                "work_sync": result,
            })
        except Exception as exc:
            err = {"key": key, "name": item.get("name"), "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
            item["work_sync"] = {"status": "error", "error": err["error"]}
            errors.append(err)
    _write_manifest_mirror(MANIFEST, manifest)
    result_errors = [row for row in backfilled if str((row.get("work_sync") or {}).get("status") or "") == "error"]
    return {
        "generated_at": now_iso(),
        "status": "ok" if not errors and not result_errors else "partial_error",
        "mode": "retry_work_errors_only" if retry_errors_only else "sync_work_existing",
        "processed": [],
        "work_sync_backfilled": backfilled,
        "backfilled_count": len(backfilled),
        "recovered_count": sum(1 for row in backfilled if str((row.get("work_sync") or {}).get("status") or "") != "error"),
        "retry_error_count": len(result_errors),
        "skipped": skipped,
        "errors": errors,
    }

def write_work_unmatched_classification(manifest: dict[str, Any]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for source_key, item in (manifest.get("processed") or {}).items():
        work_sync = item.get("work_sync") if isinstance(item.get("work_sync"), dict) else {}
        if str(work_sync.get("status") or "") != "unmatched":
            continue
        project_candidates = work_sync.get("workProjectCandidates") if isinstance(work_sync.get("workProjectCandidates"), list) else []
        match_candidates = work_sync.get("matchCandidates") if isinstance(work_sync.get("matchCandidates"), list) else []
        if len(project_candidates) == 1:
            classification = "project_candidate_requires_explicit_mapping"
        elif len(project_candidates) > 1:
            classification = "ambiguous_project_candidates"
        elif match_candidates:
            classification = "engagement_candidate_without_project_mapping"
        else:
            classification = "no_project_or_engagement_candidate"
        rows.append({
            "sourceKeySha256": hashlib.sha256(str(source_key).encode("utf-8")).hexdigest(),
            "ingestionId": work_sync.get("ingestionId"),
            "classification": classification,
            "projectCandidateCount": len(project_candidates),
            "matchCandidateCount": len(match_candidates),
            "projectCandidateSlugs": [str(candidate.get("slug")) for candidate in project_candidates if isinstance(candidate, dict) and candidate.get("slug")],
            "automaticReplayAllowed": False,
            "automaticProjectMappingAllowed": False,
            "editorialMemoryEligible": False,
            "voiceCloneEligible": False,
        })
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row["classification"])
        counts[key] = counts.get(key, 0) + 1
    payload = {
        "generatedAt": now_iso(),
        "contractVersion": "plaud-work-unmatched-classification-v1",
        "status": "classified_controlled_unmatched" if rows else "no_unmatched_items",
        "ok": True,
        "summary": f"Work transcription ingestions classified without replay: unmatched={len(rows)}",
        "counts": {"unmatched": len(rows), "byClassification": counts},
        "items": rows,
        "guards": {"readOnlyClassification": True, "automaticReplayAllowed": False, "automaticProjectMappingAllowed": False, "sourceNamesOrTranscriptContentExposed": False},
        "nextStep": "Review only explicit project-candidate rows; create or select a project mapping before any targeted rematch. Rows without a candidate remain accepted unmatched records.",
    }
    write_json(WORK_UNMATCHED_JSON, payload)
    lines = ["# Work unmatched transcription classification", "", f"Generated: {payload['generatedAt']}", f"Status: **{payload['status']}**", f"Unmatched: **{len(rows)}**", "", "No ingestion was replayed and no project mapping was applied.", "", "## Classification counts"]
    lines.extend([f"- {name}: {count}" for name, count in sorted(counts.items())] or ["- None"])
    WORK_UNMATCHED_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return payload


def _parse_existing_timestamp(value: str) -> float:
    parts = [int(part) for part in value.strip().split(":")]
    if len(parts) == 2:
        return float(parts[0] * 60 + parts[1])
    if len(parts) == 3:
        return float(parts[0] * 3600 + parts[1] * 60 + parts[2])
    raise ValueError(f"Unsupported timestamp: {value}")


def _parse_existing_transcription(path: Path) -> list[dict[str, Any]]:
    pattern = re.compile(r"^\[(\d{2}:\d{2}(?::\d{2})?)\s*->\s*(\d{2}:\d{2}(?::\d{2})?)\]\s*([^:]+):\s*(.*)$")
    paragraphs: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line.strip())
        if not match:
            continue
        paragraphs.append({
            "speaker": match.group(3).strip() or "Speaker ?",
            "start": _parse_existing_timestamp(match.group(1)),
            "end": _parse_existing_timestamp(match.group(2)),
            "text": match.group(4).strip(),
        })
    if not paragraphs:
        raise RuntimeError(f"No timestamped paragraphs parsed from {path}")
    return paragraphs


def _artifact_dir_for_file_id(file_id: str) -> Path:
    candidates = [path for path in ARTIFACTS.glob(f"*-{file_id}") if path.is_dir()]
    if not candidates:
        raise FileNotFoundError(f"No artifact directory for Drive file {file_id}")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def _find_or_download_processed_audio(item: dict[str, Any], drive: Drive) -> Path:
    file_id = str(item.get("drive_file_id") or "")
    if not file_id:
        raise ValueError("Processed item has no drive_file_id")
    candidates = [path for path in DOWNLOADS.glob(f"{file_id}_*") if path.is_file()]
    if candidates:
        return max(candidates, key=lambda path: path.stat().st_mtime)
    local_audio = DOWNLOADS / f"{file_id}_{slug(item.get('name') or 'audio')}"
    drive.download(file_id, local_audio)
    return local_audio


def _drive_folder_id_from_url(url: str | None) -> str | None:
    match = re.search(r"/folders/([^/?#]+)", str(url or ""))
    return match.group(1) if match else None


def _upload_companion_idempotent(drive: Drive, path: Path, folder_id: str, target_name: str) -> dict[str, Any]:
    existing = drive.find_child(folder_id, target_name)
    if existing:
        return {"status": "existing", "id": existing.get("id"), "name": existing.get("name"), "webViewLink": existing.get("webViewLink")}
    uploaded = drive.upload(path, folder_id, name=target_name)
    return {"status": "uploaded", "id": uploaded.get("id"), "name": uploaded.get("name"), "webViewLink": uploaded.get("webViewLink")}


def backfill_option_a_existing(
    manifest: dict[str, Any],
    drive: Drive,
    *,
    file_ids: list[str],
    limit: int,
    upload: bool,
    force: bool,
) -> dict[str, Any]:
    """Add Option A to existing meetings without retranscription or CRM/Work mutation."""
    targets = {value.strip() for raw in file_ids for value in raw.split(",") if value.strip()}
    profile_path = Path(os.environ.get("RBW_TRANSCRIPTION_OPTION_A_PROFILE", "/srv/rbw-agents-oss/voice-profiles/thibault/v1/profile.json"))
    profile_payload = read_json(profile_path, {})
    profile_version = str(profile_payload.get("version") or "unknown")
    backfilled: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    processed = manifest.get("processed") or {}
    ordered = sorted(processed.items(), key=lambda row: str((row[1] or {}).get("processed_at") or ""), reverse=True)
    for key, item in ordered:
        file_id = str(item.get("drive_file_id") or str(key).split("::", 1)[0])
        if targets and file_id not in targets:
            continue
        previous = item.get("option_a_voice_backfill") if isinstance(item.get("option_a_voice_backfill"), dict) else {}
        if not force and previous.get("status") == "ok" and previous.get("profile_version") == profile_version:
            skipped.append({"drive_file_id": file_id, "name": item.get("name"), "reason": "already_backfilled_same_profile"})
            continue
        if len(backfilled) >= max(1, limit):
            skipped.append({"drive_file_id": file_id, "name": item.get("name"), "reason": "limit_reached"})
            continue
        try:
            job_dir = _artifact_dir_for_file_id(file_id)
            transcripts = sorted(job_dir.glob("*_transcription.txt"))
            summaries = sorted(job_dir.glob("*_summary.json"))
            if not transcripts or not summaries:
                raise FileNotFoundError(f"Canonical transcript/summary missing in {job_dir}")
            transcript_path = transcripts[0]
            summary_path = summaries[0]
            paragraphs = _parse_existing_transcription(transcript_path)
            audio_path = _find_or_download_processed_audio(item, drive)
            title = str(item.get("title") or title_from_name(item.get("name") or "audio"))
            option_a = _run_option_a_voice(audio_path, paragraphs, job_dir, title, force=True)
            if not option_a or option_a.get("status") != "ok":
                raise RuntimeError(str((option_a or {}).get("error") or "Option A did not return ok"))
            annotated = option_a.get("paragraphs") or paragraphs
            companion = job_dir / f"{slug(title)}_transcription-option-a.txt"
            lines = [
                f"{datetime.now().strftime('%d/%m/%Y')} - {title} — identification Option A",
                "=" * 72,
                f"Source Drive : {item.get('source_url')}",
                f"Profil : {option_a.get('profile_version')} ({option_a.get('profile_status')})",
                "Attribution probabiliste : Thibault (probable) / autre ou inconnu. Revue humaine requise.",
                "",
            ]
            for paragraph in annotated:
                speaker = "Thibault (probable)" if paragraph.get("speaker_identity_candidate") == "thibault_high_confidence" else (paragraph.get("speaker") or "Speaker ?")
                lines.append(f"[{fmt_ts(float(paragraph.get('start') or 0))} -> {fmt_ts(float(paragraph.get('end') or 0))}] {speaker}: {str(paragraph.get('text') or '').strip()}")
            companion.write_text("\n".join(lines) + "\n", encoding="utf-8")

            backup_dir = ROOT / "option-a-backfill-backups" / datetime.now().strftime("%Y%m%d-%H%M%S") / file_id
            backup_dir.mkdir(parents=True, exist_ok=True)
            (backup_dir / summary_path.name).write_bytes(summary_path.read_bytes())
            summary = read_json(summary_path, {})
            option_summary = {
                "status": option_a.get("status"),
                "profile_version": option_a.get("profile_version"),
                "profile_status": option_a.get("profile_status"),
                "speaker_id": option_a.get("speaker_id"),
                "classification_counts": option_a.get("classification_counts") or {},
                "paragraph_classification_counts": option_a.get("paragraph_classification_counts") or {},
                "review_required": option_a.get("review_required", True),
                "method": "CAMPPlus + ERes2Net direct paragraph scoring with window fallback",
                "attribution_is_factual": False,
                "internal_only": True,
                "allowed_for_cloning_or_synthesis": False,
                "backfilled_without_retranscription": True,
                "backfilled_at": now_iso(),
            }
            summary["option_a_voice"] = option_summary
            summary["speaker_mapping_confidence"] = "two_model_onnx_probabilistic_unvalidated"
            summary["speakers"] = sorted({str(p.get("speaker") or "?") for p in annotated})
            summary["speaker_identity_details"] = [
                detail for detail in (summary.get("speaker_identity_details") or [])
                if detail.get("source") != "option_a_two_model_onnx_probabilistic"
            ] + [{
                "speaker": "Thibault",
                "source": "option_a_two_model_onnx_probabilistic",
                "profile_version": option_a.get("profile_version"),
                "profile_status": option_a.get("profile_status"),
                "classification_counts": option_a.get("classification_counts") or {},
                "paragraph_classification_counts": option_a.get("paragraph_classification_counts") or {},
                "review_required": option_a.get("review_required", True),
                "attribution_is_factual": False,
            }]
            write_json(summary_path, summary)

            local_artifacts = {"option_a_transcription": companion, **{name: Path(path) for name, path in (option_a.get("artifacts") or {}).items()}}
            drive_results: dict[str, Any] = {}
            if upload:
                folder_id = _drive_folder_id_from_url(item.get("drive_folder_url"))
                if not folder_id:
                    raise RuntimeError("Cannot resolve destination folder ID from drive_folder_url")
                upload_names = {
                    "option_a_transcription": f"{title} - Transcription identifiée Option A.txt",
                    "voice_segments": f"{title} - Segments voix Option A.json",
                    "thibault_text": f"{title} - Extraits Thibault.txt",
                    "voice_review": f"{title} - Revue voix Option A.jsonl",
                }
                for artifact_name, target_name in upload_names.items():
                    if artifact_name in local_artifacts:
                        drive_results[artifact_name] = _upload_companion_idempotent(drive, local_artifacts[artifact_name], folder_id, target_name)
            record = {
                "status": "ok",
                "backfilled_at": now_iso(),
                "profile_version": option_a.get("profile_version"),
                "profile_status": option_a.get("profile_status"),
                "classification_counts": option_a.get("classification_counts") or {},
                "paragraph_classification_counts": option_a.get("paragraph_classification_counts") or {},
                "paragraphs": len(annotated),
                "local_artifacts": {name: str(path) for name, path in local_artifacts.items()},
                "drive_artifacts": drive_results,
                "upload_requested": upload,
                "retranscription": False,
                "sellsy_mutations": 0,
                "work_mutations": 0,
                "allowed_for_cloning_or_synthesis": False,
                "summary_backup": str(backup_dir / summary_path.name),
            }
            item["option_a_voice"] = option_summary
            item["speaker_mapping_confidence"] = summary.get("speaker_mapping_confidence")
            item["speaker_identity_details"] = summary.get("speaker_identity_details") or []
            item["speakers"] = summary.get("speakers") or []
            item["option_a_voice_backfill"] = record
            _write_manifest_mirror(MANIFEST, manifest)
            backfilled.append({"drive_file_id": file_id, "name": item.get("name"), **record})
        except Exception as exc:
            error = {"drive_file_id": file_id, "name": item.get("name"), "error": f"{type(exc).__name__}: {str(exc)[:700]}"}
            item["option_a_voice_backfill"] = {"status": "error", "attempted_at": now_iso(), "error": error["error"], "profile_version": profile_version}
            _write_manifest_mirror(MANIFEST, manifest)
            errors.append(error)
    report = {
        "generated_at": now_iso(),
        "status": "ok" if not errors else ("partial_error" if backfilled else "error"),
        "mode": "option_a_backfill_existing",
        "profile_version": profile_version,
        "requested_file_ids": sorted(targets),
        "upload_requested": upload,
        "backfilled_count": len(backfilled),
        "backfilled": backfilled,
        "skipped": skipped,
        "errors": errors,
        "retranscriptions": 0,
        "sellsy_mutations": 0,
        "work_mutations": 0,
    }
    write_json(ROOT / "option-a-voice-backfill-last.json", report)
    return report


def processed_key(f: dict[str, Any]) -> str:
    return f"{f.get('id')}::{f.get('md5Checksum') or f.get('modifiedTime')}::{f.get('size')}"


async def process(args) -> dict[str, Any]:
    manifest = read_json(MANIFEST, {"processed": {}, "seen": {}})
    option_a_regression = _run_option_a_regression_gate()
    drive = Drive()
    files = drive.walk_audio(args.source_folder_id, recursive=not args.no_recursive)
    new_files = [f for f in files if processed_key(f) not in (manifest.get("processed") or {})]
    processed_history = list((manifest.get("processed") or {}).values())
    report: dict[str, Any] = {"generated_at": now_iso(), "source_folder_id": args.source_folder_id, "output_parent_id": args.output_parent_id, "audio_detected": len(files), "new_detected": len(new_files), "processed": [], "processed_count_total": len(processed_history), "processed_history": processed_history, "skipped": [], "errors": [], "runtime": {"platform": platform.platform(), "machine": platform.machine(), "raw_mlx_capable": raw_mlx_capable(), "server_engine": "faster-whisper", "server_engine_available": server_engine_available(), "hf_token_present": bool(os.environ.get("HF_TOKEN")), "option_a_regression": option_a_regression, "option_a_voice_enabled_for_run": _env_enabled("RBW_TRANSCRIPTION_OPTION_A_VOICE_ENABLED", False)}}
    for f in files:
        if processed_key(f) in (manifest.get("processed") or {}):
            report["skipped"].append({"name": f.get("name"), "reason": "already_processed"})
    if args.scan_only:
        report["status"] = "scan_only"
        return report
    recovery_limit = int(os.environ.get("RBW_TRANSCRIPTION_WORK_SYNC_RECOVERY_LIMIT", "2"))
    work_recovery = sync_existing_work_items(manifest, force=False, limit=recovery_limit, retry_errors_only=True)
    report["work_sync_recovery"] = {
        "status": work_recovery.get("status"),
        "attempted": work_recovery.get("backfilled_count"),
        "recovered": work_recovery.get("recovered_count"),
        "stillError": work_recovery.get("retry_error_count"),
        "limit": recovery_limit,
    }
    if not new_files and processed_history:
        report["status"] = "ok_all_processed" if not work_recovery.get("retry_error_count") else "degraded_work_sync_recovery"
        return report
    if not server_engine_available():
        if new_files:
            report["status"] = "blocked_requires_oss_server_transcription_engine"
            report["errors"].append({
                "code": "oss_server_transcription_engine_unavailable",
                "message": "This workflow must run on OSS server infrastructure. Install/configure faster-whisper (Linux) or another approved server-side backend before processing.",
                "pending_audio": [{"id": x.get("id"), "name": x.get("name"), "size": x.get("size"), "url": x.get("webViewLink")} for x in new_files[:10]],
            })
        else:
            report["status"] = "ok"
        return report
    for f in new_files[: args.limit]:
        item: dict[str, Any] = {"drive_file_id": f.get("id"), "name": f.get("name"), "source_url": f.get("webViewLink")}
        try:
            title = title_from_name(f.get("name", "audio"))
            org = infer_org(f.get("name", ""), " ".join(f.get("folder_path") or []))
            local_audio = DOWNLOADS / f"{f['id']}_{slug(f.get('name','audio'))}"
            if not local_audio.exists():
                expected_size = int(f["size"]) if str(f.get("size") or "").isdigit() else None
                drive.download(f["id"], local_audio, expected_size=expected_size)
            progress = {
                "generated_at": now_iso(),
                "status": "starting_transcription",
                "engine": "faster-whisper",
                "drive_file_id": f.get("id"),
                "name": f.get("name"),
                "local_audio": str(local_audio),
                "audio_index_in_run": len(report.get("processed") or []) + len(report.get("errors") or []) + 1,
                "new_detected": len(new_files),
            }
            write_json(PROGRESS_JSON, progress)
            processing_report = dict(report)
            processing_report["status"] = "processing"
            processing_report["current"] = progress
            write_json(LAST_JSON, processing_report)
            tx = transcribe_with_server_engine(local_audio, args.language, args.num_speakers, title=title, org=org, source=f)
            job_dir = ARTIFACTS / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{f['id']}"
            option_a_voice = _run_option_a_voice(local_audio, tx.paragraphs, job_dir, title)
            if option_a_voice:
                tx.paragraphs = option_a_voice.get("paragraphs") or tx.paragraphs
                detail = {
                    "speaker": "Thibault",
                    "source": "option_a_two_model_onnx_probabilistic",
                    "status": option_a_voice.get("status"),
                    "profile_version": option_a_voice.get("profile_version"),
                    "profile_status": option_a_voice.get("profile_status"),
                    "classification_counts": option_a_voice.get("classification_counts") or {},
                    "paragraph_classification_counts": option_a_voice.get("paragraph_classification_counts") or {},
                    "review_required": option_a_voice.get("review_required", True),
                    "error": option_a_voice.get("error"),
                    "attribution_is_factual": False,
                }
                tx.speaker_identity_details = list(tx.speaker_identity_details or []) + [detail]
                if option_a_voice.get("status") == "ok":
                    tx.quality_notes = list(tx.quality_notes or []) + ["Option A : reconnaissance Thibault locale par consensus CAMPPlus + ERes2Net ; attribution probabiliste, classe inconnue et revue humaine conservées."]
                else:
                    tx.quality_notes = list(tx.quality_notes or []) + [f"Option A indisponible en mode fail-open : {option_a_voice.get('error')}"]
            artifacts = write_artifacts(job_dir, f, title, org, tx, option_a_voice=option_a_voice)
            folder = drive.create_folder(f"{datetime.now().strftime('%Y-%m-%d')} - {title}", args.output_parent_id)
            urls: dict[str, str] = {"folder": folder.get("webViewLink", "")}
            up_t = drive.upload(artifacts["transcription"], folder["id"]); urls["transcription"] = up_t.get("webViewLink", "")
            up_r = drive.upload(artifacts["report"], folder["id"], name=f"{title} - Compte-rendu", google_doc=True); urls["report"] = up_r.get("webViewLink", "")
            up_s = drive.upload(artifacts["summary"], folder["id"]); urls["summary"] = up_s.get("webViewLink", "")
            if _env_enabled("RBW_TRANSCRIPTION_OPTION_A_UPLOAD_ARTIFACTS", False):
                for key in ("voice_segments", "thibault_text", "voice_review", "thibault_audio"):
                    if key in artifacts:
                        uploaded = drive.upload(artifacts[key], folder["id"])
                        urls[key] = uploaded.get("webViewLink", "")
            summary = read_json(artifacts["summary"], {})
            item.update({"title": title, "organization_hint": org, "drive_folder_url": urls["folder"], "drive_transcription_url": urls["transcription"], "drive_report_doc_url": urls["report"], "drive_summary_url": urls["summary"], "diarization_mode": summary.get("diarization_mode"), "speaker_mapping_confidence": summary.get("speaker_mapping_confidence"), "speaker_identity_details": summary.get("speaker_identity_details"), "speakers": summary.get("speakers"), "option_a_voice": summary.get("option_a_voice"), "option_a_voice_artifacts_local": {key: str(path) for key, path in artifacts.items() if key in {"voice_segments", "thibault_text", "voice_review", "thibault_audio"}}, "option_a_voice_artifact_urls": {key: value for key, value in urls.items() if key in {"voice_segments", "thibault_text", "voice_review", "thibault_audio"}}})
            try:
                item["audit_folder_routing"] = route_atria_audit_artifacts(drive, item)
            except Exception as route_exc:
                item["audit_folder_routing"] = {"status": "error", "error": str(route_exc)[:500]}
            if args.storage_mode in {"sellsy", "both"}:
                if org == "unknown":
                    item["sellsy_sync_status"] = "skipped_ambiguous_company"
                else:
                    sellsy = Sellsy()
                    company = sellsy.search_company(org) or sellsy.create_company(org, f"Créé automatiquement depuis transcription Drive : {title}")
                    opp = sellsy.create_opportunity(f"{org} — {title}", int(company["id"]), build_sellsy_note(title, summary, urls))
                    item["sellsy_sync_status"] = "synced"; item["sellsy_company_id"] = company.get("id"); item["sellsy_opportunity_id"] = opp.get("id")
            else:
                item["sellsy_sync_status"] = "not_requested"
            try:
                transcript_text = artifacts["transcription"].read_text(encoding="utf-8", errors="replace") if "transcription" in artifacts and artifacts["transcription"].exists() else ""
                item["sovereign_ingest"] = persist_audio_and_transcript(
                    external_id=str(f.get("id") or processed_key(f)),
                    title=title,
                    provider_slug="drive_audio",
                    audio_path=local_audio,
                    transcript_text=transcript_text,
                    summary_text=json.dumps(summary, ensure_ascii=False)[:2000],
                    organization_hint=org,
                    is_client_related=(org != "unknown"),
                    metadata={"driveFolderUrl": urls.get("folder"), "driveReportDocUrl": urls.get("report")},
                )
            except Exception as sov_exc:
                item["sovereign_ingest"] = {"status": "error_fail_open", "error": str(sov_exc)[:300]}
            if not getattr(args, "disable_work_sync", False):
                item["work_sync"] = sync_work_transcription(processed_key(f), f, title, org, summary, urls)
            else:
                item["work_sync"] = {"status": "skipped_disabled_by_cli"}
            manifest.setdefault("processed", {})[processed_key(f)] = {"processed_at": now_iso(), **item}
            report["processed"].append(item)
        except Exception as exc:
            item["error"] = str(exc)[:1000]
            report["errors"].append(item)
    report["status"] = "ok" if not report["errors"] else "partial_error"
    _write_manifest_mirror(MANIFEST, manifest)
    return report


def write_reports(report: dict[str, Any]) -> None:
    classification = write_work_unmatched_classification(read_json(MANIFEST, {"processed": {}, "seen": {}}))
    report["work_unmatched_classification"] = {"status": classification.get("status"), "unmatched": (classification.get("counts") or {}).get("unmatched"), "reportJson": str(WORK_UNMATCHED_JSON)}
    write_json(LAST_JSON, report)
    lines = ["# Drive Audio Transcription Autopilot", "", f"Generated: {report.get('generated_at')}", f"Status: **{report.get('status')}**", "", f"Audio detected: {report.get('audio_detected')} | New: {report.get('new_detected')} | Processed: {len(report.get('processed') or [])} | Errors: {len(report.get('errors') or [])}", ""]
    if report.get("processed"):
        lines.append("## Processed")
        for x in report["processed"]:
            work_status = ((x.get('work_sync') or {}) if isinstance(x.get('work_sync'), dict) else {}).get('status', 'not_recorded')
            lines.append(f"- {x.get('name')} → {x.get('drive_report_doc_url') or x.get('drive_folder_url')} | Sellsy: {x.get('sellsy_sync_status')} | Work: {work_status}")
    if report.get("work_sync_backfilled"):
        lines.append("## Work sync backfill")
        for x in report["work_sync_backfilled"]:
            ws = (x.get('work_sync') or {}) if isinstance(x.get('work_sync'), dict) else {}
            projects = ws.get('workProjectCandidates') or []
            top_project = projects[0].get('slug') if projects and isinstance(projects[0], dict) else 'none'
            lines.append(f"- {x.get('name')} | org: {x.get('organization_hint')} | Work: {ws.get('status')} | project: {top_project} | match: {ws.get('ingestionMatchStatus')}")
    if report.get("backfilled") and report.get("mode") == "option_a_backfill_existing":
        lines.append("## Option A voice backfill")
        for x in report["backfilled"]:
            lines.append(f"- {x.get('name')} | profile: {x.get('profile_version')} | windows: {x.get('classification_counts')} | paragraphs: {x.get('paragraph_classification_counts')} | Drive upload: {x.get('upload_requested')}")
    if report.get("errors"):
        lines.append("\n## Errors / blockers")
        for e in report["errors"]:
            lines.append(f"- {e.get('name') or e.get('code')}: {e.get('error') or e.get('message')}")
    LAST_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-folder-id", default=DEFAULT_SOURCE_FOLDER_ID)
    ap.add_argument("--output-parent-id", default=DEFAULT_OUTPUT_PARENT_ID)
    ap.add_argument("--shared-drive-id", default=DEFAULT_SHARED_DRIVE_ID)
    ap.add_argument("--storage-mode", choices=["drive", "sellsy", "both"], default=os.environ.get("RBW_TRANSCRIPTION_STORAGE_MODE", "both"))
    ap.add_argument("--language", default=os.environ.get("RBW_TRANSCRIPTION_LANGUAGE", "fr"))
    ap.add_argument("--num-speakers", type=int, default=int(os.environ["RBW_TRANSCRIPTION_NUM_SPEAKERS"]) if os.environ.get("RBW_TRANSCRIPTION_NUM_SPEAKERS") else None)
    ap.add_argument("--limit", type=int, default=int(os.environ.get("RBW_TRANSCRIPTION_LIMIT", "3")))
    ap.add_argument("--no-recursive", action="store_true")
    ap.add_argument("--scan-only", action="store_true")
    ap.add_argument("--repair-audit-routing", action="store_true")
    ap.add_argument("--sync-work-existing", action="store_true", help="Backfill Work API sync for already processed manifest items without retranscription.")
    ap.add_argument("--force-work-resync", action="store_true", help="Resend already work-synced manifest items; Work API idempotency still prevents duplicate business mutations.")
    ap.add_argument("--work-sync-limit", type=int, default=int(os.environ.get("RBW_TRANSCRIPTION_WORK_SYNC_BACKFILL_LIMIT", "50")))
    ap.add_argument("--disable-work-sync", action="store_true", help="Disable Work API Conseil ingestion for this run.")
    ap.add_argument("--option-a-backfill-existing", action="store_true", help="Add Option A recognition to existing artifacts without retranscription, Sellsy or Work mutation.")
    ap.add_argument("--option-a-backfill-file-id", action="append", default=[], help="Target one or more Drive file IDs; repeat or use comma-separated IDs.")
    ap.add_argument("--option-a-backfill-limit", type=int, default=int(os.environ.get("RBW_TRANSCRIPTION_OPTION_A_BACKFILL_LIMIT", "2")))
    ap.add_argument("--option-a-backfill-upload", action="store_true", help="Upload text/JSON/review companions to the existing internal Drive folder; never uploads audio.")
    ap.add_argument("--force-option-a-backfill", action="store_true", help="Recompute an item already backfilled with the same profile; Drive companion upload remains idempotent.")
    args = ap.parse_args()
    lock_fh = acquire_lock()
    if lock_fh is None:
        report = {
            "generated_at": now_iso(),
            "status": "skipped_already_running",
            "source_folder_id": args.source_folder_id,
            "output_parent_id": args.output_parent_id,
            "processed": [],
            "errors": [],
            "note": "Another Drive audio transcription worker process is already running; this tick was safely skipped.",
        }
        write_reports(report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    try:
        try:
            if args.option_a_backfill_existing:
                report = backfill_option_a_existing(
                    read_json(MANIFEST, {"processed": {}, "seen": {}}),
                    Drive(),
                    file_ids=args.option_a_backfill_file_id,
                    limit=args.option_a_backfill_limit,
                    upload=args.option_a_backfill_upload,
                    force=args.force_option_a_backfill,
                )
            elif args.repair_audit_routing:
                report = repair_audit_routing(read_json(MANIFEST, {"processed": {}, "seen": {}}), Drive())
            elif args.sync_work_existing:
                report = sync_existing_work_items(read_json(MANIFEST, {"processed": {}, "seen": {}}), force=args.force_work_resync, limit=args.work_sync_limit)
            else:
                report = asyncio.run(process(args))
        except Exception as exc:
            report = {
                "generated_at": now_iso(),
                "status": "error",
                "source_folder_id": args.source_folder_id,
                "output_parent_id": args.output_parent_id,
                "processed": [],
                "skipped": [],
                "errors": [{"code": type(exc).__name__, "message": str(exc)[:1200]}],
                "runtime": {"platform": platform.platform(), "machine": platform.machine(), "raw_mlx_capable": raw_mlx_capable(), "server_engine": "faster-whisper", "server_engine_available": server_engine_available(), "hf_token_present": bool(os.environ.get("HF_TOKEN"))},
            }
        write_reports(report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()


if __name__ == "__main__":
    main()