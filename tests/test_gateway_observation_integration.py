import asyncio
import json
import unittest

import httpx2
from azure.ai.projects.aio import AIProjectClient

from surecall_gateway.calls import Call
from surecall_gateway.media import LiveMediaRelay
from surecall_gateway.observation_state import CallObservation, ObservationDisposition
from surecall_gateway.semantic import ObservationResult, SemanticInterpreter, SemanticObservation
from surecall_gateway.workflow import CallWorkflow, WorkflowPhase
from tests.test_foundry_agent_contract import SyntheticCredential
from tests.test_gateway_media import FakeConnector, FakeLive, FakeWebSocket
from tests.test_gateway_semantic import observation, text_result


class ObservationIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_observer_delivers_multifact_turn_into_isolated_state(self):
        class Interpreter:
            async def interpret(self, value):
                fields = observation(
                    street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                    street_name=[{"state": "provided", "value": "Wacker", "evidence": "Wacker"}],
                    city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    issue_description="broken light",
                )
                return ObservationResult(value, SemanticObservation.model_validate(fields))

        call = Call("handle", "event", b"context", 0, connection_id="connection")
        observer = CallObservation(call.diagnostic_id, 1, Interpreter(), settle_seconds=0.01)
        state = observer.state
        workflow = CallWorkflow(call, state)
        task = asyncio.create_task(observer.run())
        try:
            await asyncio.sleep(0)
            with self.assertRaises(RuntimeError):
                await observer.run()
            with self.assertRaises(RuntimeError):
                await observer.close()
            change = state.change_number
            observer.feed(
                {"delta": "100 Wacker in Chicago, broken light", "start_ms": 0, "end_ms": 10}
            )
            while not state.turns:
                change = await asyncio.wait_for(state.wait_for_change(change), 1)
            self.assertEqual(len(state.turns), 1)
            fact = state.turns[0].observation
            self.assertEqual(fact.street_number[0].value, "100")
            self.assertEqual(fact.street_name[0].value, "Wacker")
            self.assertEqual(fact.city[0].value, "Chicago")
            self.assertEqual(fact.issue_description, "broken light")
            await workflow.select_intent(workflow.snapshot.revision, state.turns[0].turn_id)
            self.assertEqual(workflow.snapshot.phase, WorkflowPhase.INTAKE)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await observer.close()
            self.assertEqual(state.disposition, ObservationDisposition.CLOSED)
            self.assertFalse(state.turns)
            with self.assertRaises(RuntimeError):
                observer.feed({"delta": "late", "start_ms": 0, "end_ms": 1})
            with self.assertRaises(RuntimeError):
                await observer.run()

    async def test_transcript_reaches_semantic_fence_without_blocking_audio(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(request):
            started.set()
            await release.wait()
            return text_result(observation(safety="danger", safety_evidence="Smoke"))

        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http,
            AIProjectClient(
                endpoint="https://example.services.ai.azure.com/api/projects/demo",
                credential=SyntheticCredential(),
            ) as project,
            project.get_openai_client(http_client=http, max_retries=0) as client,
        ):
            model = SemanticInterpreter(client, agent_name="policy", agent_version="6")
            websocket = FakeWebSocket()
            live = FakeLive()
            call = Call("handle", "event", b"context", 0)
            await websocket.incoming.put(
                json.dumps(
                    {
                        "kind": "AudioMetadata",
                        "audioMetadata": {
                            "encoding": "PCM",
                            "sampleRate": 24000,
                            "channels": 1,
                            "length": 960,
                        },
                    }
                )
            )
            observer = CallObservation(call.diagnostic_id, 1, model)
            state = observer.state
            senders = []

            def create_observer(_, guarded_send, _playback):
                senders.append(guarded_send)
                return observer

            relay = LiveMediaRelay(
                FakeConnector(live),
                workflow_observer_factory=create_observer,
            )
            await live.incoming.put(
                {"type": "session.started", "session": {"delegation": {"type": "client"}}}
            )
            task = asyncio.create_task(relay(websocket, call))
            try:
                await asyncio.wait_for(live.outgoing.get(), 1)
                await live.incoming.put(
                    {
                        "type": "session.input_transcript.delta",
                        "delta": "Smoke in the elevator.",
                        "start_ms": 10,
                        "end_ms": 100,
                        "boundary_trusted": True,
                    }
                )
                await asyncio.wait_for(started.wait(), 1)
                event = await asyncio.wait_for(live.outgoing.get(), 1)
                self.assertEqual(event["type"], "session.input_audio.append")
                self.assertEqual(len(senders), 1)
                self.assertFalse(await senders[0]({"type": "suppressed"}, lambda: False))
                self.assertEqual(state.disposition, ObservationDisposition.OBSERVING)
                change = state.change_number
                release.set()
                while state.disposition != ObservationDisposition.ESCALATE:
                    change = await asyncio.wait_for(state.wait_for_change(change), 1)
                self.assertEqual(state.disposition, ObservationDisposition.ESCALATE)
            finally:
                call.closed.set()
                await asyncio.wait_for(task, 1)
                self.assertEqual(state.disposition, ObservationDisposition.CLOSED)
