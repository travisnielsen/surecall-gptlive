[CmdletBinding()]
param(
    [Parameter(Mandatory)][guid]$TeamsTenantId,
    [hashtable]$TeamsSession = @{}
)

$ErrorActionPreference = 'Stop'
if ($TeamsSession.Connected) {
    $connection = @(Get-CsTenant -ErrorAction Stop)
} else {
    $connectionArgs = @{ TenantId = $TeamsTenantId }
    if ($IsLinux) { $connectionArgs.UseDeviceAuthentication = $true }
    $connection = @(Connect-MicrosoftTeams @connectionArgs)
}
if ($connection.Count -ne 1 -or [string]$connection[0].TenantId -ne [string]$TeamsTenantId) {
    throw 'The connected Teams tenant does not match the requested tenant.'
}
$TeamsSession.Connected = $true
