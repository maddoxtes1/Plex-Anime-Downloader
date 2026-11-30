# Image unique : MODE=client | server | both (PLAN_v2.md D17)
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA=/data \
    PLEX=/plex \
    MODE=client \
    TZ=Europe/Paris

# tzdata : sans lui, TZ est ignoré (jour du planning, horaire de téléchargement).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

RUN useradd --create-home --uid 1000 app \
 && mkdir -p /data /plex && chown app:app /data /plex

COPY main.py .
COPY apps/ apps/

# --- Tests : docker build --target test -t pad-test . && docker run --rm pad-test
FROM base AS test
COPY tests/ tests/
USER app
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"]

# --- Image finale
# Démarre en root le temps d'appliquer PUID / PGID, puis tourne en « app » (docker-entrypoint.sh).
FROM base AS runtime
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/docker-entrypoint.sh && chmod 755 /usr/local/bin/docker-entrypoint.sh
VOLUME ["/data", "/plex"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 CMD ["python", "main.py", "--healthcheck"]
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "main.py"]
