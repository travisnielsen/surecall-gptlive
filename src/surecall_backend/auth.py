from __future__ import annotations

from typing import Any, Protocol
from uuid import UUID

import jwt
from jwt.exceptions import InvalidTokenError, PyJWKClientConnectionError, PyJWKClientError


class Authorizer(Protocol):
    def authorize(self, header: str, *, mcp: bool) -> int: ...

    def authorize_gateway(self, header: str) -> int: ...


class EntraAuthorizer:
    def __init__(
        self,
        tenant_id: str,
        audience: str,
        gateway_principal_id: str | None = None,
        gateway_client_id: str | None = None,
    ) -> None:
        self.tenant_id = str(UUID(tenant_id))
        self.audience = str(UUID(audience))
        if (gateway_principal_id is None) != (gateway_client_id is None):
            raise ValueError("Both gateway principal and client IDs are required")
        self.gateway_identity: tuple[str, str] | None = None
        if gateway_principal_id is not None and gateway_client_id is not None:
            self.gateway_identity = (
                str(UUID(gateway_principal_id)),
                str(UUID(gateway_client_id)),
            )
        self.issuer = f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"
        self.keys = jwt.PyJWKClient(
            f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys",
            timeout=5,
        )

    def _claims(self, header: str) -> tuple[dict[str, Any] | None, int]:
        parts = header.split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or len(parts[1]) > 16384:
            return None, 401
        token = parts[1]
        try:
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={
                    "require": ["exp", "nbf", "iat", "iss", "aud", "tid", "ver", "oid", "azp"]
                },
            )
        except PyJWKClientConnectionError:
            return None, 503
        except (InvalidTokenError, PyJWKClientError):
            return None, 401
        if claims.get("tid") != self.tenant_id or claims.get("ver") != "2.0":
            return None, 401
        return claims, 200

    def authorize(self, header: str, *, mcp: bool) -> int:
        claims, status = self._claims(header)
        if claims is None:
            return status
        roles = claims.get("roles")
        if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
            return 403
        if mcp:
            principal, client = claims.get("oid"), claims.get("azp")
            if (
                "Surecall.Mcp" in roles
                and isinstance(principal, str)
                and isinstance(client, str)
                and (principal, client) == self.gateway_identity
                and "scp" not in claims
            ):
                return 200
        elif (
            "Surecall.Operator" in roles
            and isinstance(claims.get("scp"), str)
            and "Operator.Access" in claims["scp"].split()
        ):
            return 200
        return 403

    def authorize_gateway(self, header: str) -> int:
        return self.authorize(header, mcp=True)
