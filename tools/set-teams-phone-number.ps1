[CmdletBinding()]
param(
    [Parameter(Mandatory)][guid]$TeamsTenantId,
    [Parameter(Mandatory)][guid]$ApplicationClientId,
    [Parameter(Mandatory)][guid]$AcsImmutableId,
    [Parameter(Mandatory)][string]$ResourceAccountUpn,
    [Parameter(Mandatory)][string]$PhoneNumber,
    [hashtable]$TeamsSession = @{},
    [switch]$RequireExisting,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
if ($RequireExisting -and $Apply) { throw 'RequireExisting cannot be combined with Apply.' }
if ($PhoneNumber -cnotmatch '^\+[1-9][0-9]{1,14}$') {
    throw 'PhoneNumber must be an E.164 number beginning with +.'
}

function Get-NumberState {
    $account = & (Join-Path $PSScriptRoot 'check-teams-resource-account.ps1') `
        -TeamsTenantId $TeamsTenantId -ApplicationClientId $ApplicationClientId `
        -AcsImmutableId $AcsImmutableId -ResourceAccountUpn $ResourceAccountUpn -TeamsSession $TeamsSession
    $numbers = @(Get-CsPhoneNumberAssignment -TelephoneNumber $PhoneNumber -ErrorAction Stop)
    if ($numbers.Count -ne 1) {
        throw 'Expected exactly one available Teams service number; inspect the number manually.'
    }
    $number = $numbers[0]
    if ([string]$number.TelephoneNumber -ne $PhoneNumber -or
        $number.ActivationState -ne 'Activated' -or
        $number.NumberType -notin @('CallingPlan', 'OperatorConnect', 'DirectRouting') -or
        @($number.Capability) -notcontains 'VoiceApplicationAssignment' -or
        $null -eq $number.PSObject.Properties['AssignedPstnTargetId'] -or
        $null -eq $number.PSObject.Properties['AssignmentBlockedState'] -or
        ([string]$number.AssignmentBlockedState -notin @('', 'NotBlocked'))) {
        throw 'The number is not an activated, unblocked Teams voice-application number.'
    }
    $assignedTo = [string]$number.AssignedPstnTargetId
    if ($assignedTo -and $assignedTo -ne [string]$account.ResourceAccountObjectId) {
        throw 'The number belongs to another account; it will not be reassigned.'
    }
    $existing = @(Get-CsPhoneNumberAssignment `
        -AssignedPstnTargetId $account.ResourceAccountObjectId -ErrorAction Stop)
    if (@($existing | Where-Object { [string]$_.TelephoneNumber -ne $PhoneNumber }).Count -gt 0) {
        throw 'The resource account already has a different number; it will not be replaced.'
    }
    if ($assignedTo -and $existing.Count -ne 1) {
        throw 'The number and account assignments are inconsistent; inspect them manually.'
    }
    if (-not $assignedTo -and $existing.Count -ne 0) {
        throw 'The number and account assignments are inconsistent; inspect them manually.'
    }
    return [pscustomobject]@{
        ObjectId = $account.ResourceAccountObjectId
        NumberType = [string]$number.NumberType
        Assigned = [bool]$assignedTo
    }
}

$state = Get-NumberState
if ($state.Assigned) {
    Write-Output 'The number is already assigned to this resource account; no changes made.'
    return
}
if ($RequireExisting) { throw 'The specified phone number is not assigned to the resource account.' }
Write-Output "Proposed: assign $PhoneNumber ($($state.NumberType)) to $ResourceAccountUpn."
if (-not $Apply) { return }
if ((Read-Host 'Type ASSIGN to authorize this change') -cne 'ASSIGN') {
    throw 'Authorization not confirmed; no changes made.'
}
$confirmed = Get-NumberState
if ($confirmed.Assigned -or $confirmed.ObjectId -ne $state.ObjectId -or
    $confirmed.NumberType -ne $state.NumberType) {
    throw 'The number or account changed after confirmation; rerun the check.'
}
Set-CsPhoneNumberAssignment -Identity $confirmed.ObjectId -TelephoneNumber $PhoneNumber `
    -NumberType $confirmed.NumberType -ErrorAction Stop | Out-Null
$verified = Get-NumberState
if (-not $verified.Assigned -or $verified.ObjectId -ne $state.ObjectId) {
    throw 'Number assignment could not be verified; inspect it manually before retrying.'
}
Write-Output 'Number assigned and verified.'
