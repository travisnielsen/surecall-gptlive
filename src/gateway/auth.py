from __future__ import annotations

from typing import Any

import jwt
from jwt.exceptions import InvalidTokenError, PyJWKClientConnectionError, PyJWKClientError


class ProviderTokenVerifier:
    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str,
        client_id: str | None = None,
        required_role: str | None = None,
    ) -> None:
        if not all(value.strip() for value in (issuer, audience, jwks_url)):
            raise ValueError("issuer, audience, and JWKS URL are required")
        if (client_id is None) != (required_role is None):
            raise ValueError("client ID and role must be configured together")
        if client_id is not None and not client_id.strip():
            raise ValueError("client ID cannot be blank")
        if required_role is not None and not required_role.strip():
            raise ValueError("role cannot be blank")
        self.issuer = issuer
        self.audience = audience
        self.client_id = client_id
        self.required_role = required_role
        self.keys = jwt.PyJWKClient(jwks_url, timeout=5)

    def authorize(self, header: str) -> int:
        parts = header.split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or len(parts[1]) > 16384:
            return 401
        token = parts[1]
        try:
            key = self.keys.get_signing_key_from_jwt(token)
            claims: dict[str, Any] = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=self.issuer,
                audience=self.audience,
                options={"require": ["exp", "iss", "aud"]},
            )
        except PyJWKClientConnectionError:
            return 503
        except (InvalidTokenError, PyJWKClientError):
            return 401
        if self.client_id is not None:
            roles = claims.get("roles")
            authorized_client = claims.get("azp") or claims.get("appid")
            if (
                authorized_client != self.client_id
                or not isinstance(roles, list)
                or self.required_role not in roles
                or "scp" in claims
            ):
                return 403
        return 200
