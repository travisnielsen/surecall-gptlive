"""Exercise the deployed policy agent with a synthetic connectivity request."""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict

from azure.ai.projects import AIProjectClient
from azure.identity import AzureCliCredential
from openai.types.responses import Response

_MARKER = re.compile(r"^\[(commentary|thinking)\](.*)$")
_EMBEDDED_MARKER = re.compile(r"\[(?:commentary|thinking)\]")


def validate_message(text: str) -> None:
    sections: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("["):
            match = _MARKER.match(line)
            if match is None:
                raise ValueError("Invalid section marker")
            sections.append((match.group(1), [match.group(2)]))
        elif not sections:
            raise ValueError("Message must start with a section marker")
        else:
            sections[-1][1].append(line)
        if (not line.startswith("[") and _EMBEDDED_MARKER.search(line)) or "```" in line:
            raise ValueError("Marker or code fence in section text")
        if line.startswith("[") and _EMBEDDED_MARKER.search(line, len(sections[-1][0]) + 2):
            raise ValueError("Marker in section text")

    if not sections or len(sections) > 16:
        raise ValueError("Message must contain one to sixteen sections")
    totals: dict[str, int] = defaultdict(int)
    for kind, lines in sections:
        content = "\n".join(lines)
        if not content.strip():
            raise ValueError("Every section must contain text")
        size = len(content.encode("utf-8"))
        if size > 500:
            raise ValueError("Section exceeds 500 UTF-8 bytes")
        totals[kind] += size
        if totals[kind] > 500:
            raise ValueError("Combined section text exceeds 500 UTF-8 bytes")


def validate_response(response: Response, max_output_tokens: int) -> None:
    if response.status != "completed" or response.max_output_tokens != max_output_tokens:
        raise ValueError("Response did not complete with the requested output-token limit")
    confirmed = False
    messages = 0
    for item in response.output:
        if item.type == "mcp_call" and item.name == "check_connectivity":
            if item.status != "completed" or not item.output:
                raise ValueError("Connectivity tool did not complete")
            try:
                result, _ = json.JSONDecoder().raw_decode(item.output.lstrip())
            except json.JSONDecodeError as error:
                raise ValueError("Connectivity result is not JSON") from error
            if not isinstance(result, dict) or result.get("outcome") != "confirmed":
                raise ValueError("Connectivity result was not confirmed")
            confirmed = True
        elif item.type == "message":
            messages += 1
            if any(part.type != "output_text" for part in item.content):
                raise ValueError("Assistant message contains non-text output")
            validate_message(
                "".join(part.text for part in item.content if part.type == "output_text")
            )
    if not confirmed:
        raise ValueError("The agent did not confirm a connectivity tool call")
    if not messages:
        raise ValueError("The agent did not return an assistant message")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True, help="Foundry project endpoint")
    parser.add_argument("--agent", default="surecall-policy", help="Deployed prompt-agent name")
    parser.add_argument("--version", required=True, help="Deployed prompt-agent version to test")
    parser.add_argument("--max-output-tokens", type=int, default=40000)
    args = parser.parse_args()
    if args.max_output_tokens <= 0:
        parser.error("--max-output-tokens must be positive")

    with AIProjectClient(endpoint=args.endpoint, credential=AzureCliCredential()) as project:
        with project.get_openai_client() as client:
            response = client.responses.create(
                input="Test the backend connection.",
                max_output_tokens=args.max_output_tokens,
                store=False,
                extra_body={
                    "agent_reference": {
                        "type": "agent_reference",
                        "name": args.agent,
                        "version": args.version,
                    }
                },
            )
    try:
        validate_response(response, args.max_output_tokens)
    except ValueError as error:
        raise SystemExit(f"Policy contract check failed: {error}") from error
    print("Connectivity and tagged response contract passed.")


if __name__ == "__main__":
    main()
