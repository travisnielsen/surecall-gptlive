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

from surecall_gateway.call_control import CallControlState
from surecall_gateway.calls import Call
from surecall_gateway.main import _configure_logging, app_from_environment
from surecall_gateway.order_matcher import OrderMatcher
from surecall_gateway.semantic import ObservationInput, SemanticInterpreter
from surecall_gateway.telemetry import GatewayTelemetry
from tests.test_foundry_agent_contract import SyntheticCredential
from tests.test_gateway_semantic import observation, text_result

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
    "APPLICATIONINSIGHTS_CONNECTION_STRING": "synthetic",
}


class GatewayMainTests(unittest.TestCase):
    def setUp(self):
        # Composed apps use real project clients; keep startup free of inference.
        patcher = patch.object(SemanticInterpreter, "warm_up", AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_debug_logging_reaches_workflow_modules_without_http_request_noise(self):
        names = ("surecall.gateway", "surecall_gateway", "httpx", "httpx2", "azure",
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
            logging.getLogger("surecall_gateway.workflow_runtime").debug("workflow diagnostic")
            logging.getLogger("surecall.gateway").debug("media diagnostic")
            logging.getLogger("httpx2").info("HTTP request noise")
        self.assertEqual(
            [record.getMessage() for record in handler.buffer],
            ["workflow diagnostic", "media diagnostic"],
        )
        handler.buffer.clear()
        with patch.dict(os.environ, {"GATEWAY_LOG_LEVEL": "INFO"}):
            _configure_logging()
            logging.getLogger("surecall_gateway.workflow_runtime").debug("hidden diagnostic")
        self.assertEqual(handler.buffer, [])

    def test_workflow_can_use_existing_unauthenticated_loopback_backend(self):
        values = {
            **ENVIRONMENT,
            "GATEWAY_ENABLE_WORKFLOW": "true",
            "GATEWAY_TRANSFER_NUMBER": "+12045550100",
            "FOUNDRY_POLICY_AGENT_NAME": "policy",
            "FOUNDRY_POLICY_AGENT_VERSION": "1",
            "FOUNDRY_ORDER_MATCHER_NAME": "matcher",
            "FOUNDRY_ORDER_MATCHER_VERSION": "1",
            "GATEWAY_WORKFLOW_VOICE_AGENT_NAME": "workflow-voice",
            "GATEWAY_WORKFLOW_VOICE_AGENT_VERSION": "2",
            "MCP_AUTH_MODE": "disabled",
            "MCP_ENDPOINT": "http://127.0.0.1:8002/mcp",
        }
        with (
            patch.dict(os.environ, values, clear=True),
            patch("surecall_gateway.main.create_gateway_telemetry"),
            patch("surecall_gateway.main.LiveMediaRelay") as relay,
        ):
            app_from_environment()
            self.assertIsNotNone(relay.call_args.kwargs["workflow_observer_factory"])
            self.assertIn("/agents/workflow-voice/", relay.call_args.args[0].url)
        with patch.dict(os.environ, {**values, "CONTAINER_APP_NAME": "demo"}, clear=True):
            with self.assertRaises(ValueError):
                app_from_environment()

    def test_workflow_enablement_requires_agents_authenticated_backend_and_destination(self):
        examples = (
            {"GATEWAY_ENABLE_WORKFLOW": "maybe"},
            {"GATEWAY_ENABLE_WORKFLOW": "true"},
            {
                "GATEWAY_ENABLE_WORKFLOW": "true",
                "FOUNDRY_POLICY_AGENT_NAME": "policy",
                "FOUNDRY_POLICY_AGENT_VERSION": "7",
                "FOUNDRY_ORDER_MATCHER_NAME": "matcher",
                "FOUNDRY_ORDER_MATCHER_VERSION": "1",
                "GATEWAY_WORKFLOW_VOICE_AGENT_NAME": "workflow-voice",
                "GATEWAY_WORKFLOW_VOICE_AGENT_VERSION": "2",
                "GATEWAY_TRANSFER_NUMBER": "invalid",
            },
            {
                "GATEWAY_ENABLE_WORKFLOW": "true",
                "FOUNDRY_POLICY_AGENT_NAME": "policy",
                "FOUNDRY_POLICY_AGENT_VERSION": "7",
                "FOUNDRY_ORDER_MATCHER_NAME": "matcher",
                "FOUNDRY_ORDER_MATCHER_VERSION": "1",
                "GATEWAY_WORKFLOW_VOICE_AGENT_NAME": "workflow-voice",
                "GATEWAY_WORKFLOW_VOICE_AGENT_VERSION": "2",
                "GATEWAY_TRANSFER_NUMBER": "+12045550100",
                "MCP_AUTH_MODE": "disabled",
            },
            {
                "GATEWAY_ENABLE_WORKFLOW": "true",
                "FOUNDRY_POLICY_AGENT_NAME": "policy",
                "FOUNDRY_POLICY_AGENT_VERSION": "7",
                "FOUNDRY_ORDER_MATCHER_NAME": "matcher",
                "FOUNDRY_ORDER_MATCHER_VERSION": "1",
                "GATEWAY_WORKFLOW_VOICE_AGENT_NAME": "voice",
                "GATEWAY_WORKFLOW_VOICE_AGENT_VERSION": "2",
                "GATEWAY_TRANSFER_NUMBER": "+12045550100",
            },
        )
        for values in examples:
            with self.subTest(values=values), patch.dict(
                os.environ, {**ENVIRONMENT, **values}, clear=True
            ):
                with self.assertRaises(ValueError):
                    app_from_environment()

    def test_opt_in_composes_per_call_workflow_after_startup(self):
        values = {
            **ENVIRONMENT,
            "GATEWAY_ENABLE_WORKFLOW": "true",
            "GATEWAY_TRANSFER_NUMBER": "+12045550100",
            "FOUNDRY_POLICY_AGENT_NAME": "policy",
            "FOUNDRY_POLICY_AGENT_VERSION": "7",
            "FOUNDRY_ORDER_MATCHER_NAME": "matcher",
            "FOUNDRY_ORDER_MATCHER_VERSION": "1",
            "GATEWAY_WORKFLOW_VOICE_AGENT_NAME": "workflow-voice",
            "GATEWAY_WORKFLOW_VOICE_AGENT_VERSION": "2",
        }
        acs = MagicMock()
        acs.close = AsyncMock()
        telemetry = MagicMock()
        with (
            patch.dict(os.environ, values, clear=True),
            patch(
                "surecall_gateway.main.ManagedIdentityCredential",
                return_value=SyntheticCredential(),
            ),
            patch("surecall_gateway.main.AcsCallControl", return_value=acs),
            patch("surecall_gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch("surecall_gateway.main.LiveMediaRelay") as relay,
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
                self.assertTrue(runtime._automatic_status)
                self.assertIsNotNone(runtime._intake_coordinator)
                second = Call("other", "other-event", b"context", 0, connection_id="other-call")
                second.greeting_outcome = "not_found"
                second.control = CallControlState(second)
                unmatched = factory(second, AsyncMock(), MagicMock())
                self.assertNotEqual(
                    runtime.workflow.snapshot.call_id, unmatched.workflow.snapshot.call_id
                )
                self.assertTrue(unmatched._unmatched_handoff)
                self.assertIsNone(unmatched._call_context)

    def test_telemetry_is_configured_and_shutdown_after_acs_failure(self):
        credential = MagicMock()
        credential.close = AsyncMock()
        acs = MagicMock()
        acs.close = AsyncMock(side_effect=RuntimeError("synthetic shutdown failure"))
        telemetry = MagicMock()
        with (
            patch.dict(os.environ, ENVIRONMENT, clear=True),
            patch("surecall_gateway.main.ManagedIdentityCredential", return_value=credential),
            patch("surecall_gateway.main.AcsCallControl", return_value=acs),
            patch("surecall_gateway.main.create_gateway_telemetry", return_value=telemetry) as make,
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
        values = {
            **ENVIRONMENT,
            "FOUNDRY_POLICY_AGENT_NAME": "policy",
            "FOUNDRY_POLICY_AGENT_VERSION": "7",
        }
        with (
            patch.dict(os.environ, values, clear=True),
            patch("surecall_gateway.main.ManagedIdentityCredential", return_value=credential),
            patch("surecall_gateway.main.AcsCallControl", return_value=acs),
            patch("surecall_gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch("surecall_gateway.main.AIProjectClient", return_value=project) as make_project,
            patch("surecall_gateway.main.project_interpreter", return_value=context) as make_model,
        ):
            app = app_from_environment()
            make_project.assert_not_called()
            with TestClient(app):
                self.assertIs(app.state.semantic_interpreter, interpreter)
                make_project.assert_called_once_with(
                    endpoint=values["FOUNDRY_PROJECT_ENDPOINT"], credential=credential
                )
                make_model.assert_called_once_with(
                    project, agent_name="policy", agent_version="7", telemetry=telemetry,
                    reasoning_effort="low",
                )
                interpreter.interpret.assert_not_called()
            self.assertIsNone(app.state.semantic_interpreter)
        interpreter.warm_up.assert_called_once_with()
        context.__aexit__.assert_awaited_once()
        project.__aexit__.assert_awaited_once()
        credential.close.assert_awaited_once()
        telemetry.shutdown.assert_called_once()

    def test_partial_semantic_configuration_is_rejected(self):
        with patch.dict(
            os.environ, {**ENVIRONMENT, "FOUNDRY_POLICY_AGENT_NAME": "policy"}, clear=True
        ):
            with self.assertRaisesRegex(ValueError, "must be configured together"):
                app_from_environment()

    def test_invalid_reasoning_effort_is_rejected_before_startup(self):
        for value in ("", "LOW", " low", "fast"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {
                    **ENVIRONMENT, "FOUNDRY_POLICY_REASONING_EFFORT": value,
                }, clear=True),
                patch("surecall_gateway.main.create_gateway_telemetry"),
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
                patch("surecall_gateway.main.create_gateway_telemetry"),
            ):
                with self.assertRaises(ValueError):
                    app_from_environment()

    def test_matcher_requires_complete_configuration_and_semantic_agent(self):
        examples = (
            {"FOUNDRY_ORDER_MATCHER_NAME": "matcher"},
            {"FOUNDRY_ORDER_MATCHER_NAME": "matcher", "FOUNDRY_ORDER_MATCHER_VERSION": "1"},
            {
                "FOUNDRY_POLICY_AGENT_NAME": "policy",
                "FOUNDRY_POLICY_AGENT_VERSION": "7",
                "FOUNDRY_ORDER_MATCHER_NAME": "matcher",
                "FOUNDRY_ORDER_MATCHER_VERSION": "0",
            },
        )
        for values in examples:
            with self.subTest(values=values), patch.dict(
                os.environ, {**ENVIRONMENT, **values}, clear=True
            ):
                with self.assertRaises(ValueError):
                    app_from_environment()

    def test_matcher_and_observer_share_project_lifecycle(self):
        acs = MagicMock()
        acs.close = AsyncMock()
        telemetry = MagicMock()
        values = {
            **ENVIRONMENT,
            "FOUNDRY_POLICY_AGENT_NAME": "policy",
            "FOUNDRY_POLICY_AGENT_VERSION": "7",
            "FOUNDRY_ORDER_MATCHER_NAME": "matcher",
            "FOUNDRY_ORDER_MATCHER_VERSION": "2",
        }
        with (
            patch.dict(os.environ, values, clear=True),
            patch(
                "surecall_gateway.main.ManagedIdentityCredential",
                return_value=SyntheticCredential(),
            ),
            patch("surecall_gateway.main.AcsCallControl", return_value=acs),
            patch("surecall_gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch(
                "azure.ai.projects.aio.operations.AgentsOperations.get_version",
                AsyncMock(return_value=AgentVersionDetails(definition=PromptAgentDefinition(
                    model="synthetic", reasoning=Reasoning(effort="low"),
                ))),
            ),
        ):
            app = app_from_environment()
            with TestClient(app):
                self.assertIsInstance(app.state.semantic_interpreter, SemanticInterpreter)
                self.assertIsInstance(app.state.order_matcher, OrderMatcher)
            self.assertIsNone(app.state.order_matcher)

    def test_installed_project_client_can_start_and_close_without_inference(self):
        acs = MagicMock()
        acs.close = AsyncMock()
        telemetry = MagicMock()
        with (
            patch.dict(
                os.environ,
                {
                    **ENVIRONMENT,
                    "FOUNDRY_POLICY_AGENT_NAME": "policy",
                    "FOUNDRY_POLICY_AGENT_VERSION": "7",
                },
                clear=True,
            ),
            patch(
                "surecall_gateway.main.ManagedIdentityCredential",
                return_value=SyntheticCredential(),
            ),
            patch("surecall_gateway.main.AcsCallControl", return_value=acs),
            patch("surecall_gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch(
                "azure.ai.projects.aio.operations.AgentsOperations.get_version",
                AsyncMock(return_value=AgentVersionDetails(definition=PromptAgentDefinition(
                    model="synthetic", reasoning=Reasoning(effort="low"),
                ))),
            ),
        ):
            app = app_from_environment()
            with TestClient(app):
                self.assertIsInstance(app.state.semantic_interpreter, SemanticInterpreter)
            self.assertIsNone(app.state.semantic_interpreter)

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
            "FOUNDRY_POLICY_AGENT_NAME": "policy",
            "FOUNDRY_POLICY_AGENT_VERSION": "7",
            "FOUNDRY_POLICY_REASONING_EFFORT": "high",
        }
        try:
            with (
                patch.dict(os.environ, values, clear=True),
                patch(
                    "surecall_gateway.main.ManagedIdentityCredential",
                    return_value=SyntheticCredential(),
                ),
                patch("surecall_gateway.main.AcsCallControl", return_value=acs),
                patch("surecall_gateway.main.create_gateway_telemetry", return_value=telemetry),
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
                    result = await app.state.semantic_interpreter.interpret(source)
                    return {"topic": result.observation.topic}

                with TestClient(app) as client:
                    self.assertEqual(client.get("/synthetic-inference").status_code, 200)
            self.assertEqual(requests[0]["agent_reference"]["name"], "policy")
            self.assertEqual(requests[0]["agent_reference"]["version"], "7")
            self.assertNotIn("reasoning", requests[0])
            get_version.assert_awaited_once_with(agent_name="policy", agent_version="7")
            self.assertFalse(requests[0]["store"])
            spans = exporter.get_finished_spans()
            self.assertEqual(len(spans), 1)
            self.assertEqual(spans[0].name, "gateway.semantic.observe")
            self.assertNotIn("Synthetic caller input", repr(spans[0].attributes))
        finally:
            provider.shutdown()

    def test_semantic_startup_failure_closes_project_and_dependencies(self):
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
            patch.dict(
                os.environ,
                {
                    **ENVIRONMENT,
                    "FOUNDRY_POLICY_AGENT_NAME": "policy",
                    "FOUNDRY_POLICY_AGENT_VERSION": "7",
                },
                clear=True,
            ),
            patch("surecall_gateway.main.ManagedIdentityCredential", return_value=credential),
            patch("surecall_gateway.main.AcsCallControl", return_value=acs),
            patch("surecall_gateway.main.create_gateway_telemetry", return_value=telemetry),
            patch("surecall_gateway.main.AIProjectClient", return_value=project),
            patch("surecall_gateway.main.project_interpreter", return_value=context),
        ):
            app = app_from_environment()
            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                with TestClient(app):
                    pass
        project.__aexit__.assert_awaited_once()
        credential.close.assert_awaited_once()
        telemetry.shutdown.assert_called_once()
