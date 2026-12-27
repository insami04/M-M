from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse


def normalize_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    host = parsed.netloc.lower()
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in {"utm_source", "utm_medium", "utm_campaign", "si", "feature", "pp"}
    ]
    query_pairs.sort()
    normalized_query = urlencode(query_pairs)
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((parsed.scheme.lower(), host, path, "", normalized_query, ""))


def make_cache_key(
    *,
    video_id: str | None,
    url: str,
    bitrate_kbps: int,
    embed_thumbnail: bool,
) -> str:
    identity = f"vid:{video_id}" if video_id else f"url:{normalize_url(url)}"
    raw = f"{identity}|br:{bitrate_kbps}|thumb:{int(embed_thumbnail)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class CacheEntry:
    key: str
    filename: str
    bitrate_kbps: int
    duration_sec: int | None
    video_id: str | None
    created_at: str


class ConversionCache:
    def __init__(self, index_path: Path, downloads_dir: Path) -> None:
        self.index_path = Path(index_path)
        self.downloads_dir = Path(downloads_dir)
        self._lock = threading.Lock()
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self._entries: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        if not self.index_path.exists():
            return {}
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _persist(self) -> None:
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._entries, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.index_path)

    def get(self, key: str) -> CacheEntry | None:
        with self._lock:
            item = self._entries.get(key)
            if not item:
                return None
            filename = item.get("filename")
            if not filename or not (self.downloads_dir / filename).is_file():
                # 실제 파일이 삭제된 경우 캐시 무효화
                self._entries.pop(key, None)
                self._persist()
                return None
            return CacheEntry(
                key=key,
                filename=filename,
                bitrate_kbps=int(item.get("bitrate_kbps", 192)),
                duration_sec=item.get("duration_sec"),
                video_id=item.get("video_id"),
                created_at=str(item.get("created_at", "")),
            )

    def put(self, key: str, entry: CacheEntry) -> None:
        with self._lock:
            self._entries[key] = {
                "filename": entry.filename,
                "bitrate_kbps": entry.bitrate_kbps,
                "duration_sec": entry.duration_sec,
                "video_id": entry.video_id,
                "created_at": entry.created_at,
            }
            self._persist()