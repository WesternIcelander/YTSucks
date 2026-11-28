# YTSucks, single-container build.
# One image runs the API, yt-dlp, and the bgutil PO token provider (on Deno).
# Everything except the OS base updates itself at runtime, without downtime:
# see app/toolchain.py and app/runtime.py.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata xz-utils tini \
 && rm -rf /var/lib/apt/lists/*

# The app's own environment (FastAPI). yt-dlp lives in separate toolchains.
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    DENO_NO_UPDATE_CHECK=1 \
    DATA_DIR=/data

COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Bake a complete toolchain (yt-dlp + plugin venv, Deno, ffmpeg, PO token
# server) so the container works immediately. Updates go to /data/tools.
COPY app/toolchain.py /app/toolchain.py
RUN python /app/toolchain.py bake

COPY app /app
RUN chmod +x /app/entrypoint.sh
WORKDIR /app

# World-writable (sticky) so a new volume works when run as any user,
# e.g. docker run -u 1000:1000. Docker copies these permissions into it.
RUN mkdir -p /data && chmod 1777 /data
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=1m --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"
ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
