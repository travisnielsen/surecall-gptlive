"""Validate the demo policy-agent definition locally; Terraform owns deployment."""

import argparse
import json
from pathlib import Path
from urllib.parse import urlparse

from azure.ai.projects.models import (
    MCPTool,
    PromptAgentDefinition,
    PromptAgentDefinitionTextOptions,
    TextResponseFormatText,
)

TOOLS = json.loads(
    (Path(__file__).resolve().parents[1] / "voice/backend-tools.json").read_text(encoding="utf-8")
)


def build_definition(model: str, server_url: str, connection: str) -> PromptAgentDefinition:
    parsed = urlparse(server_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path != "/mcp":
        raise ValueError("MCP endpoint must be an HTTPS URL ending in /mcp")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("MCP endpoint must not contain credentials, query, or fragment")
    if not model.strip() or not connection.strip():
        raise ValueError("model and connection must not be blank")
    instructions_path = Path(__file__).resolve().parents[1] / "voice/backend-instructions.md"
    instructions = instructions_path.read_text(encoding="utf-8")
    return PromptAgentDefinition(
        model=model,
        instructions=instructions,
        text=PromptAgentDefinitionTextOptions(format=TextResponseFormatText()),
        tools=[
            MCPTool(
                server_label="surecall",
                server_url=server_url,
                project_connection_id=connection,
                allowed_tools=TOOLS,
                require_approval="never",
            )
        ],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--connection", required=True)
    args = parser.parse_args()
    build_definition(args.model, args.mcp_url, args.connection)
    print("Configuration validated locally; Terraform manages the deployed agent.")


if __name__ == "__main__":
    main()
