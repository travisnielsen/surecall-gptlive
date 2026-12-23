[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ResourceAccountUpn,
    [Parameter(Mandatory)][string]$PhoneNumber,
    [string]$DisplayName = 'Foundry Voice Agent',
    [string]$UsageLocation,
    [ValidateSet('Prepare', 'Consent', 'Verify')][string]$Phase = 'Prepare',
    [switch]$AllowUnverifiedCrossTenant,
    [switch]$ReviewedExistingRoutes,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'PowerShell 7 or later is required.' }
if ($Phase -eq 'Verify' -and $Apply) { throw 'The Verify phase is read-only; omit -Apply.' }
if ($PhoneNumber -cnotmatch '^\+[1-9][0-9]{1,14}$') { throw 'PhoneNumber must be in E.164 format.' }
if ([string]::IsNullOrWhiteSpace($ResourceAccountUpn) -or [string]::IsNullOrWhiteSpace($DisplayName)) {
    throw 'Resource-account UPN and display name are required.'
}
if ($UsageLocation -and $UsageLocation -cnotmatch '^[A-Z]{2}$') {
    throw 'UsageLocation must be a two-letter uppercase country code.'
}
foreach ($command in @(
    'terraform', 'az', 'uv', 'Connect-MicrosoftTeams', 'Get-CsOnlineApplicationInstance',
    'New-CsOnlineApplicationInstance', 'Set-CsOnlineApplicationInstance',
    'Sync-CsOnlineApplicationInstance', 'Get-CsPhoneNumberAssignment', 'Set-CsPhoneNumberAssignment',
    'Connect-MgGraph', 'Get-MgContext', 'Get-MgUser', 'Get-MgSubscribedSku',
    'Update-MgUser', 'Set-MgUserLicense'
)) {
    if (-not (Get-Command $command -ErrorAction SilentlyContinue)) {
        throw "Required command $command is unavailable. Install the prerequisites in docs/teams-phone.md."
    }
}

$root = Split-Path -Parent $PSScriptRoot
$infra = Join-Path $root 'infra'
$output = & terraform "-chdir=$infra" output -json teams_phone_identity 2>$null
if ($LASTEXITCODE -ne 0) {
    throw 'Could not read Terraform output. Apply the reviewed infrastructure plan first.'
}
try { $identity = $output | ConvertFrom-Json -ErrorAction Stop }
catch { throw 'Terraform returned invalid Teams identity output.' }
if ($null -eq $identity) {
    throw 'Teams identity is disabled. Set enable_teams_phone_identity = true and apply a reviewed plan.'
}
foreach ($key in @('azure_tenant_id', 'teams_tenant_id', 'subscription_id', 'application_client_id')) {
    $parsed = [guid]::Empty
    if (-not [guid]::TryParse([string]$identity.$key, [ref]$parsed) -or $parsed -eq [guid]::Empty) {
        throw "Terraform Teams identity output has an invalid $key."
    }
}
if ([string]::IsNullOrWhiteSpace([string]$identity.acs_resource_id) -or
    [string]::IsNullOrWhiteSpace([string]$identity.azure_bot_resource_id)) {
    throw 'Terraform Teams identity output is missing an ACS or Bot resource ID.'
}
if ($identity.azure_tenant_id -ne $identity.teams_tenant_id -and -not $AllowUnverifiedCrossTenant) {
    throw 'Cross-tenant setup requires -AllowUnverifiedCrossTenant.'
}

function Test-Routes {
    & uv --directory $root run --locked python -m tools.check_event_routes `
        --azure-tenant-id $identity.azure_tenant_id --subscription-id $identity.subscription_id `
        --acs-resource-id $identity.acs_resource_id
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
        AzureTenantId = $identity.azure_tenant_id
        TeamsTenantId = $identity.teams_tenant_id
        SubscriptionId = $identity.subscription_id
        ApplicationClientId = $identity.application_client_id
        AcsResourceId = $identity.acs_resource_id
        BotResourceId = $identity.azure_bot_resource_id
        ResourceAccountUpn = $ResourceAccountUpn
        DisplayName = $DisplayName
        AllowUnverifiedCrossTenant = $AllowUnverifiedCrossTenant
        Apply = $Apply
    }
    & (Join-Path $PSScriptRoot 'new-teams-resource-account.ps1') @accountArgs
    if (-not $Apply) {
        Write-Output 'Review the proposal, then rerun with -Apply. Each change requires its own confirmation.'
        return
    }
}

$acsJson = & az resource show --ids $identity.acs_resource_id --api-version 2023-03-31 `
    --query '{id:id,immutableId:properties.immutableResourceId}' --output json --only-show-errors 2>$null
if ($LASTEXITCODE -ne 0) { throw 'Could not read the ACS resource; check Azure CLI access.' }
try { $acs = $acsJson | ConvertFrom-Json -ErrorAction Stop }
catch { throw 'Azure CLI returned invalid ACS JSON.' }
$immutableId = [guid]::Empty
if ([string]$acs.id -ine [string]$identity.acs_resource_id -or
    -not [guid]::TryParse([string]$acs.immutableId, [ref]$immutableId) -or $immutableId -eq [guid]::Empty) {
    throw 'ACS resource ID or immutable ID could not be verified.'
}
$account = & (Join-Path $PSScriptRoot 'check-teams-resource-account.ps1') `
    -TeamsTenantId $identity.teams_tenant_id -ApplicationClientId $identity.application_client_id `
    -AcsImmutableId $immutableId -ResourceAccountUpn $ResourceAccountUpn

$licenseArgs = @{
    TeamsTenantId = $identity.teams_tenant_id
    ResourceAccountObjectId = $account.ResourceAccountObjectId
    ResourceAccountUpn = $ResourceAccountUpn
    Apply = ($Phase -eq 'Prepare' -and $Apply)
    RequireExisting = ($Phase -ne 'Prepare')
}
if ($UsageLocation) { $licenseArgs.UsageLocation = $UsageLocation }
& (Join-Path $PSScriptRoot 'set-teams-resource-license.ps1') @licenseArgs

& (Join-Path $PSScriptRoot 'set-teams-phone-number.ps1') `
    -TeamsTenantId $identity.teams_tenant_id -ApplicationClientId $identity.application_client_id `
    -AcsImmutableId $immutableId -ResourceAccountUpn $ResourceAccountUpn -PhoneNumber $PhoneNumber `
    -Apply:($Phase -eq 'Prepare' -and $Apply) -RequireExisting:($Phase -ne 'Prepare')

if ($Phase -ne 'Prepare') {
    & (Join-Path $PSScriptRoot 'check-teams-consent.ps1') `
        -AzureTenantId $identity.azure_tenant_id -TeamsTenantId $identity.teams_tenant_id `
        -SubscriptionId $identity.subscription_id -ApplicationClientId $identity.application_client_id `
        -AcsResourceId $identity.acs_resource_id -ResourceAccountUpn $ResourceAccountUpn `
        -AllowUnverifiedCrossTenant:$AllowUnverifiedCrossTenant -Apply:$Apply `
        -RequireExisting:($Phase -eq 'Verify')
}

if ($Phase -eq 'Verify') { Test-Routes }
Write-Output "Foundry resource-account object ID: $($account.FoundryBindingId)"
Write-Output "ACS resource ID: $($identity.acs_resource_id)"
Write-Output 'Use the deployment guide to configure or inspect the Foundry phone binding and secure delivery.'
