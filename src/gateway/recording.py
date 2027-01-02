"""Optional ACS call recording, held in ACS temporary storage for 24 hours."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from azure.core.exceptions import AzureError

from .calls import Call

RECORDING_FILE_EVENT = "Microsoft.Communication.RecordingFileStatusUpdated"
RECORDING_STATE_EVENT = "Microsoft.Communication.RecordingStateChanged"

logger = logging.getLogger("gateway")


class RecordingControl(Protocol):
    async def start_recording(
        self, connection_id: str, callback_url: str
    ) -> tuple[str, bool]: ...


async def start_call_recording(
    acs: RecordingControl, call: Call, *, callback_base: str, timeout: float = 8.0
) -> None:
    """Start recording and wait for ACS to report it active. A failure never ends the call."""
    if not call.connection_id:
        return
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        async with asyncio.timeout(timeout):
            # Media can connect first, and ACS records only an established call.
            await call.connected.wait()
            recording_id, active = await acs.start_recording(
                call.connection_id, f"{callback_base}/callbacks/{call.handle}"
            )
            logger.info(
                "Recording started: call=%s recording=%s", call.diagnostic_id, recording_id
            )
            if not active:
                await call.recording_active.wait()
    except TimeoutError:
        logger.warning(
            "Recording not confirmed active; greeting without it: call=%s connected=%s",
            call.diagnostic_id, call.connected.is_set(),
        )
    except AzureError as error:
        detail = getattr(error, "error", None)
        logger.warning(
            "Recording failed: call=%s error_type=%s status=%s code=%s message=%s",
            call.diagnostic_id, type(error).__name__, getattr(error, "status_code", None),
            getattr(detail, "code", None), " ".join(str(error.message).split())[:300],
        )
    else:
        logger.info(
            "Recording active: call=%s wait_ms=%.0f",
            call.diagnostic_id, (loop.time() - started) * 1000,
        )


def _log_value(value: object) -> str:
    """Return a provider string that is safe to put in one log line."""
    if isinstance(value, str) and 0 < len(value) <= 2048 and value.isprintable():
        if " " not in value:
            return value
    return "unknown"


def record_state(call: Call, data: dict[str, Any]) -> None:
    """Release the greeting when ACS reports that the recording is active."""
    state = data.get("state")
    logger.info(
        "Recording state: call=%s state=%s start_time=%s",
        call.diagnostic_id, _log_value(state), _log_value(data.get("startDateTime")),
    )
    if state == "active":
        call.recording_active.set()


def log_recording_files(event: dict[str, Any]) -> None:
    """Log where to download a finished recording; ACS deletes it after 24 hours."""
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    storage = data.get("recordingStorageInfo")
    chunks = storage.get("recordingChunks") if isinstance(storage, dict) else None
    subject = event.get("subject")
    recording_id = subject.rpartition("/recordingId/")[2] if isinstance(subject, str) else None
    duration = data.get("recordingDurationMs")
    for chunk in chunks if isinstance(chunks, list) else []:
        if not isinstance(chunk, dict):
            continue
        index = chunk.get("index")
        logger.info(
            "Recording file ready: recording=%s index=%d duration_ms=%s content=%s metadata=%s",
            _log_value(recording_id),
            index if type(index) is int else 0,
            duration if type(duration) is int else "unknown",
            _log_value(chunk.get("contentLocation")),
            _log_value(chunk.get("metadataLocation")),
        )
