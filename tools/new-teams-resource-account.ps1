[CmdletBinding()]
param(
    [Parameter(Mandatory)][guid]$AzureTenantId,
    [Parameter(Mandatory)][guid]$TeamsTenantId,
    [Parameter(Mandatory)][guid]$SubscriptionId,
    [Parameter(Mandatory)][guid]$ApplicationClientId,
    [Parameter(Mandatory)][string]$AcsResourceId,
    [Parameter(Mandatory)][string]$BotResourceId,
    [Parameter(Mandatory)][string]$ResourceAccountUpn,
    [Parameter(Mandatory)][string]$DisplayName,
    [switch]$AllowUnverifiedCrossTenant,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
foreach ($id in @($AzureTenantId, $TeamsTenantId, $SubscriptionId, $ApplicationClientId)) {
    if ($id -eq [guid]::Empty) { throw 'Tenant, subscription and application IDs must be nonempty GUIDs.' }
}
if ($AzureTenantId -ne $TeamsTenantId -and -not $AllowUnverifiedCrossTenant) {
    throw 'Cross-tenant setup requires -AllowUnverifiedCrossTenant.'
}
if ([string]::IsNullOrWhiteSpace($ResourceAccountUpn) -or
    [string]::IsNullOrWhiteSpace($DisplayName)) {
    throw 'A resource-account UPN and display name are required.'
}
$subscriptionPattern = [regex]::Escape([string]$SubscriptionId)
$armPrefix = "^/subscriptions/$subscriptionPattern/resourceGroups/[^/]+/providers/"
if ($AcsResourceId -notmatch "${armPrefix}Microsoft\.Communication/communicationServices/[^/]+$" -or
    $BotResourceId -notmatch "${armPrefix}Microsoft\.BotService/botServices/[^/]+$") {
    throw 'ACS and Bot IDs must be ARM resource IDs in the selected subscription.'
}

function Get-AzJson {
    param([string]$Operation, [string[]]$Arguments)
    $response = & az @Arguments --output json --only-show-errors 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI $Operation failed with exit code $LASTEXITCODE." }
    try { $parsed = $response | ConvertFrom-Json -ErrorAction Stop }
    catch { throw "Azure CLI $Operation returned invalid JSON." }
    if ($null -eq $parsed -or $parsed -is [array]) {
        throw "Azure CLI $Operation returned an unexpected response."
    }
    return $parsed
}

function Assert-EventGridUrl {
    param([string]$Value)
    if ($Value.TrimEnd('/') -ne 'https://eventgrid.azure.net') {
        throw 'Azure Bot endpoint or Teams calling webhook does not match the Event Grid endpoint.'
    }
}

function Get-VerifiedContext {
    $context = Get-AzJson 'account show' @('account', 'show')
    if ([string]$context.tenantId -ne [string]$AzureTenantId -or
        [string]$context.id -ne [string]$SubscriptionId) {
        throw 'Azure CLI tenant or subscription does not match the requested configuration.'
    }
    $acs = Get-AzJson 'ACS resource show' @(
        'resource', 'show', '--ids', $AcsResourceId, '--api-version', '2023-03-31',
        '--query', '{id:id,immutableId:properties.immutableResourceId}'
    )
    $immutableId = [guid]::Empty
    if ([string]$acs.id -ne $AcsResourceId -or
        -not [guid]::TryParse([string]$acs.immutableId, [ref]$immutableId) -or
        $immutableId -eq [guid]::Empty) {
        throw 'ACS identity could not be verified against the requested resource.'
    }
    $app = Get-AzJson 'application show' @(
        'ad', 'app', 'show', '--id', [string]$ApplicationClientId,
        '--query', '{appId:appId,audience:signInAudience}'
    )
    $principal = Get-AzJson 'service principal show' @(
        'ad', 'sp', 'show', '--id', [string]$ApplicationClientId,
        '--query', '{appId:appId,id:id}'
    )
    $principalId = [guid]::Empty
    $expectedAudience = if ($AzureTenantId -eq $TeamsTenantId) { 'AzureADMyOrg' } else { 'AzureADMultipleOrgs' }
    if ([string]$app.appId -ne [string]$ApplicationClientId -or
        [string]$app.audience -ne $expectedAudience -or
        [string]$principal.appId -ne [string]$ApplicationClientId -or
        -not [guid]::TryParse([string]$principal.id, [ref]$principalId) -or
        $principalId -eq [guid]::Empty) {
        throw 'Calling application or tenant-local service principal does not match.'
    }
    $bot = Get-AzJson 'Azure Bot show' @(
        'resource', 'show', '--ids', $BotResourceId, '--api-version', '2022-09-15',
        '--query', '{id:id,appId:properties.msaAppId,appType:properties.msaAppType,tenantId:properties.msaAppTenantId,endpoint:properties.endpoint}'
    )
    if ([string]$bot.id -ne $BotResourceId -or
        [string]$bot.appId -ne [string]$ApplicationClientId -or
        [string]$bot.appType -ne 'SingleTenant' -or
        [string]$bot.tenantId -ne [string]$AzureTenantId) {
        throw 'Azure Bot identity does not match the requested application and tenant.'
    }
    Assert-EventGridUrl ([string]$bot.endpoint)
    $channel = Get-AzJson 'Teams channel show' @(
        'resource', 'show', '--ids', "$BotResourceId/channels/MsTeamsChannel",
        '--api-version', '2022-09-15',
        '--query', '{id:id,channel:properties.channelName,enabled:properties.properties.isEnabled,calling:properties.properties.enableCalling,webhook:properties.properties.callingWebhook}'
    )
    if ([string]$channel.id -ne "$BotResourceId/channels/MsTeamsChannel" -or
        [string]$channel.channel -ne 'MsTeamsChannel' -or
        $channel.enabled -ne $true -or $channel.calling -ne $true) {
        throw 'Azure Bot Teams calling channel is not enabled as expected.'
    }
    Assert-EventGridUrl ([string]$channel.webhook)
    $connection = @(Connect-MicrosoftTeams -TenantId $TeamsTenantId)
    if ($connection.Count -ne 1 -or [string]$connection[0].TenantId -ne [string]$TeamsTenantId) {
        throw 'The connected Teams tenant does not match the requested tenant.'
    }
    return $immutableId
}

function Get-ResourceAccount {
    param([string]$Identity)
    try { return @(Get-CsOnlineApplicationInstance -Identity $Identity -ErrorAction Stop) }
    catch {
        if ($_.CategoryInfo.Category -eq [System.Management.Automation.ErrorCategory]::ObjectNotFound) {
            return @()
        }
        throw
    }
}

function Assert-Account {
    param($Account, [guid]$ImmutableId, [guid]$ExpectedObjectId, [bool]$AllowUnbound)
    $objectId = [guid]::Empty
    if ([string]$Account.UserPrincipalName -ne $ResourceAccountUpn -or
        [string]$Account.ApplicationId -ne [string]$ApplicationClientId -or
        -not [guid]::TryParse([string]$Account.ObjectId, [ref]$objectId) -or
        $objectId -eq [guid]::Empty -or
        ($ExpectedObjectId -ne [guid]::Empty -and $ExpectedObjectId -ne $objectId)) {
        throw 'Resource-account identity or application binding conflicts with the request.'
    }
    $actualAcs = [string]$Account.AcsResourceId
    if ($actualAcs -ne [string]$ImmutableId -and
        -not ($AllowUnbound -and [string]::IsNullOrWhiteSpace($actualAcs))) {
        throw 'Resource-account ACS binding conflicts with the requested ACS resource.'
    }
    return $objectId
}

$immutableId = Get-VerifiedContext
$existing = @(Get-ResourceAccount $ResourceAccountUpn)
if ($existing.Count -gt 1) { throw 'Resource-account lookup is ambiguous.' }
if ($existing.Count -eq 1) {
    $objectId = Assert-Account $existing[0] $immutableId ([guid]::Empty) $false
    Write-Output "Matching account exists; no changes made. Foundry binding GUID: $objectId"
    return
}
Write-Output 'Proposed: create a new resource account, associate it with the verified ACS resource, and synchronize it.'
Write-Output 'No phone number, server consent, Foundry binding, or Event Grid subscription will be changed.'
if (-not $Apply) { return }
if ((Read-Host 'Type CREATE to authorize these changes') -cne 'CREATE') {
    throw 'Authorization not confirmed; no changes made.'
}
$confirmedId = Get-VerifiedContext
if ($confirmedId -ne $immutableId) { throw 'ACS immutable ID changed after confirmation; stopping.' }
if (@(Get-ResourceAccount $ResourceAccountUpn).Count -ne 0) {
    throw 'Resource account appeared after confirmation; rerun the read-only check.'
}
$created = New-CsOnlineApplicationInstance -UserPrincipalName $ResourceAccountUpn `
    -ApplicationId $ApplicationClientId -DisplayName $DisplayName -ErrorAction Stop
$createdId = [guid]::Empty
if (-not [guid]::TryParse([string]$created.ObjectId, [ref]$createdId) -or $createdId -eq [guid]::Empty) {
    throw 'Created account did not return an object ID; inspect it manually before retrying.'
}
$visible = $null
for ($attempt = 0; $attempt -lt 10; $attempt++) {
    $matches = @(Get-ResourceAccount ([string]$createdId))
    if ($matches.Count -gt 1) { throw 'Created resource-account lookup is ambiguous; stop and inspect.' }
    if ($matches.Count -eq 1) { $visible = $matches[0]; break }
    if ($attempt -lt 9) { Start-Sleep -Seconds 30 }
}
if ($null -eq $visible) {
    throw 'Created account did not propagate within 270 seconds; inspect it manually before retrying.'
}
[void](Assert-Account $visible $immutableId $createdId $true)
if ([string]$visible.AcsResourceId -ne [string]$immutableId) {
    Set-CsOnlineApplicationInstance -Identity $createdId -ApplicationId $ApplicationClientId `
        -AcsResourceId $immutableId -ErrorAction Stop | Out-Null
}
Sync-CsOnlineApplicationInstance -ObjectId $createdId -ApplicationId $ApplicationClientId `
    -AcsResourceId $immutableId -ErrorAction Stop | Out-Null
$final = @(Get-ResourceAccount ([string]$createdId))
if ($final.Count -ne 1) { throw 'Could not verify the completed account; inspect it manually.' }
[void](Assert-Account $final[0] $immutableId $createdId $false)
Write-Output "Account created and verified. Foundry binding GUID: $createdId"
