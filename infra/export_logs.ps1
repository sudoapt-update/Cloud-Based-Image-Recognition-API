<#
.SYNOPSIS
  Exports logs and deployment state from Azure into logs/ (evidence for submission).

.DESCRIPTION
  Read-only: queries Log Analytics and the Azure CLI, writes files locally.

  logs/container_logs.csv         all application logs (Log Analytics)
  logs/replica_starts.csv         replica start events (deployments + scale-out)
  logs/predictions_per_minute.csv predictions and active replicas per minute
  logs/predictions_by_replica.csv load distribution across replicas
  logs/revisions.txt              Container App revisions
  logs/replicas.txt               current replicas
  logs/image_tags.txt             image versions in the container registry
  logs/app_config.json            app configuration (CPU/RAM, scaling, ingress; no secret values)

.EXAMPLE
  ./infra/export_logs.ps1
  ./infra/export_logs.ps1 -Days 3
#>
param(
    [string]$ResourceGroup = "rg-imgrec",
    [string]$Prefix = "imgrec",
    [int]$Days = 7
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force $logDir | Out-Null

function Invoke-Az {
    $output = & az @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') failed (exit $LASTEXITCODE)" }
    return $output
}
function Write-Step($text) { Write-Host "==> $text" -ForegroundColor Green }

$subscriptionId = Invoke-Az account show --query id -o tsv
$suffix = $subscriptionId.Replace("-", "").Substring(0, 6)
$acrName = "${Prefix}acr$suffix"
$appName = "$Prefix-api"
$workspaceId = Invoke-Az monitor log-analytics workspace show --resource-group $ResourceGroup `
    --workspace-name "$Prefix-logs" --query customerId -o tsv

# Run a KQL query through the Log Analytics REST API and save the result as CSV
function Export-LogQuery([string]$Query, [string]$FileName) {
    $bodyFile = Join-Path $env:TEMP "export_logs_query.json"
    $body = @{ query = $Query; timespan = "P${Days}D" } | ConvertTo-Json -Compress
    [IO.File]::WriteAllText($bodyFile, $body, (New-Object System.Text.UTF8Encoding($false)))
    $json = Invoke-Az rest --method post `
        --url "https://api.loganalytics.io/v1/workspaces/$workspaceId/query" `
        --resource "https://api.loganalytics.io" --body "@$bodyFile" -o json
    $table = ($json | Out-String | ConvertFrom-Json).tables[0]
    $columns = $table.columns | ForEach-Object { $_.name }
    $rows = foreach ($row in $table.rows) {
        $obj = [ordered]@{}
        for ($i = 0; $i -lt $columns.Count; $i++) { $obj[$columns[$i]] = $row[$i] }
        [pscustomobject]$obj
    }
    $path = Join-Path $logDir $FileName
    $rows | Export-Csv -Path $path -NoTypeInformation -Encoding UTF8
    Write-Host "    $FileName ($($table.rows.Count) rows)"
}

$app = "ContainerAppConsoleLogs_CL | where ContainerAppName_s == '$appName'"

Write-Step "Log Analytics (last $Days days)"
Export-LogQuery "$app | project TimeGenerated, Revision = RevisionName_s, Replica = ContainerGroupId_g, Stream = Stream_s, Log = Log_s | order by TimeGenerated asc" "container_logs.csv"
Export-LogQuery "$app | where Log_s has 'api - Startup complete' | project TimeGenerated, Replica = ContainerGroupId_g, Log = Log_s | order by TimeGenerated asc" "replica_starts.csv"
Export-LogQuery "$app | summarize Predictions = countif(Log_s has 'prediction id='), ActiveReplicas = dcount(ContainerGroupId_g) by bin(TimeGenerated, 1m) | order by TimeGenerated asc" "predictions_per_minute.csv"
Export-LogQuery "$app | where Log_s has 'prediction id=' and Log_s has 'replica=' | parse Log_s with * 'replica=' Replica | summarize Predictions = count(), FirstSeen = min(TimeGenerated), LastSeen = max(TimeGenerated) by Replica | order by FirstSeen asc" "predictions_by_replica.csv"

Write-Step "Azure resources"
Invoke-Az containerapp revision list --resource-group $ResourceGroup --name $appName --all `
    --query "[].{revision:name, image:properties.template.containers[0].image, active:properties.active, created:properties.createdTime}" `
    -o table | Out-File (Join-Path $logDir "revisions.txt") -Encoding utf8
Invoke-Az containerapp replica list --resource-group $ResourceGroup --name $appName `
    --query "[].{replica:name, created:properties.createdTime, state:properties.runningState}" `
    -o table | Out-File (Join-Path $logDir "replicas.txt") -Encoding utf8
Invoke-Az acr repository show-tags --name $acrName --repository "$Prefix-api" --orderby time_asc `
    -o tsv | Out-File (Join-Path $logDir "image_tags.txt") -Encoding utf8
Invoke-Az containerapp show --resource-group $ResourceGroup --name $appName `
    --query "{name:name, location:location, url:properties.configuration.ingress.fqdn, image:properties.template.containers[0].image, resources:properties.template.containers[0].resources, env:properties.template.containers[0].env, scale:properties.template.scale, ingress:{external:properties.configuration.ingress.external, targetPort:properties.configuration.ingress.targetPort}}" `
    -o json | Out-File (Join-Path $logDir "app_config.json") -Encoding utf8
Write-Host "    revisions.txt, replicas.txt, image_tags.txt, app_config.json"

Write-Step "Done -> logs/"
