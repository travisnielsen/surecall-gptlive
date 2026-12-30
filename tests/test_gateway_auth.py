import logging
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientConnectionError

from gateway.auth import ProviderTokenVerifier
from gateway.main import _configure_logging, app_from_environment, main


class ProviderTokenVerifierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.verifier = ProviderTokenVerifier(
            issuer="https://issuer.example",
            audience="resource-id",
            jwks_url="https://issuer.example/keys",
            client_id="event-grid-client",
            required_role="EventGrid.Deliver",
        )
        patcher = patch.object(
            self.verifier.keys,
            "get_signing_key_from_jwt",
            return_value=SimpleNamespace(key=self.key.public_key()),
        )
        self.keys = patcher.start()
        self.addCleanup(patcher.stop)

    def token(self, **changes):
        claims = {
            "iss": self.verifier.issuer,
            "aud": self.verifier.audience,
            "exp": int(time.time()) + 300,
            "azp": "event-grid-client",
            "roles": ["EventGrid.Deliver"],
        }
        claims.update(changes)
        return "Bearer " + jwt.encode(claims, self.key, algorithm="RS256")

    def test_requires_trusted_issuer_audience_client_and_role(self):
        self.assertEqual(self.verifier.authorize(self.token()), 200)
        self.assertEqual(self.verifier.authorize(self.token(iss="https://wrong.example")), 401)
        self.assertEqual(self.verifier.authorize(self.token(aud="wrong-resource")), 401)
        self.assertEqual(self.verifier.authorize(self.token(exp=int(time.time()) - 1)), 401)
        self.assertEqual(self.verifier.authorize(self.token(azp="other-client")), 403)
        self.assertEqual(self.verifier.authorize(self.token(roles=[])), 403)
        self.assertEqual(self.verifier.authorize(self.token(scp="delegated")), 403)
        self.assertEqual(self.verifier.authorize("Bearer invalid"), 401)

    def test_unavailable_signing_keys_do_not_authorize(self):
        self.keys.side_effect = PyJWKClientConnectionError("unavailable")
        self.assertEqual(self.verifier.authorize(self.token()), 503)

    def test_provider_token_may_omit_client_specific_claims(self):
        self.verifier.client_id = None
        self.verifier.required_role = None
        self.assertEqual(self.verifier.authorize(self.token(azp=None, roles=None)), 200)

    def test_gateway_uses_immutable_acs_id_for_token_audience(self):
        arm_id = (
            "/subscriptions/test/resourceGroups/test/providers/"
            "Microsoft.Communication/communicationServices/test"
        )
        immutable_id = "11111111-1111-4111-8111-111111111111"
        guid = "22222222-2222-4222-8222-222222222222"
        env = {
            "GATEWAY_PUBLIC_URL": "https://gateway.example",
            "ACS_RESOURCE_ID": arm_id,
            "ACS_AUTH_AUDIENCE": immutable_id,
            "ACS_TARGET_RAW_ID": "28:orgid:target",
            "ACS_ENDPOINT": "https://acs.example",
            "EVENTGRID_TENANT_ID": guid,
            "EVENTGRID_AUDIENCE": guid,
            "EVENTGRID_CLIENT_ID": guid,
            "AZURE_CLIENT_ID": guid,
            "ENTRA_API_CLIENT_ID": guid,
            "MCP_ENDPOINT": "https://backend.example/mcp",
            "FOUNDRY_PROJECT_ENDPOINT": "https://foundry.example",
            "FOUNDRY_VOICE_AGENT_NAME": "voice",
            "FOUNDRY_VOICE_AGENT_VERSION": "1",
            "FOUNDRY_CALL_OBSERVER_AGENT_NAME": "observer",
            "FOUNDRY_CALL_OBSERVER_AGENT_VERSION": "1",
            "GATEWAY_TRANSFER_NUMBER": "+12045550111",
        }
        with (
            patch.dict("os.environ", env, clear=True),
            patch("gateway.main.ProviderTokenVerifier") as verifier,
            patch("gateway.main.ManagedIdentityCredential"),
            patch("gateway.main.AcsCallControl"),
            patch("gateway.main.McpConnectivityClient"),
            patch("gateway.main.FoundryLiveConnector"),
            patch("gateway.main.LiveMediaRelay"),
            patch("gateway.main.create_app") as create_app,
        ):
            app_from_environment()
        self.assertEqual(verifier.call_args_list[1].kwargs["audience"], immutable_id)
        self.assertEqual(create_app.call_args.args[0].acs_resource_id, arm_id)

    def test_gateway_can_use_azure_cli_and_local_mcp(self):
        guid = "22222222-2222-4222-8222-222222222222"
        env = {
            "GATEWAY_PUBLIC_URL": "https://gateway.example",
            "ACS_RESOURCE_ID": "/subscriptions/test/resourceGroups/test/providers/acs/test",
            "ACS_AUTH_AUDIENCE": guid,
            "ACS_TARGET_RAW_ID": "28:orgid:target",
            "ACS_ENDPOINT": "https://acs.example",
            "EVENTGRID_TENANT_ID": guid,
            "EVENTGRID_AUDIENCE": guid,
            "EVENTGRID_CLIENT_ID": guid,
            "GATEWAY_AZURE_AUTH_MODE": "azure_cli",
            "MCP_AUTH_MODE": "disabled",
            "MCP_ENDPOINT": "http://127.0.0.1:8002/mcp",
            "FOUNDRY_PROJECT_ENDPOINT": "https://foundry.example",
            "FOUNDRY_VOICE_AGENT_NAME": "voice",
            "FOUNDRY_VOICE_AGENT_VERSION": "1",
            "FOUNDRY_CALL_OBSERVER_AGENT_NAME": "observer",
            "FOUNDRY_CALL_OBSERVER_AGENT_VERSION": "1",
            "GATEWAY_TRANSFER_NUMBER": "+12045550111",
        }
        with (
            patch.dict("os.environ", env, clear=True),
            patch("gateway.main.AzureCliCredential") as cli,
            patch("gateway.main.ManagedIdentityCredential") as managed,
            patch("gateway.main.AcsCallControl"),
            patch("gateway.main.McpConnectivityClient") as mcp,
            patch("gateway.main.FoundryLiveConnector"),
            patch("gateway.main.LiveMediaRelay"),
            patch("gateway.main.create_app"),
        ):
            app_from_environment()
        cli.assert_called_once_with()
        managed.assert_not_called()
        mcp.assert_called_once_with(
            "http://127.0.0.1:8002/mcp", None, cli.return_value, auth_mode="disabled"
        )

    def test_gateway_port_defaults_to_8000_and_can_be_overridden(self):
        for env, port in (({}, 8000), ({"GATEWAY_PORT": "8001"}, 8001)):
            with (
                self.subTest(port=port),
                patch.dict("os.environ", env, clear=True),
                patch("gateway.main.uvicorn.run") as run,
            ):
                main()
                self.assertEqual(run.call_args.kwargs["port"], port)

    def test_gateway_log_level_is_independent_and_validated(self):
        logger = logging.getLogger("gateway")
        previous_level = logger.level
        self.addCleanup(logger.setLevel, previous_level)
        with patch.dict("os.environ", {"LOG_LEVEL": "DEBUG"}, clear=True):
            _configure_logging()
            self.assertEqual(logger.level, logging.INFO)
        with patch.dict("os.environ", {"GATEWAY_LOG_LEVEL": "debug"}, clear=True):
            _configure_logging()
            self.assertEqual(logger.level, logging.DEBUG)
        with patch.dict("os.environ", {"GATEWAY_LOG_LEVEL": "invalid"}, clear=True):
            with self.assertRaisesRegex(ValueError, "GATEWAY_LOG_LEVEL must be"):
                _configure_logging()

    def test_gateway_rejects_invalid_caller_logging_opt_in(self):
        with patch.dict("os.environ", {"GATEWAY_LOG_CALLER_ID": "yes"}, clear=True):
            with self.assertRaisesRegex(ValueError, "GATEWAY_LOG_CALLER_ID must be"):
                app_from_environment()


if __name__ == "__main__":
    unittest.main()
