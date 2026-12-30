import json
import logging
import logging.handlers
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
from azure.ai.projects.aio import AIProjectClient
from azure.ai.projects.models import AgentVersionDetails, PromptAgentDefinition, Reasoning
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from gateway.call_control import CallControlState
from gateway.call_observer import CallObserver, ObservationInput
from gateway.calls import Call
from gateway.main import _configure_logging, app_from_environment
from gateway.telemetry import GatewayTelemetry
from tests.support import SyntheticCredential
from tests.test_gateway_call_observer import observation, text_result, with_caller

ENVIRONMENT = {
    "GATEWAY_PUBLIC_URL": "https://gateway.example",
    "ACS_RESOURCE_ID": "/subscriptions/test/acs",
    "ACS_TARGET_RAW_ID": "28:orgid:target",
    "EVENTGRID_TENANT_ID": "11111111-1111-1111-1111-111111111111",
    "EVENTGRID_AUDIENCE": "22222222-2222-2222-2222-222222222222",
    "EVENTGRID_CLIENT_ID": "33333333-3333-3333-3333-333333333333",
    "ACS_AUTH_AUDIENCE": "44444444-4444-4444-4444-444444444444",
    "AZURE_CLIENT_ID": "55555555-5555-5555-5555-555555555555",
    "ACS_ENDPOINT": "https://acs.example",
    "ENTRA_API_CLIENT_ID": "66666666-6666-6666-6666-666666666666",
    "MCP_ENDPOINT": "https://backend.example/mcp",
    "FOUNDRY_PROJECT_ENDPOINT": "https://example.services.ai.azure.com/api/projects/demo",
    "FOUNDRY_VOICE_AGENT_NAME": "voice",
    "FOUNDRY_VOICE_AGENT_VERSION": "1",
    "FOUNDRY_CALL_OBSERVER_AGENT_NAME": "observer",
    "FOUNDRY_CALL_OBSERVER_AGENT_VERSION": "7",
    "GATEWAY_TRANSFER_NUMBER": "+12045550100",
    "APPLICATIONINSIGHTS_CONNECTION_STRING": "synthetic",
}


class GatewayMainTests(unittest.TestCase):
    def setUp(self):
        # Composed apps use real project clients; keep startup free of inference.
        patcher = patch.object(CallObserver, "warm_up", AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_debug_logging_reaches_workflow_modules_without_http_request_noise(self):
        names = ("gateway", "gateway", "httpx", "httpx2", "azure",
                 "websockets.client")
        root = logging.getLogger()
        self.addCleanup(root.setLevel, root.level)
        for name in names:
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
        root.setLevel(logging.INFO)
        handler = logging.handlers.BufferingHandler(100)
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        with patch.dict(os.environ, {"GATEWAY_LOG_LEVEL": "DEBUG"}):
            _configure_logging()
            logging.getLogger("gateway.workflow_runtime").debug("workflow diagnostic")
            logging.getLogger("gateway").debug("media diagnostic")
            logging.getLogger("httpx2").info("HTTP request noise")
        self.assertEqual(
            [record.getMessage() for record in handler.buffer],
            ["workflow diagnostic", "media diagnostic"],
        )
        handler.buffer.clear()
        with patch.dict(os.environ, {"GATEWAY_LOG_LEVEL": "INFO"}):
            _configure_logging()
            logging.getLogger("gateway.workflow_runtime").debug("hidden diagnostic")
        self.assertEqual(handler.buffer, [])

    def test_workflow_can_use_existing_unauthenticated_loopback_backend(self):
        values = {
            **ENVIRONMENT,
            "FOUNDRY_VOICE_AGENT_NAME": "workflow-voice",
            "FOUNDRY_VOICE_AGENT_VERSION": "2",
            "MCP_AUTH_MODE": "disabled",
            "MCP_ENDPOINT": "http://127.0.0.1:8002/mcp",
        }
        with (
            patch.dict(os.environ, values, clear=True),
            patch("gateway.main.create_gateway_telemetry"),
            patch("gateway.main.LiveMediaRelay") as relay,
        ):
            app_from_environment()
            self.assertIsNotNone(relay.call_args.kwargs["workflow_observer_factory"])
            self.assertIn("/agents/workflow-voice/", relay.call_args.args[0].url)
        with patch.dict(os.environ, {**values, "CONTAINER_APP_NAME": "demo"}, clear=True):
            with self.assertRaises(ValueError):
                app_from_environment()

    def test_startup_requires_agents_and_a_valid_transfer_destination(self):
        for name in (
            "FOUNDRY_VOICE_AGENT_NAME",
            "FOUNDRY_CALL_OBSERVER_AGENT_NAME",
            "FOUNDRY_CALL_OBSERVER_AGENT_VERSION",
            "GATEWAY_TRANSFER_NUMBER",
        ):
            values = {key: value for key, value in ENVIRONMENT.items() if key != name}
            with self.subTest(missing=name), patch.dict(os.environ, values, clear=True):
                with self.assertRaises(KeyError):
                    app_from_environment()
        for invalid in (
            {"FOUNDRY_CALL_OBSERVER_AGENT_VERSION": "0"},
            {"GATEWAY_TRANSFER_NUMBER": "invalid"},
        ):
            with self.subTest(invalid=invalid), patch.dict(
                os.environ, {**ENVIRONMENT, **invalid}, clear=True
            ):
                with self.assertRaises(ValueError):
                    app_from_environment()

    def test_composes_per_call_workflow_after_startup(self):
        values = {
            **ENVIRONMENT,
            "FOUNDRY_VOICE_AGENT_NAME": "workflow-voice",
            "FOUNDRY_VOICE_AGENT_VERSION": "2",
        }
        acs = MagicMock()
        acs.close = AsyncMock()
        telemetry = MagicMock()
        with (
            patch.dict(os.environ, values, clear=True),
            patch(
                "gateway.main.ManagedIdentityCredential",
                return_value=SyntheticCredential(),
            ),
            patch("gateway.main.AcsCallControl", return_value=acs),
            patch("gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch("gateway.main.LiveMediaRelay") as relay,
            patch(
                "azure.ai.projects.aio.operations.AgentsOperations.get_version",
                AsyncMock(return_value=AgentVersionDetails(definition=PromptAgentDefinition(
                    model="synthetic", reasoning=Reasoning(effort="low"),
                ))),
            ),
        ):
            app = app_from_environment()
            factory = relay.call_args.kwargs["workflow_observer_factory"]
            connector = relay.call_args.args[0]
            self.assertIn("/agents/workflow-voice/", connector.url)
            self.assertIn("agent_version_override=2", connector.url)
            call = Call("handle", "event", b"context", 0, connection_id="provider-call")
            call.greeting_outcome = "matched"
            call.trusted_caller_phone = "+12045550100"
            call.control = CallControlState(call)
            with TestClient(app):
                runtime = factory(call, AsyncMock(), MagicMock())
                self.assertEqual(runtime.workflow.snapshot.call_id, call.diagnostic_id)
                self.assertIsNotNone(runtime._call_context)
                second = Call("other", "other-event", b"context", 0, connection_id="other-call")
                second.greeting_outcome = "not_found"
                second.control = CallControlState(second)
                unmatched = factory(second, AsyncMock(), MagicMock())
                self.assertNotEqual(
                    runtime.workflow.snapshot.call_id, unmatched.workflow.snapshot.call_id
                )
                self.assertIsNone(unmatched._call_context)

    def test_telemetry_is_configured_and_shutdown_after_acs_failure(self):
        credential = MagicMock()
        credential.close = AsyncMock()
        acs = MagicMock()
        acs.close = AsyncMock(side_effect=RuntimeError("synthetic shutdown failure"))
        telemetry = MagicMock()
        with (
            patch.dict(os.environ, ENVIRONMENT, clear=True),
            patch("gateway.main.ManagedIdentityCredential", return_value=credential),
            patch("gateway.main.AcsCallControl", return_value=acs),
            patch("gateway.main.create_gateway_telemetry", return_value=telemetry) as make,
        ):
            app = app_from_environment()
            make.assert_called_once_with("synthetic", export_logs=False)
            with self.assertRaisesRegex(RuntimeError, "synthetic shutdown failure"):
                with TestClient(app):
                    pass
        credential.close.assert_awaited_once()
        telemetry.shutdown.assert_called_once_with()

    def test_configured_project_and_interpreter_share_app_lifetime(self):
        credential = MagicMock()
        credential.close = AsyncMock()
        acs = MagicMock()
        acs.close = AsyncMock()
        telemetry = MagicMock()
        project = MagicMock()
        project.__aenter__ = AsyncMock(return_value=project)
        project.__aexit__ = AsyncMock(return_value=False)
        interpreter = MagicMock()
        interpreter.warm_up = AsyncMock()
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=interpreter)
        context.__aexit__ = AsyncMock(return_value=False)
        values = {**ENVIRONMENT}
        with (
            patch.dict(os.environ, values, clear=True),
            patch("gateway.main.ManagedIdentityCredential", return_value=credential),
            patch("gateway.main.AcsCallControl", return_value=acs),
            patch("gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch("gateway.main.AIProjectClient", return_value=project) as make_project,
            patch("gateway.main.project_call_observer", return_value=context) as make_model,
        ):
            app = app_from_environment()
            make_project.assert_not_called()
            with TestClient(app):
                self.assertIs(app.state.call_observer, interpreter)
                make_project.assert_called_once_with(
                    endpoint=values["FOUNDRY_PROJECT_ENDPOINT"], credential=credential
                )
                make_model.assert_called_once_with(
                    project, agent_name="observer", agent_version="7", telemetry=telemetry,
                    reasoning_effort="low",
                )
                interpreter.interpret.assert_not_called()
            self.assertIsNone(app.state.call_observer)
        interpreter.warm_up.assert_called_once_with()
        context.__aexit__.assert_awaited_once()
        project.__aexit__.assert_awaited_once()
        credential.close.assert_awaited_once()
        telemetry.shutdown.assert_called_once()

    def test_invalid_reasoning_effort_is_rejected_before_startup(self):
        for value in ("", "LOW", " low", "fast"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {
                    **ENVIRONMENT, "FOUNDRY_CALL_OBSERVER_REASONING_EFFORT": value,
                }, clear=True),
                patch("gateway.main.create_gateway_telemetry"),
            ):
                with self.assertRaisesRegex(ValueError, "reasoning effort"):
                    app_from_environment()

    def test_invalid_greeting_protection_is_rejected_before_startup(self):
        for value in ("", "-1", "31", "nan", "five"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {
                    **ENVIRONMENT, "GATEWAY_GREETING_PROTECTION_SECONDS": value,
                }, clear=True),
                patch("gateway.main.create_gateway_telemetry"),
            ):
                with self.assertRaises(ValueError):
                    app_from_environment()

    def test_installed_project_client_can_start_and_close_without_inference(self):
        acs = MagicMock()
        acs.close = AsyncMock()
        telemetry = MagicMock()
        with (
            patch.dict(os.environ, ENVIRONMENT, clear=True),
            patch(
                "gateway.main.ManagedIdentityCredential",
                return_value=SyntheticCredential(),
            ),
            patch("gateway.main.AcsCallControl", return_value=acs),
            patch("gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch(
                "azure.ai.projects.aio.operations.AgentsOperations.get_version",
                AsyncMock(return_value=AgentVersionDetails(definition=PromptAgentDefinition(
                    model="synthetic", reasoning=Reasoning(effort="low"),
                ))),
            ),
        ):
            app = app_from_environment()
            with TestClient(app):
                self.assertIsInstance(app.state.call_observer, CallObserver)
            self.assertIsNone(app.state.call_observer)

    def test_composed_interpreter_uses_pinned_agent_and_gateway_telemetry(self):
        requests = []

        async def handler(request):
            requests.append(json.loads(request.content))
            return text_result(observation())

        original_client = AIProjectClient.get_openai_client

        def mock_client(project, **kwargs):
            transport = httpx2.MockTransport(handler)
            return original_client(
                project, http_client=httpx2.AsyncClient(transport=transport), **kwargs
            )

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        telemetry = GatewayTelemetry(provider.get_tracer("test.gateway"))
        acs = MagicMock()
        acs.close = AsyncMock()
        values = {
            **ENVIRONMENT,
            "FOUNDRY_CALL_OBSERVER_REASONING_EFFORT": "high",
        }
        try:
            with (
                patch.dict(os.environ, values, clear=True),
                patch(
                    "gateway.main.ManagedIdentityCredential",
                    return_value=SyntheticCredential(),
                ),
                patch("gateway.main.AcsCallControl", return_value=acs),
                patch("gateway.main.create_gateway_telemetry", return_value=telemetry),
                patch.object(AIProjectClient, "get_openai_client", mock_client),
                patch(
                    "azure.ai.projects.aio.operations.AgentsOperations.get_version",
                    AsyncMock(return_value=AgentVersionDetails(definition=PromptAgentDefinition(
                        model="synthetic", reasoning=Reasoning(effort="high"),
                    ))),
                ) as get_version,
            ):
                app = app_from_environment()

                @app.get("/synthetic-inference")
                async def synthetic_inference():
                    source = ObservationInput(
                        call_id="0123456789abcdef",
                        turn_id="turn-1",
                        transcript_event_ids=("event-1",),
                        generation=1,
                        workflow_revision=0,
                        issue_revision=0,
                        utterance="Synthetic caller input",
                    )
                    result = await app.state.call_observer.interpret(with_caller(source))
                    return {"topic": result.observation.topic}

                with TestClient(app) as client:
                    self.assertEqual(client.get("/synthetic-inference").status_code, 200)
            self.assertEqual(requests[0]["agent_reference"]["name"], "observer")
            self.assertEqual(requests[0]["agent_reference"]["version"], "7")
            self.assertNotIn("reasoning", requests[0])
            get_version.assert_awaited_once_with(agent_name="observer", agent_version="7")
            self.assertFalse(requests[0]["store"])
            spans = exporter.get_finished_spans()
            self.assertEqual(len(spans), 1)
            self.assertEqual(spans[0].name, "gateway.call_observer.observe")
            self.assertNotIn("Synthetic caller input", repr(spans[0].attributes))
        finally:
            provider.shutdown()

    def test_call_observer_startup_failure_closes_project_and_dependencies(self):
        credential = MagicMock()
        credential.close = AsyncMock()
        acs = MagicMock()
        acs.close = AsyncMock()
        telemetry = MagicMock()
        project = MagicMock()
        project.__aenter__ = AsyncMock(return_value=project)
        project.__aexit__ = AsyncMock(return_value=False)
        context = MagicMock()
        context.__aenter__ = AsyncMock(side_effect=RuntimeError("startup failed"))
        context.__aexit__ = AsyncMock(return_value=False)
        with (
            patch.dict(os.environ, ENVIRONMENT, clear=True),
            patch("gateway.main.ManagedIdentityCredential", return_value=credential),
            patch("gateway.main.AcsCallControl", return_value=acs),
            patch("gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch("gateway.main.AIProjectClient", return_value=project),
            patch("gateway.main.project_call_observer", return_value=context),
        ):
            app = app_from_environment()
            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                with TestClient(app):
                    pass
        project.__aexit__.assert_awaited_once()
        credential.close.assert_awaited_once()
        telemetry.shutdown.assert_called_once()
