#!/usr/bin/env python3
"""Check development and deployment tools and install project dependencies."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = REPOSITORY_ROOT / "src" / "web"
ENV_DIRECTORIES = (REPOSITORY_ROOT / "src" / "backend", REPOSITORY_ROOT / "src" / "gateway")
POWERSHELL_MODULES = {
    "MicrosoftTeams": "7.5.0",
    "Microsoft.Graph.Authentication": None,
    "Microsoft.Graph.Users": None,
    "Microsoft.Graph.Users.Actions": None,
    "Microsoft.Graph.Identity.DirectoryManagement": None,
}

DEVELOPMENT = "Development (required)"
DEPLOYMENT = "Deployment"
LOCAL_CALLS = "Local calls"


@dataclass(frozen=True)
class Tool:
    group: str
    commands: tuple[str, ...]
    install: str
    minimum: tuple[int, ...] | None = None


TOOLS = (
    Tool(DEVELOPMENT, ("uv",), "https://docs.astral.sh/uv/getting-started/installation/"),
    Tool(DEVELOPMENT, ("git",), "https://git-scm.com/downloads"),
    Tool(DEVELOPMENT, ("node",), "https://nodejs.org/en/download", (26,)),
    Tool(DEVELOPMENT, ("npm",), "installed with Node.js"),
    Tool(DEPLOYMENT, ("az",), "https://learn.microsoft.com/cli/azure/install-azure-cli"),
    Tool(DEPLOYMENT, ("terraform",), "https://developer.hashicorp.com/terraform/install", (1, 11)),
    Tool(DEPLOYMENT, ("pwsh",), "https://learn.microsoft.com/powershell/scripting/install", (7,)),
    Tool(
        LOCAL_CALLS,
        ("devtunnel",),
        "https://learn.microsoft.com/azure/developer/dev-tunnels/get-started",
    ),
    # Either one can host Azurite.
    Tool(LOCAL_CALLS, ("docker", "wslc.exe"), "https://docs.docker.com/get-started/get-docker/"),
)


def _version(executable: str) -> tuple[int, ...] | None:
    result = subprocess.run([executable, "--version"], capture_output=True, text=True, check=False)
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout)
    return tuple(int(part) for part in match.groups()) if match else None


def _check_tools() -> dict[str, list[str]]:
    """Print the status of every tool and return the problems by group."""

    problems: dict[str, list[str]] = {}
    group = None
    for tool in TOOLS:
        if tool.group != group:
            group = tool.group
            print(f"\n{group}")
        label = " or ".join(tool.commands)
        found = next((name for name in tool.commands if shutil.which(name)), None)
        problem = None
        if found is None:
            problem = f"{label} is missing: {tool.install}"
        elif tool.minimum:
            version = _version(shutil.which(found) or found)
            if version is None or version < tool.minimum:
                wanted = ".".join(map(str, tool.minimum))
                problem = f"{label} {wanted}+ is required: {tool.install}"
        print(f"  [{'!!' if problem else 'ok'}] {problem or found}")
        if problem:
            problems.setdefault(tool.group, []).append(problem)
    return problems


def _run(command: list[str], *, cwd: Path = REPOSITORY_ROOT) -> None:
    print(f"\n> {' '.join(command)}", flush=True)
    executable = shutil.which(command[0]) or command[0]
    subprocess.run([executable, *command[1:]], cwd=cwd, check=True)


def _create_env_files() -> None:
    """Copy each .env.example to .env without overwriting existing settings."""

    print()
    for directory in ENV_DIRECTORIES:
        target = directory / ".env"
        relative = target.relative_to(REPOSITORY_ROOT)
        if target.exists():
            print(f"Kept existing {relative}")
            continue
        target.touch(mode=0o600)
        target.write_bytes((directory / ".env.example").read_bytes())
        print(f"Created {relative}; replace its placeholder values")


def _install_powershell_modules() -> None:
    """Install the Teams Phone setup modules for the current user if missing."""

    statements = ["$ErrorActionPreference = 'Stop'"]
    for name, minimum in POWERSHELL_MODULES.items():
        version_filter = f" | Where-Object Version -ge '{minimum}'" if minimum else ""
        version_option = f" -MinimumVersion {minimum}" if minimum else ""
        statements.append(
            f"if (-not (Get-Module -ListAvailable {name}{version_filter})) "
            f"{{ Write-Host 'Installing {name}'; "
            f"Install-Module {name}{version_option} -Scope CurrentUser -Force }}"
        )
    _run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", "; ".join(statements)])


def _install_az_extension() -> None:
    """The call-analysis skill queries Application Insights through this extension."""

    _run(["az", "extension", "add", "--name", "application-insights", "--upgrade", "--yes"])


def _validate() -> None:
    _run(["uv", "run", "--locked", "ruff", "check", "."])
    _run(["uv", "run", "--locked", "basedpyright"])
    _run(["uv", "run", "--locked", "python", "-m", "unittest", "discover", "-s", "tests"])
    _run(["node", "--test"], cwd=WEB_ROOT)


def setup(*, check_only: bool, validate: bool, skip_deployment: bool) -> int:
    problems = _check_tools()
    if check_only:
        return 1 if problems else 0
    if DEVELOPMENT in problems:
        print("\nInstall the required development tools, then run this script again.")
        return 1

    # uv reads .python-version and downloads Python 3.15 if it is not installed.
    _run(["uv", "sync", "--locked"])
    _run(["npm", "ci", "--no-audit", "--no-fund"], cwd=WEB_ROOT)
    _run(["npm", "run", "build"], cwd=WEB_ROOT)
    _create_env_files()

    if not skip_deployment:
        if shutil.which("pwsh"):
            _install_powershell_modules()
        if shutil.which("az"):
            _install_az_extension()
    if validate:
        _validate()

    print("\nProject dependencies are installed.")
    if problems:
        print("Still needed before you can use these features:")
        for group, items in problems.items():
            for item in items:
                print(f"  - {group}: {item}")
    print("Next steps: docs/development.md")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up this repository for development.")
    parser.add_argument(
        "--check-only", action="store_true", help="Check tools without installing anything."
    )
    parser.add_argument(
        "--validate", action="store_true", help="Run lint, type checks and tests after setup."
    )
    parser.add_argument(
        "--skip-deployment",
        action="store_true",
        help="Do not install PowerShell modules or the Azure CLI extension.",
    )
    args = parser.parse_args()
    try:
        return setup(
            check_only=args.check_only,
            validate=args.validate,
            skip_deployment=args.skip_deployment,
        )
    except subprocess.CalledProcessError as exc:
        print(f"\nSetup failed with exit code {exc.returncode}.", file=sys.stderr)
        return exc.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())
