[CmdletBinding()]
param(
    [Parameter(Mandatory)][guid]$TeamsTenantId,
    [Parameter(Mandatory)][guid]$ResourceAccountObjectId,
    [Parameter(Mandatory)][string]$ResourceAccountUpn,
    [string]$UsageLocation,
    [switch]$RequireExisting,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
if ($RequireExisting -and $Apply) { throw 'RequireExisting cannot be combined with Apply.' }
if ($TeamsTenantId -eq [guid]::Empty -or $ResourceAccountObjectId -eq [guid]::Empty) {
    throw 'Tenant and resource-account IDs must be nonempty GUIDs.'
}
if ([string]::IsNullOrWhiteSpace($ResourceAccountUpn)) {
    throw 'The resource-account UPN is required.'
}
if ($UsageLocation -and $UsageLocation -cnotmatch '^[A-Z]{2}$') {
    throw 'UsageLocation must be a two-letter uppercase country code.'
}

$scopes = if ($Apply) {
    @('User.ReadWrite.All', 'Organization.Read.All', 'LicenseAssignment.ReadWrite.All')
} else {
    @('User.Read.All', 'Organization.Read.All')
}
Connect-MgGraph -TenantId $TeamsTenantId -Scopes $scopes -NoWelcome -ErrorAction Stop | Out-Null
$context = Get-MgContext
if ([string]$context.TenantId -ne [string]$TeamsTenantId) {
    throw 'The connected Microsoft Graph tenant does not match the Teams tenant.'
}

function Get-LicenseState {
    $user = Get-MgUser -UserId $ResourceAccountObjectId `
        -Property 'id,userPrincipalName,usageLocation,assignedLicenses' -ErrorAction Stop
    if ([string]$user.Id -ne [string]$ResourceAccountObjectId -or
        [string]$user.UserPrincipalName -ine $ResourceAccountUpn) {
        throw 'Microsoft Graph returned a different resource account.'
    }
    if ($UsageLocation -and $user.UsageLocation -and $user.UsageLocation -ine $UsageLocation) {
        throw 'The existing usage location differs; no changes made.'
    }
    if (-not $user.UsageLocation -and -not $UsageLocation) {
        throw 'The account has no usage location. Supply -UsageLocation with its two-letter country code.'
    }
    $skus = @(Get-MgSubscribedSku -All -ErrorAction Stop |
        Where-Object { $_.SkuPartNumber -eq 'PHONESYSTEM_VIRTUALUSER' })
    if ($skus.Count -ne 1 -or $null -eq $skus[0].SkuId -or
        $skus[0].CapabilityStatus -ne 'Enabled') {
        throw 'Exactly one enabled Microsoft Teams Phone Resource Account subscription is required.'
    }
    $sku = $skus[0]
    $assigned = @($user.AssignedLicenses | Where-Object { [string]$_.SkuId -eq [string]$sku.SkuId })
    if ($assigned.Count -gt 1 -or ($assigned.Count -eq 1 -and
        @($assigned[0].DisabledPlans | Where-Object { $null -ne $_ }).Count -gt 0)) {
        throw 'The existing license has unexpected disabled plans; inspect it manually.'
    }
    if ($assigned.Count -eq 0 -and
        ($null -eq $sku.PrepaidUnits.Enabled -or $null -eq $sku.ConsumedUnits -or
         $sku.PrepaidUnits.Enabled -le $sku.ConsumedUnits)) {
        throw 'No available Teams Phone Resource Account license was found.'
    }
    return [pscustomobject]@{ User = $user; Sku = $sku; Assigned = ($assigned.Count -eq 1) }
}

$state = Get-LicenseState
if ($state.Assigned -and $state.User.UsageLocation) {
    Write-Output 'Resource-account license is already assigned; no changes made.'
    return
}
if ($RequireExisting) { throw 'The resource-account license or usage location is not configured.' }
Write-Output "Proposed: assign the Teams Phone Resource Account license to $ResourceAccountUpn."
if (-not $state.User.UsageLocation) { Write-Output "Set usage location to $UsageLocation." }
if (-not $Apply) { return }
if ((Read-Host 'Type LICENSE to authorize these changes') -cne 'LICENSE') {
    throw 'Authorization not confirmed; no changes made.'
}
$confirmed = Get-LicenseState
if ([string]$confirmed.Sku.SkuId -ne [string]$state.Sku.SkuId -or
    $confirmed.Assigned -ne $state.Assigned -or
    [string]$confirmed.User.UsageLocation -ne [string]$state.User.UsageLocation) {
    throw 'License state changed after confirmation; rerun the check.'
}
if (-not $confirmed.User.UsageLocation) {
    Update-MgUser -UserId $ResourceAccountObjectId -UsageLocation $UsageLocation -ErrorAction Stop
}
if (-not $confirmed.Assigned) {
    Set-MgUserLicense -UserId $ResourceAccountObjectId `
        -AddLicenses @(@{ SkuId = $confirmed.Sku.SkuId }) -RemoveLicenses @() `
        -ErrorAction Stop | Out-Null
}
$verified = Get-LicenseState
if (-not $verified.Assigned -or -not $verified.User.UsageLocation) {
    throw 'License assignment could not be verified; inspect the account before retrying.'
}
Write-Output 'Resource-account license assigned; allow time for service provisioning.'
