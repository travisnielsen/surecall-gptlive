import shutil
import subprocess
import unittest
from pathlib import Path

from tests.test_teams_phone_setup import ACCOUNT, ACS, ACS_ARM, APP, BOT_ARM, OTHER, SP, SUB, TENANT

ROOT = Path(__file__).resolve().parents[1]

LICENSE_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$global:operations = [System.Collections.Generic.List[string]]::new()
$global:assigned = '__ASSIGNED__' -eq 'yes'
$global:location = '__LOCATION__'
$global:reads = 0
function Connect-MgGraph { param($TenantId, $Scopes, $NoWelcome) }
function Get-MgContext { return @{ TenantId = '__CONTEXT__' } }
function Get-MgUser {
    param($UserId, $Property)
    $global:reads++
    if ('__RACE__' -eq 'yes' -and $global:reads -gt 1) { $global:assigned = $true }
    $licenses = if ($global:assigned) {
        @([pscustomobject]@{
            SkuId = '__SKU__'; DisabledPlans = @('__DISABLED__') | Where-Object { $_ }
        })
    } else { @() }
    return [pscustomobject]@{
        Id = '__ACCOUNT__'; UserPrincipalName = 'fixture@example.test';
        UsageLocation = $global:location; AssignedLicenses = $licenses
    }
}
function Get-MgSubscribedSku {
    param($All)
    return [pscustomobject]@{
        SkuId = '__SKU__'; SkuPartNumber = 'PHONESYSTEM_VIRTUALUSER';
        CapabilityStatus = 'Enabled'; ConsumedUnits = [int]'__CONSUMED__';
        PrepaidUnits = [pscustomobject]@{ Enabled = 1 }
    }
}
function Update-MgUser {
    param($UserId, $UsageLocation)
    $global:operations.Add('location')
    $global:location = $UsageLocation
}
function Set-MgUserLicense {
    param($UserId, $AddLicenses, $RemoveLicenses)
    if ($RemoveLicenses.Count -ne 0) { throw 'Existing licenses must not be removed.' }
    $global:operations.Add('license')
    $global:assigned = $true
}
function Read-Host { param($Prompt) return '__CONFIRM__' }
try {
    & '__SCRIPT__' -TeamsTenantId '__TENANT__' -ResourceAccountObjectId '__ACCOUNT__' `
        -ResourceAccountUpn 'fixture@example.test' __USAGE__ __REQUIRE__ __APPLY__
    Write-Output "OPERATIONS:$($global:operations -join ',')"
} catch {
    Write-Output "ERROR:$($_.Exception.Message)"
    Write-Output "OPERATIONS:$($global:operations -join ',')"
    exit 1
}
"""

NUMBER_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$global:operations = [System.Collections.Generic.List[string]]::new()
$global:assigned = '__ASSIGNED__'
$global:connections = 0
function Connect-MicrosoftTeams {
    param($TenantId, [switch]$UseDeviceAuthentication)
    $global:connections++
    if ('__RACE__' -eq 'yes' -and $global:connections -gt 1) { $global:assigned = '__OTHER__' }
    return @{ TenantId = '__CONTEXT__' }
}
function Get-CsTenant {
    $global:connections++
    if ('__RACE__' -eq 'yes' -and $global:connections -gt 1) { $global:assigned = '__OTHER__' }
    return @{ TenantId = '__CONTEXT__' }
}
function Get-CsOnlineApplicationInstance {
    param($Identity)
    return @{
        ObjectId = '__ACCOUNT__'; UserPrincipalName = 'fixture@example.test';
        ApplicationId = '__ACCOUNT_APP__'; AcsResourceId = '__ACS__'
    }
}
function Get-CsPhoneNumberAssignment {
    param($TelephoneNumber, $AssignedPstnTargetId)
    $item = [pscustomobject]@{
        TelephoneNumber = '+12065550123'; ActivationState = 'Activated'; NumberType = 'CallingPlan';
        Capability = @('__CAPABILITY__'); AssignmentBlockedState = '__BLOCK__';
        AssignedPstnTargetId = $global:assigned
    }
    if ($TelephoneNumber) { return $item }
    if ($global:assigned -eq '__ACCOUNT__') { return $item }
    if ('__OTHER_ACCOUNT_NUMBER__' -eq 'yes') {
        return [pscustomobject]@{ TelephoneNumber = '+12065550999' }
    }
}
function Set-CsPhoneNumberAssignment {
    param($Identity, $TelephoneNumber, $NumberType)
    $global:operations.Add('assign')
    $global:assigned = '__ACCOUNT__'
}
function Read-Host { param($Prompt) return '__CONFIRM__' }
try {
    & '__SCRIPT__' -TeamsTenantId '__TENANT__' -ApplicationClientId '__APP__' `
        -AcsImmutableId '__ACS__' -ResourceAccountUpn 'fixture@example.test' `
        -PhoneNumber '__PHONE__' __REQUIRE__ __APPLY__
    Write-Output "OPERATIONS:$($global:operations -join ',')"
} catch {
    Write-Output "ERROR:$($_.Exception.Message)"
    Write-Output "OPERATIONS:$($global:operations -join ',')"
    exit 1
}
"""

FLOW_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$global:operations = [System.Collections.Generic.List[string]]::new()
$global:account = '__INITIAL__' -in @('ready', 'partial')
$global:bound = '__INITIAL__' -eq 'ready'
$global:licensed = $global:bound
$global:number = $global:bound
$global:consent = $global:bound -and '__NO_CONSENT__' -ne 'yes'
$global:location = if ($global:licensed) { 'US' } else { '' }
$global:expectedUpn = '__EXPECTED_UPN__'
$global:teamsConnections = 0
$global:tenantChecks = 0
function terraform {
    $global:LASTEXITCODE = 0
    return (@{
        azure_tenant_id = '__TENANT__'; teams_tenant_id = '__TEAMS_TENANT__';
        subscription_id = '__SUB__'; application_client_id = '__APP__';
        acs_resource_id = '__ACS_ARM__'; azure_bot_resource_id = '__BOT_ARM__'
    } | ConvertTo-Json -Compress)
}
function uv {
    $global:operations.Add('routes')
    $global:LASTEXITCODE = [int]'__ROUTE__'
}
function az {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'account') {
        if ('__AZ_ACCOUNT__' -eq 'error') { $global:LASTEXITCODE = 1; return }
        if ('__AZ_ACCOUNT__' -eq 'invalid') { return 'invalid-json' }
        return (@{ tenantId = '__AZ_TENANT__'; id = '__AZ_SUB__' } | ConvertTo-Json -Compress)
    }
    if ($args[0] -eq 'ad' -and $args[1] -eq 'app') {
        return (@{ appId = '__APP__'; audience = 'AzureADMyOrg' } | ConvertTo-Json -Compress)
    }
    if ($args[0] -eq 'ad' -and $args[1] -eq 'sp') {
        return (@{ appId = '__APP__'; id = '__SP__' } | ConvertTo-Json -Compress)
    }
    $id = $args[3]
    if ($id -eq '__ACS_ARM__') {
        return (@{ id = $id; immutableId = '__ACS__'; host = 'fixture.communication.azure.com' } |
            ConvertTo-Json -Compress)
    }
    if ($id -eq '__BOT_ARM__') {
        return (@{
            id = $id; appId = '__APP__'; appType = 'SingleTenant'; tenantId = '__TENANT__';
            endpoint = 'https://eventgrid.azure.net'
        } | ConvertTo-Json -Compress)
    }
    if ($id -eq '__BOT_ARM__/channels/MsTeamsChannel') {
        return (@{
            id = $id; channel = 'MsTeamsChannel'; enabled = $true; calling = $true;
            webhook = 'https://eventgrid.azure.net'
        } | ConvertTo-Json -Compress)
    }
    throw 'Unexpected mocked Azure request.'
}
function Connect-MicrosoftTeams {
    param($TenantId, [switch]$UseDeviceAuthentication)
    $global:teamsConnections++
    return @{ TenantId = '__TEAMS_TENANT__' }
}
function Get-CsTenant {
    $global:tenantChecks++
    if ('__TENANT_CHECK__' -eq 'error') { throw 'Tenant check failed.' }
    if ('__TENANT_CHECK__' -eq 'empty') { return }
    if ('__TENANT_CHECK__' -eq 'multiple') {
        return @(@{ TenantId = '__TEAMS_TENANT__' }, @{ TenantId = '__OTHER__' })
    }
    if ($global:tenantChecks -eq [int]'__CHANGE_AT__') { return @{ TenantId = '__OTHER__' } }
    return @{ TenantId = '__TEAMS_TENANT__' }
}
function Get-CsOnlineApplicationInstance {
    param($Identity)
    if (-not $global:account) { return }
    $acs = if ($global:bound) { '__ACS__' } else { '' }
    return [pscustomobject]@{
        ObjectId = '__ACCOUNT__'; UserPrincipalName = $global:expectedUpn;
        ApplicationId = '__APP__'; AcsResourceId = $acs
    }
}
function New-CsOnlineApplicationInstance {
    param($UserPrincipalName, $ApplicationId, $DisplayName)
    $global:operations.Add('create-account')
    $global:account = $true
    return @{ ObjectId = '__ACCOUNT__' }
}
function Set-CsOnlineApplicationInstance {
    param($Identity, $ApplicationId, $AcsResourceId)
    $global:operations.Add('associate')
    $global:bound = $true
}
function Sync-CsOnlineApplicationInstance {
    param($ObjectId, $ApplicationId, $AcsResourceId)
    $global:operations.Add('sync')
}
function Connect-MgGraph {
    param($TenantId, $Scopes, $NoWelcome)
    if ([string]$TenantId -ne '__TEAMS_TENANT__') { throw 'Incorrect Graph tenant requested.' }
    if ('__GRAPH_CONNECT__' -eq 'error' -and 'Domain.Read.All' -in $Scopes) {
        throw 'Domain authorization failed.'
    }
}
function Get-MgContext { return @{ TenantId = '__GRAPH_CONTEXT__' } }
function Get-MgDomain {
    param($All)
    if ('__DOMAINS__' -eq 'error') { throw 'Domain lookup failed.' }
    if ('__DOMAINS__' -eq 'none') { return }
    $initial = [pscustomobject]@{
        Id = '__DOMAIN__'; IsInitial = $true; IsVerified = ('__DOMAINS__' -ne 'unverified')
    }
    if ('__DOMAINS__' -eq 'duplicate') { return @($initial, $initial) }
    if ('__DOMAINS__' -eq 'mixed') {
        return @($initial, [pscustomobject]@{
            Id = 'unverified.example.test'; IsInitial = $true; IsVerified = $false
        })
    }
    return @($initial, [pscustomobject]@{
        Id = 'other.example.test'; IsInitial = $false; IsVerified = $true
    })
}
function Get-MgUser {
    param($UserId, $Property)
    $licenses = if ($global:licensed) {
        @([pscustomobject]@{ SkuId = '__SKU__'; DisabledPlans = @() })
    } else { @() }
    return [pscustomobject]@{
        Id = '__ACCOUNT__'; UserPrincipalName = $global:expectedUpn;
        UsageLocation = $global:location; AssignedLicenses = $licenses
    }
}
function Get-MgSubscribedSku {
    param($All)
    return [pscustomobject]@{
        SkuId = '__SKU__'; SkuPartNumber = 'PHONESYSTEM_VIRTUALUSER'; CapabilityStatus = 'Enabled';
        ConsumedUnits = 0; PrepaidUnits = [pscustomobject]@{ Enabled = 1 }
    }
}
function Update-MgUser {
    param($UserId, $UsageLocation)
    $global:operations.Add('location')
    $global:location = $UsageLocation
}
function Set-MgUserLicense {
    param($UserId, $AddLicenses, $RemoveLicenses)
    $global:operations.Add('license')
    $global:licensed = $true
}
function Get-CsPhoneNumberAssignment {
    param($TelephoneNumber, $AssignedPstnTargetId)
    $assigned = if ($global:number) { '__ACCOUNT__' } else { '' }
    $item = [pscustomobject]@{
        TelephoneNumber = '+12065550123'; ActivationState = 'Activated'; NumberType = 'CallingPlan';
        Capability = @('VoiceApplicationAssignment'); AssignmentBlockedState = 'NotBlocked';
        AssignedPstnTargetId = $assigned
    }
    if ($TelephoneNumber -or $global:number) { return $item }
}
function Set-CsPhoneNumberAssignment {
    param($Identity, $TelephoneNumber, $NumberType)
    $global:operations.Add('assign-number')
    $global:number = $true
}
function Read-Host {
    param($Prompt, [switch]$AsSecureString)
    if ($AsSecureString) { return (ConvertTo-SecureString 'ZGVtby1rZXk=' -AsPlainText -Force) }
    if ($Prompt -match 'CREATE') { return 'CREATE' }
    if ($Prompt -match 'RESUME') { return 'RESUME' }
    if ($Prompt -match 'LICENSE') { return 'LICENSE' }
    if ($Prompt -match 'ASSIGN') { return 'ASSIGN' }
    if ($Prompt -match 'CONSENT') { return 'CONSENT' }
    throw 'Unexpected prompt.'
}
function Invoke-WebRequest {
    param($Method, $Uri, $Headers, $MaximumRedirection, $TimeoutSec, $SkipHttpErrorCheck,
        $ErrorAction, $ContentType, $Body)
    $global:operations.Add("consent-$Method")
    if ($Method -eq 'PUT') { $global:consent = $true; return @{ StatusCode = 201; Content = '' } }
    if (-not $global:consent) { return @{ StatusCode = 404; Content = '' } }
    return @{
        StatusCode = 200
        Content = (@{
            tenantId = '__TEAMS_TENANT__'; objectId = '__ACCOUNT__';
            principalType = 'teamsResourceAccount'; clientIds = @()
        } | ConvertTo-Json -Compress)
    }
}
try {
    & '__SCRIPT__' __UPN_OPTION__ -PhoneNumber '+12065550123' `
        -UsageLocation US __PHASE__ __REVIEW__ __RESUME__ __APPLY__
    Write-Output "OPERATIONS:$($global:operations -join ',')"
    Write-Output "TEAMS_CONNECTIONS:$global:teamsConnections"
} catch {
    Write-Output "ERROR:$($_.Exception.Message)"
    Write-Output "OPERATIONS:$($global:operations -join ',')"
    Write-Output "TEAMS_CONNECTIONS:$global:teamsConnections"
    exit 1
}
"""


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell is required for Teams checks")
class ProvisioningTests(unittest.TestCase):
    def run_harness(
        self, harness: str, script: str, **overrides: str
    ) -> subprocess.CompletedProcess[str]:
        values = {
            "SCRIPT": str(ROOT / "tools" / script),
            "TENANT": TENANT,
            "CONTEXT": TENANT,
            "ACCOUNT": ACCOUNT,
            "OTHER": OTHER,
            "APP": APP,
            "ACCOUNT_APP": APP,
            "ACS": ACS,
            "SKU": "88888888-8888-8888-8888-888888888888",
            "ASSIGNED": "",
            "LOCATION": "US",
            "CONSUMED": "0",
            "DISABLED": "",
            "USAGE": "",
            "REQUIRE": "",
            "APPLY": "",
            "CONFIRM": "LICENSE" if harness == LICENSE_HARNESS else "ASSIGN",
            "PHONE": "+12065550123",
            "CAPABILITY": "VoiceApplicationAssignment",
            "BLOCK": "NotBlocked",
            "OTHER_ACCOUNT_NUMBER": "no",
            "RACE": "no",
        }
        values.update(overrides)
        command = harness
        for key, value in values.items():
            command = command.replace(f"__{key}__", value)
        return subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def test_license_is_reviewed_and_idempotent(self) -> None:
        for values in ({}, {"ASSIGNED": "yes", "APPLY": "-Apply"}):
            result = self.run_harness(LICENSE_HARNESS, "set-teams-resource-license.ps1", **values)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("OPERATIONS:\n", result.stdout)
        result = self.run_harness(
            LICENSE_HARNESS, "set-teams-resource-license.ps1",
            LOCATION="", USAGE="-UsageLocation US", APPLY="-Apply",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:location,license", result.stdout)

    def test_license_rejects_conflicts_and_unconfirmed_changes(self) -> None:
        for values in (
            {"CONTEXT": OTHER},
            {"CONSUMED": "1"},
            {"LOCATION": ""},
            {"LOCATION": "CA", "USAGE": "-UsageLocation US"},
            {"ASSIGNED": "yes", "DISABLED": OTHER},
            {"CONFIRM": "no", "APPLY": "-Apply"},
            {"RACE": "yes", "APPLY": "-Apply"},
            {"REQUIRE": "-RequireExisting"},
        ):
            with self.subTest(values=values):
                result = self.run_harness(
                    LICENSE_HARNESS, "set-teams-resource-license.ps1", **values
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("OPERATIONS:\n", result.stdout)

    def test_number_assignment_is_guarded_and_idempotent(self) -> None:
        for values in ({}, {"ASSIGNED": ACCOUNT, "APPLY": "-Apply"}):
            result = self.run_harness(NUMBER_HARNESS, "set-teams-phone-number.ps1", **values)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("OPERATIONS:\n", result.stdout)
        result = self.run_harness(NUMBER_HARNESS, "set-teams-phone-number.ps1", APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:assign", result.stdout)

    def test_number_rejects_conflicts_and_unconfirmed_changes(self) -> None:
        for values in (
            {"ASSIGNED": OTHER},
            {"OTHER_ACCOUNT_NUMBER": "yes"},
            {"ACCOUNT_APP": OTHER},
            {"CONTEXT": OTHER},
            {"CAPABILITY": "UserAssignment"},
            {"BLOCK": "BlockedForever"},
            {"PHONE": "12065550123"},
            {"CONFIRM": "no"},
            {"RACE": "yes"},
        ):
            with self.subTest(values=values):
                result = self.run_harness(
                    NUMBER_HARNESS, "set-teams-phone-number.ps1", APPLY="-Apply", **values
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("OPERATIONS:\n", result.stdout)
        result = self.run_harness(
            NUMBER_HARNESS, "set-teams-phone-number.ps1", REQUIRE="-RequireExisting"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not assigned", result.stdout)

    def run_flow(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        values = {
            "SCRIPT": str(ROOT / "tools/setup-teams-phone.ps1"),
            "TENANT": TENANT,
            "TEAMS_TENANT": TENANT,
            "AZ_ACCOUNT": "valid",
            "AZ_TENANT": TENANT,
            "AZ_SUB": SUB,
            "GRAPH_CONTEXT": TENANT,
            "GRAPH_CONNECT": "valid",
            "SUB": SUB,
            "APP": APP,
            "SP": SP,
            "ACS": ACS,
            "ACCOUNT": ACCOUNT,
            "OTHER": OTHER,
            "ACS_ARM": ACS_ARM,
            "BOT_ARM": BOT_ARM,
            "SKU": "88888888-8888-8888-8888-888888888888",
            "INITIAL": "new",
            "NO_CONSENT": "no",
            "ROUTE": "0",
            "TENANT_CHECK": "valid",
            "CHANGE_AT": "0",
            "UPN_OPTION": "-ResourceAccountUpn 'fixture@example.test'",
            "EXPECTED_UPN": "fixture@example.test",
            "DOMAIN": "example.test",
            "DOMAINS": "valid",
            "REVIEW": "",
            "RESUME": "",
            "PHASE": "",
            "APPLY": "",
        }
        values.update(overrides)
        command = FLOW_HARNESS
        for key, value in values.items():
            command = command.replace(f"__{key}__", value)
        return subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def test_guided_flow_discovers_upn_for_each_phase(self) -> None:
        auto = {
            "UPN_OPTION": "",
            "EXPECTED_UPN": "voice-assistant@example.test",
        }
        for values in (
            {},
            {"APPLY": "-Apply"},
            {"INITIAL": "ready", "APPLY": "-Apply"},
            {"INITIAL": "ready", "PHASE": "-Phase Consent"},
            {"INITIAL": "ready", "PHASE": "-Phase Verify"},
        ):
            with self.subTest(values=values):
                result = self.run_flow(**(auto | values))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("voice-assistant@example.test", result.stdout)

    def test_upn_discovery_fails_closed_for_invalid_tenant_or_domains(self) -> None:
        auto = {"UPN_OPTION": "", "EXPECTED_UPN": "voice-assistant@example.test"}
        for values, expected in (
            ({"GRAPH_CONTEXT": OTHER}, "does not match the Teams tenant"),
            ({"GRAPH_CONNECT": "error"}, "Domain authorization failed"),
            ({"DOMAINS": "none"}, "verified initial Teams tenant domain"),
            ({"DOMAINS": "unverified"}, "verified initial Teams tenant domain"),
            ({"DOMAINS": "duplicate"}, "verified initial Teams tenant domain"),
            ({"DOMAINS": "mixed"}, "verified initial Teams tenant domain"),
            ({"DOMAINS": "error"}, "Domain lookup failed"),
            ({"DOMAIN": "bad@domain"}, "verified initial Teams tenant domain"),
        ):
            with self.subTest(values=values):
                result = self.run_flow(**(auto | values), APPLY="-Apply")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(expected, result.stdout)
                self.assertIn("OPERATIONS:\n", result.stdout)

    def test_explicit_upn_skips_domain_discovery(self) -> None:
        result = self.run_flow(DOMAINS="error", GRAPH_CONNECT="error", APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Resource-account UPN: fixture@example.test", result.stdout)

    def test_setup_fails_early_with_azure_context_instructions(self) -> None:
        for values in (
            {"AZ_TENANT": OTHER},
            {"AZ_SUB": OTHER},
            {"AZ_ACCOUNT": "error"},
            {"AZ_ACCOUNT": "invalid"},
        ):
            for phase in ("", "-Phase Consent", "-Phase Verify"):
                with self.subTest(values=values, phase=phase):
                    result = self.run_flow(**values, PHASE=phase)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("Azure CLI", result.stdout)
                    if values.get("AZ_ACCOUNT") != "invalid":
                        self.assertIn(f"az account set --subscription {SUB}", result.stdout)
                        self.assertIn(f"az login --tenant {TENANT}", result.stdout)
                    self.assertIn("OPERATIONS:\n", result.stdout)

    def test_guided_flow_orders_guarded_changes(self) -> None:
        result = self.run_flow(APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "OPERATIONS:routes,create-account,associate,sync,location,license,"
            "assign-number\n",
            result.stdout,
        )
        self.assertNotIn("ZGVtby1rZXk=", result.stdout + result.stderr)

    def test_guided_flow_resumes_partial_account_without_creating(self) -> None:
        options = {"INITIAL": "partial", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}"}
        result = self.run_flow(**options)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:routes\n", result.stdout)
        result = self.run_flow(**options, APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:routes,associate,sync,location,license,assign-number", result.stdout)
        self.assertNotIn("create-account", result.stdout)

    def test_setup_reuses_one_teams_connection_per_run(self) -> None:
        for values in (
            {"APPLY": "-Apply"},
            {"INITIAL": "partial", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}", "APPLY": "-Apply"},
            {"INITIAL": "ready", "PHASE": "-Phase Consent", "NO_CONSENT": "yes", "APPLY": "-Apply"},
            {"INITIAL": "ready", "PHASE": "-Phase Verify"},
        ):
            with self.subTest(values=values):
                result = self.run_flow(**values)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("TEAMS_CONNECTIONS:1\n", result.stdout)

    def test_reused_teams_connection_must_still_match_before_changes(self) -> None:
        for values in (
            {"CHANGE_AT": "1"},
            {"TENANT_CHECK": "error"},
            {"TENANT_CHECK": "empty"},
            {"TENANT_CHECK": "multiple"},
        ):
            with self.subTest(values=values):
                result = self.run_flow(**values, APPLY="-Apply")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("OPERATIONS:routes\n", result.stdout)
                self.assertIn("TEAMS_CONNECTIONS:1\n", result.stdout)
        result = self.run_flow(CHANGE_AT="4", APPLY="-Apply")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("assign-number", result.stdout)
        self.assertIn("TEAMS_CONNECTIONS:1\n", result.stdout)

    def test_consent_phase_runs_after_existing_account_setup(self) -> None:
        result = self.run_flow(
            INITIAL="ready", PHASE="-Phase Consent", NO_CONSENT="yes", APPLY="-Apply"
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:consent-GET,consent-GET,consent-PUT,consent-GET", result.stdout)
        self.assertNotIn("ZGVtby1rZXk=", result.stdout + result.stderr)
        result = self.run_flow(PHASE="-Phase Consent", APPLY="-Apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("OPERATIONS:\n", result.stdout)

    def test_route_conflict_stops_before_changes(self) -> None:
        result = self.run_flow(ROUTE="2", APPLY="-Apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("OPERATIONS:routes\n", result.stdout)
        result = self.run_flow(ROUTE="2", REVIEW="-ReviewedExistingRoutes", APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_verification_requires_existing_consent_and_reports_routes(self) -> None:
        result = self.run_flow(INITIAL="ready", PHASE="-Phase Verify", ROUTE="2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:consent-GET,routes", result.stdout)
        result = self.run_flow(INITIAL="ready", PHASE="-Phase Verify", NO_CONSENT="yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No matching ACS server consent exists", result.stdout)


if __name__ == "__main__":
    unittest.main()
