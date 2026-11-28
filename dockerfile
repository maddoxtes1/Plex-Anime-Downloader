# Image unique : MODE=client | server | both (PLAN_v2.md D17)
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    DOWNLOADS_DIR=/downloads \
    MODE=client

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

RUN useradd --create-home --uid 1000 app \
 && mkdir -p /data /downloads && chown app:app /data /downloads

COPY main.py .
COPY apps/ apps/

# --- Tests : docker build --target test -t pad-test . && docker run --rm pad-test
FROM base AS test
COPY tests/ tests/
USER app
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"]

# --- Image finale
FROM base AS runtime
USER app
VOLUME ["/data", "/downloads"]
EXPOSE 8080
CMD ["python", "main.py"]
