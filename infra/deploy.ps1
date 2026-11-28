<#
.SYNOPSIS
  Creates all Azure resources and deploys the Image Recognition API to Azure Container Apps.

.DESCRIPTION
  Idempotent: safe to run again. The first run creates everything; later runs
  rebuild the image and roll out a new revision of the existing Container App.

  Requires: Azure CLI (logged in) and a running Docker.

  Resources (all in one resource group):
    - Azure Container Registry (Basic)   - stores Docker images (built locally, pushed with docker push)
    - Storage Account                    - Blob (uploaded images) + Table (prediction history)
    - Log Analytics workspace            - container logs
    - Container Apps environment + app   - runs the API with public HTTPS and autoscaling

  Image versions: v1, v2, v3... The next version is detected automatically
  from the tags already in the registry (or set explicitly with -Version).

.EXAMPLE
  ./infra/deploy.ps1
  ./infra/deploy.ps1 -Location germanywestcentral
  ./infra/deploy.ps1 -Version 5
#>
param(
    [string]$Location = "centralindia",
    [string]$ResourceGroup = "rg-imgrec",
    [string]$Prefix = "imgrec",
    [int]$Version = 0
)

$ErrorActionPreference = "Stop"
$env:PYTHONIOENCODING = "utf-8"
$root = Split-Path -Parent $PSScriptRoot   # project root (one level above infra/)

# Save the deployment output to logs/
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$logFile = Join-Path $logDir ("deploy-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".log")
Start-Transcript -Path $logFile | Out-Null

# Native commands (az) don't throw in PowerShell on failure -> check exit codes explicitly
function Invoke-Az {
    $output = & az @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') failed (exit $LASTEXITCODE)" }
    return $output
}
function Invoke-Native {
    $exe, $rest = $args
    & $exe @rest
    if ($LASTEXITCODE -ne 0) { throw "$($args -join ' ') failed (exit $LASTEXITCODE)" }
}
# For "does it exist?" checks: a failing az call (resource not found) must not stop the script
function Get-AzOptional {
    $ErrorActionPreference = "Continue"
    $output = & az @args 2>$null
    if ($LASTEXITCODE -eq 0) { return $output }
    return $null
}
function Write-Step($text) { Write-Host "`n==> $text" -ForegroundColor Green }

# ---------- names ----------
# ACR and Storage names must be globally unique (lowercase letters/digits only)
# -> add a stable suffix derived from the subscription id
$subscriptionId = Invoke-Az account show --query id -o tsv
$suffix = $subscriptionId.Replace("-", "").Substring(0, 6)
$acrName = "${Prefix}acr$suffix"
$storageName = "${Prefix}st$suffix"
$workspaceName = "$Prefix-logs"
$envName = "$Prefix-env"
$appName = "$Prefix-api"
$repository = "imgrec-api"

Write-Host "Subscription : $subscriptionId"
Write-Host "Location     : $Location"
Write-Host "Group        : $ResourceGroup"

Write-Step "Ensuring Azure CLI containerapp extension"
Invoke-Az extension add --name containerapp --upgrade --only-show-errors | Out-Null

# ---------- 1. resource group ----------
Write-Step "1/6 Resource group"
Invoke-Az group create --name $ResourceGroup --location $Location --output none

# ---------- 2. container registry + cloud build ----------
Write-Step "2/6 Container registry + image build and push"
Invoke-Az acr create --resource-group $ResourceGroup --name $acrName --sku Basic `
    --admin-enabled true --output none

# Next version = highest existing vN tag + 1 (v1 on the first deploy)
if ($Version -le 0) {
    $tags = Get-AzOptional acr repository show-tags --name $acrName --repository $repository -o tsv
    $latest = ($tags | Where-Object { $_ -match '^v(\d+)$' } |
               ForEach-Object { [int]$_.Substring(1) } | Measure-Object -Maximum).Maximum
    $Version = [int]$latest + 1
}
$imageTag = "v$Version"
$image = "$acrName.azurecr.io/${repository}:$imageTag"
Write-Host "Image        : $image" -ForegroundColor Cyan

# Build locally and push to ACR
$latestImage = "$acrName.azurecr.io/${repository}:latest"
Invoke-Az acr login --name $acrName
Invoke-Native docker build --tag $image --tag $latestImage $root
Invoke-Native docker push $image
Invoke-Native docker push $latestImage
$acrUser = Invoke-Az acr credential show --name $acrName --query username -o tsv
$acrPassword = Invoke-Az acr credential show --name $acrName --query "passwords[0].value" -o tsv

# ---------- 3. storage ----------
Write-Step "3/6 Storage account (Blob + Table)"
Invoke-Az storage account create --resource-group $ResourceGroup --name $storageName `
    --location $Location --sku Standard_LRS --kind StorageV2 `
    --min-tls-version TLS1_2 --allow-blob-public-access false --output none
$storageConn = Invoke-Az storage account show-connection-string `
    --resource-group $ResourceGroup --name $storageName --query connectionString -o tsv
# Auto-delete uploaded images after 7 days (cost + privacy)
Invoke-Az storage account management-policy create --resource-group $ResourceGroup `
    --account-name $storageName --policy "@$PSScriptRoot/lifecycle-policy.json" --output none

# ---------- 4. logs ----------
Write-Step "4/6 Log Analytics workspace"
Invoke-Az monitor log-analytics workspace create --resource-group $ResourceGroup `
    --workspace-name $workspaceName --location $Location --output none
$workspaceId = Invoke-Az monitor log-analytics workspace show --resource-group $ResourceGroup `
    --workspace-name $workspaceName --query customerId -o tsv
$workspaceKey = Invoke-Az monitor log-analytics workspace get-shared-keys --resource-group $ResourceGroup `
    --workspace-name $workspaceName --query primarySharedKey -o tsv

# ---------- 5. container apps environment ----------
Write-Step "5/6 Container Apps environment"
$envExists = Get-AzOptional containerapp env show --resource-group $ResourceGroup --name $envName --query name -o tsv
if (-not $envExists) {
    Invoke-Az containerapp env create --resource-group $ResourceGroup --name $envName `
        --location $Location --logs-destination log-analytics `
        --logs-workspace-id $workspaceId --logs-workspace-key $workspaceKey --output none
}

# ---------- 6. container app ----------
Write-Step "6/6 Container app"
$appExists = Get-AzOptional containerapp show --resource-group $ResourceGroup --name $appName --query name -o tsv
if (-not $appExists) {
    # Storage connection string is stored as a Container Apps SECRET and injected as an env var
    Invoke-Az containerapp create --resource-group $ResourceGroup --name $appName `
        --environment $envName --image $image --revision-suffix $imageTag `
        --registry-server "$acrName.azurecr.io" --registry-username $acrUser --registry-password $acrPassword `
        --ingress external --target-port 8000 `
        --cpu 0.5 --memory 1.0Gi `
        --min-replicas 1 --max-replicas 3 `
        --scale-rule-name http-scaling --scale-rule-type http --scale-rule-http-concurrency 10 `
        --secrets "storage-conn=$storageConn" `
        --env-vars "AZURE_STORAGE_CONNECTION_STRING=secretref:storage-conn" `
        --output none
} else {
    # Re-deploy: just roll out the new image as a new revision
    Invoke-Az containerapp update --resource-group $ResourceGroup --name $appName --image $image `
        --revision-suffix $imageTag --output none
}

$fqdn = Invoke-Az containerapp show --resource-group $ResourceGroup --name $appName `
    --query properties.configuration.ingress.fqdn -o tsv

Write-Step "Done"
Write-Host "Version : $imageTag"
Write-Host "App URL : https://$fqdn" -ForegroundColor Cyan
Write-Host "Swagger : https://$fqdn/docs"
Write-Host "Health  : https://$fqdn/health"

Stop-Transcript | Out-Null
$finalLog = Join-Path $logDir "deploy-$imageTag.log"
if (Test-Path $finalLog) { Remove-Item $finalLog }
Rename-Item $logFile $finalLog
Write-Host "Log     : logs/deploy-$imageTag.log"
