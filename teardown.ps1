<#
.SYNOPSIS
    Lists, safeguards, and tears down Azure Cognitive Services fine-tuned deployments,
    and optionally configures a monthly Azure Consumption budget alert.
.DESCRIPTION
    Manages fine-tuned model deployments on an Azure Cognitive Services / Microsoft Foundry
    account without mutating the default Azure CLI subscription. Supports -WhatIf and -Confirm
    via SupportsShouldProcess.
.PARAMETER SubscriptionId
    Target Azure subscription ID passed explicitly to every az command.
.PARAMETER ResourceGroup
    Target Azure resource group name.
.PARAMETER AccountName
    Target Azure Cognitive Services / Foundry account name.
.PARAMETER ListOnly
    List current deployments and exit without deleting deployments.
.PARAMETER DeploymentNames
    Explicit deployment name(s) to delete. Base (non-fine-tuned) deployments are refused
    unless -AllowBaseDeletion is explicitly supplied.
.PARAMETER DeleteAllFineTuned
    Delete all fine-tuned deployments (detected strictly via properties.model.name).
.PARAMETER AllowBaseDeletion
    Explicit opt-in switch permitting deletion of base (non-fine-tuned) deployments
    requested via -DeploymentNames.
.PARAMETER CreateBudget
    Create or update a $100 monthly Azure Consumption budget via ARM REST PUT with
    Actual 50% ($50) warning and Forecasted 100% ($100) critical alerts.
.PARAMETER BudgetName
    Name of the monthly Azure Consumption budget resource.
.PARAMETER BudgetEmail
    Default notification email for the monthly budget alert.
.PARAMETER ContactEmails
    Notification email list for the monthly budget alert (defaults to @($BudgetEmail)).
.EXAMPLE
    .\teardown.ps1 -ListOnly
.EXAMPLE
    .\teardown.ps1 -CreateBudget -WhatIf
.EXAMPLE
    .\teardown.ps1 -DeleteAllFineTuned -WhatIf
.EXAMPLE
    .\teardown.ps1 -DeploymentNames @("my-ft-deployment")
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$SubscriptionId = $env:AZURE_SUBSCRIPTION_ID,
    [string]$ResourceGroup = $env:AZURE_RESOURCE_GROUP,
    [string]$AccountName = $env:FOUNDRY_ACCOUNT_NAME,
    [switch]$ListOnly,
    [string[]]$DeploymentNames = @(),
    [switch]$DeleteAllFineTuned,
    [switch]$AllowBaseDeletion,
    [switch]$CreateBudget,
    [string]$BudgetName = "rg-itsm-ft-monthly-100",
    [string]$BudgetEmail = $env:BUDGET_ALERT_EMAIL,
    [string[]]$ContactEmails = @()
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($SubscriptionId) -or [string]::IsNullOrWhiteSpace($ResourceGroup) -or [string]::IsNullOrWhiteSpace($AccountName)) {
    throw "Missing required Azure target parameters. Set AZURE_SUBSCRIPTION_ID, AZURE_RESOURCE_GROUP, and FOUNDRY_ACCOUNT_NAME (see .env.example) or pass -SubscriptionId, -ResourceGroup, and -AccountName."
}
if ($ContactEmails.Count -eq 0 -and -not [string]::IsNullOrWhiteSpace($BudgetEmail)) {
    $ContactEmails = @($BudgetEmail)
}
if ($CreateBudget -and $ContactEmails.Count -eq 0) {
    throw "Budget creation requires -BudgetEmail / -ContactEmails or BUDGET_ALERT_EMAIL."
}

function Invoke-AzJson {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    $output = & az @Arguments --subscription $SubscriptionId -o json
    if ($LASTEXITCODE -ne 0) {
        throw "az command failed ($LASTEXITCODE): az $($Arguments -join ' ')"
    }
    if ([string]::IsNullOrWhiteSpace($output)) { return @() }
    return $output | ConvertFrom-Json
}

function Get-Deployments {
    @(Invoke-AzJson cognitiveservices account deployment list `
            --resource-group $ResourceGroup `
            --name $AccountName)
}

function Test-FineTuned {
    param([object]$Deployment)
    if ($null -eq $Deployment -or
        $null -eq $Deployment.properties -or
        $null -eq $Deployment.properties.model) {
        return $false
    }
    $modelName = [string]$Deployment.properties.model.name
    if ([string]::IsNullOrWhiteSpace($modelName)) {
        return $false
    }
    return [bool]($modelName -match '(^ft:|\.ft-)')
}

function Remove-FineTunedDeployment {
    [CmdletBinding(SupportsShouldProcess = $true)]
    param(
        [Alias("Name")]
        [string]$depName
    )
    if ($PSCmdlet.ShouldProcess("$AccountName/$depName", "Delete Cognitive Services deployment")) {
        & az cognitiveservices account deployment delete `
            --subscription $SubscriptionId `
            --resource-group $ResourceGroup `
            --name $AccountName `
            --deployment-name $depName `
            --output none
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to delete deployment '$depName'."
        }
    }
}

function New-BudgetAlert {
    [CmdletBinding(SupportsShouldProcess = $true)]
    param(
        [string]$BudgetName = "rg-itsm-ft-monthly-100",
        [int]$Amount = 100,
        [string[]]$Emails = $ContactEmails
    )
    $cleanEmails = @($Emails | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
    if ($cleanEmails.Count -eq 0) {
        throw "At least one notification email is required via -BudgetEmail or -ContactEmails."
    }

    $utcNow = (Get-Date).ToUniversalTime()
    $startDate = $utcNow.ToString("yyyy-MM-01T00:00:00Z")
    $endDate = $utcNow.AddYears(1).ToString("yyyy-MM-01T00:00:00Z")
    $uri = "https://management.azure.com/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroup/providers/Microsoft.Consumption/budgets/${BudgetName}?api-version=2023-11-01"

    $payload = [ordered]@{
        properties = [ordered]@{
            category      = "Cost"
            amount        = $Amount
            timeGrain     = "Monthly"
            timePeriod    = [ordered]@{
                startDate = $startDate
                endDate   = $endDate
            }
            notifications = [ordered]@{
                Actual_50_Warning = [ordered]@{
                    enabled       = $true
                    operator      = "GreaterThan"
                    threshold     = 50
                    thresholdType = "Actual"
                    contactEmails = @($cleanEmails)
                }
                Forecasted_100_Critical = [ordered]@{
                    enabled       = $true
                    operator      = "GreaterThan"
                    threshold     = 100
                    thresholdType = "Forecasted"
                    contactEmails = @($cleanEmails)
                }
            }
        }
    }

    if ($PSCmdlet.ShouldProcess(
            "$ResourceGroup/$BudgetName",
            "PUT $Amount USD monthly budget ($uri) [Actual >50%, Forecasted >100%]")) {
        $tmpFile = Join-Path ([System.IO.Path]::GetTempPath()) "az-budget-$([guid]::NewGuid().ToString('N')).json"
        try {
            $json = $payload | ConvertTo-Json -Depth 10
            [System.IO.File]::WriteAllText($tmpFile, $json, (New-Object System.Text.UTF8Encoding($false)))
            & az rest `
                --method PUT `
                --url $uri `
                --headers "Content-Type=application/json" `
                --body "@$tmpFile" `
                --subscription $SubscriptionId `
                --output none
            if ($LASTEXITCODE -ne 0) {
                throw "Failed to create budget '$BudgetName' via ARM REST PUT."
            }
        } finally {
            if (Test-Path -LiteralPath $tmpFile) {
                Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

$initial = Get-Deployments
$initial | Select-Object name, @{n = "sku"; e = { $_.sku.name } },
    @{n = "model"; e = { $_.properties.model.name } } |
    Format-Table -AutoSize

if ($CreateBudget) {
    New-BudgetAlert -BudgetName $BudgetName -Amount 100 -Emails $ContactEmails
}

if (-not $ListOnly) {
    if ($DeploymentNames.Count -gt 0 -and $DeleteAllFineTuned) {
        throw "Specify either -DeploymentNames or -DeleteAllFineTuned, not both."
    }

    $targets = @()
    if ($DeploymentNames.Count -gt 0) {
        $deploymentsByName = @{}
        foreach ($dep in $initial) {
            if ($null -ne $dep -and -not [string]::IsNullOrWhiteSpace($dep.name)) {
                $deploymentsByName[$dep.name] = $dep
            }
        }

        $requested = @($DeploymentNames | Select-Object -Unique)
        $missing = @($requested | Where-Object { -not $deploymentsByName.ContainsKey($_) })
        if ($missing.Count -gt 0) {
            throw "Unknown deployment name(s): $($missing -join ', ')"
        }

        $baseTargets = @($requested | Where-Object { -not (Test-FineTuned $deploymentsByName[$_]) })
        if ($baseTargets.Count -gt 0 -and -not $AllowBaseDeletion) {
            throw "Refusing to delete base (non-fine-tuned) deployment(s): $($baseTargets -join ', '). Pass -AllowBaseDeletion to explicitly allow base deployment deletion."
        }

        $targets = @($requested | ForEach-Object { $deploymentsByName[$_].name } | Select-Object -Unique)
    } elseif ($DeleteAllFineTuned) {
        $targets = @($initial | Where-Object { Test-FineTuned $_ } | ForEach-Object { $_.name } | Select-Object -Unique)
    } elseif (-not $CreateBudget) {
        Write-Warning "No deletion requested. Use -DeploymentNames or -DeleteAllFineTuned."
        return
    } else {
        return
    }

    if ($targets.Count -eq 0) {
        Write-Host "0 fine-tuned deployments found — nothing to delete."
        return
    }

    foreach ($depName in $targets) {
        Remove-FineTunedDeployment -depName $depName
    }

    if (-not $WhatIfPreference) {
        Write-Host "`nVerification:"
        $remaining = Get-Deployments
        $remaining | Select-Object name, @{n = "sku"; e = { $_.sku.name } },
            @{n = "model"; e = { $_.properties.model.name } } |
            Format-Table -AutoSize

        if ($DeploymentNames.Count -gt 0) {
            $remainingNames = @($remaining | ForEach-Object { $_.name })
            $stillPresent = @($targets | Where-Object { $_ -in $remainingNames })
            if ($stillPresent.Count -gt 0) {
                throw "Verification failed: requested deployment(s) still present after deletion: $($stillPresent -join ', ')"
            }
            Write-Host "Verified: requested deployment(s) deleted ($($targets -join ', '))."
        } elseif ($DeleteAllFineTuned) {
            $fineTunedRemaining = @($remaining | Where-Object { Test-FineTuned $_ })
            if ($fineTunedRemaining.Count -gt 0) {
                throw "Verification failed: $($fineTunedRemaining.Count) hourly-billed fine-tuned deployment(s) remain: $(
                    ($fineTunedRemaining | ForEach-Object { $_.name }) -join ', ')"
            }
            Write-Host "Verified: 0 hourly-billed fine-tuned deployments remain."
        }
    }
}
