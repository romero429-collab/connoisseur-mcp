# syntax=docker/dockerfile:1
# Connoisseur AI V2 — Slim Production Google Cloud Run Container Image

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    CONNOISSEUR_DB_PATH=/tmp/connoisseur.db \
    GRADIO_SERVER_NAME=0.0.0.0 \
    HOST=0.0.0.0 \
    PORT=8080 \
    LLM_PROVIDER=demo

WORKDIR /app

# Create non-root runtime user
RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid appgroup --shell /usr/sbin/nologin --create-home appuser

# Install slim production Python dependencies first for optimal layer caching
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy V2 production application code, static editorial SPA, and seed catalog data
COPY api.py mcp_surface.py server.py data_loader.py client.py ./
COPY store/ ./store/
COPY engine/ ./engine/
COPY web/ ./web/
COPY data/ ./data/
COPY scripts/ ./scripts/

RUN chown -R appuser:appgroup /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3)" || exit 1

CMD ["python", "api.py"]
