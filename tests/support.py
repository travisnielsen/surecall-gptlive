from types import TracebackType

from azure.core.credentials import AccessToken

from gateway.call_observer import ObservationInput

TEXT_UPDATES_QUESTION = "Would you like a text when there's news about the repair?"


class SyntheticCredential:
    async def __aenter__(self):
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await self.close()

    async def get_token(self, *scopes, **kwargs):
        return AccessToken("synthetic-token", 2000000000)

    async def close(self):
        pass


def response_with_content(content, status="completed"):
    return {
        "id": "resp_synthetic",
        "object": "response",
        "created_at": 1,
        "status": status,
        "model": "synthetic-model",
        "output": [
            {
                "id": "msg_synthetic",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": content,
            }
        ],
        "parallel_tool_calls": False,
        "tool_choice": "none",
        "tools": [],
    }


def source(candidate):
    return ObservationInput(
        call_id="call-1",
        turn_id=candidate.turn_id,
        transcript_event_ids=candidate.event_ids,
        generation=1,
        workflow_revision=2,
        issue_revision=3,
        utterance=candidate.text,
    )
