<#
.SYNOPSIS
    Turnkey Google Cloud Run deployment for Connoisseur AI (Windows PowerShell 5.1+).
.DESCRIPTION
    Builds and pushes the production container remotely via Google Cloud Build (zero local Docker required),
    then deploys directly to Google Cloud Run using your authenticated gcloud session.
#>
[CmdletBinding()]
param(
    [string]$ProjectId = "",
    [string]$Region = "us-central1",
    [string]$ArRepo = "connoisseur-mcp",
    [string]$ImageName = "connoisseur-ai",
    [string]$ServiceName = "connoisseur-ai",
    [ValidateSet("auto", "anthropic", "openai", "watsonx", "demo")]
    [string]$LlmProvider = "auto",
    [bool]$AllowUnauthenticated = $true,
    [string]$SecretBindings = ""
)

$ErrorActionPreference = "Stop"

if (-not $ProjectId) {
    $ProjectId = (gcloud config get-value project 2>$null).Trim()
}
if (-not $ProjectId -or $ProjectId -eq "(unset)") {
    throw "ProjectId is not set. Run 'gcloud config set project YOUR_PROJECT_ID' or pass -ProjectId."
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ImageUri = "$Region-docker.pkg.dev/$ProjectId/$ArRepo/${ImageName}:latest"

Write-Host "==> Target GCP Project : $ProjectId" -ForegroundColor Cyan
Write-Host "==> Region / Service   : $Region / $ServiceName" -ForegroundColor Cyan
Write-Host "==> Container Image    : $ImageUri" -ForegroundColor Cyan
Write-Host ""

Write-Host "==> Enabling required Google Cloud APIs..." -ForegroundColor Cyan
gcloud services enable `
    run.googleapis.com `
    cloudbuild.googleapis.com `
    artifactregistry.googleapis.com `
    secretmanager.googleapis.com `
    --project $ProjectId
if ($LASTEXITCODE -ne 0) { throw "Failed to enable Google Cloud APIs." }

Write-Host "==> Ensuring Artifact Registry repository '$ArRepo' exists in '$Region'..." -ForegroundColor Cyan
$ErrorActionPreference = "Continue"
gcloud artifacts repositories describe $ArRepo --location $Region --project $ProjectId 2>$null | Out-Null
$repoExists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"

if (-not $repoExists) {
    gcloud artifacts repositories create $ArRepo `
        --repository-format docker `
        --location $Region `
        --description "Connoisseur AI container images" `
        --project $ProjectId
    if ($LASTEXITCODE -ne 0) { throw "Failed to create Artifact Registry repository." }
}

$Substitutions = "_REGION=$Region,_AR_REPO=$ArRepo,_IMAGE_NAME=$ImageName"

Write-Host "==> Building & pushing container remotely via Google Cloud Build..." -ForegroundColor Cyan
Push-Location $RepoRoot
try {
    gcloud builds submit `
        --project $ProjectId `
        --config cloud/gcp/cloudbuild.yaml `
        --substitutions $Substitutions `
        .
    if ($LASTEXITCODE -ne 0) { throw "Cloud Build image build failed." }
} finally {
    Pop-Location
}

Write-Host "==> Deploying '$ServiceName' to Google Cloud Run..." -ForegroundColor Cyan
$DeployArgs = @(
    "run", "deploy", $ServiceName,
    "--project", $ProjectId,
    "--image", $ImageUri,
    "--region", $Region,
    "--platform", "managed",
    "--port", "8080",
    "--cpu", "1",
    "--memory", "1Gi",
    "--min-instances", "0",
    "--max-instances", "5",
    "--concurrency", "20",
    "--timeout", "300",
    "--set-env-vars", "LLM_PROVIDER=$LlmProvider,GRADIO_SERVER_NAME=0.0.0.0"
)
if ($AllowUnauthenticated) {
    $DeployArgs += "--allow-unauthenticated"
} else {
    $DeployArgs += "--no-allow-unauthenticated"
}
if ($SecretBindings) {
    $DeployArgs += @("--set-secrets", $SecretBindings)
}

& gcloud @DeployArgs
if ($LASTEXITCODE -ne 0) { throw "Cloud Run deployment failed." }

$ServiceUrl = (gcloud run services describe $ServiceName --region $Region --project $ProjectId --format "value(status.url)").Trim()
Write-Host ""
Write-Host "=================================================================" -ForegroundColor Green
Write-Host " Connoisseur AI deployed successfully!" -ForegroundColor Green
Write-Host " Image : $ImageUri" -ForegroundColor Green
Write-Host " URL   : $ServiceUrl" -ForegroundColor Green
Write-Host "=================================================================" -ForegroundColor Green

if ($AllowUnauthenticated -and $ServiceUrl) {
    Write-Host "==> Verifying live endpoint health..." -ForegroundColor Cyan
    $resp = Invoke-WebRequest -Uri $ServiceUrl -UseBasicParsing -TimeoutSec 20
    Write-Host "[PASS] Live Cloud Run probe returned HTTP $($resp.StatusCode): $ServiceUrl" -ForegroundColor Green
}
