# syntax=docker/dockerfile:1
# Connoisseur AI — Production Google Cloud Run Container Image

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    GRADIO_SERVER_NAME=0.0.0.0 \
    PORT=8080

WORKDIR /app

# Create non-root runtime user
RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid appgroup --shell /usr/sbin/nologin --create-home appuser

# Install Python dependencies first for optimal layer caching
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source and restaurant catalog data
COPY data_loader.py server.py client.py app.py ./
COPY scripts/ ./scripts/
COPY data/ ./data/

RUN chown -R appuser:appgroup /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=3)" || exit 1

CMD ["python", "app.py"]
