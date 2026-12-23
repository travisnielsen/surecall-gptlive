param(
    [Parameter(Mandatory)][guid]$TeamsTenantId,
    [Parameter(Mandatory)][guid]$ApplicationClientId,
    [Parameter(Mandatory)][guid]$AcsImmutableId,
    [Parameter(Mandatory)][string]$ResourceAccountUpn
)

$ErrorActionPreference = 'Stop'
$tenant = @(Connect-MicrosoftTeams -TenantId $TeamsTenantId)
if ($tenant.Count -ne 1 -or [string]$tenant[0].TenantId -ne [string]$TeamsTenantId) {
    throw 'The connected Teams tenant does not match the requested tenant.'
}
$accounts = @(Get-CsOnlineApplicationInstance -Identity $ResourceAccountUpn)
if ($accounts.Count -ne 1 -or $null -eq $accounts[0]) {
    throw 'Expected exactly one existing resource account; no changes were made.'
}
$account = $accounts[0]
if ([string]$account.UserPrincipalName -ne $ResourceAccountUpn) {
    throw 'Returned resource account UPN does not match; no changes were made.'
}
$accountId = [guid]::Empty
if (-not [guid]::TryParse([string]$account.ObjectId, [ref]$accountId) -or $accountId -eq [guid]::Empty) {
    throw 'Resource account has no valid object ID.'
}
if ([string]$account.ApplicationId -ne [string]$ApplicationClientId) {
    throw 'Resource account application binding does not match; no changes were made.'
}
if ([string]$account.AcsResourceId -ne [string]$AcsImmutableId) {
    throw 'Resource account ACS binding does not match; no changes were made.'
}
[pscustomobject]@{
    ResourceAccountObjectId = $accountId
    FoundryBindingId = [string]$accountId
    AzdBindingId = "28:orgid:$accountId"
}
