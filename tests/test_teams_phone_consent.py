import base64
import hashlib
import hmac
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.test_teams_phone_setup import ACCOUNT, ACS, ACS_ARM, APP, OTHER, SUB, TENANT

SCRIPT = Path(__file__).resolve().parents[1] / "tools/check-teams-consent.ps1"

HARNESS = r"""
$ErrorActionPreference = 'Stop'
$global:operations = [System.Collections.Generic.List[string]]::new()
$global:azureCalls = 0
$global:getCount = 0
$global:assignment = '__ASSIGNMENT__'
$global:signed = ''
function az {
    $global:azureCalls++
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'account') {
        return (@{ tenantId = '__AZURE_CONTEXT__'; id = '__SUB__' } | ConvertTo-Json -Compress)
    }
    if ($args[0] -eq 'ad' -and $args[1] -eq 'app') {
        return (@{ appId = '__APP__'; audience = '__AUDIENCE__' } | ConvertTo-Json -Compress)
    }
    return (@{ id = '__ACS_ARM__'; immutableId = '__ACS__'; host = '__HOST__' } |
        ConvertTo-Json -Compress)
}
function Connect-MicrosoftTeams {
    param($TenantId, [switch]$UseDeviceAuthentication)
    return @{ TenantId = '__TEAMS_CONTEXT__' }
}
function Get-CsTenant { return @{ TenantId = '__TEAMS_CONTEXT__' } }
function Get-CsOnlineApplicationInstance {
    param($Identity)
    return @{
        ObjectId = '__ACCOUNT__'; UserPrincipalName = 'fixture@example.test';
        ApplicationId = '__ACCOUNT_APP__'; AcsResourceId = '__ACS__'
    }
}
function Read-Host {
    param($Prompt, [switch]$AsSecureString)
    if ($AsSecureString) {
        return (ConvertTo-SecureString 'ZGVtby1rZXk=' -AsPlainText -Force)
    }
    return '__CONFIRM__'
}
function Invoke-WebRequest {
    param($Method, $Uri, $Headers, $MaximumRedirection, $TimeoutSec, $SkipHttpErrorCheck,
        $ErrorAction, $ContentType, $Body)
    $global:operations.Add($Method)
    if ($MaximumRedirection -ne 0 -or $Headers.Authorization -notlike 'HMAC-SHA256 *') {
        throw 'Request was not securely configured.'
    }
    if ($Method -eq 'GET' -and -not $global:signed) {
        $global:signed = "$($Headers['x-ms-date'])|$($Headers['x-ms-content-sha256'])|" +
            "$($Headers.Authorization)"
    }
    if ($Method -eq 'PUT') {
        if ([Text.Encoding]::UTF8.GetString($Body) -ne '{"principalType":"teamsResourceAccount"}') {
            throw 'Unexpected request body.'
        }
        $global:assignment = 'matching'
        return @{ StatusCode = [int]'__PUT_STATUS__'; Content = '' }
    }
    $global:getCount++
    if ('__POST_FAILURE__' -eq 'yes' -and $global:getCount -gt 2) {
        return @{ StatusCode = 403; Content = '' }
    }
    if ('__RACE__' -eq 'yes' -and $global:getCount -gt 1) { $global:assignment = 'matching' }
    if ('__GET_STATUS__' -ne '200') { return @{ StatusCode = [int]'__GET_STATUS__'; Content = '' } }
    if ($global:assignment -eq 'absent') { return @{ StatusCode = 404; Content = '' } }
    if ($global:assignment -eq 'invalid') { return @{ StatusCode = 200; Content = '{' } }
    $clientIds = if ($global:assignment -eq 'conflict') { @('__OTHER__') } else { @() }
    $content = @{
        tenantId = '__TEAMS_TENANT__'; objectId = '__ACCOUNT__';
        principalType = '__PRINCIPAL__'; clientIds = $clientIds
    } | ConvertTo-Json -Compress
    return @{ StatusCode = 200; Content = $content }
}
try {
    & '__SCRIPT__' -AzureTenantId '__TENANT__' -TeamsTenantId '__TEAMS_TENANT__' `
        -SubscriptionId '__SUB__' -ApplicationClientId '__APP__' -AcsResourceId '__ACS_ARM__' `
        -ResourceAccountUpn 'fixture@example.test' __OPT_IN__ __APPLY__
    Write-Output "OPERATIONS:$($global:operations -join ',')"
    Write-Output "AZURE_CALLS:$global:azureCalls"
    Write-Output "TEST_SIGNATURE:$global:signed"
} catch {
    Write-Output "ERROR:$($_.Exception.Message)"
    Write-Output "OPERATIONS:$($global:operations -join ',')"
    Write-Output "AZURE_CALLS:$global:azureCalls"
    exit 1
}
"""


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell is required for Teams checks")
class ConsentTests(unittest.TestCase):
    def run_consent(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        values = {
            "TENANT": TENANT,
            "TEAMS_TENANT": TENANT,
            "TEAMS_CONTEXT": TENANT,
            "AZURE_CONTEXT": TENANT,
            "SUB": SUB,
            "APP": APP,
            "ACCOUNT_APP": APP,
            "AUDIENCE": "AzureADMultipleOrgs",
            "ACS": ACS,
            "ACS_ARM": ACS_ARM,
            "ACCOUNT": ACCOUNT,
            "OTHER": OTHER,
            "SCRIPT": str(SCRIPT),
            "HOST": "example.communication.azure.com",
            "ASSIGNMENT": "absent",
            "PRINCIPAL": "teamsResourceAccount",
            "CONFIRM": "CONSENT",
            "APPLY": "",
            "OPT_IN": "",
            "RACE": "no",
            "GET_STATUS": "200",
            "PUT_STATUS": "201",
            "POST_FAILURE": "no",
        }
        values.update(overrides)
        command = HARNESS
        for key, value in values.items():
            command = command.replace(f"__{key}__", value)
        return subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def test_read_only_and_existing_assignment_do_not_write(self) -> None:
        for values in (
            {},
            {"ASSIGNMENT": "matching", "APPLY": "-Apply"},
            {"ASSIGNMENT": "matching", "PRINCIPAL": "resourceAccount"},
        ):
            with self.subTest(values=values):
                result = self.run_consent(**values)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("OPERATIONS:GET\n", result.stdout)
                self.assertNotIn("ZGVtby1rZXk=", result.stdout + result.stderr)

    def test_confirmation_and_recheck_precede_write(self) -> None:
        result = self.run_consent(APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:GET,GET,PUT,GET", result.stdout)
        self.assertIn(ACS_ARM, result.stdout)
        self.assertIn(ACCOUNT, result.stdout)
        for values in ({"CONFIRM": "no"}, {"RACE": "yes"}):
            with self.subTest(values=values):
                result = self.run_consent(APPLY="-Apply", **values)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("PUT", result.stdout)

    def test_signed_get_matches_acs_request_contract(self) -> None:
        result = self.run_consent()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = next(
            line for line in result.stdout.splitlines() if line.startswith("TEST_SIGNATURE:")
        )
        date, digest, authorization = line.removeprefix("TEST_SIGNATURE:").split("|")
        self.assertEqual(digest, base64.b64encode(hashlib.sha256(b"").digest()).decode())
        path = (
            f"/access/teamsExtension/tenants/{TENANT}/assignments/{ACCOUNT}?api-version=2025-06-30"
        )
        signed = f"GET\n{path}\n{date};example.communication.azure.com;{digest}".encode()
        expected = base64.b64encode(hmac.digest(b"demo-key", signed, "sha256")).decode()
        self.assertEqual(
            authorization,
            "HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256&Signature=" + expected,
        )

    def test_cross_tenant_and_wrong_context_fail_before_consent_request(self) -> None:
        for values in (
            {"TEAMS_TENANT": OTHER},
            {"AZURE_CONTEXT": OTHER},
            {"TEAMS_CONTEXT": OTHER},
            {"ACCOUNT_APP": OTHER},
            {"HOST": "evil.example.test"},
        ):
            with self.subTest(values=values):
                result = self.run_consent(APPLY="-Apply", **values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("OPERATIONS:\n", result.stdout)
                if "TEAMS_TENANT" in values:
                    self.assertIn("AZURE_CALLS:0", result.stdout)

    def test_cross_tenant_experiment_preserves_confirmation_and_target_checks(self) -> None:
        experiment = {
            "TEAMS_TENANT": OTHER,
            "TEAMS_CONTEXT": OTHER,
            "OPT_IN": "-AllowUnverifiedCrossTenant",
        }
        result = self.run_consent(TEAMS_TENANT=OTHER, TEAMS_CONTEXT=OTHER)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:GET\n", result.stdout)
        result = self.run_consent(**experiment, APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:GET,GET,PUT,GET", result.stdout)
        for extra in (
            {"AUDIENCE": "AzureADMyOrg"},
            {"CONFIRM": "no"},
            {"ACCOUNT_APP": OTHER},
            {"ASSIGNMENT": "conflict"},
            {"TEAMS_CONTEXT": TENANT},
        ):
            with self.subTest(extra=extra):
                result = self.run_consent(**(experiment | extra), APPLY="-Apply")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("PUT", result.stdout)

    def test_failures_and_conflicts_do_not_create(self) -> None:
        for values in (
            {"GET_STATUS": "403"},
            {"ASSIGNMENT": "invalid"},
            {"ASSIGNMENT": "conflict"},
            {"ASSIGNMENT": "matching", "PRINCIPAL": "user"},
        ):
            with self.subTest(values=values):
                result = self.run_consent(APPLY="-Apply", **values)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertNotIn("PUT", result.stdout)
        result = self.run_consent(APPLY="-Apply", PUT_STATUS="200")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("inspect the assignment manually", result.stdout)
        result = self.run_consent(APPLY="-Apply", POST_FAILURE="yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("inspect it manually", result.stdout)


if __name__ == "__main__":
    unittest.main()
