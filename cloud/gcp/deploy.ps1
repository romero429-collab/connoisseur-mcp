<#
.SYNOPSIS
    Turnkey Google Cloud Run deployment for Connoisseur AI V2 (Windows PowerShell 5.1+).
.DESCRIPTION
    Builds and pushes the slim V2 production container remotely via Google Cloud Build (zero local Docker required),
    then deploys directly to Google Cloud Run using your authenticated gcloud session.
#>
[CmdletBinding()]
param(
    [string]$ProjectId = $(if ($env:PROJECT_ID) { $env:PROJECT_ID } else { "" }),
    [string]$Region = $(if ($env:REGION) { $env:REGION } else { "us-central1" }),
    [string]$ArRepo = $(if ($env:AR_REPO) { $env:AR_REPO } else { "connoisseur-mcp" }),
    [string]$ImageName = $(if ($env:IMAGE_NAME) { $env:IMAGE_NAME } else { "connoisseur-ai" }),
    [string]$ServiceName = $(if ($env:SERVICE_NAME) { $env:SERVICE_NAME } else { "connoisseur-ai" }),
    [ValidateSet("auto", "gemini", "anthropic", "openai", "ollama", "demo")]
    [string]$LlmProvider = $(if ($env:LLM_PROVIDER) { $env:LLM_PROVIDER } else { "demo" }),
    [ValidateSet("discovery", "brand")]
    [string]$DeploymentMode = $(if ($env:DEPLOYMENT_MODE) { $env:DEPLOYMENT_MODE } else { "discovery" }),
    [string]$BrandTenantId = $(if ($env:BRAND_TENANT_ID) { $env:BRAND_TENANT_ID } else { "" }),
    [bool]$AllowUnauthenticated = $true,
    [string]$SecretBindings = $(if ($env:SECRET_BINDINGS) { $env:SECRET_BINDINGS } else { "" })
)

$ErrorActionPreference = "Stop"

# Auto-detect Google Cloud SDK bin directory if gcloud is not yet on PATH
if (-not (Get-Command gcloud -ErrorAction SilentlyContinue)) {
    $SdkBinCandidates = @(
        (Join-Path $env:LOCALAPPDATA "Google\Cloud SDK\google-cloud-sdk\bin"),
        "C:\Program Files (x86)\Google\Cloud SDK\google-cloud-sdk\bin",
        "C:\Program Files\Google\Cloud SDK\google-cloud-sdk\bin"
    )
    foreach ($binDir in $SdkBinCandidates) {
        if ($binDir -and (Test-Path (Join-Path $binDir "gcloud.cmd"))) {
            $env:PATH = "$binDir;$env:PATH"
            break
        }
    }
}

$GcloudInfo = Get-Command gcloud -ErrorAction SilentlyContinue
if (-not $GcloudInfo) {
    throw "Google Cloud CLI ('gcloud') was not found on PATH or standard install locations."
}
$GcloudCmd = $GcloudInfo.Source

function Invoke-Gcloud {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Arguments,
        [string]$FailureMessage = "gcloud command failed."
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $GcloudCmd @Arguments
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if ($exitCode -ne 0) {
        throw "$FailureMessage (exit code $exitCode)"
    }
}

if (-not $ProjectId) {
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $ProjectId = ((& $GcloudCmd config get-value project 2>$null) | Out-String).Trim()
    $ErrorActionPreference = $prevPref
}
if (-not $ProjectId -or $ProjectId -eq "(unset)") {
    throw "ProjectId is not set. Run 'gcloud config set project YOUR_PROJECT_ID' or pass -ProjectId."
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ImageUri = "$Region-docker.pkg.dev/$ProjectId/$ArRepo/${ImageName}:latest"

Write-Host "==> Target GCP Project : $ProjectId" -ForegroundColor Cyan
Write-Host "==> Region / Service   : $Region / $ServiceName" -ForegroundColor Cyan
Write-Host "==> Mode / Provider    : $DeploymentMode / $LlmProvider" -ForegroundColor Cyan
Write-Host "==> Container Image    : $ImageUri" -ForegroundColor Cyan
Write-Host ""

Write-Host "==> Enabling required Google Cloud APIs..." -ForegroundColor Cyan
Invoke-Gcloud -Arguments @(
    "services", "enable",
    "run.googleapis.com",
    "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com",
    "secretmanager.googleapis.com",
    "--project", $ProjectId
) -FailureMessage "Failed to enable required Google Cloud APIs"

Write-Host "==> Ensuring Artifact Registry repository '$ArRepo' exists in '$Region'..." -ForegroundColor Cyan
$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $GcloudCmd artifacts repositories describe $ArRepo --location $Region --project $ProjectId 2>$null | Out-Null
$repoExists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = $prevPref

if (-not $repoExists) {
    Invoke-Gcloud -Arguments @(
        "artifacts", "repositories", "create", $ArRepo,
        "--repository-format", "docker",
        "--location", $Region,
        "--description", "Connoisseur AI V2 container images",
        "--project", $ProjectId
    ) -FailureMessage "Failed to create Artifact Registry repository '$ArRepo'"
}

$Substitutions = "_REGION=$Region,_AR_REPO=$ArRepo,_IMAGE_NAME=$ImageName"

Write-Host "==> Building & pushing container remotely via Google Cloud Build..." -ForegroundColor Cyan
Push-Location $RepoRoot
try {
    Invoke-Gcloud -Arguments @(
        "builds", "submit",
        "--project", $ProjectId,
        "--config", "cloud/gcp/cloudbuild.yaml",
        "--substitutions", $Substitutions,
        "."
    ) -FailureMessage "Cloud Build remote container build failed"
} finally {
    Pop-Location
}

$EnvVars = "ENV=production,LLM_PROVIDER=$LlmProvider,DEPLOYMENT_MODE=$DeploymentMode,CONNOISSEUR_DB_PATH=/tmp/connoisseur.db,HOST=0.0.0.0"
if ($BrandTenantId) {
    $EnvVars = "$EnvVars,BRAND_TENANT_ID=$BrandTenantId"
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
    "--max-instances", "2",
    "--concurrency", "20",
    "--timeout", "120",
    "--set-env-vars", $EnvVars
)
if ($AllowUnauthenticated) {
    $DeployArgs += "--allow-unauthenticated"
} else {
    $DeployArgs += "--no-allow-unauthenticated"
}
if ($SecretBindings) {
    $DeployArgs += @("--set-secrets", $SecretBindings)
}

Invoke-Gcloud -Arguments $DeployArgs -FailureMessage "Cloud Run deployment failed"

$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$ServiceUrl = ((& $GcloudCmd run services describe $ServiceName --region $Region --project $ProjectId --format "value(status.url)") | Out-String).Trim()
$RevisionName = ((& $GcloudCmd run services describe $ServiceName --region $Region --project $ProjectId --format "value(status.latestReadyRevisionName)") | Out-String).Trim()
$ErrorActionPreference = $prevPref

Write-Host ""
Write-Host "=================================================================" -ForegroundColor Green
Write-Host " Connoisseur AI V2 deployed successfully!" -ForegroundColor Green
Write-Host " Image    : $ImageUri" -ForegroundColor Green
Write-Host " Revision : $RevisionName" -ForegroundColor Green
Write-Host " URL      : $ServiceUrl" -ForegroundColor Green
Write-Host "=================================================================" -ForegroundColor Green

if ($AllowUnauthenticated -and $ServiceUrl) {
    Write-Host "==> Verifying live /api/v1/health and / endpoints..." -ForegroundColor Cyan
    $healthResp = Invoke-WebRequest -Uri "$ServiceUrl/api/v1/health" -UseBasicParsing -TimeoutSec 30
    $healthJson = $healthResp.Content | ConvertFrom-Json
    if ($healthResp.StatusCode -ne 200 -or $healthJson.status -ne "ok") {
        throw "Health probe failed: HTTP $($healthResp.StatusCode)"
    }
    $rootResp = Invoke-WebRequest -Uri "$ServiceUrl/" -UseBasicParsing -TimeoutSec 30
    $brandOk = ($rootResp.Content -match "Connoisseur AI")
    if ($rootResp.StatusCode -ne 200 -or -not $brandOk) {
        throw "Root HTML probe failed: HTTP $($rootResp.StatusCode)"
    }
    Write-Host "[PASS] /api/v1/health HTTP $($healthResp.StatusCode) (venues=$($healthJson.venue_count), provider=$($healthJson.llm_provider)) | / HTTP $($rootResp.StatusCode) | URL=$ServiceUrl" -ForegroundColor Green
}
