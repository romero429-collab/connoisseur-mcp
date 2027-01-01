# syntax=docker/dockerfile:1
# Connoisseur AI V2.1 — Hardened Slim Production Google Cloud Run Container Image

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONHASHSEED=random \
    PIP_NO_CACHE_DIR=1 \
    ENV=production \
    CONNOISSEUR_DB_PATH=/tmp/connoisseur.db \
    HOST=0.0.0.0 \
    PORT=8080 \
    LLM_PROVIDER=demo

WORKDIR /app

# Create non-root runtime user
RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid appgroup --shell /usr/sbin/nologin --create-home appuser

# Install slim production Python dependencies first for optimal layer caching (zero test tools)
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy V2.1 production application code, static editorial SPA, and seed catalog data
COPY api.py mcp_surface.py server.py data_loader.py ./
COPY store/ ./store/
COPY engine/ ./engine/
COPY web/ ./web/
COPY data/ ./data/

# Keep /app owned by root:root and strictly read-only for appuser (SQLite writes only to /tmp/connoisseur.db)
RUN chown -R root:root /app \
    && chmod -R a+rX,a-w /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/api/v1/health', timeout=3)" || exit 1

CMD ["python", "api.py"]
