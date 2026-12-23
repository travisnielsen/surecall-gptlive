"""Read-only validation of local Teams Phone settings and, optionally, Azure context."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from uuid import UUID

KEYS = {
    "TENANT_A",
    "TENANT_B",
    "SUB_ID",
    "SUBSCRIPTION_ID",
    "RG",
    "ACS_NAME",
    "ACS_IMMUTABLE_ID",
    "BOT_APP_ID",
}


class PreflightError(Exception):
    pass


def read_settings(path: Path) -> dict[str, str]:
    settings: dict[str, str] = {}
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*", line)
        if not match:
            raise PreflightError(f"Invalid setting at line {number}; expected KEY=VALUE.")
        key, value = match.groups()
        if key in seen:
            raise PreflightError(f"Duplicate setting at line {number}: {key}.")
        seen.add(key)
        if key not in KEYS:
            continue
        if value.startswith(("'", '"')):
            if len(value) < 2 or not value.endswith(value[0]):
                raise PreflightError(f"Unmatched quote for {key} at line {number}.")
            value = value[1:-1]
        settings[key] = value
    return settings


def guid(value: str, name: str) -> str:
    try:
        result = UUID(value)
    except ValueError as exc:
        raise PreflightError(f"{name} must be a GUID.") from exc
    if result.int == 0:
        raise PreflightError(f"{name} must not be an empty GUID.")
    return str(result)


def validate_settings(settings: dict[str, str]) -> dict[str, str]:
    result = dict(settings)
    for key in ("TENANT_A", "TENANT_B"):
        if not settings.get(key):
            raise PreflightError(f"Missing {key}.")
        result[key] = guid(settings[key], key)
    subscriptions = [
        guid(settings[key], key) for key in ("SUB_ID", "SUBSCRIPTION_ID") if settings.get(key)
    ]
    if not subscriptions:
        raise PreflightError("Missing SUBSCRIPTION_ID or SUB_ID.")
    if len(set(subscriptions)) != 1:
        raise PreflightError("SUBSCRIPTION_ID and SUB_ID disagree.")
    result["SUBSCRIPTION_ID"] = subscriptions[0]
    for key in ("ACS_IMMUTABLE_ID", "BOT_APP_ID"):
        if settings.get(key):
            result[key] = guid(settings[key], key)
    return result


def az_json(*arguments: str) -> dict[str, object]:
    try:
        proc = subprocess.run(
            ["az", *arguments, "--output", "json", "--only-show-errors"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError("Azure CLI could not complete the read-only request.") from exc
    if proc.returncode:
        operation = " ".join(arguments[:2])
        raise PreflightError(
            f"Azure CLI {operation} failed (exit {proc.returncode}); verify access and sign-in."
        )
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise PreflightError("Azure CLI returned invalid JSON.") from exc
    if not isinstance(result, dict):
        raise PreflightError("Azure CLI returned an unexpected response.")
    return result


def check_azure(settings: dict[str, str]) -> None:
    for key in ("RG", "ACS_NAME"):
        if not settings.get(key):
            raise PreflightError(f"{key} is required for the Azure check.")
    account = az_json("account", "show")
    if str(account.get("tenantId", "")).lower() != settings["TENANT_A"]:
        raise PreflightError("Signed-in Azure tenant does not match TENANT_A.")
    if str(account.get("id", "")).lower() != settings["SUBSCRIPTION_ID"]:
        raise PreflightError("Selected Azure subscription does not match the configuration.")
    resource = az_json(
        "resource",
        "show",
        "--subscription",
        settings["SUBSCRIPTION_ID"],
        "--resource-group",
        settings["RG"],
        "--name",
        settings["ACS_NAME"],
        "--resource-type",
        "Microsoft.Communication/communicationServices",
        "--api-version",
        "2023-03-31",
    )
    properties = resource.get("properties")
    if not isinstance(properties, dict):
        raise PreflightError("ACS resource did not return properties.")
    immutable_id = properties.get("immutableResourceId")
    host = properties.get("hostName")
    if not isinstance(immutable_id, str) or not isinstance(host, str) or not host:
        raise PreflightError("ACS resource did not return an immutable ID and endpoint host.")
    actual_id = guid(immutable_id, "ACS immutable resource ID")
    if settings.get("ACS_IMMUTABLE_ID") and settings["ACS_IMMUTABLE_ID"] != actual_id:
        raise PreflightError("Configured ACS_IMMUTABLE_ID does not match the Azure resource.")
    print("Azure context and ACS resource: verified (read-only).")
    print(f"ACS immutable resource ID: {actual_id}")
    print(f"ACS endpoint host: {host}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", required=True, type=Path, help="Local peer-style KEY=VALUE file")
    parser.add_argument("--azure-check", action="store_true", help="Read Azure context and ACS")
    args = parser.parse_args()
    try:
        settings = validate_settings(read_settings(args.env))
        print("Local configuration: valid.")
        if settings["TENANT_A"] != settings["TENANT_B"]:
            print("Cross-tenant target: compatibility unverified; affected writes remain blocked.")
        else:
            print("Same-tenant target: live setup still requires separate approval.")
        if args.azure_check:
            check_azure(settings)
    except (OSError, UnicodeError, PreflightError) as exc:
        print(f"Preflight failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
