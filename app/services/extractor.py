from __future__ import annotations

import argparse
import dataclasses
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import urlparse


import yt_dlp

BitrateOption = Literal[128, 192, 320]
StageName = Literal["queued", "checking", "downloading", "converting", "completed", "failed"]


class ExtractionError(Exception):
    """추출 파이프라인 공통 예외."""

    def __init__(self, message: str, code: str = "EXTRACTION_FAILED") -> None:
        super().__init__(message)
        self.code = code


class InvalidURLError(ExtractionError):
    """입력 오류(프론트엔드 '입력 오류' 상태 매핑용)."""

    def __init__(self, message: str = "https:// 로 시작하는 올바른 동영상 링크를 입력하세요.") -> None:
        super().__init__(message, code="INVALID_URL")


class UnavailableMediaError(ExtractionError):
    """비공개/삭제/지역제한/인증 필요 등 접근 불가."""

    def __init__(self, message: str = "영상에 접근할 수 없어요. 공개 상태나 링크를 확인해 주세요.") -> None:
        super().__init__(message, code="UNAVAILABLE_MEDIA")


class FFmpegNotFoundError(ExtractionError):
    """시스템 FFmpeg 미설치."""

    def __init__(self, message: str = "FFmpeg를 찾을 수 없어요. PATH 설정을 확인해 주세요.") -> None:
        super().__init__(message, code="FFMPEG_NOT_FOUND")


@dataclasses.dataclass(slots=True)
class MediaMetadata:
    video_id: str
    title: str
    uploader: str | None
    duration_sec: int | None
    webpage_url: str
    thumbnail_url: str | None


@dataclasses.dataclass(slots=True)
class ProgressEvent:
    stage: StageName
    percent: float  # 0.0 ~ 100.0
    message: str
    speed_bps: float | None = None
    eta_sec: int | None = None


@dataclasses.dataclass(slots=True)
class ExtractionResult:
    video_id: str
    title: str
    file_path: Path
    filename: str
    bitrate_kbps: BitrateOption
    duration_sec: int | None
    file_size_bytes: int
    elapsed_sec: float


ProgressCallback = Callable[[ProgressEvent], None]


def validate_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise InvalidURLError()
    return cleaned


def sanitize_filename(name: str, max_length: int = 120) -> str:
    # 경로 순회 및 OS 금지 문자 제거
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "audio"
    return cleaned[:max_length].rstrip(" .")


def format_duration(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _ensure_ffmpeg() -> str:
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        raise FFmpegNotFoundError()
    return ffmpeg_path


class AudioExtractor:
    def __init__(
        self,
        output_dir: Path = Path("./downloads"),
        temp_dir: Path = Path("./temp"),
        cookies_from_browser: str | None = None,
        socket_timeout: int = 30,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.temp_dir = Path(temp_dir)
        self.cookies_from_browser = cookies_from_browser
        self.socket_timeout = socket_timeout

    def _base_ydl_opts(self, *, quiet: bool = True) -> dict:
        opts: dict = {
            "quiet": quiet,
            "no_warnings": quiet,
            "noplaylist": True,
            "socket_timeout": self.socket_timeout,
            "retries": 3,
            "fragment_retries": 3,
        }
        if self.cookies_from_browser:
            opts["cookiesfrombrowser"] = (self.cookies_from_browser,)
        return opts

    def probe_metadata(self, url: str) -> MediaMetadata:
        valid_url = validate_http_url(url)
        opts = self._base_ydl_opts(quiet=True)
        opts["skip_download"] = True

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(valid_url, download=False)
        except yt_dlp.utils.DownloadError as exc:
            raise self._map_ydl_error(exc) from exc
        except Exception as exc:
            raise ExtractionError(f"메타데이터 조회 중 오류가 발생했어요: {exc}") from exc

        if not info:
            raise UnavailableMediaError()

        duration = info.get("duration")
        return MediaMetadata(
            video_id=str(info.get("id") or "unknown"),
            title=str(info.get("title") or "untitled"),
            uploader=info.get("uploader") or info.get("channel"),
            duration_sec=int(duration) if isinstance(duration, (int, float)) else None,
            webpage_url=str(info.get("webpage_url") or valid_url),
            thumbnail_url=info.get("thumbnail"),
        )

    def extract_mp3(
        self,
        url: str,
        bitrate_kbps: BitrateOption = 192,
        *,
        embed_thumbnail: bool = True,
        progress_callback: ProgressCallback | None = None,
    ) -> ExtractionResult:
        if bitrate_kbps not in (128, 192, 320):
            raise ExtractionError(f"지원하지 않는 음질입니다: {bitrate_kbps} kbps", code="INVALID_BITRATE")

        valid_url = validate_http_url(url)
        _ensure_ffmpeg()

        self.output_dir.mkdir(parents=True, exist_ok=True)
        job_temp_dir = self.temp_dir / f"job_{int(time.time() * 1000)}"
        job_temp_dir.mkdir(parents=True, exist_ok=True)

        started_at = time.monotonic()

        def emit(
            stage: StageName,
            percent: float,
            message: str,
            speed_bps: float | None = None,
            eta_sec: int | None = None,
        ) -> None:
            if progress_callback:
                progress_callback(
                    ProgressEvent(
                        stage=stage,
                        percent=max(0.0, min(100.0, percent)),
                        message=message,
                        speed_bps=speed_bps,
                        eta_sec=eta_sec,
                    )
                )

        def on_progress(d: dict) -> None:
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                downloaded = d.get("downloaded_bytes", 0)
                pct = (downloaded / total * 75.0) if total else 25.0
                emit(
                    "downloading",
                    percent=pct,
                    message="오디오 스트림을 내려받고 있어요.",
                    speed_bps=d.get("speed"),
                    eta_sec=d.get("eta"),
                )
            elif status == "finished":
                emit("converting", percent=80.0, message="MP3로 인코딩하고 있어요.")

        def on_postprocessor(d: dict) -> None:
            if d.get("status") == "started":
                emit("converting", percent=88.0, message="메타데이터 및 MP3 변환을 마무리 중이에요.")

        postprocessors: list[dict] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(bitrate_kbps),
            },
            {
                "key": "FFmpegMetadata",
                "add_metadata": True,
            },
        ]
        if embed_thumbnail:
            postprocessors.append({"key": "EmbedThumbnail"})

        outtmpl = str(job_temp_dir / "%(title).120B [%(id)s].%(ext)s")
        opts = self._base_ydl_opts(quiet=True)
        opts.update(
            {
                "format": "bestaudio/best",
                "outtmpl": outtmpl,
                "postprocessors": postprocessors,
                "writethumbnail": embed_thumbnail,
                "progress_hooks": [on_progress],
                "postprocessor_hooks": [on_postprocessor],
            }
        )

        emit("checking", percent=5.0, message="링크와 오디오 스트림을 확인하고 있어요.")

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(valid_url, download=True)
                if not info:
                    raise UnavailableMediaError()

                video_id = str(info.get("id") or "unknown")
                raw_title = str(info.get("title") or "audio")
                safe_title = sanitize_filename(raw_title)
                duration = info.get("duration")
                duration_sec = int(duration) if isinstance(duration, (int, float)) else None

                mp3_candidates = list(job_temp_dir.glob("*.mp3"))
                if not mp3_candidates:
                    raise ExtractionError("MP3 변환 결과 파일을 찾지 못했어요.")

                built_mp3 = mp3_candidates[0]
                final_filename = f"{safe_title}.mp3"
                final_path = self.output_dir / final_filename

                # 동일 파일명 충돌 시 짧은 접미사로 구분
                if final_path.exists():
                    final_filename = f"{safe_title} ({video_id}).mp3"
                    final_path = self.output_dir / final_filename

                shutil.move(str(built_mp3), str(final_path))

        except yt_dlp.utils.DownloadError as exc:
            mapped = self._map_ydl_error(exc)
            emit("failed", percent=100.0, message=str(mapped))
            raise mapped from exc
        except ExtractionError as exc:
            emit("failed", percent=100.0, message=str(exc))
            raise
        except Exception as exc:
            err = ExtractionError(f"변환 중 예기치 못한 오류가 발생했어요: {exc}")
            emit("failed", percent=100.0, message=str(err))
            raise err from exc
        finally:
            # 임시 스트림/썸네일 파일 정리
            shutil.rmtree(job_temp_dir, ignore_errors=True)

        elapsed = round(time.monotonic() - started_at, 2)
        file_size = final_path.stat().st_size
        emit("completed", percent=100.0, message="MP3 변환이 완료되었어요.")

        return ExtractionResult(
            video_id=video_id,
            title=raw_title,
            file_path=final_path,
            filename=final_filename,
            bitrate_kbps=bitrate_kbps,
            duration_sec=duration_sec,
            file_size_bytes=file_size,
            elapsed_sec=elapsed,
        )

    @staticmethod
    def _map_ydl_error(exc: yt_dlp.utils.DownloadError) -> ExtractionError:
        msg = str(exc).lower()
        if any(k in msg for k in ("private", "sign in", "age-restricted", "members-only", "403", "forbidden")):
            return UnavailableMediaError("비공개/인증이 필요한 영상이에요. 브라우저 쿠키 옵션을 확인해 주세요.")
        if any(k in msg for k in ("not available", "removed", "deleted", "404", "does not exist")):
            return UnavailableMediaError("삭제되었거나 존재하지 않는 영상이에요.")
        if any(k in msg for k in ("unsupported url", "is not a valid url")):
            return InvalidURLError()
        if any(k in msg for k in ("timed out", "timeout", "connection reset", "network")):
            return ExtractionError("네트워크 시간이 초과되었어요. 잠시 후 다시 시도해 주세요.", code="NETWORK_TIMEOUT")
        return ExtractionError(f"영상 정보를 가져오지 못했어요: {exc}")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phase 2 단독 오디오 추출기 테스트 CLI")
    parser.add_argument("url", help="동영상 URL")
    parser.add_argument("--bitrate", type=int, choices=[128, 192, 320], default=192)
    parser.add_argument("--output-dir", type=Path, default=Path("./downloads"))
    parser.add_argument("--temp-dir", type=Path, default=Path("./temp"))
    parser.add_argument("--cookies-from-browser", default=None, help="예: chrome, edge, firefox")
    parser.add_argument("--probe-only", action="store_true", help="메타데이터만 조회")
    parser.add_argument("--no-thumb", action="store_true", help="썸네일 임베드 비활성화")
    parser.add_argument("--json", action="store_true", help="결과를 JSON으로 출력")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    extractor = AudioExtractor(
        output_dir=args.output_dir,
        temp_dir=args.temp_dir,
        cookies_from_browser=args.cookies_from_browser,
    )

    def cli_progress(ev: ProgressEvent) -> None:
        if not args.json:
            print(f"[{ev.stage:11s}] {ev.percent:5.1f}% - {ev.message}")

    try:
        if args.probe_only:
            meta = extractor.probe_metadata(args.url)
            payload = dataclasses.asdict(meta)
            payload["duration_formatted"] = format_duration(meta.duration_sec)
        else:
            result = extractor.extract_mp3(
                args.url,
                bitrate_kbps=args.bitrate,  # type: ignore[arg-type]
                embed_thumbnail=not args.no_thumb,
                progress_callback=cli_progress,
            )
            payload = {
                "video_id": result.video_id,
                "title": result.title,
                "filename": result.filename,
                "file_path": str(result.file_path.resolve()),
                "bitrate_kbps": result.bitrate_kbps,
                "duration_sec": result.duration_sec,
                "duration_formatted": format_duration(result.duration_sec),
                "file_size_bytes": result.file_size_bytes,
                "file_size_mb": round(result.file_size_bytes / (1024 * 1024), 2),
                "elapsed_sec": result.elapsed_sec,
            }
    except ExtractionError as exc:
        err_payload = {"ok": False, "code": exc.code, "error": str(exc)}
        if args.json:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print(f"[ERROR:{exc.code}] {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({"ok": True, **payload}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())