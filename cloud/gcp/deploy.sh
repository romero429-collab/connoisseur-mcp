#!/usr/bin/env bash
# Turnkey Google Cloud Run deployment for Connoisseur AI (zero local Docker required).
# Works directly from Google Cloud Shell, Linux, or macOS.

set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-us-central1}"
REPO_NAME="${REPO_NAME:-connoisseur-mcp}"
SERVICE_NAME="${SERVICE_NAME:-connoisseur-ai}"
LLM_PROVIDER="${LLM_PROVIDER:-auto}"
ALLOW_UNAUTHENTICATED="${ALLOW_UNAUTHENTICATED:-true}"
ANTHROPIC_SECRET="${ANTHROPIC_SECRET:-}"
OPENAI_SECRET="${OPENAI_SECRET:-}"

if [ -z "${PROJECT_ID}" ]; then
  echo "Error: PROJECT_ID is not set. Run 'gcloud config set project YOUR_PROJECT_ID' or export PROJECT_ID." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/${SERVICE_NAME}:latest"

echo "==> Enabling required Google Cloud APIs..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  --project "${PROJECT_ID}"

echo "==> Ensuring Artifact Registry repository '${REPO_NAME}' exists in '${REGION}'..."
if ! gcloud artifacts repositories describe "${REPO_NAME}" --location "${REGION}" --project "${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${REPO_NAME}" \
    --repository-format docker \
    --location "${REGION}" \
    --description "Connoisseur AI container images" \
    --project "${PROJECT_ID}"
fi

echo "==> Building container remotely via Google Cloud Build (no local Docker required)..."
pushd "${REPO_ROOT}" >/dev/null
gcloud builds submit \
  --project "${PROJECT_ID}" \
  --config cloud/gcp/cloudbuild.yaml \
  --substitutions "_REGION=${REGION},_REPO=${REPO_NAME},_SERVICE=${SERVICE_NAME},_ALLOW_UNAUTHENTICATED=${ALLOW_UNAUTHENTICATED},_LLM_PROVIDER=${LLM_PROVIDER},_ANTHROPIC_SECRET=${ANTHROPIC_SECRET},_OPENAI_SECRET=${OPENAI_SECRET}" \
  .
popd >/dev/null

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" \
  --region "${REGION}" \
  --project "${PROJECT_ID}" \
  --format 'value(status.url)')"

echo ""
echo "================================================================="
echo " Connoisseur AI deployed successfully!"
echo " Image : ${IMAGE_URI}"
echo " URL   : ${SERVICE_URL}"
echo "================================================================="
