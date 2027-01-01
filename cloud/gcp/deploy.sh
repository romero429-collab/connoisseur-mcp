#!/usr/bin/env bash
# Turnkey Google Cloud Run deployment for Connoisseur AI V2.1 (zero local Docker required).
# Works directly from Google Cloud Shell, Linux, or macOS.

set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-us-central1}"
AR_REPO="${AR_REPO:-connoisseur-mcp}"
IMAGE_NAME="${IMAGE_NAME:-connoisseur-ai}"
SERVICE_NAME="${SERVICE_NAME:-connoisseur-ai}"
LLM_PROVIDER="${LLM_PROVIDER:-demo}"
DEPLOYMENT_MODE="${DEPLOYMENT_MODE:-discovery}"
BRAND_TENANT_ID="${BRAND_TENANT_ID:-}"
ALLOW_UNAUTHENTICATED="${ALLOW_UNAUTHENTICATED:-true}"
SECRET_BINDINGS="${SECRET_BINDINGS:-}"

if [ -z "${PROJECT_ID}" ] || [ "${PROJECT_ID}" = "(unset)" ]; then
  echo "Error: PROJECT_ID is not set." >&2
  echo "Run 'gcloud config set project YOUR_PROJECT_ID' or export PROJECT_ID=YOUR_PROJECT_ID and retry." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${IMAGE_NAME}:latest"

echo "==> Target GCP Project : ${PROJECT_ID}"
echo "==> Region / Service   : ${REGION} / ${SERVICE_NAME}"
echo "==> Mode / Provider    : ${DEPLOYMENT_MODE} / ${LLM_PROVIDER}"
echo "==> Container Image    : ${IMAGE_URI}"
echo ""

echo "==> Enabling required Google Cloud APIs..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  --project "${PROJECT_ID}"

echo "==> Ensuring Artifact Registry repository '${AR_REPO}' exists in '${REGION}'..."
if ! gcloud artifacts repositories describe "${AR_REPO}" --location "${REGION}" --project "${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format docker \
    --location "${REGION}" \
    --description "Connoisseur AI V2.1 container images" \
    --project "${PROJECT_ID}"
fi

echo "==> Building & pushing container remotely via Google Cloud Build..."
pushd "${REPO_ROOT}" >/dev/null
gcloud builds submit \
  --project "${PROJECT_ID}" \
  --config cloud/gcp/cloudbuild.yaml \
  --substitutions "_REGION=${REGION},_AR_REPO=${AR_REPO},_IMAGE_NAME=${IMAGE_NAME}" \
  .
popd >/dev/null

ENV_VARS="ENV=production,LLM_PROVIDER=${LLM_PROVIDER},DEPLOYMENT_MODE=${DEPLOYMENT_MODE},CONNOISSEUR_DB_PATH=/tmp/connoisseur.db,HOST=0.0.0.0"
if [ -n "${BRAND_TENANT_ID}" ]; then
  ENV_VARS="${ENV_VARS},BRAND_TENANT_ID=${BRAND_TENANT_ID}"
fi

echo "==> Deploying '${SERVICE_NAME}' to Google Cloud Run..."
DEPLOY_ARGS=(
  run deploy "${SERVICE_NAME}"
  --project "${PROJECT_ID}"
  --image "${IMAGE_URI}"
  --region "${REGION}"
  --platform managed
  --port 8080
  --cpu 1
  --memory 1Gi
  --min-instances 0
  --max-instances 2
  --concurrency 20
  --timeout 120
  --set-env-vars "${ENV_VARS}"
)

if [ "${ALLOW_UNAUTHENTICATED}" = "true" ]; then
  DEPLOY_ARGS+=(--allow-unauthenticated)
else
  DEPLOY_ARGS+=(--no-allow-unauthenticated)
fi

if [ -n "${SECRET_BINDINGS}" ]; then
  DEPLOY_ARGS+=(--set-secrets "${SECRET_BINDINGS}")
fi

gcloud "${DEPLOY_ARGS[@]}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" \
  --region "${REGION}" \
  --project "${PROJECT_ID}" \
  --format 'value(status.url)')"

echo ""
echo "================================================================="
echo " Connoisseur AI V2.1 deployed successfully!"
echo " Image : ${IMAGE_URI}"
echo " URL   : ${SERVICE_URL}"
echo "================================================================="

if [ "${ALLOW_UNAUTHENTICATED}" = "true" ] && [ -n "${SERVICE_URL}" ]; then
  echo "==> Verifying live /api/v1/health and / endpoints..."
  HEALTH_CODE="$(curl -sSf -o /dev/null -w "%{http_code}" "${SERVICE_URL}/api/v1/health")"
  ROOT_CODE="$(curl -sSf -o /dev/null -w "%{http_code}" "${SERVICE_URL}/")"
  echo "[PASS] /api/v1/health HTTP ${HEALTH_CODE} | / HTTP ${ROOT_CODE} | URL=${SERVICE_URL}"
fi
