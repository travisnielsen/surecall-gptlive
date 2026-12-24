[CmdletBinding()]
param(
    [Parameter(Mandatory)][guid]$AzureTenantId,
    [Parameter(Mandatory)][guid]$TeamsTenantId,
    [Parameter(Mandatory)][guid]$SubscriptionId,
    [Parameter(Mandatory)][guid]$ApplicationClientId,
    [Parameter(Mandatory)][string]$AcsResourceId,
    [Parameter(Mandatory)][string]$ResourceAccountUpn,
    [hashtable]$TeamsSession = @{},
    [switch]$AllowUnverifiedCrossTenant,
    [switch]$RequireExisting,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
if ($RequireExisting -and $Apply) { throw 'RequireExisting cannot be combined with Apply.' }
if ($PSVersionTable.PSVersion.Major -lt 7) {
    throw 'PowerShell 7 or later is required for the consent check.'
}
foreach ($id in @($AzureTenantId, $TeamsTenantId, $SubscriptionId, $ApplicationClientId)) {
    if ($id -eq [guid]::Empty) { throw 'Tenant, subscription and application IDs must be nonempty GUIDs.' }
}
if ($Apply -and $AzureTenantId -ne $TeamsTenantId -and -not $AllowUnverifiedCrossTenant) {
    throw 'Cross-tenant consent changes require -AllowUnverifiedCrossTenant.'
}
if ([string]::IsNullOrWhiteSpace($ResourceAccountUpn)) {
    throw 'A resource-account UPN is required.'
}
$subscriptionPattern = [regex]::Escape([string]$SubscriptionId)
if ($AcsResourceId -notmatch "^/subscriptions/$subscriptionPattern/resourceGroups/[^/]+/providers/Microsoft\.Communication/communicationServices/[^/]+$") {
    throw 'ACS must be an ARM resource ID in the selected subscription.'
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

function Get-VerifiedTarget {
    $context = Get-AzJson 'account show' @('account', 'show')
    if ([string]$context.tenantId -ne [string]$AzureTenantId -or
        [string]$context.id -ne [string]$SubscriptionId) {
        throw 'Azure CLI tenant or subscription does not match the requested configuration.'
    }
    if ($Apply -and $AzureTenantId -ne $TeamsTenantId) {
        $app = Get-AzJson 'application show' @(
            'ad', 'app', 'show', '--id', [string]$ApplicationClientId,
            '--query', '{appId:appId,audience:signInAudience}'
        )
        if ([string]$app.appId -ne [string]$ApplicationClientId -or
            [string]$app.audience -ne 'AzureADMultipleOrgs') {
            throw 'The calling application is not the expected multitenant app.'
        }
    }
    $acs = Get-AzJson 'ACS resource show' @(
        'resource', 'show', '--ids', $AcsResourceId, '--api-version', '2023-03-31',
        '--query', '{id:id,immutableId:properties.immutableResourceId,host:properties.hostName}'
    )
    $immutableId = [guid]::Empty
    if ([string]$acs.id -ne $AcsResourceId -or
        -not [guid]::TryParse([string]$acs.immutableId, [ref]$immutableId) -or
        $immutableId -eq [guid]::Empty) {
        throw 'ACS identity could not be verified against the requested resource.'
    }
    $hostName = [string]$acs.host
    if ($hostName -notmatch '^[a-z0-9][a-z0-9.-]*\.communication\.azure\.com$' -or
        $hostName.Contains('..')) {
        throw 'The verified ACS resource returned an invalid public-cloud endpoint host.'
    }
    $account = & (Join-Path $PSScriptRoot 'check-teams-resource-account.ps1') `
        -TeamsTenantId $TeamsTenantId -ApplicationClientId $ApplicationClientId `
        -AcsImmutableId $immutableId -ResourceAccountUpn $ResourceAccountUpn -TeamsSession $TeamsSession
    return [pscustomobject]@{
        HostName = $hostName
        ImmutableId = $immutableId
        ObjectId = [guid]$account.ResourceAccountObjectId
    }
}

function Invoke-Assignment {
    param([string]$Method, $Target, [byte[]]$Key)
    $path = "/access/teamsExtension/tenants/$TeamsTenantId/assignments/$($Target.ObjectId)?api-version=2025-06-30"
    $body = if ($Method -eq 'PUT') { '{"principalType":"teamsResourceAccount"}' } else { '' }
    $bodyBytes = [Text.Encoding]::UTF8.GetBytes($body)
    $date = [DateTime]::UtcNow.ToString('r', [Globalization.CultureInfo]::InvariantCulture)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $hash = [Convert]::ToBase64String($sha.ComputeHash($bodyBytes)) }
    finally { $sha.Dispose() }
    $toSign = "$Method`n$path`n$date;$($Target.HostName);$hash"
    $hmac = [Security.Cryptography.HMACSHA256]::new($Key)
    try { $signature = [Convert]::ToBase64String($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($toSign))) }
    finally { $hmac.Dispose() }
    $headers = @{
        'x-ms-date' = $date
        'x-ms-content-sha256' = $hash
        Authorization = "HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256&Signature=$signature"
    }
    $parameters = @{
        Method = $Method
        Uri = "https://$($Target.HostName)$path"
        Headers = $headers
        MaximumRedirection = 0
        TimeoutSec = 30
        SkipHttpErrorCheck = $true
        ErrorAction = 'Stop'
    }
    if ($Method -eq 'PUT') {
        $parameters.ContentType = 'application/json'
        $parameters.Body = $bodyBytes
    }
    try { $response = Invoke-WebRequest @parameters }
    catch { throw "ACS consent $Method request failed; verify connectivity and credentials." }
    return $response
}

function Get-AssignmentState {
    param($Target, [byte[]]$Key)
    $response = Invoke-Assignment 'GET' $Target $Key
    if ($response.StatusCode -eq 404) { return 'absent' }
    if ($response.StatusCode -ne 200) { throw "ACS consent GET failed with HTTP $($response.StatusCode)." }
    try { $assignment = $response.Content | ConvertFrom-Json -ErrorAction Stop }
    catch { throw 'ACS consent GET returned invalid JSON.' }
    if ([string]$assignment.tenantId -ne [string]$TeamsTenantId -or
        [string]$assignment.objectId -ne [string]$Target.ObjectId -or
        [string]$assignment.principalType -notin @('teamsResourceAccount', 'resourceAccount') -or
        @($assignment.clientIds | Where-Object { $null -ne $_ }).Count -gt 0) {
        throw 'Existing consent does not match the requested resource account; no changes made.'
    }
    return 'matching'
}

$target = Get-VerifiedTarget
$secureKey = Read-Host 'Enter the ACS access key (not a connection string)' -AsSecureString
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
try {
    $keyText = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    try { $keyBytes = [Convert]::FromBase64String($keyText) }
    catch { throw 'ACS access key is not valid Base64.' }
}
finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    $keyText = $null
    $secureKey.Dispose()
}
if ($keyBytes.Length -eq 0) { throw 'ACS access key must not be empty.' }
try {
    $state = Get-AssignmentState $target $keyBytes
    if ($state -eq 'matching') {
        Write-Output 'Matching consent exists; no changes made.'
        return
    }
    if ($RequireExisting) { throw 'No matching ACS server consent exists.' }
    Write-Output 'Proposed: create consent for the verified Teams resource account and ACS resource.'
    Write-Output "ACS resource: $AcsResourceId"
    Write-Output "Teams tenant: $TeamsTenantId"
    Write-Output "Resource-account object ID: $($target.ObjectId)"
    Write-Output 'The check and write are not atomic; do not make concurrent consent changes.'
    if (-not $Apply) { return }
    if ((Read-Host 'Type CONSENT to authorize this change') -cne 'CONSENT') {
        throw 'Authorization not confirmed; no changes made.'
    }
    $confirmed = Get-VerifiedTarget
    if ($confirmed.HostName -ne $target.HostName -or
        $confirmed.ImmutableId -ne $target.ImmutableId -or
        $confirmed.ObjectId -ne $target.ObjectId) {
        throw 'Consent target changed after confirmation; stopping.'
    }
    if ((Get-AssignmentState $confirmed $keyBytes) -ne 'absent') {
        throw 'Consent appeared after confirmation; rerun the read-only check.'
    }
    $response = Invoke-Assignment 'PUT' $confirmed $keyBytes
    if ($response.StatusCode -ne 201) {
        throw "ACS consent PUT returned HTTP $($response.StatusCode); inspect the assignment manually."
    }
    try { $verified = Get-AssignmentState $confirmed $keyBytes }
    catch { throw 'Consent could not be verified after creation; inspect it manually.' }
    if ($verified -ne 'matching') {
        throw 'Consent could not be verified after creation; inspect it manually.'
    }
    Write-Output 'Consent created and verified.'
}
finally {
    [Array]::Clear($keyBytes, 0, $keyBytes.Length)
}
