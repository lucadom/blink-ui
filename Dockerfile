FROM python:3.12-slim

# ffmpeg serve per la diretta e le anteprime delle clip
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home app && mkdir /data && chown app:app /data
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py blink_backend.py demo_backend.py clip_archive.py sync_progress.py passkeys.py ./
COPY static ./static

# token Blink, chiave di sessione e cache delle clip: da montare come volume
ENV BLINK_UI_HOST=0.0.0.0 \
    BLINK_UI_PORT=8765 \
    BLINK_UI_DATA=/data \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8765
USER app

CMD ["python", "server.py"]
