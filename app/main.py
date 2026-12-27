from __future__ import annotations

import dataclasses
import datetime
import json
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Literal
from app.services.cache import CacheEntry, ConversionCache, make_cache_key

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from app.services.extractor import (
    AudioExtractor,
    BitrateOption,
    ExtractionError,
    InvalidURLError,
    ProgressEvent,
    StageName,
    format_duration,
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_HTML = Path(__file__).resolve().parent / "static" / "index.html"
DOWNLOADS_DIR = Path(os.getenv("MM_DOWNLOADS_DIR", BASE_DIR / "downloads"))
TEMP_DIR = Path(os.getenv("MM_TEMP_DIR", BASE_DIR / "temp"))
META_DIR = DOWNLOADS_DIR / ".meta"
COOKIES_BROWSER = os.getenv("MM_COOKIES_FROM_BROWSER") or None

DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
TEMP_DIR.mkdir(parents=True, exist_ok=True)
META_DIR.mkdir(parents=True, exist_ok=True)

META_DIR.mkdir(parents=True, exist_ok=True)

CACHE = ConversionCache(
    index_path=META_DIR / "cache_index.json",
    downloads_dir=DOWNLOADS_DIR,
)

app = FastAPI(title="M-M Audio Extractor API", version="0.3.0")


class CreateJobRequest(BaseModel):
    url: str = Field(..., min_length=1)
    bitrate_kbps: Literal[128, 192, 320] = 192
    embed_thumbnail: bool = True


class JobRecord(BaseModel):
    job_id: str
    url: str
    bitrate_kbps: int
    status: StageName
    percent: float = 0.0
    message: str = "대기 중이에요."
    error: str | None = None
    result: dict | None = None


_jobs: dict[str, JobRecord] = {}
_jobs_lock = threading.Lock()


def _set_job(job_id: str, **updates: object) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return
        for k, v in updates.items():
            setattr(job, k, v)


def _save_sidecar_meta(filename: str, bitrate_kbps: int, duration_sec: int | None, video_id: str) -> None:
    meta_path = META_DIR / f"{filename}.json"
    payload = {
        "bitrate": bitrate_kbps,
        "duration_sec": duration_sec,
        "video_id": video_id,
        "created_at": datetime.datetime.now().strftime("%Y.%m.%d"),
    }
    meta_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _run_extraction_job(job_id: str, url: str, bitrate_kbps: BitrateOption, embed_thumbnail: bool) -> None:
    extractor = AudioExtractor(
        output_dir=DOWNLOADS_DIR,
        temp_dir=TEMP_DIR,
        cookies_from_browser=COOKIES_BROWSER,
    )

    # 1) URL 기준 1차 캐시 확인
    url_key = make_cache_key(
        video_id=None,
        url=url,
        bitrate_kbps=bitrate_kbps,
        embed_thumbnail=embed_thumbnail,
    )
    cached = CACHE.get(url_key)

    # 2) 메타데이터 조회 후 video_id 기준 2차 캐시 확인
    if not cached:
        _set_job(job_id, status="checking", percent=8.0, message="중복 변환 여부를 확인하고 있어요.")
        try:
            meta = extractor.probe_metadata(url)
            vid_key = make_cache_key(
                video_id=meta.video_id,
                url=url,
                bitrate_kbps=bitrate_kbps,
                embed_thumbnail=embed_thumbnail,
            )
            cached = CACHE.get(vid_key)
        except ExtractionError:
            cached = None

    # 3) 캐시 히트 시 즉시 완료 처리
    if cached:
        file_path = DOWNLOADS_DIR / cached.filename
        result_dict = {
            "filename": cached.filename,
            "bitrate": cached.bitrate_kbps,
            "duration": format_duration(cached.duration_sec),
            "size_mb": f"{file_path.stat().st_size / (1024 * 1024):.1f} MB",
            "elapsed_sec": 0.0,
            "cached": True,
            "download_url": f"/api/files/{cached.filename}",
        }
        _set_job(
            job_id,
            status="completed",
            percent=100.0,
            message="이미 변환된 MP3를 바로 불러왔어요.",
            result=result_dict,
        )
        return

    # 4) 캐시 미스 시 실제 추출 및 캐시 저장
    def on_progress(ev: ProgressEvent) -> None:
        _set_job(job_id, status=ev.stage, percent=round(ev.percent, 1), message=ev.message)

    try:
        res = extractor.extract_mp3(
            url=url,
            bitrate_kbps=bitrate_kbps,
            embed_thumbnail=embed_thumbnail,
            progress_callback=on_progress,
        )
        created_at = datetime.datetime.now().strftime("%Y.%m.%d")
        _save_sidecar_meta(res.filename, res.bitrate_kbps, res.duration_sec, res.video_id)

        entry = CacheEntry(
            key="",
            filename=res.filename,
            bitrate_kbps=res.bitrate_kbps,
            duration_sec=res.duration_sec,
            video_id=res.video_id,
            created_at=created_at,
        )
        CACHE.put(url_key, entry)
        CACHE.put(
            make_cache_key(
                video_id=res.video_id,
                url=url,
                bitrate_kbps=bitrate_kbps,
                embed_thumbnail=embed_thumbnail,
            ),
            entry,
        )

        result_dict = {
            "filename": res.filename,
            "bitrate": res.bitrate_kbps,
            "duration": format_duration(res.duration_sec),
            "size_mb": f"{res.file_size_bytes / (1024 * 1024):.1f} MB",
            "elapsed_sec": res.elapsed_sec,
            "cached": False,
            "download_url": f"/api/files/{res.filename}",
        }
        _set_job(
            job_id,
            status="completed",
            percent=100.0,
            message="MP3 변환이 완료되었어요.",
            result=result_dict,
        )
    except ExtractionError as exc:
        _set_job(job_id, status="failed", percent=100.0, message=str(exc), error=str(exc))

    def on_progress(ev: ProgressEvent) -> None:
        _set_job(
            job_id,
            status=ev.stage,
            percent=round(ev.percent, 1),
            message=ev.message,
        )

    try:
        res = extractor.extract_mp3(
            url=url,
            bitrate_kbps=bitrate_kbps,
            embed_thumbnail=embed_thumbnail,
            progress_callback=on_progress,
        )
        _save_sidecar_meta(res.filename, res.bitrate_kbps, res.duration_sec, res.video_id)
        result_dict = {
            "filename": res.filename,
            "bitrate": res.bitrate_kbps,
            "duration": format_duration(res.duration_sec),
            "size_mb": f"{res.file_size_bytes / (1024 * 1024):.1f} MB",
            "elapsed_sec": res.elapsed_sec,
            "download_url": f"/api/files/{res.filename}",
        }
        _set_job(
            job_id,
            status="completed",
            percent=100.0,
            message="MP3 변환이 완료되었어요.",
            result=result_dict,
        )
    except ExtractionError as exc:
        _set_job(
            job_id,
            status="failed",
            percent=100.0,
            message=str(exc),
            error=str(exc),
        )


def _safe_download_path(filename: str) -> Path:
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="잘못된 파일명입니다.")
    cleaned = re.sub(r"[\x00-\x1f]", "", filename)
    target = (DOWNLOADS_DIR / cleaned).resolve()
    if target.parent != DOWNLOADS_DIR.resolve() or not target.is_file():
        raise HTTPException(status_code=404, detail="파일을 찾을 수 없어요.")
    return target


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    if not STATIC_HTML.exists():
        raise HTTPException(status_code=500, detail="index.html을 찾을 수 없어요.")
    return HTMLResponse(STATIC_HTML.read_text(encoding="utf-8"))


@app.post("/api/jobs", status_code=202)
def create_job(req: CreateJobRequest) -> dict:
    try:
        AudioExtractor.probe_metadata  # noqa: B018
        from app.services.extractor import validate_http_url

        validate_http_url(req.url)
    except InvalidURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    job_id = uuid.uuid4().hex[:12]
    record = JobRecord(
        job_id=job_id,
        url=req.url.strip(),
        bitrate_kbps=req.bitrate_kbps,
        status="queued",
        percent=0.0,
        message="변환 대기열에 등록했어요.",
    )
    with _jobs_lock:
        _jobs[job_id] = record

    worker = threading.Thread(
        target=_run_extraction_job,
        args=(job_id, record.url, req.bitrate_kbps, req.embed_thumbnail),
        daemon=True,
    )
    worker.start()

    return {"job_id": job_id, "status": record.status}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="작업을 찾을 수 없어요.")
        return dataclasses.asdict(dataclasses.make_dataclass("JobView", [])) if False else job.model_dump()


@app.get("/api/history")
def get_history() -> dict:
    files = sorted(
        DOWNLOADS_DIR.glob("*.mp3"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    items: list[dict] = []
    for mp3 in files:
        stat = mp3.stat()
        meta_file = META_DIR / f"{mp3.name}.json"
        meta = {}
        if meta_file.exists():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                meta = {}

        duration_sec = meta.get("duration_sec")
        items.append(
            {
                "filename": mp3.name,
                "date": meta.get("created_at")
                or datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y.%m.%d"),
                "duration": format_duration(duration_sec if isinstance(duration_sec, int) else None),
                "bitrate": meta.get("bitrate", 192),
                "size_mb": f"{stat.st_size / (1024 * 1024):.1f} MB",
                "status": "완료",
                "url": f"/api/files/{mp3.name}",
            }
        )
    return {"items": items}


@app.get("/api/files/{filename}")
def download_file(filename: str) -> FileResponse:
    path = _safe_download_path(filename)
    return FileResponse(
        path=path,
        media_type="audio/mpeg",
        filename=path.name,
    )