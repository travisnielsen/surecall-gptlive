from __future__ import annotations

from azure.communication.callautomation import (
    AudioFormat,
    CommunicationIdentifier,
    MediaStreamingAudioChannelType,
    MediaStreamingContentType,
    MediaStreamingOptions,
    RecordingChannel,
    RecordingContent,
    RecordingFormat,
    RecordingState,
    StreamingTransportType,
)
from azure.communication.callautomation.aio import CallAutomationClient
from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import AzureError


class AcsCallControl:
    def __init__(self, endpoint: str, credential: AsyncTokenCredential) -> None:
        self._client = CallAutomationClient(endpoint=endpoint, credential=credential)

    async def answer(self, incoming_context: str, callback_url: str, media_url: str) -> str:
        media = MediaStreamingOptions(
            transport_url=media_url,
            transport_type=StreamingTransportType.WEBSOCKET,
            content_type=MediaStreamingContentType.AUDIO,
            audio_channel_type=MediaStreamingAudioChannelType.MIXED,
            start_media_streaming=True,
            enable_bidirectional=True,
            audio_format=AudioFormat.PCM24_K_MONO,
        )
        result = await self._client.answer_call(
            incoming_call_context=incoming_context,
            callback_url=callback_url,
            media_streaming=media,
        )
        if not result.call_connection_id:
            raise RuntimeError("ACS answer response has no connection ID")
        return result.call_connection_id

    async def hang_up(self, connection_id: str) -> None:
        await self._client.get_call_connection(connection_id).hang_up(is_for_everyone=True)

    async def start_recording(self, connection_id: str, callback_url: str) -> tuple[str, bool]:
        """Record audio with one channel per participant; return the ID and whether active."""
        # Teams Phone Extensibility calls can only be recorded by call connection ID.
        result = await self._client.start_recording(
            call_connection_id=connection_id,
            recording_state_callback_url=callback_url,
            recording_content_type=RecordingContent.AUDIO,
            recording_channel_type=RecordingChannel.UNMIXED,
            recording_format_type=RecordingFormat.WAV,
        )
        if not result.recording_id:
            raise AzureError("ACS recording response has no recording ID")
        return result.recording_id, result.recording_state == RecordingState.ACTIVE

    async def submit_transfer(
        self, connection_id: str, target: CommunicationIdentifier, operation_context: str
    ) -> None:
        if (
            not connection_id.strip()
            or len(connection_id) > 512
            or not operation_context.strip()
            or len(operation_context) > 256
        ):
            raise ValueError("Invalid call connection or transfer operation context")
        await self._client.get_call_connection(connection_id).transfer_call_to_participant(
            target, operation_context=operation_context
        )

    async def close(self) -> None:
        await self._client.close()
