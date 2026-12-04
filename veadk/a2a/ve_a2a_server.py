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

import hashlib
import json
import os
from contextlib import asynccontextmanager

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes import (
    add_a2a_routes_to_fastapi,
    create_agent_card_routes,
    create_jsonrpc_routes,
    create_rest_routes,
)
from a2a.types import AgentCard, AgentSkill
from a2a.utils.errors import UnsupportedOperationError
from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from veadk import Agent
from veadk.a2a.agent_card import get_agent_card
from veadk.a2a.config import A2AServerConfig
from veadk.a2a.plugins import build_plugin_manager
from veadk.a2a.push import build_push_sender
from veadk.a2a.security import A2AAuthMiddleware, BearerJWTVerifier
from veadk.a2a.signing import build_agent_card_signer
from veadk.a2a.stores import VeServerCallContextBuilder, build_stores
from veadk.memory.short_term_memory import ShortTermMemory
from veadk.runner import Runner
from veadk.utils.logger import get_logger
from veadk.version import VERSION

from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
from google.adk.auth.credential_service.base_credential_service import (
    BaseCredentialService,
)

logger = get_logger(__name__)

_PUBLIC_PATHS = (
    "/docs",
    "/redoc",
    "/openapi.json",
    "/healthz",
)

__all__ = ["A2AServerConfig", "VeA2AServer", "init_app"]


def _agent_card_1x_payload(agent_card: AgentCard) -> dict:
    """Return a 1.x-shaped AgentCard payload accepted by AgentKit A2A Center.

    a2a-sdk's compatibility layer injects a top-level ``protocolVersion`` next
    to ``supportedInterfaces``. AgentKit A2A Center rejects that combination
    with ``protocolVersion and supportedInterfaces cannot be used together``.
    Keep the legacy shape at ``/.well-known/agent.json`` and serve this 1.x
    shape at the standard card path.
    """
    payload = agent_card_to_dict(agent_card)
    payload.pop("protocolVersion", None)
    return payload


def _resolve_public_url(server_url: str) -> str:
    """Resolve the public URL advertised in the AgentCard.

    The FaaS template historically passed ``0.0.0.0`` (a bind address).  Keep
    that process alive: prefer the deployment-injected
    ``VEADK_A2A_PUBLIC_URL``, then the existing MPA/CLI convention
    ``A2A_PUBLIC_URL``, and only warn when neither is available.
    """
    candidates = (
        server_url,
        os.getenv("VEADK_A2A_PUBLIC_URL", ""),
        os.getenv("A2A_PUBLIC_URL", ""),
    )
    for candidate in candidates:
        normalized = (candidate or "").strip().rstrip("/")
        if normalized and not normalized.startswith("0.0.0.0"):
            return normalized

    logger.warning(
        "A2A public URL is empty or 0.0.0.0; AgentCard clients will not be "
        "able to reach the agent. Set VEADK_A2A_PUBLIC_URL or pass a public "
        "URL. Falling back to %r.",
        server_url,
    )
    return (server_url or "").rstrip("/")


class VeA2AServer:
    def __init__(
        self,
        agent: Agent,
        url: str,
        app_name: str,
        short_term_memory: ShortTermMemory,
        credential_service: BaseCredentialService | None = None,
        config: A2AServerConfig | None = None,
    ):
        self.config = config or A2AServerConfig()
        self.stores = build_stores(self.config)
        self.plugins = build_plugin_manager(self.config)
        self.push_sender = build_push_sender(
            self.config, self.stores.push_config_store, self.plugins
        )
        self.signer = build_agent_card_signer(self.config.signing)
        self.agent_card = get_agent_card(
            agent,
            _resolve_public_url(url),
            version=self.config.card_version or VERSION,
            compat_v0_3=self.config.compat_v0_3,
            push_notifications=self.config.push_enabled,
            extensions=self.config.extensions,
            extended_card=bool(self.config.extended_card_skills),
            security_schemes=self.config.security_schemes,
            security_requirements=self.config.security_requirements,
            signer=self.signer,
        )
        self.extended_agent_card = self._build_extended_card()

        self.agent_executor = A2aAgentExecutor(
            runner=Runner(
                agent=agent,
                app_name=app_name,
                short_term_memory=short_term_memory,
                credential_service=credential_service,
            )
        )

        self.task_store = self.stores.task_store

        self.request_handler = DefaultRequestHandler(
            agent_executor=self.agent_executor,
            task_store=self.stores.task_store,
            agent_card=self.agent_card,
            push_config_store=self.stores.push_config_store,
            push_sender=self.push_sender,
            extended_agent_card=self.extended_agent_card,
            extended_card_modifier=self._extended_card_modifier,
            validate_input_modes=self.config.validate_input_modes,
            event_stream=self.stores.event_stream,
            plugins=self.plugins,
            validate_required_extensions=self.config.validate_required_extensions,
        )

    def _build_extended_card(self) -> AgentCard | None:
        if not self.config.extended_card_skills:
            return None
        extended = AgentCard()
        extended.CopyFrom(self.agent_card)
        extended.capabilities.extended_agent_card = True
        # The base signature does not cover the extra skills, so re-sign the
        # extended card instead of inheriting an invalid signature.
        del extended.signatures[:]
        for skill in self.config.extended_card_skills:
            extended.skills.append(
                skill if isinstance(skill, AgentSkill) else AgentSkill(**skill)
            )
        if self.signer is not None:
            extended = self.signer(extended)
        return extended

    @staticmethod
    async def _extended_card_modifier(card: AgentCard, context) -> AgentCard:
        if not context.user.is_authenticated:
            raise UnsupportedOperationError(
                message="Authentication required for the extended AgentCard"
            )
        return card

    @asynccontextmanager
    async def _lifespan(self, _app: FastAPI):
        await self.stores.initialize()
        try:
            yield
        finally:
            await self.request_handler.aclose()
            if self.push_sender is not None:
                client = getattr(self.push_sender, "_client", None)
                if client is not None:
                    await client.aclose()
            await self.stores.close()

    def build(self) -> FastAPI:
        # The standard card path must be 1.x-shaped for AgentKit A2A Center
        # registration. a2a-sdk's create_agent_card_routes always merges the
        # legacy ``protocolVersion`` back in, which the center rejects when
        # ``supportedInterfaces`` is also present. Serve the 1.x payload directly
        # and keep the merged legacy card on the historical path below.
        card_routes = [
            Route(
                "/.well-known/agent-card.json",
                endpoint=self._serve_1x_agent_card,
                methods=["GET"],
            )
        ]
        if self.config.compat_v0_3:
            # a2a-sdk 0.3.x served both paths; keep the historical one so
            # existing discovery code keeps working after the upgrade.
            card_routes.extend(
                create_agent_card_routes(
                    self.agent_card,
                    card_url="/.well-known/agent.json",
                )
            )
        context_builder = VeServerCallContextBuilder(self.config.tenant_header)
        rpc_routes = create_jsonrpc_routes(
            self.request_handler,
            rpc_url="/",
            enable_v0_3_compat=self.config.compat_v0_3,
            context_builder=context_builder,
        )
        rest_routes = []
        if self.config.rest_enabled:
            rest_routes = create_rest_routes(
                self.request_handler,
                context_builder=context_builder,
                # REST is a 1.0 binding. The v0.3 REST adapter reuses the same
                # ``/v1/...`` paths and would shadow the 1.0 routes, so v0.3
                # peers keep using the JSON-RPC endpoint.
                enable_v0_3_compat=False,
                path_prefix=self.config.rest_path_prefix,
            )

        if self.config.docs_enabled:
            app = FastAPI(lifespan=self._lifespan)
            add_a2a_routes_to_fastapi(
                app,
                agent_card_routes=card_routes,
                jsonrpc_routes=rpc_routes,
                rest_routes=rest_routes,
            )
        else:
            app = FastAPI(
                routes=[*card_routes, *rpc_routes, *rest_routes],
                lifespan=self._lifespan,
            )

        if self.config.require_auth:
            if not self.config.oidc_issuer or not self.config.oidc_jwks_uri:
                raise ValueError("require_auth needs oidc_issuer and oidc_jwks_uri")
            app.add_middleware(
                A2AAuthMiddleware,
                verifier=BearerJWTVerifier(
                    issuer=self.config.oidc_issuer,
                    jwks_uri=self.config.oidc_jwks_uri,
                    audience=self.config.oidc_audience,
                ),
                public_paths=_PUBLIC_PATHS,
            )
        return app

    async def _serve_1x_agent_card(self, request: Request) -> Response:
        payload = _agent_card_1x_payload(self.agent_card)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        etag = f'"{hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]}"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return Response(
            content=body,
            media_type="application/json",
            headers={"ETag": etag},
        )


def init_app(
    server_url: str,
    app_name: str,
    agent: Agent,
    short_term_memory: ShortTermMemory,
    credential_service: BaseCredentialService | None = None,
    config: A2AServerConfig | None = None,
) -> FastAPI:
    """Init the fastapi application in terms of VeADK agent.

    Args:
        server_url: str, the url of the server
        app_name: str, the name of the app
        agent: Agent, the agent of the app
        short_term_memory: ShortTermMemory, the short term memory of the app
        credential_service: optional credential service used by the runner
        config: optional server configuration; defaults to dual-stack v0.3 +
            v1.0 with the legacy card path enabled

    Returns:
        FastAPI, the fastapi app
    """

    server = VeA2AServer(
        agent=agent,
        url=_resolve_public_url(server_url),
        app_name=app_name,
        short_term_memory=short_term_memory,
        credential_service=credential_service,
        config=config,
    )
    return server.build()
