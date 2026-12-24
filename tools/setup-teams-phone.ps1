[CmdletBinding()]
param(
    [string]$ResourceAccountUpn,
    [Parameter(Mandatory)][string]$PhoneNumber,
    [string]$DisplayName = 'SureCall Voice Assistant',
    [string]$UsageLocation,
    [ValidateSet('Prepare', 'Consent', 'Verify')][string]$Phase = 'Prepare',
    [guid]$ResumeResourceAccountObjectId,
    [switch]$AllowUnverifiedCrossTenant,
    [switch]$ReviewedExistingRoutes,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'PowerShell 7 or later is required.' }
if ($Phase -eq 'Verify' -and $Apply) { throw 'The Verify phase is read-only; omit -Apply.' }
if ($PSBoundParameters.ContainsKey('ResumeResourceAccountObjectId') -and
    ($Phase -ne 'Prepare' -or $ResumeResourceAccountObjectId -eq [guid]::Empty)) {
    throw 'ResumeResourceAccountObjectId must be a nonempty GUID and can only be used in the Prepare phase.'
}
if ($PhoneNumber -cnotmatch '^\+[1-9][0-9]{1,14}$') { throw 'PhoneNumber must be in E.164 format.' }
if (($PSBoundParameters.ContainsKey('ResourceAccountUpn') -and
        [string]::IsNullOrWhiteSpace($ResourceAccountUpn)) -or
    [string]::IsNullOrWhiteSpace($DisplayName)) {
    throw 'Resource-account UPN, when supplied, and display name must not be empty.'
}
if ($UsageLocation -and $UsageLocation -cnotmatch '^[A-Z]{2}$') {
    throw 'UsageLocation must be a two-letter uppercase country code.'
}
foreach ($command in @(
    'terraform', 'az', 'uv', 'Connect-MicrosoftTeams', 'Get-CsTenant', 'Get-CsOnlineApplicationInstance',
    'New-CsOnlineApplicationInstance', 'Set-CsOnlineApplicationInstance',
    'Sync-CsOnlineApplicationInstance', 'Get-CsPhoneNumberAssignment', 'Set-CsPhoneNumberAssignment',
    'Connect-MgGraph', 'Get-MgContext', 'Get-MgUser', 'Get-MgSubscribedSku',
    'Update-MgUser', 'Set-MgUserLicense'
)) {
    if (-not (Get-Command $command -ErrorAction SilentlyContinue)) {
        throw "Required command $command is unavailable. Install the prerequisites in docs/teams-phone.md."
    }
}
if (-not $PSBoundParameters.ContainsKey('ResourceAccountUpn') -and
    -not (Get-Command Get-MgDomain -ErrorAction SilentlyContinue)) {
    throw 'Required command Get-MgDomain is unavailable. Install Microsoft.Graph.Identity.DirectoryManagement.'
}

$root = Split-Path -Parent $PSScriptRoot
$infra = Join-Path $root 'infra'
$output = & terraform "-chdir=$infra" output -json teams_phone_identity 2>$null
if ($LASTEXITCODE -ne 0) {
    throw 'Could not read Terraform output. Apply the reviewed infrastructure plan first.'
}
try { $voiceAgentAzureDeployment = $output | ConvertFrom-Json -ErrorAction Stop }
catch { throw 'Terraform returned invalid Teams Phone configuration output.' }
if ($null -eq $voiceAgentAzureDeployment) {
    throw 'Teams identity is disabled. Set enable_teams_phone_identity = true and apply a reviewed plan.'
}
foreach ($key in @('azure_tenant_id', 'teams_tenant_id', 'subscription_id', 'application_client_id')) {
    $parsed = [guid]::Empty
    if (-not [guid]::TryParse([string]$voiceAgentAzureDeployment.$key, [ref]$parsed) -or $parsed -eq [guid]::Empty) {
        throw "Terraform Teams Phone configuration output has an invalid $key."
    }
}
if ([string]::IsNullOrWhiteSpace([string]$voiceAgentAzureDeployment.acs_resource_id) -or
    [string]::IsNullOrWhiteSpace([string]$voiceAgentAzureDeployment.azure_bot_resource_id)) {
    throw 'Terraform Teams Phone configuration output is missing an ACS or Bot resource ID.'
}
if ($voiceAgentAzureDeployment.azure_tenant_id -ne $voiceAgentAzureDeployment.teams_tenant_id -and -not $AllowUnverifiedCrossTenant) {
    throw 'Cross-tenant setup requires -AllowUnverifiedCrossTenant.'
}

$azureSignIn = "Run 'az account set --subscription $($voiceAgentAzureDeployment.subscription_id)'. " +
    "If the subscription is unavailable, first run 'az login --tenant $($voiceAgentAzureDeployment.azure_tenant_id)'."
$accountJson = & az account show --output json --only-show-errors 2>$null
if ($LASTEXITCODE -ne 0) { throw "Azure CLI account show failed. $azureSignIn" }
try { $azureContext = $accountJson | ConvertFrom-Json -ErrorAction Stop }
catch { throw 'Azure CLI account show returned invalid JSON.' }
if ($null -eq $azureContext -or $azureContext -is [array]) {
    throw 'Azure CLI account show returned an unexpected response.'
}
if ([string]$azureContext.tenantId -ine [string]$voiceAgentAzureDeployment.azure_tenant_id -or
    [string]$azureContext.id -ine [string]$voiceAgentAzureDeployment.subscription_id) {
    throw "Azure CLI tenant or subscription does not match the Terraform configuration. $azureSignIn"
}

if (-not $PSBoundParameters.ContainsKey('ResourceAccountUpn')) {
    Connect-MgGraph -TenantId $voiceAgentAzureDeployment.teams_tenant_id -Scopes 'Domain.Read.All' `
        -NoWelcome -ErrorAction Stop | Out-Null
    $context = Get-MgContext
    if ([string]$context.TenantId -ine [string]$voiceAgentAzureDeployment.teams_tenant_id) {
        throw 'The connected Microsoft Graph tenant does not match the Teams tenant.'
    }
    $domains = @(Get-MgDomain -All -ErrorAction Stop | Where-Object { $_.IsInitial -eq $true })
    if ($domains.Count -ne 1 -or $domains[0].IsVerified -ne $true -or
        [string]$domains[0].Id -notmatch '^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$') {
        throw 'Could not identify exactly one verified initial Teams tenant domain. Check Graph access or supply -ResourceAccountUpn explicitly.'
    }
    $ResourceAccountUpn = "surecall-voice@$($domains[0].Id)"
}
Write-Output "Resource-account UPN: $ResourceAccountUpn"
$teamsSession = @{}

function Test-Routes {
    & uv --directory $root run --locked python -m tools.check_event_routes `
        --azure-tenant-id $voiceAgentAzureDeployment.azure_tenant_id --subscription-id $voiceAgentAzureDeployment.subscription_id `
        --acs-resource-id $voiceAgentAzureDeployment.acs_resource_id
    $result = $LASTEXITCODE
    if ($result -eq 1 -or $result -notin @(0, 2)) { throw 'Event Grid route inventory failed.' }
    if ($result -eq 2 -and $Phase -eq 'Prepare' -and -not $ReviewedExistingRoutes) {
        throw 'Review existing routes with an administrator, then explicitly use -ReviewedExistingRoutes.'
    }
    if ($result -eq 2) {
        Write-Output 'Review the listed routes and their filters; this check cannot establish safe delivery.'
    }
}

if ($Phase -eq 'Prepare') {
    Test-Routes
    $accountArgs = @{
        AzureTenantId = $voiceAgentAzureDeployment.azure_tenant_id
        TeamsTenantId = $voiceAgentAzureDeployment.teams_tenant_id
        SubscriptionId = $voiceAgentAzureDeployment.subscription_id
        ApplicationClientId = $voiceAgentAzureDeployment.application_client_id
        AcsResourceId = $voiceAgentAzureDeployment.acs_resource_id
        BotResourceId = $voiceAgentAzureDeployment.azure_bot_resource_id
        ResourceAccountUpn = $ResourceAccountUpn
        DisplayName = $DisplayName
        AllowUnverifiedCrossTenant = $AllowUnverifiedCrossTenant
        Apply = $Apply
        TeamsSession = $teamsSession
    }
    if ($PSBoundParameters.ContainsKey('ResumeResourceAccountObjectId')) {
        $accountArgs.ResumeResourceAccountObjectId = $ResumeResourceAccountObjectId
    }
    & (Join-Path $PSScriptRoot 'new-teams-resource-account.ps1') @accountArgs
    if (-not $Apply) {
        Write-Output 'Review the proposal, then rerun with -Apply. Each change requires its own confirmation.'
        return
    }
}

$acsJson = & az resource show --ids $voiceAgentAzureDeployment.acs_resource_id --api-version 2023-03-31 `
    --query '{id:id,immutableId:properties.immutableResourceId}' --output json --only-show-errors 2>$null
if ($LASTEXITCODE -ne 0) { throw 'Could not read the ACS resource; check Azure CLI access.' }
try { $acs = $acsJson | ConvertFrom-Json -ErrorAction Stop }
catch { throw 'Azure CLI returned invalid ACS JSON.' }
$immutableId = [guid]::Empty
if ([string]$acs.id -ine [string]$voiceAgentAzureDeployment.acs_resource_id -or
    -not [guid]::TryParse([string]$acs.immutableId, [ref]$immutableId) -or $immutableId -eq [guid]::Empty) {
    throw 'ACS resource ID or immutable ID could not be verified.'
}
$account = & (Join-Path $PSScriptRoot 'check-teams-resource-account.ps1') `
    -TeamsTenantId $voiceAgentAzureDeployment.teams_tenant_id -ApplicationClientId $voiceAgentAzureDeployment.application_client_id `
    -AcsImmutableId $immutableId -ResourceAccountUpn $ResourceAccountUpn -TeamsSession $teamsSession

$licenseArgs = @{
    TeamsTenantId = $voiceAgentAzureDeployment.teams_tenant_id
    ResourceAccountObjectId = $account.ResourceAccountObjectId
    ResourceAccountUpn = $ResourceAccountUpn
    Apply = ($Phase -eq 'Prepare' -and $Apply)
    RequireExisting = ($Phase -ne 'Prepare')
}
if ($UsageLocation) { $licenseArgs.UsageLocation = $UsageLocation }
& (Join-Path $PSScriptRoot 'set-teams-resource-license.ps1') @licenseArgs

& (Join-Path $PSScriptRoot 'set-teams-phone-number.ps1') `
    -TeamsTenantId $voiceAgentAzureDeployment.teams_tenant_id -ApplicationClientId $voiceAgentAzureDeployment.application_client_id `
    -AcsImmutableId $immutableId -ResourceAccountUpn $ResourceAccountUpn -PhoneNumber $PhoneNumber `
    -TeamsSession $teamsSession `
    -Apply:($Phase -eq 'Prepare' -and $Apply) -RequireExisting:($Phase -ne 'Prepare')

if ($Phase -ne 'Prepare') {
    & (Join-Path $PSScriptRoot 'check-teams-consent.ps1') `
        -AzureTenantId $voiceAgentAzureDeployment.azure_tenant_id -TeamsTenantId $voiceAgentAzureDeployment.teams_tenant_id `
        -SubscriptionId $voiceAgentAzureDeployment.subscription_id -ApplicationClientId $voiceAgentAzureDeployment.application_client_id `
        -AcsResourceId $voiceAgentAzureDeployment.acs_resource_id -ResourceAccountUpn $ResourceAccountUpn `
        -TeamsSession $teamsSession `
        -AllowUnverifiedCrossTenant:$AllowUnverifiedCrossTenant -Apply:$Apply `
        -RequireExisting:($Phase -eq 'Verify')
}

if ($Phase -eq 'Verify') { Test-Routes }
Write-Output "Resource-account object ID: $($account.ResourceAccountObjectId)"
Write-Output "Gateway target raw ID: $($account.TargetRawId)"
Write-Output "ACS resource ID: $($voiceAgentAzureDeployment.acs_resource_id)"
Write-Output 'Use the deployment guide to review the gateway route and secure delivery.'
