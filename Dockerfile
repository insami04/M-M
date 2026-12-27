FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MM_DOWNLOADS_DIR=/app/downloads \
    MM_TEMP_DIR=/app/temp

WORKDIR /app

# yt-dlp MP3 변환 및 썸네일/메타데이터 임베드용 ffmpeg 설치
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -U yt-dlp

COPY app ./app

RUN mkdir -p /app/downloads /app/temp /app/downloads/.meta

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]