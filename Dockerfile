# =====================================================================
# Telegram Trading Bot - Production Container
# =====================================================================
# Works on: Fly.io / Railway / Render / Oracle Cloud / your VPS / Pi.
# Slim, fast, single-stage. Runs as a 24/7 worker process.
# Persistent SQLite db at /app/data (mount a volume there).
# Memory footprint: ~50MB at idle, fits Fly's 256MB free tier easily.
# =====================================================================
FROM python:3.11-slim

# Don't write .pyc, flush stdout immediately (live log streaming)
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=UTC

WORKDIR /app

# CA certs needed for HTTPS to Telegram / Binance / brokers
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        tzdata \
        procps \
        libatomic1 \
        git \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# Install Python deps first (better layer caching on rebuilds)
COPY requirements.txt requirements-vest.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Browser for the Vest broker (Playwright + Chromium). Set --build-arg INSTALL_VEST=0 to skip.
ARG INSTALL_VEST=1
# libatomic1 (apt step above) is required by Playwright's node driver on slim images.
# If the browser install ever fails, the build still succeeds (Vest broker just won't work) instead of killing the deploy.
RUN if [ "$INSTALL_VEST" = "1" ]; then \
      ( pip install --no-cache-dir -r requirements-vest.txt \
        && playwright install --with-deps chromium \
        && rm -rf /var/lib/apt/lists/* ) \
      || echo "WARNING: Vest browser install failed - continuing without it"; \
    fi

# Copy the application code
COPY . .

# Persistent storage mount point (Fly volume / Railway volume / docker -v)
RUN mkdir -p /app/data
VOLUME ["/app/data"]

# Default storage path inside the container (override with env var)
ENV STORAGE_PATH=/app/data/bot.db

# Healthcheck: verify the python process is alive
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
    CMD pgrep -f "python.*main.py" >/dev/null || exit 1

# Run the bot (unbuffered so logs stream in real time)
CMD python -c "import os, threading, subprocess; from http.server import HTTPServer, BaseHTTPRequestHandler; H=type('H',(BaseHTTPRequestHandler,),{'do_GET':lambda s:(s.send_response(200),s.end_headers(),s.wfile.write(b'OK'))}); threading.Thread(target=lambda:HTTPServer(('0.0.0.0',int(os.environ.get('PORT',10000))),H).serve_forever(),daemon=True).start(); subprocess.run(['python','main.py'],check=True)"

