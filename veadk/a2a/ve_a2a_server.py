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

import os
from dataclasses import dataclass

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (
    add_a2a_routes_to_fastapi,
    create_agent_card_routes,
    create_jsonrpc_routes,
)
from a2a.server.tasks import InMemoryTaskStore
from fastapi import FastAPI

from veadk import Agent
from veadk.a2a.agent_card import get_agent_card
from veadk.runner import Runner
from veadk.memory.short_term_memory import ShortTermMemory
from veadk.utils.logger import get_logger

from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
from google.adk.auth.credential_service.base_credential_service import (
    BaseCredentialService,
)

logger = get_logger(__name__)


@dataclass
class A2AServerConfig:
    """Configuration for the veadk A2A server.

    ``compat_v0_3`` keeps the legacy JSON-RPC methods and the historical
    ``/.well-known/agent.json`` card path enabled.  ``docs_enabled`` registers
    the A2A routes through ``add_a2a_routes_to_fastapi`` so they appear in the
    generated OpenAPI schema; it is opt-in and does not change runtime RPC
    behavior.
    """

    compat_v0_3: bool = True
    docs_enabled: bool = False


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
        self.agent_card = get_agent_card(
            agent,
            _resolve_public_url(url),
            compat_v0_3=self.config.compat_v0_3,
        )

        self.agent_executor = A2aAgentExecutor(
            runner=Runner(
                agent=agent,
                app_name=app_name,
                short_term_memory=short_term_memory,
                credential_service=credential_service,
            )
        )

        self.task_store = InMemoryTaskStore()

        self.request_handler = DefaultRequestHandler(
            agent_executor=self.agent_executor,
            task_store=self.task_store,
            agent_card=self.agent_card,
        )

    def build(self) -> FastAPI:
        card_routes = [*create_agent_card_routes(self.agent_card)]
        if self.config.compat_v0_3:
            # a2a-sdk 0.3.x served both paths; keep the historical one so
            # existing discovery code keeps working after the upgrade.
            card_routes.extend(
                create_agent_card_routes(
                    self.agent_card,
                    card_url="/.well-known/agent.json",
                )
            )
        rpc_routes = create_jsonrpc_routes(
            self.request_handler,
            rpc_url="/",
            enable_v0_3_compat=self.config.compat_v0_3,
        )

        if self.config.docs_enabled:
            app = FastAPI()
            add_a2a_routes_to_fastapi(
                app,
                agent_card_routes=card_routes,
                jsonrpc_routes=rpc_routes,
            )
            return app

        return FastAPI(routes=[*card_routes, *rpc_routes])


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
