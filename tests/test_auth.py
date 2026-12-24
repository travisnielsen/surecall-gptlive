import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientConnectionError

from surecall_backend.auth import EntraAuthorizer

TENANT = "11111111-1111-1111-1111-111111111111"
AUDIENCE = "22222222-2222-2222-2222-222222222222"
PROJECT_PRINCIPAL = "33333333-3333-3333-3333-333333333333"
PROJECT_CLIENT = "44444444-4444-4444-4444-444444444444"
USER = "55555555-5555-5555-5555-555555555555"
CLIENT = "66666666-6666-6666-6666-666666666666"
GATEWAY_PRINCIPAL = "77777777-7777-7777-7777-777777777777"
GATEWAY_CLIENT = "88888888-8888-8888-8888-888888888888"


class EntraAuthorizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.auth = EntraAuthorizer(TENANT, AUDIENCE, GATEWAY_PRINCIPAL, GATEWAY_CLIENT)
        patcher = patch.object(
            self.auth.keys,
            "get_signing_key_from_jwt",
            return_value=SimpleNamespace(key=self.key.public_key()),
        )
        self.keys = patcher.start()
        self.addCleanup(patcher.stop)

    def token(self, *, mcp=False, **changes):
        now = int(time.time())
        claims = {
            "iss": self.auth.issuer,
            "aud": AUDIENCE,
            "tid": TENANT,
            "ver": "2.0",
            "iat": now,
            "nbf": now - 1,
            "exp": now + 300,
            "oid": GATEWAY_PRINCIPAL if mcp else USER,
            "azp": GATEWAY_CLIENT if mcp else CLIENT,
            "roles": ["Surecall.Mcp" if mcp else "Surecall.Operator"],
        }
        if not mcp:
            claims["scp"] = "Operator.Access"
        claims.update(changes)
        return "Bearer " + jwt.encode(claims, self.key, algorithm="RS256")

    def test_operator_and_gateway_permissions_are_separate(self):
        self.assertEqual(self.auth.authorize(self.token(), mcp=False), 200)
        self.assertEqual(self.auth.authorize(self.token(mcp=True), mcp=True), 200)
        self.assertEqual(self.auth.authorize(self.token(), mcp=True), 403)
        self.assertEqual(self.auth.authorize(self.token(mcp=True), mcp=False), 403)
        self.assertEqual(self.auth.authorize(self.token(roles=[]), mcp=False), 403)
        self.assertEqual(self.auth.authorize(self.token(scp="other"), mcp=False), 403)
        self.assertEqual(self.auth.authorize(self.token(mcp=True, oid=USER), mcp=True), 403)
        self.assertEqual(self.auth.authorize(self.token(mcp=True, azp=CLIENT), mcp=True), 403)
        self.assertEqual(self.auth.authorize(self.token(mcp=True, scp="other"), mcp=True), 403)

    def test_untrusted_or_expired_tokens_are_rejected(self):
        for token in (
            "",
            "Bearer malformed",
            self.token(aud=CLIENT),
            self.token(iss="https://example.invalid"),
            self.token(tid=USER),
            self.token(exp=int(time.time()) - 1),
        ):
            with self.subTest(token=token[:12]):
                self.assertEqual(self.auth.authorize(token, mcp=False), 401)
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.keys.return_value = SimpleNamespace(key=other_key.public_key())
        self.assertEqual(self.auth.authorize(self.token(), mcp=False), 401)

    def test_signing_key_service_failure_is_not_authorized(self):
        self.keys.side_effect = PyJWKClientConnectionError("unavailable")
        self.assertEqual(self.auth.authorize(self.token(), mcp=False), 503)

    def test_gateway_identity_is_an_exact_optional_pair(self):
        self.assertEqual(self.auth.authorize_gateway(self.token(mcp=True)), 200)
        for principal, client in (
            (PROJECT_PRINCIPAL, PROJECT_CLIENT),
            (GATEWAY_PRINCIPAL, PROJECT_CLIENT),
            (PROJECT_PRINCIPAL, GATEWAY_CLIENT),
        ):
            token = self.token(mcp=True, oid=principal, azp=client)
            self.assertEqual(self.auth.authorize(token, mcp=True), 403)
            self.assertEqual(self.auth.authorize_gateway(token), 403)
        with self.assertRaises(ValueError):
            EntraAuthorizer(TENANT, AUDIENCE, GATEWAY_PRINCIPAL)
        auth_without_gateway = EntraAuthorizer(TENANT, AUDIENCE)
        with patch.object(
            auth_without_gateway.keys,
            "get_signing_key_from_jwt",
            return_value=self.keys.return_value,
        ):
            self.assertEqual(auth_without_gateway.authorize_gateway(self.token(mcp=True)), 403)


if __name__ == "__main__":
    unittest.main()
