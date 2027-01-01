<#
.SYNOPSIS
    Installs monthly USD Billing Budgets and a Cloud Functions Gen 2 Pub/Sub auto-shutoff
    kill-switch across all projects linked to the active Google Cloud Billing Account.
.DESCRIPTION
    Idempotent, zero-secret operational script for Windows PowerShell 5.1+.
    Automatically discovers the active open billing account (never hardcoding billing IDs),
    deploys the Gen 2 Cloud Function `stop-billing-on-cap` wired to Pub/Sub topic
    `budget-killswitch-alerts`, binds least-privilege `roles/billing.projectManager` on each
    protected project, and creates one monthly cap budget per billed project named
    `cap-<CapUsd>usd-<PROJECT_ID>`.
#>
[CmdletBinding()]
param(
    [string]$HostProjectId = $(if ($env:PROJECT_ID) { $env:PROJECT_ID } else { "" }),
    [string]$Region = "us-central1",
    [int]$CapUsd = 10,
    [string]$BillingAccountId = "",
    [string]$TopicName = "budget-killswitch-alerts",
    [string]$ServiceAccountId = "billing-killswitch-sa",
    [string]$FunctionName = "stop-billing-on-cap",
    [switch]$ForceRedeployFunction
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

$GcloudCmdInfo = Get-Command gcloud.cmd -ErrorAction SilentlyContinue
if (-not $GcloudCmdInfo) {
    $GcloudCmdInfo = Get-Command gcloud -ErrorAction SilentlyContinue
}
if (-not $GcloudCmdInfo) {
    throw "Google Cloud CLI ('gcloud') was not found on PATH or standard install locations."
}
$GcloudCmd = $GcloudCmdInfo.Source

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

function Invoke-GcloudCapture {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Arguments
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & $GcloudCmd @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
    return [PSCustomObject]@{
        ExitCode = $exitCode
        Lines    = @($out | ForEach-Object { "$_" })
        Text     = ($out | Out-String).Trim()
    }
}

if (-not $HostProjectId) {
    $projRes = Invoke-GcloudCapture -Arguments @("config", "get-value", "project")
    $HostProjectId = $projRes.Text
}
if (-not $HostProjectId -or $HostProjectId -eq "(unset)") {
    throw "HostProjectId is not set. Run 'gcloud config set project YOUR_PROJECT_ID', set PROJECT_ID env var, or pass -HostProjectId."
}

# 1. Enable required APIs on host project first (enables dedicated quota via --billing-project)
Write-Host "==> Enabling required APIs on '$HostProjectId'..." -ForegroundColor Cyan
Invoke-Gcloud -Arguments @(
    "services", "enable",
    "billingbudgets.googleapis.com",
    "pubsub.googleapis.com",
    "cloudfunctions.googleapis.com",
    "cloudbilling.googleapis.com",
    "eventarc.googleapis.com",
    "run.googleapis.com",
    "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com",
    "--project", $HostProjectId
) -FailureMessage "Failed to enable required billing kill-switch APIs"

# 2. Discover active open billing account (zero hardcoded IDs)
if (-not $BillingAccountId) {
    Write-Host "==> Discovering active open Google Cloud Billing Account..." -ForegroundColor Cyan
    $acctRes = Invoke-GcloudCapture -Arguments @(
        "billing", "accounts", "list",
        "--billing-project=$HostProjectId",
        "--filter=open=true",
        "--format=value(name)"
    )
    if ($acctRes.ExitCode -ne 0) {
        throw "Failed to list open billing accounts: $($acctRes.Text)"
    }
    $openAccounts = @($acctRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($openAccounts.Count -eq 0) {
        throw "No open Google Cloud Billing Accounts found."
    }
    if ($openAccounts.Count -gt 1) {
        throw "Multiple open billing accounts found ($($openAccounts.Count)). Pass -BillingAccountId explicitly."
    }
    $BillingAccountId = $openAccounts[0] -replace '^billingAccounts/', ''
} else {
    $BillingAccountId = $BillingAccountId -replace '^billingAccounts/', ''
}

$MaskedBilling = if ($BillingAccountId.Length -gt 6) {
    "****-" + $BillingAccountId.Substring($BillingAccountId.Length - 6)
} else {
    "****"
}

$ServiceAccountEmail = "$ServiceAccountId@$HostProjectId.iam.gserviceaccount.com"
$TopicFullPath = "projects/$HostProjectId/topics/$TopicName"
$SourceDir = (Resolve-Path (Join-Path $PSScriptRoot "billing-killswitch")).Path

Write-Host "==> Host Project     : $HostProjectId" -ForegroundColor Cyan
Write-Host "==> Region           : $Region" -ForegroundColor Cyan
Write-Host "==> Monthly Cap      : `$$CapUsd USD / project" -ForegroundColor Cyan
Write-Host "==> Billing Account  : $MaskedBilling" -ForegroundColor Cyan
Write-Host "==> Kill-Switch SA   : $ServiceAccountEmail" -ForegroundColor Cyan
Write-Host "==> Pub/Sub Topic    : $TopicFullPath" -ForegroundColor Cyan
Write-Host ""

# 3. Create Pub/Sub topic (idempotent)
Write-Host "==> Ensuring Pub/Sub topic '$TopicName' exists..." -ForegroundColor Cyan
$topicCheck = Invoke-GcloudCapture -Arguments @(
    "pubsub", "topics", "describe", $TopicName,
    "--project", $HostProjectId
)
if ($topicCheck.ExitCode -ne 0) {
    Invoke-Gcloud -Arguments @(
        "pubsub", "topics", "create", $TopicName,
        "--project", $HostProjectId
    ) -FailureMessage "Failed to create Pub/Sub topic '$TopicName'"
} else {
    Write-Host "    [OK] Topic '$TopicName' already exists." -ForegroundColor Green
}

# 4. Create dedicated least-privilege service account (idempotent)
Write-Host "==> Ensuring service account '$ServiceAccountEmail' exists..." -ForegroundColor Cyan
$saCheck = Invoke-GcloudCapture -Arguments @(
    "iam", "service-accounts", "describe", $ServiceAccountEmail,
    "--project", $HostProjectId
)
if ($saCheck.ExitCode -ne 0) {
    Invoke-Gcloud -Arguments @(
        "iam", "service-accounts", "create", $ServiceAccountId,
        "--display-name", "Billing Auto-Shutoff Kill-Switch",
        "--project", $HostProjectId
    ) -FailureMessage "Failed to create service account '$ServiceAccountEmail'"
    Write-Host "    Waiting 8s for new service account IAM propagation..." -ForegroundColor Yellow
    Start-Sleep -Seconds 8
} else {
    Write-Host "    [OK] Service account '$ServiceAccountEmail' already exists." -ForegroundColor Green
}

# 5. Deploy Gen 2 Cloud Function kill-switch (skip if already ACTIVE unless -ForceRedeployFunction)
$fnCheck = Invoke-GcloudCapture -Arguments @(
    "functions", "describe", $FunctionName,
    "--gen2",
    "--project", $HostProjectId,
    "--region", $Region,
    "--format=value(state)"
)
if ($ForceRedeployFunction -or $fnCheck.ExitCode -ne 0 -or $fnCheck.Text.Trim() -ne "ACTIVE") {
    Write-Host "==> Deploying Gen 2 Cloud Function '$FunctionName' in '$Region'..." -ForegroundColor Cyan
    Invoke-Gcloud -Arguments @(
        "functions", "deploy", $FunctionName,
        "--gen2",
        "--project", $HostProjectId,
        "--region", $Region,
        "--runtime", "python312",
        "--source", $SourceDir,
        "--entry-point", "stop_billing",
        "--trigger-topic", $TopicName,
        "--service-account", $ServiceAccountEmail,
        "--ingress-settings=internal-only",
        "--timeout=60",
        "--memory", "256Mi",
        "--max-instances", "2",
        "--quiet"
    ) -FailureMessage "Failed to deploy Cloud Function '$FunctionName'"
} else {
    Write-Host "    [OK] Gen 2 Cloud Function '$FunctionName' is already ACTIVE (pass -ForceRedeployFunction to update)." -ForegroundColor Green
}

# 6. List ALL billing-linked projects (using dedicated host project quota)
Write-Host "==> Listing all projects linked to billing account ($MaskedBilling)..." -ForegroundColor Cyan
$linkedRes = Invoke-GcloudCapture -Arguments @(
    "billing", "projects", "list",
    "--billing-account=$BillingAccountId",
    "--billing-project=$HostProjectId",
    "--format=value(projectId)"
)
if ($linkedRes.ExitCode -ne 0) {
    throw "Failed to list billing-linked projects: $($linkedRes.Text)"
}
$linkedProjects = @($linkedRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ })
Write-Host "    Found $($linkedProjects.Count) billing-linked project(s): $($linkedProjects -join ', ')" -ForegroundColor Cyan

# 7. Bind least-privilege roles/billing.projectManager on EACH protected project
Write-Host "==> Binding project-level roles/billing.projectManager to '$ServiceAccountEmail'..." -ForegroundColor Cyan
$IamBoundProjects = @()
$IamFailedProjects = @()
foreach ($projId in $linkedProjects) {
    $bindRes = Invoke-GcloudCapture -Arguments @(
        "projects", "add-iam-policy-binding", $projId,
        "--member=serviceAccount:$ServiceAccountEmail",
        "--role=roles/billing.projectManager",
        "--quiet"
    )
    if ($bindRes.ExitCode -eq 0) {
        $IamBoundProjects += $projId
        Write-Host "    [OK] Bound roles/billing.projectManager on project '$projId'." -ForegroundColor Green
    } else {
        $IamFailedProjects += $projId
        Write-Host "    [WARN] Could not bind roles/billing.projectManager on '$projId': $($bindRes.Text)" -ForegroundColor Yellow
    }
}

# 8. Create $CapUsd/month budgets across ALL billing-linked projects (idempotent)
$existingBudgetsRes = Invoke-GcloudCapture -Arguments @(
    "billing", "budgets", "list",
    "--billing-account=$BillingAccountId",
    "--billing-project=$HostProjectId",
    "--format=value(displayName)"
)
$existingBudgetNames = @()
if ($existingBudgetsRes.ExitCode -eq 0) {
    $existingBudgetNames = @($existingBudgetsRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}

foreach ($projId in $linkedProjects) {
    $budgetName = "cap-${CapUsd}usd-$projId"
    if ($existingBudgetNames -contains $budgetName) {
        Write-Host "    [SKIP] Budget '$budgetName' already exists." -ForegroundColor Green
        continue
    }

    $numRes = Invoke-GcloudCapture -Arguments @(
        "projects", "describe", $projId,
        "--format=value(projectNumber)"
    )
    if ($numRes.ExitCode -ne 0 -or -not $numRes.Text) {
        throw "Failed to resolve projectNumber for '$projId': $($numRes.Text)"
    }
    $projNumber = $numRes.Text.Trim()

    Write-Host "==> Creating `$$CapUsd USD/mo budget '$budgetName' (projects/$projNumber)..." -ForegroundColor Cyan
    Invoke-Gcloud -Arguments @(
        "billing", "budgets", "create",
        "--billing-account=$BillingAccountId",
        "--billing-project=$HostProjectId",
        "--display-name=$budgetName",
        "--budget-amount=${CapUsd}USD",
        "--filter-projects=projects/$projNumber",
        "--threshold-rule=percent=0.25",
        "--threshold-rule=percent=0.50",
        "--threshold-rule=percent=0.80",
        "--threshold-rule=percent=0.90",
        "--threshold-rule=percent=1.00",
        "--notifications-rule-pubsub-topic=$TopicFullPath"
    ) -FailureMessage "Failed to create budget '$budgetName'"
}

# 9. Final verification
Write-Host ""
Write-Host "=================================================================" -ForegroundColor Green
Write-Host " Billing Caps & Auto-Shutoff Kill-Switch Verification" -ForegroundColor Green
Write-Host "=================================================================" -ForegroundColor Green
$fnStateRes = Invoke-GcloudCapture -Arguments @(
    "functions", "describe", $FunctionName,
    "--gen2",
    "--project", $HostProjectId,
    "--region", $Region,
    "--format=value(state)"
)
Write-Host "Kill-Switch Function : $FunctionName | State=$($fnStateRes.Text)" -ForegroundColor Green
Write-Host "Pub/Sub Alert Topic  : $TopicFullPath" -ForegroundColor Green
Write-Host "IAM Bound Projects   : $($IamBoundProjects.Count)/$($linkedProjects.Count) ($($IamBoundProjects -join ', '))" -ForegroundColor Green
if ($IamFailedProjects.Count -gt 0) {
    Write-Host "IAM Failed Projects  : $($IamFailedProjects -join ', ')" -ForegroundColor Yellow
}
Write-Host ""
Write-Host "==> Active Billing Budgets ($MaskedBilling):" -ForegroundColor Cyan
Invoke-Gcloud -Arguments @(
    "billing", "budgets", "list",
    "--billing-account=$BillingAccountId",
    "--billing-project=$HostProjectId",
    "--format=table(displayName,amount.specifiedAmount.units,amount.specifiedAmount.currencyCode,budgetFilter.projects.list(),notificationsRule.pubsubTopic)"
) -FailureMessage "Failed to list billing budgets for verification"
