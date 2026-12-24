from __future__ import annotations

from typing import Protocol
from uuid import UUID

import jwt
from jwt.exceptions import InvalidTokenError, PyJWKClientConnectionError, PyJWKClientError


class Authorizer(Protocol):
    def authorize(self, header: str, *, mcp: bool) -> int: ...


class EntraAuthorizer:
    def __init__(
        self,
        tenant_id: str,
        audience: str,
        mcp_principal_id: str,
        mcp_client_id: str,
        gateway_principal_id: str | None = None,
        gateway_client_id: str | None = None,
    ) -> None:
        self.tenant_id = str(UUID(tenant_id))
        self.audience = str(UUID(audience))
        self.mcp_principal_id = str(UUID(mcp_principal_id))
        self.mcp_client_id = str(UUID(mcp_client_id))
        if (gateway_principal_id is None) != (gateway_client_id is None):
            raise ValueError("Both gateway principal and client IDs are required")
        self.mcp_identities = {(self.mcp_principal_id, self.mcp_client_id)}
        if gateway_principal_id is not None and gateway_client_id is not None:
            self.mcp_identities.add((str(UUID(gateway_principal_id)), str(UUID(gateway_client_id))))
        self.issuer = f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"
        self.keys = jwt.PyJWKClient(
            f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys",
            timeout=5,
        )

    def authorize(self, header: str, *, mcp: bool) -> int:
        parts = header.split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or len(parts[1]) > 16384:
            return 401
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
            return 503
        except (InvalidTokenError, PyJWKClientError):
            return 401
        if claims.get("tid") != self.tenant_id or claims.get("ver") != "2.0":
            return 401
        roles = claims.get("roles")
        if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
            return 403
        if mcp:
            principal, client = claims.get("oid"), claims.get("azp")
            if (
                "Surecall.Mcp" in roles
                and isinstance(principal, str)
                and isinstance(client, str)
                and (principal, client) in self.mcp_identities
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
