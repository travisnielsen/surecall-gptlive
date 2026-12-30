import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy.sh"
DIGEST = "sha256:" + "a" * 64
GATEWAY_DIGEST = "sha256:" + "b" * 64
DEPLOYED_BACKEND_DIGEST = "sha256:" + "c" * 64
DEPLOYED_GATEWAY_DIGEST = "sha256:" + "d" * 64


class DeployScriptTests(unittest.TestCase):
    def run_deploy(
        self,
        answers: str,
        *,
        digest: str = DIGEST,
        gateway_digest: str = GATEWAY_DIGEST,
        args: tuple[str, ...] = (),
        lookup_fails=False,
        gateway_lookup_fails=False,
        deployed_backend_digest=DEPLOYED_BACKEND_DIGEST,
        deployed_gateway_digest=DEPLOYED_GATEWAY_DIGEST,
    ):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            log = path / "calls"
            log.touch()
            terraform = path / "terraform"
            terraform.write_text(
                "#!/usr/bin/env bash\n"
                'printf "terraform %s\\n" "$*" >> "$CALLS"\n'
                'if [[ "$2" == output && "$4" == backend_registry_name ]]; then echo demoacr; fi\n'
                'if [[ "$2" == output && "$4" == backend_registry_subscription_id ]]; then '
                "echo demo-subscription; fi\n"
                'if [[ "$2" == console ]]; then\n'
                '  read -r expression\n'
                '  if [[ "$expression" == *"azurerm_container_app.backend"* ]]; then\n'
                '    echo "\\"demoacr.azurecr.io/backend@$DEPLOYED_BACKEND_DIGEST\\""\n'
                '  else\n'
                '    echo "\\"demoacr.azurecr.io/gateway@$DEPLOYED_GATEWAY_DIGEST\\""\n'
                '  fi\n'
                'fi\n'
            )
            az = path / "az"
            az.write_text(
                "#!/usr/bin/env bash\n"
                'printf "az %s\\n" "$*" >> "$CALLS"\n'
                'if [[ "$1 $2 $3" == "acr repository show-tags" && "$LOOKUP_FAILS" == 1 ]]; '
                "then echo 'Registry lookup failed' >&2; exit 1; fi\n"
                'if [[ "$*" == *"--repository gateway"* && '
                '"$GATEWAY_LOOKUP_FAILS" == 1 ]]; '
                "then echo 'Gateway lookup failed' >&2; exit 1; fi\n"
                'if [[ "$*" == *"--repository gateway"* || '
                '"$*" == *"--image gateway:"* ]]; then '
                'echo "$GATEWAY_DIGEST"; exit 0; fi\n'
                'if [[ "$1 $2 $3" == "acr repository show" || '
                '"$1 $2 $3" == "acr repository show-tags" ]]; then echo "$DIGEST"; fi\n'
            )
            terraform.chmod(0o755)
            az.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{path}{os.pathsep}{os.environ['PATH']}",
                "CALLS": str(log),
                "DIGEST": digest,
                "GATEWAY_DIGEST": gateway_digest,
                "LOOKUP_FAILS": "1" if lookup_fails else "0",
                "GATEWAY_LOOKUP_FAILS": "1" if gateway_lookup_fails else "0",
                "DEPLOYED_BACKEND_DIGEST": deployed_backend_digest,
                "DEPLOYED_GATEWAY_DIGEST": deployed_gateway_digest,
                "TMPDIR": directory,
            }
            result = subprocess.run(
                ["bash", str(SCRIPT), *args],
                input=answers,
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            calls = log.read_text().splitlines()
            remaining_plans = list(path.glob("deploy-*"))
        return result, calls, remaining_plans

    def test_build_digest_is_used_in_full_plan(self):
        result, calls, remaining_plans = self.run_deploy("APPLY\nAPPLY\n", args=("--build",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any("-target=azurerm_container_registry.backend" in c for c in calls))
        self.assertTrue(any("-target=azurerm_eventgrid_system_topic.acs" in c for c in calls))
        builds = [call for call in calls if call.startswith("az acr build ")]
        self.assertEqual(len(builds), 2)
        self.assertTrue(any("--file Dockerfile.gateway" in call for call in builds))
        self.assertTrue(any(
            f"-var=backend_image_digest={DIGEST}" in c
            and f"-var=gateway_image_digest={GATEWAY_DIGEST}" in c
            and "-var=enable_gateway=true" in c
            and "-var=enable_gateway_webhook_identity=true" in c
            for c in calls
        ))
        self.assertEqual(sum(" apply " in c for c in calls), 2)
        self.assertEqual(remaining_plans, [])

    def test_gateway_only_build_preserves_deployed_backend_image(self):
        result, calls, remaining = self.run_deploy("APPLY\nAPPLY\n", args=("--build-gateway",))
        self.assertEqual(result.returncode, 0, result.stderr)
        builds = [call for call in calls if call.startswith("az acr build ")]
        self.assertEqual(len(builds), 1)
        self.assertIn("--file Dockerfile.gateway", builds[0])
        self.assertTrue(any(
            f"-var=backend_image_digest={DEPLOYED_BACKEND_DIGEST}" in call
            and f"-var=gateway_image_digest={GATEWAY_DIGEST}" in call
            for call in calls
        ))
        self.assertFalse(any("--repository backend" in call for call in calls))
        self.assertEqual(remaining, [])

    def test_backend_only_build_preserves_deployed_gateway_image(self):
        result, calls, remaining = self.run_deploy("APPLY\nAPPLY\n", args=("--build-backend",))
        self.assertEqual(result.returncode, 0, result.stderr)
        builds = [call for call in calls if call.startswith("az acr build ")]
        self.assertEqual(len(builds), 1)
        self.assertNotIn("--file Dockerfile.gateway", builds[0])
        self.assertTrue(any(
            f"-var=backend_image_digest={DIGEST}" in call
            and f"-var=gateway_image_digest={DEPLOYED_GATEWAY_DIGEST}" in call
            for call in calls
        ))
        self.assertFalse(any("--repository gateway" in call for call in calls))
        self.assertEqual(remaining, [])

    def test_selective_build_rejects_missing_deployed_other_image(self):
        cases = (
            (("--build-gateway",), {"deployed_backend_digest": ""}, "backend"),
            (("--build-backend",), {"deployed_gateway_digest": ""}, "gateway"),
        )
        for args, kwargs, service in cases:
            with self.subTest(service=service):
                result, calls, _ = self.run_deploy("APPLY\n", args=args, **kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"deployed {service} image", result.stderr)
                self.assertFalse(any(call.startswith("az acr build ") for call in calls))
                self.assertFalse(any("-var=backend_image_digest=" in call for call in calls))

    def test_selective_flags_can_build_both_images(self):
        result, calls, _ = self.run_deploy(
            "APPLY\nAPPLY\n", args=("--build-backend", "--build-gateway")
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum(call.startswith("az acr build ") for call in calls), 2)
        self.assertFalse(any(" console " in call for call in calls))

    def test_default_uses_latest_tagged_images_without_building(self):
        result, calls, remaining_plans = self.run_deploy("APPLY\nAPPLY\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("az acr build ") for c in calls))
        self.assertTrue(
            any(
                c.startswith("az acr repository show-tags ") and "--orderby time_desc --top 1" in c
                for c in calls
            )
        )
        self.assertTrue(any(f"-var=backend_image_digest={DIGEST}" in c for c in calls))
        self.assertTrue(any("--repository gateway" in c for c in calls))
        self.assertTrue(any(
            f"-var=gateway_image_digest={GATEWAY_DIGEST}" in c
            and "-var=enable_gateway=true" in c
            and "-var=enable_gateway_webhook_identity=true" in c
            for c in calls
        ))
        self.assertEqual(remaining_plans, [])

    def test_legacy_gateway_flag_remains_compatible(self):
        result, calls, remaining_plans = self.run_deploy(
            "APPLY\nAPPLY\n", args=("--gateway",)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            any(
                f"-var=backend_image_digest={DIGEST}" in call
                and f"-var=gateway_image_digest={GATEWAY_DIGEST}" in call
                and "-var=enable_gateway=true" in call
                and "-var=enable_gateway_webhook_identity=true" in call
                for call in calls
            )
        )
        self.assertEqual(remaining_plans, [])

    def test_gateway_lookup_failure_stops_before_full_plan(self):
        result, calls, remaining = self.run_deploy(
            "APPLY\n", gateway_lookup_fails=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Could not look up the gateway image", result.stderr)
        self.assertFalse(any("-var=enable_gateway=true" in call for call in calls))
        self.assertEqual(remaining, [])

    def test_invalid_gateway_digest_stops_before_full_plan(self):
        result, calls, _ = self.run_deploy("APPLY\n", gateway_digest="invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No valid gateway image digest", result.stderr)
        self.assertFalse(any("-var=backend_image_digest=" in c for c in calls))

    def test_missing_image_stops_with_build_instruction(self):
        result, calls, remaining_plans = self.run_deploy("APPLY\n", digest="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--build", result.stderr)
        self.assertFalse(any(c.startswith("az acr build ") for c in calls))
        self.assertFalse(any("-var=backend_image_digest=" in c for c in calls))
        self.assertEqual(remaining_plans, [])

    def test_registry_lookup_failure_stops_deployment(self):
        result, calls, remaining_plans = self.run_deploy("APPLY\n", lookup_fails=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Registry lookup failed", result.stderr)
        self.assertIn("Could not look up", result.stderr)
        self.assertFalse(any("-var=backend_image_digest=" in c for c in calls))
        self.assertEqual(remaining_plans, [])

    def test_unknown_option_stops_before_deployment(self):
        result, calls, _ = self.run_deploy("", args=("--unknown",))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Usage:", result.stderr)
        self.assertEqual(calls, [])

    def test_declined_bootstrap_does_not_apply_or_build(self):
        result, calls, remaining_plans = self.run_deploy("no\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(" apply " in c or c.startswith("az ") for c in calls))
        self.assertEqual(remaining_plans, [])

    def test_invalid_digest_stops_before_full_plan(self):
        result, calls, _ = self.run_deploy("APPLY\n", digest="invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any("-var=backend_image_digest=" in c for c in calls))

    def test_declined_full_plan_does_not_apply_it(self):
        result, calls, remaining_plans = self.run_deploy("APPLY\nno\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any(f"-var=backend_image_digest={DIGEST}" in c for c in calls))
        self.assertEqual(sum(" apply " in c for c in calls), 1)
        self.assertEqual(remaining_plans, [])


if __name__ == "__main__":
    unittest.main()
