# YTSucks, single-container build.
# One image runs the API, yt-dlp, and the bgutil PO token provider (on Deno).
# Everything except the OS base updates itself at runtime; see app/updater.py.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata xz-utils tini \
 && rm -rf /var/lib/apt/lists/*

# Deno runs both yt-dlp's JS challenge solver and the PO token provider server.
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    DENO_NO_UPDATE_CHECK=1 \
    DATA_DIR=/data

COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
 && pip install --no-cache-dir "yt-dlp[default]" bgutil-ytdlp-pot-provider

COPY app/updater.py /app/updater.py
# Bake in the provider server matching the plugin, plus a static ffmpeg, so the
# container works immediately; the updater refreshes them at runtime.
RUN python /app/updater.py bake \
 && ln -s /opt/ytsucks/ffmpeg/current/bin/ffmpeg /usr/local/bin/ffmpeg \
 && ln -s /opt/ytsucks/ffmpeg/current/bin/ffprobe /usr/local/bin/ffprobe

COPY app /app
RUN chmod +x /app/entrypoint.sh
WORKDIR /app

VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=1m --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"
ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
