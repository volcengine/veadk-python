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

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentInterface,
    AgentProvider,
    AgentSkill,
)

from veadk import Agent
from veadk.a2a.config import (
    A2ASecurityScheme,
    security_requirements_to_proto,
)
from veadk.utils.logger import get_logger
from veadk.version import VERSION

logger = get_logger(__name__)


def _normalize_public_url(url: str) -> str:
    """Return a URL suitable for ``AgentInterface.url``.

    ``0.0.0.0`` is a bind address, not a public URL.  Existing callers may
    still pass it (the FaaS template used to), so keep the process alive and
    only warn; the deployment flow is responsible for injecting a real public
    URL via ``VEADK_A2A_PUBLIC_URL``.
    """
    normalized = (url or "").strip().rstrip("/")
    if not normalized:
        return ""
    if normalized.startswith("0.0.0.0"):
        logger.warning(
            "AgentCard URL %r is a bind address, not a public URL. "
            "A2A clients will not be able to reach the agent; configure "
            "VEADK_A2A_PUBLIC_URL or pass a public URL.",
            normalized,
        )
    return normalized


def get_agent_card(
    agent: Agent,
    url: str,
    version: str = VERSION,
    provider: str = "veadk",
    compat_v0_3: bool = True,
    *,
    push_notifications: bool = False,
    extensions: tuple[str, ...] = (),
    extended_card: bool = False,
    security_schemes: tuple[A2ASecurityScheme, ...] = (),
    security_requirements: tuple[dict[str, tuple[str, ...]], ...] = (),
    signer=None,
) -> AgentCard:
    public_url = _normalize_public_url(url)
    agent_provider = AgentProvider(organization=provider, url="")
    # ``VeA2AServer`` always runs ``A2aAgentExecutor``, whose
    # ``DefaultRequestHandler`` serves ``message/stream`` for both the 0.3 and
    # 1.0 JSON-RPC bindings.  Advertise it so 1.0 clients that honour the card
    # do not silently downgrade to non-streaming ``message/send``.
    agent_capabilities = AgentCapabilities(
        streaming=True,
        push_notifications=push_notifications,
        extended_agent_card=extended_card,
        extensions=[
            AgentExtension(
                uri=uri,
                description="VeADK A2A extension",
                required=True,
                params={},
            )
            for uri in extensions
        ],
    )
    agent_skills = [
        AgentSkill(
            id="0",
            name="chat",
            description="Basically chat with user.",
            tags=["chat", "talk"],
        )
    ]
    supported_interfaces = []
    if compat_v0_3:
        # Keep the legacy interface first: clients that do not implement the
        # SDK's version preference (including hand-written v0.3 clients) read
        # the first entry.  The SDK client itself always prefers 1.0.
        supported_interfaces.append(
            AgentInterface(
                url=public_url,
                protocol_binding="JSONRPC",
                protocol_version="0.3",
            )
        )
    supported_interfaces.append(
        AgentInterface(
            url=public_url,
            protocol_binding="JSONRPC",
            protocol_version="1.0",
        )
    )
    agent_card = AgentCard(
        capabilities=agent_capabilities,
        description=agent.description,
        name=agent.name,
        default_input_modes=["text"],
        default_output_modes=["text"],
        provider=agent_provider,
        skills=agent_skills,
        supported_interfaces=supported_interfaces,
        version=version,
        security_schemes={
            scheme.scheme_id: scheme.to_proto() for scheme in security_schemes
        },
        security_requirements=security_requirements_to_proto(security_requirements),
    )
    if signer is not None:
        agent_card = signer(agent_card)
    return agent_card
