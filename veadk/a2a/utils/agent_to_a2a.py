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

from __future__ import annotations

import copy
import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Literal, Optional, Union

from a2a.client.card_resolver import parse_agent_card
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCard, AgentInterface
from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
from google.adk.a2a.utils.agent_card_builder import AgentCardBuilder
from google.adk.agents import BaseAgent
from google.adk.artifacts.in_memory_artifact_service import (
    InMemoryArtifactService,
)
from google.adk.auth.credential_service.in_memory_credential_service import (
    InMemoryCredentialService,
)
from google.adk.memory.in_memory_memory_service import InMemoryMemoryService
from google.adk.runners import Runner as AdkRunner
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from veadk import Runner
from veadk.a2a.ve_middlewares import build_a2a_auth_middleware
from veadk.auth.ve_credential_service import VeCredentialService
from veadk.consts import DEFAULT_AGENT_NAME
from veadk.utils.logger import get_logger

logger = get_logger(__name__)

_AGENT_CARD_WELL_KNOWN_PATH = "/.well-known/agent-card.json"
_PREV_AGENT_CARD_WELL_KNOWN_PATH = "/.well-known/agent.json"


def _agent_card_1x_payload(card: AgentCard) -> dict:
    """Return a 1.x-shaped AgentCard payload accepted by AgentKit A2A Center.

    a2a-sdk's compatibility layer injects a top-level ``protocolVersion`` next
    to ``supportedInterfaces``. AgentKit A2A Center rejects that combination
    with ``protocolVersion and supportedInterfaces cannot be used together``.
    Keep the merged 0.3 card on the legacy path and serve this 1.x payload on
    the standard card path.
    """
    payload = agent_card_to_dict(card)
    payload.pop("protocolVersion", None)
    # Keep the legacy ``url`` for clients that do not understand
    # ``supportedInterfaces`` yet (for example a 1.0-only card).
    if not payload.get("url") and payload.get("supportedInterfaces"):
        payload["url"] = payload["supportedInterfaces"][0]["url"]
    return payload


def _load_agent_card(agent_card: Union[AgentCard, str, None]) -> Optional[AgentCard]:
    """Load a caller-provided AgentCard from an object or a JSON path."""
    if agent_card is None:
        return None
    if isinstance(agent_card, str):
        with Path(agent_card).open("r", encoding="utf-8") as f:
            return parse_agent_card(json.load(f))
    return agent_card


def _has_protocol_version(card: AgentCard, prefix: str) -> bool:
    return any(
        (interface.protocol_version or "").startswith(prefix)
        for interface in card.supported_interfaces
    )


def _augment_agent_card(card: AgentCard, rpc_url: str) -> AgentCard:
    """Ensure the card advertises both a v0.3 and a v1.0 JSON-RPC interface.

    ADK's ``AgentCardBuilder`` only emits a 1.0 interface under a2a-sdk 1.x.
    A 1.0-only card has no legacy top-level ``url``, so a2a-sdk 0.3.x clients
    fail discovery before they reach the v0.3-compatible RPC route.  Keep the
    caller's card untouched and return an augmented copy.
    """
    augmented = copy.deepcopy(card)
    interfaces = list(augmented.supported_interfaces)
    base_url = next(
        (interface.url for interface in interfaces if interface.url), rpc_url
    )

    if not _has_protocol_version(augmented, "0.3"):
        interfaces.insert(
            0,
            AgentInterface(
                url=base_url,
                protocol_binding="JSONRPC",
                protocol_version="0.3",
            ),
        )
    if not _has_protocol_version(augmented, "1."):
        interfaces.append(
            AgentInterface(
                url=base_url,
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            ),
        )

    del augmented.supported_interfaces[:]
    augmented.supported_interfaces.extend(interfaces)
    return augmented


def _create_default_runner(agent: BaseAgent) -> AdkRunner:
    """Create the same in-memory runner ADK's ``to_a2a`` uses by default."""
    return AdkRunner(
        app_name=agent.name or "adk_agent",
        agent=agent,
        artifact_service=InMemoryArtifactService(),
        session_service=InMemorySessionService(),
        memory_service=InMemoryMemoryService(),
        credential_service=InMemoryCredentialService(),
    )


def to_a2a(
    agent: BaseAgent,
    *,
    host: str = "localhost",
    port: int = 8000,
    protocol: str = "http",
    agent_card: Optional[Union[AgentCard, str]] = None,
    runner: Optional[Runner] = None,
    enable_auth: bool = False,
    auth_method: Literal["header", "querystring"] = "header",
) -> Starlette:
    """Convert an ADK agent to a dual-stack A2A Starlette application.

    The public signature is intentionally unchanged.  The implementation no
    longer delegates to ``google.adk.a2a.utils.agent_to_a2a`` because that
    helper only advertises a 1.0 interface under a2a-sdk 1.x.  This wrapper
    builds the same ``A2aAgentExecutor`` + ``DefaultRequestHandler`` stack,
    augments the ADK-built card with a 0.3 interface, and serves both
    well-known card paths so a2a-sdk 0.3.x and 1.x clients can discover and
    call the agent.

    Args:
        agent: The ADK agent to convert to an A2A server.
        host: The host for the A2A RPC URL (default: "localhost").
        port: The port for the A2A RPC URL (default: 8000).
        protocol: The protocol for the A2A RPC URL (default: "http").
        agent_card: Optional pre-built AgentCard object or path to an agent
            card JSON file. If not provided, the card is built from the agent.
        runner: Optional pre-built Runner object. If not provided, a default
            runner will be created using in-memory services.
        enable_auth: Whether to enable VeADK authentication features.
        auth_method: Authentication method for A2A requests (only used when
            enable_auth=True). Options: "header" or "querystring".

    Returns:
        A Starlette application that can be run with uvicorn.
    """
    app_name = agent.name or DEFAULT_AGENT_NAME
    middleware = None

    if enable_auth:
        credential_service = VeCredentialService()
        if runner is not None:
            if runner.credential_service is not None:
                if not isinstance(runner.credential_service, VeCredentialService):
                    raise TypeError(
                        "When enable_auth=True, runner.credential_service must "
                        "be a VeCredentialService instance, got "
                        f"{type(runner.credential_service).__name__}"
                    )
                credential_service = runner.credential_service
            else:
                runner.credential_service = credential_service
        else:
            runner = Runner(
                app_name=app_name,
                agent=agent,
                artifact_service=InMemoryArtifactService(),
                session_service=InMemorySessionService(),
                memory_service=InMemoryMemoryService(),
                credential_service=credential_service,
            )

        middleware = build_a2a_auth_middleware(
            app_name=app_name,
            credential_service=credential_service,
            auth_method=auth_method,
        )

    if runner is None:
        runner = _create_default_runner(agent)

    provided_card = _load_agent_card(agent_card)
    rpc_url = f"{protocol}://{host}:{port}/"
    card_builder = AgentCardBuilder(agent=agent, rpc_url=rpc_url)
    agent_executor = A2aAgentExecutor(runner=runner)
    task_store = InMemoryTaskStore()

    async def setup_a2a(app: Starlette) -> None:
        if provided_card is not None:
            final_card = _augment_agent_card(provided_card, rpc_url)
        else:
            final_card = _augment_agent_card(await card_builder.build(), rpc_url)

        handler = DefaultRequestHandler(
            agent_executor=agent_executor,
            task_store=task_store,
            agent_card=final_card,
        )

        async def _serve_1x_card(request: Request) -> Response:
            payload = _agent_card_1x_payload(final_card)
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            etag = f'"{hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]}"'
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers={"ETag": etag})
            return Response(
                content=body,
                media_type="application/json",
                headers={"ETag": etag},
            )

        app.routes.extend(
            [
                Route(
                    _AGENT_CARD_WELL_KNOWN_PATH,
                    endpoint=_serve_1x_card,
                    methods=["GET"],
                ),
                *create_agent_card_routes(
                    final_card, card_url=_PREV_AGENT_CARD_WELL_KNOWN_PATH
                ),
                *create_jsonrpc_routes(
                    handler,
                    rpc_url="/",
                    enable_v0_3_compat=True,
                ),
            ]
        )

    @asynccontextmanager
    async def _lifespan(app: Starlette) -> AsyncIterator[None]:
        await setup_a2a(app)
        yield

    app = Starlette(lifespan=_lifespan)

    if middleware:
        app.add_middleware(middleware)

    return app
