# Deploying Connoisseur AI V2.1 on Google Cloud Run

This deployment stack packages **Connoisseur AI V2.1** (FastAPI web backend, 3-zone editorial SPA, SQLite FTS5 + NumPy hybrid engine, and Streamable HTTP `/mcp` surface) into a hardened, non-root, read-only `/app` container image optimized for **Google Cloud Run** with automatic scale-to-zero.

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
3. Builds and pushes the slim production image remotely via `cloud/gcp/cloudbuild.yaml` (tagging `${BUILD_ID}` and `latest`, zero test tools baked in).
4. Deploys to Google Cloud Run using your authenticated `gcloud` session (`--max-instances 2`, `--timeout 120`, `ENV=production`, `CONNOISSEUR_DB_PATH=/tmp/connoisseur.db`).
5. Prints the live `https://*.run.app` URL and verifies HTTP `200` on `/api/v1/health` and `/`.

Out of the box (without API keys), Connoisseur AI V2.1 launches immediately in **Instant Demo Concierge** mode using deterministic grounded SQLite hybrid synthesis.

---

## 2. Configure Secrets via Google Cloud Secret Manager

Never bake API keys or signing secrets into Docker images or commit them to source control. Store credentials in **Google Cloud Secret Manager** and bind them via `SECRET_BINDINGS` (or `-SecretBindings` in PowerShell).

### Recommended Production Secrets (`BOOKING_SIGNING_SECRET`, `MCP_API_KEY`, and LLM Keys)

```bash
# 1. Persistent 32+ byte HMAC-SHA256 signing key for 2-phase HITL reservations
openssl rand -hex 32 | gcloud secrets create connoisseur-booking-secret --data-file=-

# 2. Optional Bearer API key protecting /mcp Streamable HTTP endpoint
openssl rand -hex 24 | gcloud secrets create connoisseur-mcp-api-key --data-file=-

# 3. Google Gemini (Recommended for <$5/mo Cloud Run)
printf '%s' "your-gemini-key" | gcloud secrets create connoisseur-gemini-key --data-file=-

LLM_PROVIDER="gemini" \
SECRET_BINDINGS="GEMINI_API_KEY=connoisseur-gemini-key:latest,BOOKING_SIGNING_SECRET=connoisseur-booking-secret:latest,MCP_API_KEY=connoisseur-mcp-api-key:latest" \
./cloud/gcp/deploy.sh
```

### Anthropic Claude or OpenAI

```bash
# Anthropic Claude
printf '%s' "sk-ant-your-key" | gcloud secrets create connoisseur-anthropic-key --data-file=-

LLM_PROVIDER="anthropic" \
SECRET_BINDINGS="ANTHROPIC_API_KEY=connoisseur-anthropic-key:latest,BOOKING_SIGNING_SECRET=connoisseur-booking-secret:latest" \
./cloud/gcp/deploy.sh

# OpenAI
printf '%s' "sk-your-openai-key" | gcloud secrets create connoisseur-openai-key --data-file=-

LLM_PROVIDER="openai" \
SECRET_BINDINGS="OPENAI_API_KEY=connoisseur-openai-key:latest,BOOKING_SIGNING_SECRET=connoisseur-booking-secret:latest" \
./cloud/gcp/deploy.sh
```

Ensure the dedicated Cloud Run runtime service account (`connoisseur-runtime-sa@PROJECT_ID.iam.gserviceaccount.com`) holds least-privilege `roles/secretmanager.secretAccessor` only on referenced secrets.

---

## 3. Declarative Knative Deployment (`service.yaml`)

For GitOps or infrastructure-as-code workflows, update `PROJECT_ID`, `REGION`, optional `serviceAccountName`, and Secret Manager bindings in `cloud/gcp/service.yaml` and apply directly:

```bash
gcloud run services replace cloud/gcp/service.yaml --region us-central1
```

---

## 4. Custom Domain Mapping & Single-Brand Locking

Map a restaurant brand domain (for example, `concierge.yourrestaurant.com`) to a server-locked Brand Mode deployment:

```powershell
.\cloud\gcp\deploy.ps1 -ProjectId "your-gcp-project-id" -DeploymentMode brand -BrandTenantId harbor-group
```

```bash
gcloud beta run domain-mappings create \
  --service connoisseur-ai \
  --domain concierge.yourrestaurant.com \
  --region us-central1
```

---

## 5. Cost Optimization & Billing Kill-Switch (`<$5/mo` Target)

The deployment scripts and `service.yaml` enforce:

- `--min-instances=0` — **zero idle compute charges** during off-hours
- `--max-instances=2` — bounded concurrency cap protecting against traffic spikes
- `--cpu=1`, `--memory=1Gi`, `--concurrency=20`, `--timeout=120` — balanced hospitality footprint
- `run.googleapis.com/startup-cpu-boost: "true"` — fast cold starts for the first diner session

Install the optional monthly USD budget cap + Gen 2 Pub/Sub auto-shutoff kill-switch (`--ingress-settings=internal-only`, `--timeout=60`):

```powershell
.\cloud\gcp\install_billing_caps.ps1 -HostProjectId "your-gcp-project-id" -CapUsd 10
```

---

## 6. Production Security Checklist

- [x] Non-root container user (`appuser`, UID `10001`) with `allowPrivilegeEscalation: false` and read-only `root:root` `/app` (`chmod -R a+rX,a-w /app`)
- [x] Slim runtime image (`requirements.txt` only — zero `pytest` or dev/legacy packages)
- [x] GFE-safe `/api/v1/health` startup, liveness, and Docker healthcheck probes
- [x] Per-IP sliding-window rate limiting (rightmost untrusted `X-Forwarded-For` hop), 64 KiB/256 KiB body size caps, strict CSP/HSTS/COOP/Permissions-Policy headers, and `/docs` disabled in `ENV=production`
- [x] Optional `MCP_API_KEY` constant-time Bearer auth + `Origin` anti-DNS-rebinding validation on `/mcp`
- [x] Set `ALLOW_UNAUTHENTICATED=false` for private internal staff deployments behind IAM or IAP
- [x] Rotate API keys and `BOOKING_SIGNING_SECRET` in Secret Manager without rebuilding container images
