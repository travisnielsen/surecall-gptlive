"""Download a call's ACS recording with the Azure CLI sign-in, within 24 hours of the call.

Run from the repository root: uv run python <this file> [call ID]
The gateway logs the download address, so it needs GATEWAY_EXPORT_LOGS=true.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
from pathlib import Path

from azure.communication.callautomation.aio import CallAutomationClient
from azure.identity.aio import AzureCliCredential
from call_timeline import _ENV_FILE, _REPO, app_id_from_environment, query

_STARTED = re.compile(r"Recording started: call=([0-9a-f]{16}) recording=(\S+)")
_READY = re.compile(
    r"Recording file ready: recording=(\S+) index=(\d+) duration_ms=(\S+) "
    r"content=(\S+) metadata=(\S+)"
)


def select_files(messages: list[str], call: str | None) -> tuple[str, dict[int, tuple[str, str]]]:
    """Return (recording ID, {chunk index: (content URL, metadata URL)}); newest first in."""
    wanted = None
    if call:
        started = (match for message in messages if (match := _STARTED.search(message)))
        wanted = next((match[2] for match in started if match[1] == call), None)
        if wanted is None:
            raise SystemExit(f"No recording was started for call {call}. Try a longer --since.")
    files: dict[int, tuple[str, str]] = {}
    for message in messages:
        match = _READY.search(message)
        if match and (wanted is None or match[1] == wanted):
            wanted = match[1]
            files.setdefault(int(match[2]), (match[4], match[5]))
    if wanted is None or not files:
        raise SystemExit(
            "No finished recording found. It is announced a few minutes after the call ends."
        )
    return wanted, files


def _endpoint() -> str:
    value = os.environ.get("ACS_ENDPOINT", "")
    if not value and _ENV_FILE.is_file():
        for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("ACS_ENDPOINT="):
                value = line.split("=", 1)[1]
    if not value:
        raise SystemExit("Set ACS_ENDPOINT or add it to src/gateway/.env")
    return value


async def download(files: dict[int, tuple[str, str]], folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    async with AzureCliCredential() as credential:
        async with CallAutomationClient(endpoint=_endpoint(), credential=credential) as client:
            for index, (content, metadata) in sorted(files.items()):
                for url, name in (
                    (content, f"recording-{index}.wav"),
                    (metadata, f"metadata-{index}.json"),
                ):
                    stream = await client.download_recording(url)
                    with (folder / name).open("wb") as output:
                        # The SDK returns the HTTP response despite its AsyncIterable hint.
                        async for chunk in stream.iter_bytes():
                            output.write(chunk)
                    print(folder / name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("call", nargs="?", help="16-hex gateway call ID; default: newest recording")
    parser.add_argument("--since", default="24h", help="lookback, e.g. 3h")
    parser.add_argument("--app", help="Application Insights application ID")
    parser.add_argument("--out", type=Path, help="default: .private/call-data/recordings/<ID>")
    args = parser.parse_args()
    app_id = args.app or app_id_from_environment()
    if not app_id:
        raise SystemExit("Pass --app or set APPLICATIONINSIGHTS_CONNECTION_STRING")
    rows = query(
        app_id,
        args.since,
        'traces | where message startswith "Recording " '
        "| project timestamp, message | order by timestamp desc",
    )
    recording, files = select_files([row["message"] for row in rows], args.call)
    # Recording IDs are long base64 strings; keep the folder name short and path safe.
    name = re.sub(r"[^A-Za-z0-9]", "", recording)[-24:]
    asyncio.run(download(files, args.out or _REPO / ".private" / "call-data" / "recordings" / name))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
