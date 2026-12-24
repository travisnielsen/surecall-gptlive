import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.teams_phone_preflight import (
    PreflightError,
    check_azure,
    read_settings,
    validate_settings,
)

TENANT = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
SUB = "33333333-3333-3333-3333-333333333333"
APP = "44444444-4444-4444-4444-444444444444"
ACS = "55555555-5555-5555-5555-555555555555"
ACCOUNT = "66666666-6666-6666-6666-666666666666"


class ConfigurationTests(unittest.TestCase):
    def test_reads_peer_format_without_retaining_unrelated_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / ".env"
            path.write_text(
                f'TENANT_A="{TENANT}"\nTENANT_B={OTHER}\nSUBSCRIPTION_ID={SUB}\n'
                "SECRET=do-not-retain\n",
                encoding="utf-8",
            )
            result = validate_settings(read_settings(path))
        self.assertNotIn("SECRET", result)
        self.assertEqual(result["SUBSCRIPTION_ID"], SUB)

    def test_rejects_conflicting_subscription_aliases_and_duplicate_settings(self) -> None:
        with self.assertRaisesRegex(PreflightError, "disagree"):
            validate_settings(
                {"TENANT_A": TENANT, "TENANT_B": OTHER, "SUBSCRIPTION_ID": SUB, "SUB_ID": APP}
            )
        with self.assertRaisesRegex(PreflightError, "empty GUID"):
            validate_settings(
                {"TENANT_A": "00000000-0000-0000-0000-000000000000",
                 "TENANT_B": OTHER, "SUBSCRIPTION_ID": SUB}
            )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / ".env"
            path.write_text(f"TENANT_A={TENANT}\nTENANT_A={OTHER}\n", encoding="utf-8")
            with self.assertRaisesRegex(PreflightError, "Duplicate"):
                read_settings(path)

    @patch("tools.teams_phone_preflight.az_json")
    def test_azure_checks_tenant_subscription_and_immutable_id(
        self, az: unittest.mock.Mock
    ) -> None:
        settings = validate_settings(
            {
                "TENANT_A": TENANT,
                "TENANT_B": OTHER,
                "SUBSCRIPTION_ID": SUB,
                "RG": "demo",
                "ACS_NAME": "demo-acs",
                "ACS_IMMUTABLE_ID": ACS,
            }
        )
        az.return_value = {"tenantId": OTHER, "id": SUB}
        with self.assertRaisesRegex(PreflightError, "tenant"):
            check_azure(settings)
        az.side_effect = [
            {"tenantId": TENANT, "id": SUB},
            {"properties": {"immutableResourceId": APP, "hostName": "example.test"}},
        ]
        with self.assertRaisesRegex(PreflightError, "does not match"):
            check_azure(settings)


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell is required for Teams checks")
class TeamsAccountTests(unittest.TestCase):
    def run_check(
        self, *, tenant: str = TENANT, app: str = APP, acs: str = ACS
    ) -> subprocess.CompletedProcess[str]:
        script = Path(__file__).resolve().parents[1] / "tools/check-teams-resource-account.ps1"
        command = f"""
        function Connect-MicrosoftTeams {{
            param($TenantId, [switch]$UseDeviceAuthentication)
            if ($IsLinux -and -not $UseDeviceAuthentication) {{ throw 'Linux requires device authentication.' }}
            @{{ TenantId = '{tenant}' }}
        }}
        function Get-CsOnlineApplicationInstance {{
            param($Identity)
            @{{ ObjectId = '{ACCOUNT}'; ApplicationId = '{app}'; AcsResourceId = '{acs}';
                UserPrincipalName = 'fixture@example.test' }}
        }}
        & '{script}' -TeamsTenantId '{TENANT}' -ApplicationClientId '{APP}' `
            -AcsImmutableId '{ACS}' -ResourceAccountUpn 'fixture@example.test' |
            ConvertTo-Json -Compress
        """
        return subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def test_matching_account_returns_both_binding_formats(self) -> None:
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"28:orgid:{ACCOUNT}", result.stdout)
        self.assertIn(ACCOUNT, result.stdout)

    def test_rejects_wrong_tenant_or_conflicting_bindings(self) -> None:
        for values in ({"tenant": OTHER}, {"app": OTHER}, {"acs": OTHER}):
            with self.subTest(values=values):
                result = self.run_check(**values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("does not match", result.stderr)


if __name__ == "__main__":
    unittest.main()
