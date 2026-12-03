# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Bearer-token authentication for the A2A server.

Implements the server half of A2A specification section 7.3: the AgentCard
declares ``securitySchemes`` and the server validates the credential the
client injects.  Token issuance stays with the identity provider (Volcano
Engine Identity Service exposes OIDC discovery and JWKS).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import jwt
from a2a.auth.user import User
from starlette.types import ASGIApp, Receive, Scope, Send

from veadk.utils.logger import get_logger

logger = get_logger(__name__)

_DEFAULT_ALGORITHMS = ("RS256",)


class A2AUser(User):
    """Authenticated A2A caller derived from a verified access token."""

    def __init__(self, claims: dict[str, Any]) -> None:
        self._claims = claims

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        for key in ("sub", "client_id", "username", "uid"):
            value = self._claims.get(key)
            if value:
                return str(value)
        return "unknown"

    @property
    def display_name(self) -> str:
        """Starlette-compatible alias used by the default context builder."""
        return self.user_name

    @property
    def claims(self) -> dict[str, Any]:
        return dict(self._claims)


class BearerJWTVerifier:
    """Verify bearer JWTs against an OIDC issuer / JWKS endpoint."""

    def __init__(
        self,
        *,
        issuer: str,
        jwks_uri: str | None = None,
        audience: str | None = None,
        algorithms: tuple[str, ...] = _DEFAULT_ALGORITHMS,
    ) -> None:
        self.issuer = issuer
        self.audience = audience
        self.algorithms = list(algorithms)
        if jwks_uri:
            self._jwks_client: jwt.PyJWKClient | None = jwt.PyJWKClient(
                jwks_uri, cache_keys=True
            )
        else:
            self._jwks_client = None

    def _verify_sync(self, token: str) -> dict[str, Any]:
        if self._jwks_client is not None:
            signing_key = self._jwks_client.get_signing_key_from_jwt(token)
            key = signing_key.key
        else:
            raise ValueError("BearerJWTVerifier requires a JWKS URI")
        return jwt.decode(
            token,
            key=key,
            algorithms=self.algorithms,
            audience=self.audience,
            issuer=self.issuer,
        )

    async def verify(self, token: str) -> dict[str, Any]:
        """Verify a token and return its claims."""
        return await asyncio.to_thread(self._verify_sync, token)


async def _send_unauthorized(send: Send, error: str, description: str) -> None:
    """Send a 401 response with a Bearer challenge."""
    body = json.dumps({"error": error, "error_description": description}).encode()
    response_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"www-authenticate", b'Bearer realm="a2a"'),
    ]
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": response_headers,
        }
    )
    await send({"type": "http.response.body", "body": body})


class A2AAuthMiddleware:
    """Require a valid bearer token on every non-public route."""

    def __init__(
        self,
        app: ASGIApp,
        verifier: BearerJWTVerifier,
        public_paths: tuple[str, ...] = (),
    ) -> None:
        self.app = app
        self.verifier = verifier
        self.public_paths = tuple(public_paths)

    def _is_public(self, path: str) -> bool:
        if path in self.public_paths:
            return True
        return path.startswith("/.well-known/")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if self._is_public(path):
            await self.app(scope, receive, send)
            return

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        authorization = headers.get("authorization", "")
        if not authorization.lower().startswith("bearer "):
            await _send_unauthorized(send, "invalid_request", "Missing bearer token")
            return
        token = authorization[7:].strip()
        try:
            claims = await self.verifier.verify(token)
        except Exception as exc:  # noqa: BLE001 - any validation failure is 401
            logger.warning("Rejected A2A bearer token: %s", exc)
            await _send_unauthorized(send, "invalid_token", "Token validation failed")
            return

        scope["user"] = A2AUser(claims)
        await self.app(scope, receive, send)
