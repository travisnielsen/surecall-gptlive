import shutil
import subprocess
import unittest
from pathlib import Path

TENANT = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
SUB = "33333333-3333-3333-3333-333333333333"
APP = "44444444-4444-4444-4444-444444444444"
ACS = "55555555-5555-5555-5555-555555555555"
ACCOUNT = "66666666-6666-6666-6666-666666666666"
SP = "77777777-7777-7777-7777-777777777777"
ACS_ARM = (
    f"/subscriptions/{SUB}/resourceGroups/example/providers/"
    "Microsoft.Communication/communicationServices/example"
)
BOT_ARM = (
    f"/subscriptions/{SUB}/resourceGroups/example/providers/"
    "Microsoft.BotService/botServices/example"
)
SCRIPT = Path(__file__).resolve().parents[1] / "tools/new-teams-resource-account.ps1"

HARNESS = r"""
$ErrorActionPreference = 'Stop'
$global:operations = [System.Collections.Generic.List[string]]::new()
$global:azureCalls = 0
$global:state = '__STATE__'
$global:connectCount = 0
$global:propagationReads = 0
if ('__LOOKUP_ERROR__' -ne 'none') {
    Add-Type -TypeDefinition @'
namespace Microsoft.Teams.ConfigAPI.Cmdlets.Generated.Runtime {
    public class UndeclaredResponseException : System.Exception {
        public UndeclaredResponseException(string message) : base(message) {}
    }
}
'@
}
function az {
    $global:azureCalls++
    if ('__AZURE_FAIL__' -eq 'yes') { $global:LASTEXITCODE = 1; return }
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'account') {
        return (@{ tenantId = '__AZURE_CONTEXT__'; id = '__SUB__' } | ConvertTo-Json -Compress)
    }
    if ($args[0] -eq 'ad' -and $args[1] -eq 'app') {
        return (@{ appId = '__APP__'; audience = '__AUDIENCE__' } | ConvertTo-Json -Compress)
    }
    if ($args[0] -eq 'ad' -and $args[1] -eq 'sp') {
        return (@{ appId = '__APP__'; id = '__SP__' } | ConvertTo-Json -Compress)
    }
    $resource = $args[3]
    if ($resource -eq '__ACS_ARM__') {
        return (@{ id = $resource; immutableId = '__ACS__' } | ConvertTo-Json -Compress)
    }
    if ($resource -eq '__BOT_ARM__') {
        return (@{
            id = $resource; appId = '__BOT_APP__'; appType = 'SingleTenant';
            tenantId = '__TENANT__'; endpoint = 'https://eventgrid.azure.net'
        } | ConvertTo-Json -Compress)
    }
    if ($resource -eq '__BOT_ARM__/channels/MsTeamsChannel') {
        return (@{
            id = $resource; channel = 'MsTeamsChannel'; enabled = $true;
            calling = ('__CALLING__' -eq 'yes'); webhook = '__WEBHOOK__'
        } | ConvertTo-Json -Compress)
    }
    throw 'Unexpected mocked Azure request.'
}
function Connect-MicrosoftTeams {
    param($TenantId, [switch]$UseDeviceAuthentication)
    if ($IsLinux -and -not $UseDeviceAuthentication) { throw 'Linux requires device authentication.' }
    $global:connectCount++
    if ('__RACE__' -eq 'yes' -and $global:connectCount -gt 1) { $global:state = 'bound' }
    return @{ TenantId = '__TEAMS_CONTEXT__' }
}
function Get-CsTenant {
    $global:connectCount++
    if ('__RACE__' -eq 'yes' -and $global:connectCount -gt 1) { $global:state = 'bound' }
    return @{ TenantId = '__TEAMS_CONTEXT__' }
}
function Get-CsOnlineApplicationInstance {
    param($Identity)
    if ($global:state -eq 'absent') {
        if ('__LOOKUP_ERROR__' -ne 'none') {
            $message = if ('__LOOKUP_ERROR__' -eq 'other-message') { 'Different failure' } else { 'userId was not found' }
            $id = if ('__LOOKUP_ERROR__' -eq 'other-id') {
                'Forbidden,Microsoft.Teams.ConfigAPI.Cmdlets.Generated.Cmdlets.GetCsOnlineApplicationInstanceV2_Get'
            } else {
                'NotFound,Microsoft.Teams.ConfigAPI.Cmdlets.Generated.Cmdlets.GetCsOnlineApplicationInstanceV2_Get'
            }
            $exception = if ('__LOOKUP_ERROR__' -eq 'other-type') {
                [System.Exception]::new($message)
            } else {
                [Microsoft.Teams.ConfigAPI.Cmdlets.Generated.Runtime.UndeclaredResponseException]::new($message)
            }
            throw [System.Management.Automation.ErrorRecord]::new(
                $exception, $id, [System.Management.Automation.ErrorCategory]::InvalidOperation, $Identity
            )
        }
        return
    }
    if ($Identity -eq '__ACCOUNT__' -and '__TIMEOUT__' -eq 'yes') { return }
    if ($Identity -eq '__ACCOUNT__' -and $global:state -eq 'new' -and
        '__LOOKUP_ERROR__' -in @('admin-pending', 'admin-other-id')) {
        $global:propagationReads++
        if ($global:propagationReads -le 2) {
            $id = if ('__LOOKUP_ERROR__' -eq 'admin-other-id') { '__OTHER__' } else { $Identity }
            $exception = [Microsoft.Teams.ConfigAPI.Cmdlets.Generated.Runtime.UndeclaredResponseException]::new(
                "user $id was not found in AdminApi."
            )
            throw [System.Management.Automation.ErrorRecord]::new(
                $exception, 'NotFound,Microsoft.Teams.ConfigAPI.Cmdlets.Generated.Cmdlets.GetCsOnlineApplicationInstanceV2_Get',
                [System.Management.Automation.ErrorCategory]::InvalidOperation, $Identity
            )
        }
    }
    $acs = if ($global:state -eq 'bound') { '__ACCOUNT_ACS__' } else { '' }
    $account = [pscustomobject]@{
        ObjectId = '__ACCOUNT__'; UserPrincipalName = '__ACCOUNT_UPN__';
        ApplicationId = '__ACCOUNT_APP__'
    }
    if ('__MISSING_ACS__' -ne 'yes') {
        $account | Add-Member -NotePropertyName AcsResourceId -NotePropertyValue $acs
    }
    return $account
}
function New-CsOnlineApplicationInstance {
    param($UserPrincipalName, $ApplicationId, $DisplayName)
    $global:operations.Add('create')
    $global:state = 'new'
    return @{ ObjectId = '__ACCOUNT__' }
}
function Set-CsOnlineApplicationInstance {
    param($Identity, $ApplicationId, $AcsResourceId)
    $global:operations.Add('associate')
    $global:state = 'bound'
}
function Sync-CsOnlineApplicationInstance {
    param($ObjectId, $ApplicationId, $AcsResourceId)
    $global:operations.Add('sync')
    if ('__SYNC_FAILURE__' -eq 'yes') { throw 'Demo sync failure.' }
}
function Start-Sleep { param($Seconds) }
function Read-Host { param($Prompt) return '__CONFIRM__' }
try {
    & '__SCRIPT__' -AzureTenantId '__TENANT__' -TeamsTenantId '__TEAMS_TENANT__' `
        -SubscriptionId '__SUB__' -ApplicationClientId '__APP__' `
        -AcsResourceId '__ACS_ARM__' -BotResourceId '__BOT_ARM__' `
        -ResourceAccountUpn 'fixture@example.test' -DisplayName 'Fixture' __OPT_IN__ __RESUME__ __APPLY__
    Write-Output "OPERATIONS:$($global:operations -join ',')"
    Write-Output "AZURE_CALLS:$global:azureCalls"
    Write-Output "PROPAGATION_READS:$global:propagationReads"
} catch {
    Write-Output "ERROR:$($_.Exception.Message)"
    Write-Output "OPERATIONS:$($global:operations -join ',')"
    Write-Output "AZURE_CALLS:$global:azureCalls"
    exit 1
}
"""


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell is required for Teams checks")
class TeamsSetupTests(unittest.TestCase):
    def run_setup(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        values = {
            "STATE": "absent",
            "AZURE_CONTEXT": TENANT,
            "TENANT": TENANT,
            "TEAMS_TENANT": TENANT,
            "TEAMS_CONTEXT": TENANT,
            "SUB": SUB,
            "APP": APP,
            "BOT_APP": APP,
            "ACCOUNT_APP": APP,
            "ACCOUNT_UPN": "fixture@example.test",
            "MISSING_ACS": "no",
            "AUDIENCE": "AzureADMyOrg",
            "ACCOUNT_ACS": ACS,
            "ACS": ACS,
            "ACCOUNT": ACCOUNT,
            "OTHER": OTHER,
            "SP": SP,
            "ACS_ARM": ACS_ARM,
            "BOT_ARM": BOT_ARM,
            "SCRIPT": str(SCRIPT),
            "CONFIRM": "CREATE",
            "APPLY": "",
            "OPT_IN": "",
            "RESUME": "",
            "TIMEOUT": "no",
            "SYNC_FAILURE": "no",
            "RACE": "no",
            "AZURE_FAIL": "no",
            "LOOKUP_ERROR": "none",
            "CALLING": "yes",
            "WEBHOOK": "https://eventgrid.azure.net/",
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

    def test_default_and_matching_rerun_do_not_mutate(self) -> None:
        for values in ({}, {"STATE": "bound", "APPLY": "-Apply"}):
            with self.subTest(values=values):
                result = self.run_setup(**values)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("OPERATIONS:", result.stdout)
                self.assertNotIn("OPERATIONS:create", result.stdout)

    def test_teams_not_found_error_allows_review_and_confirmed_creation(self) -> None:
        for apply, expected in (("", "OPERATIONS:\n"), ("-Apply", "OPERATIONS:create,associate,sync")):
            with self.subTest(apply=apply):
                result = self.run_setup(LOOKUP_ERROR="not-found", APPLY=apply)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)
        result = self.run_setup(LOOKUP_ERROR="not-found", APPLY="-Apply", CONFIRM="no")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("OPERATIONS:\n", result.stdout)

    def test_other_teams_lookup_errors_do_not_allow_creation(self) -> None:
        for error in ("other-id", "other-message", "other-type"):
            with self.subTest(error=error):
                result = self.run_setup(LOOKUP_ERROR=error, APPLY="-Apply")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("OPERATIONS:\n", result.stdout)

    def test_new_account_admin_api_propagation_is_retried(self) -> None:
        result = self.run_setup(LOOKUP_ERROR="admin-pending", APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:create,associate,sync", result.stdout)
        self.assertIn("PROPAGATION_READS:3", result.stdout)

        result = self.run_setup(LOOKUP_ERROR="admin-other-id", APPLY="-Apply")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("OPERATIONS:create\n", result.stdout)

    def test_resume_existing_unbound_account_requires_confirmation(self) -> None:
        options = {"STATE": "new", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}"}
        result = self.run_setup(**options)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:\n", result.stdout)
        self.assertIn(ACCOUNT, result.stdout)

        result = self.run_setup(**options, APPLY="-Apply", CONFIRM="RESUME")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:associate,sync", result.stdout)

        result = self.run_setup(**options, APPLY="-Apply", CONFIRM="no")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("OPERATIONS:\n", result.stdout)

    def test_resume_rejects_mismatches_and_changed_state(self) -> None:
        for values in (
            {"STATE": "absent", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}"},
            {"STATE": "new", "RESUME": f"-ResumeResourceAccountObjectId {OTHER}"},
            {"STATE": "new", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}", "ACCOUNT_APP": OTHER},
            {"STATE": "new", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}", "ACCOUNT_UPN": "other@example.test"},
            {"STATE": "new", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}", "MISSING_ACS": "yes"},
            {"STATE": "new", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}", "RACE": "yes"},
            {"STATE": "bound", "RESUME": f"-ResumeResourceAccountObjectId {ACCOUNT}"},
        ):
            with self.subTest(values=values):
                result = self.run_setup(**values, APPLY="-Apply", CONFIRM="RESUME")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("OPERATIONS:\n", result.stdout)

    def test_cross_tenant_wrong_context_and_conflicts_are_rejected(self) -> None:
        for values in (
            {"TEAMS_TENANT": OTHER},
            {"AZURE_CONTEXT": OTHER},
            {"TEAMS_CONTEXT": OTHER},
            {"BOT_APP": OTHER},
            {"AZURE_FAIL": "yes"},
            {"CALLING": "no"},
            {"WEBHOOK": "https://example.test/"},
            {"STATE": "bound", "ACCOUNT_APP": OTHER},
            {"STATE": "bound", "ACCOUNT_ACS": OTHER},
            {"STATE": "new"},
        ):
            with self.subTest(values=values):
                result = self.run_setup(**values, APPLY="-Apply")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("OPERATIONS:", result.stdout)
                self.assertNotIn("OPERATIONS:create", result.stdout)

    def test_cross_tenant_rejected_before_cloud_checks(self) -> None:
        result = self.run_setup(TEAMS_TENANT=OTHER, APPLY="-Apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AZURE_CALLS:0", result.stdout)
        self.assertIn("OPERATIONS:\n", result.stdout)

    def test_cross_tenant_experiment_guards(self) -> None:
        experiment = {
            "TEAMS_TENANT": OTHER,
            "TEAMS_CONTEXT": OTHER,
            "OPT_IN": "-AllowUnverifiedCrossTenant",
            "AUDIENCE": "AzureADMultipleOrgs",
        }
        result = self.run_setup(**experiment)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:\n", result.stdout)
        result = self.run_setup(**experiment, APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:create,associate,sync", result.stdout)
        for extra in (
            {"AUDIENCE": "AzureADMyOrg"},
            {"CONFIRM": "no"},
            {"TEAMS_CONTEXT": TENANT},
            {"STATE": "bound", "ACCOUNT_APP": OTHER},
            {"STATE": "new"},
        ):
            with self.subTest(extra=extra):
                result = self.run_setup(**(experiment | extra), APPLY="-Apply")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("OPERATIONS:create", result.stdout)

    def test_explicit_confirmation_and_second_preflight_are_required(self) -> None:
        for values in ({"CONFIRM": "no"}, {"RACE": "yes"}):
            with self.subTest(values=values):
                result = self.run_setup(**values, APPLY="-Apply")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("OPERATIONS:", result.stdout)
                self.assertNotIn("OPERATIONS:create", result.stdout)

    def test_authorized_new_account_is_created_bound_and_synced(self) -> None:
        result = self.run_setup(APPLY="-Apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OPERATIONS:create,associate,sync", result.stdout)
        self.assertIn(ACCOUNT, result.stdout)

    def test_propagation_timeout_and_sync_failure_are_visible(self) -> None:
        for values, expected in (
            ({"TIMEOUT": "yes"}, "OPERATIONS:create"),
            ({"SYNC_FAILURE": "yes"}, "OPERATIONS:create,associate,sync"),
        ):
            with self.subTest(values=values):
                result = self.run_setup(**values, APPLY="-Apply")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(expected, result.stdout)
                self.assertIn("ERROR:", result.stdout)


if __name__ == "__main__":
    unittest.main()
