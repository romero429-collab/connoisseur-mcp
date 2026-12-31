<#
.SYNOPSIS
    Turnkey Google Cloud Run deployment for Connoisseur AI (Windows PowerShell 5.1+).
.DESCRIPTION
    Builds the production container remotely via Google Cloud Build (zero local Docker required),
    pushes to Artifact Registry, and deploys Connoisseur AI to Google Cloud Run with scale-to-zero.
#>
[CmdletBinding()]
param(
    [string]$ProjectId = "",
    [string]$Region = "us-central1",
    [string]$RepoName = "connoisseur-mcp",
    [string]$ServiceName = "connoisseur-ai",
    [ValidateSet("auto", "anthropic", "openai", "watsonx", "demo")]
    [string]$LlmProvider = "auto",
    [bool]$AllowUnauthenticated = $true,
    [string]$AnthropicSecret = "",
    [string]$OpenAiSecret = ""
)

$ErrorActionPreference = "Stop"

if (-not $ProjectId) {
    $ProjectId = (gcloud config get-value project 2>$null).Trim()
}
if (-not $ProjectId) {
    throw "ProjectId is not set. Run 'gcloud config set project YOUR_PROJECT_ID' or pass -ProjectId."
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$AllowFlag = if ($AllowUnauthenticated) { "true" } else { "false" }

Write-Host "==> Enabling required Google Cloud APIs..." -ForegroundColor Cyan
gcloud services enable `
    run.googleapis.com `
    cloudbuild.googleapis.com `
    artifactregistry.googleapis.com `
    secretmanager.googleapis.com `
    --project $ProjectId
if ($LASTEXITCODE -ne 0) { throw "Failed to enable Google Cloud APIs." }

Write-Host "==> Ensuring Artifact Registry repository '$RepoName' exists in '$Region'..." -ForegroundColor Cyan
$ErrorActionPreference = "Continue"
gcloud artifacts repositories describe $RepoName --location $Region --project $ProjectId 2>$null | Out-Null
$repoExists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"

if (-not $repoExists) {
    gcloud artifacts repositories create $RepoName `
        --repository-format docker `
        --location $Region `
        --description "Connoisseur AI container images" `
        --project $ProjectId
    if ($LASTEXITCODE -ne 0) { throw "Failed to create Artifact Registry repository." }
}

$Substitutions = "_REGION=$Region,_REPO=$RepoName,_SERVICE=$ServiceName,_ALLOW_UNAUTHENTICATED=$AllowFlag,_LLM_PROVIDER=$LlmProvider,_ANTHROPIC_SECRET=$AnthropicSecret,_OPENAI_SECRET=$OpenAiSecret"

Write-Host "==> Submitting remote build and Cloud Run deployment..." -ForegroundColor Cyan
Push-Location $RepoRoot
try {
    gcloud builds submit `
        --project $ProjectId `
        --config cloud/gcp/cloudbuild.yaml `
        --substitutions $Substitutions `
        .
    if ($LASTEXITCODE -ne 0) { throw "Cloud Build deployment failed." }
} finally {
    Pop-Location
}

$ServiceUrl = (gcloud run services describe $ServiceName --region $Region --project $ProjectId --format "value(status.url)").Trim()
Write-Host ""
Write-Host "=================================================================" -ForegroundColor Green
Write-Host " Connoisseur AI deployed successfully!" -ForegroundColor Green
Write-Host " Service : $ServiceName ($Region)" -ForegroundColor Green
Write-Host " URL     : $ServiceUrl" -ForegroundColor Green
Write-Host "=================================================================" -ForegroundColor Green
