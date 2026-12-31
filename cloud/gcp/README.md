# Deploying Connoisseur AI on Google Cloud Run

This deployment stack packages **Connoisseur AI** (the Gradio concierge host + embedded stdio MCP server + restaurant catalog) into a hardened, non-root container image optimized for **Google Cloud Run** with automatic scale-to-zero.

## Prerequisites

- A Google Cloud project with billing enabled
- `gcloud` CLI authenticated (`gcloud auth login`) **or** Google Cloud Shell (zero local Docker required)

---

## 1. Zero-Docker Quickstart (Google Cloud Shell / Linux / macOS)

Open **Google Cloud Shell**, clone this repository, and run:

```bash
git clone https://github.com/romero429-collab/connoisseur-mcp.git
cd connoisseur-mcp

export PROJECT_ID="$(gcloud config get-value project)"
export REGION="us-central1"

chmod +x cloud/gcp/deploy.sh
./cloud/gcp/deploy.sh
```

Or on **Windows PowerShell**:

```powershell
.\cloud\gcp\deploy.ps1 -ProjectId "your-gcp-project-id" -Region "us-central1"
```

What `deploy.sh` / `deploy.ps1` does automatically:
1. Enables Cloud Run, Cloud Build, Artifact Registry, and Secret Manager APIs.
2. Creates the `connoisseur-mcp` Docker repository in Artifact Registry if needed.
3. Builds and pushes the image remotely via `cloud/gcp/cloudbuild.yaml` (tagging `${BUILD_ID}` and `latest`).
4. Deploys to Google Cloud Run using your authenticated `gcloud` session (no custom Cloud Build IAM required on fresh projects).
5. Prints the live `https://*.run.app` URL and verifies HTTP `200` health automatically.

Out of the box (without API keys), Connoisseur AI launches immediately in **Instant Demo Concierge** mode using live MCP stdio tools against your restaurant catalog.

---

## 2. Configure Live LLM API Keys via Secret Manager

Never bake API keys into Docker images or commit them to source control. Store provider credentials in **Google Cloud Secret Manager** and pass them via `SECRET_BINDINGS` (or `-SecretBindings` in PowerShell).

### Option A — Anthropic Claude (Recommended)

```bash
printf '%s' "sk-ant-your-key" | gcloud secrets create connoisseur-anthropic-key --data-file=-

LLM_PROVIDER="anthropic" \
SECRET_BINDINGS="ANTHROPIC_API_KEY=connoisseur-anthropic-key:latest" \
./cloud/gcp/deploy.sh
```

### Option B — OpenAI or Google Gemini (OpenAI-Compatible Endpoint)

```bash
printf '%s' "your-api-key" | gcloud secrets create connoisseur-openai-key --data-file=-

# For OpenAI (gpt-4o-mini):
LLM_PROVIDER="openai" \
SECRET_BINDINGS="OPENAI_API_KEY=connoisseur-openai-key:latest" \
./cloud/gcp/deploy.sh

# For Google Gemini via OpenAI-compatible API:
gcloud run services update connoisseur-ai \
  --region us-central1 \
  --update-env-vars "LLM_PROVIDER=openai,OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai,OPENAI_MODEL=gemini-2.0-flash" \
  --set-secrets "OPENAI_API_KEY=connoisseur-openai-key:latest"
```

### Option C — IBM watsonx.ai

```bash
printf '%s' "your-watsonx-key" | gcloud secrets create connoisseur-watsonx-key --data-file=-

gcloud run services update connoisseur-ai \
  --region us-central1 \
  --update-env-vars "LLM_PROVIDER=watsonx,WATSONX_AI_PROJECT_ID=your-project-id,WATSONX_URL=https://us-south.ml.cloud.ibm.com" \
  --set-secrets "WATSONX_APIKEY=connoisseur-watsonx-key:latest"
```

Ensure the Cloud Run runtime service account holds `roles/secretmanager.secretAccessor` on any referenced secrets.

---

## 3. Declarative Knative Deployment (`service.yaml`)

For GitOps or infrastructure-as-code workflows, update `PROJECT_ID` and `REGION` in `cloud/gcp/service.yaml` and apply directly:

```bash
gcloud run services replace cloud/gcp/service.yaml --region us-central1
```

---

## 4. Custom Domain Mapping for Restaurants & Hospitality Groups

Map your brand domain (for example, `concierge.yourrestaurant.com`) to the Cloud Run service:

```bash
gcloud beta run domain-mappings create \
  --service connoisseur-ai \
  --domain concierge.yourrestaurant.com \
  --region us-central1
```

Follow the DNS record instructions printed by `gcloud` to enable automatic Google-managed TLS certificates.

---

## 5. Cost Optimization (Scale-to-Zero)

The deployment scripts and `service.yaml` configure:

- `--min-instances=0` — **zero idle compute charges** during off-hours
- `--max-instances=5` — bounded concurrency cap protecting against traffic spikes
- `--cpu=1`, `--memory=1Gi`, `--concurrency=20` — balanced footprint for hospitality workloads
- `run.googleapis.com/startup-cpu-boost: "true"` — fast cold starts for the first diner session

To eliminate cold starts during peak dinner service, raise `--min-instances=1` via Cloud Scheduler before service hours and return to `0` after closing.

---

## 6. Production Security Checklist

- [x] Non-root container user (`appuser`, UID `10001`) with `allowPrivilegeEscalation: false`
- [x] Least-privilege subprocess env scrubbing: LLM keys stored in Cloud Run are **never** forwarded to the `server.py` MCP stdio subprocess
- [x] Strict read-only data containment (`DATA_DIR` constrained inside `/app`, 5 MB file limit)
- [x] Gradio `share=False` hardcoded (no third-party public tunnels)
- [x] Set `ALLOW_UNAUTHENTICATED=false` for private internal staff/concierge deployments behind IAM or Identity-Aware Proxy (IAP)
- [x] Rotate API keys in Secret Manager without rebuilding container images
