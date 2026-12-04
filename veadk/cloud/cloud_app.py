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

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from uuid import uuid4

import httpx
from a2a.client import A2ACardResolver, ClientCallContext, ClientConfig, ClientFactory
from a2a.types import (
    AgentCard,
    AgentCapabilities,
    AgentInterface,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamResponse,
)
from google.protobuf.json_format import MessageToDict

from veadk.config import getenv
from veadk.utils.logger import get_logger
from veadk.integrations.ve_faas.ve_faas import VeFaaS

logger = get_logger(__name__)

_AGENT_CARD_PATHS = (
    "/.well-known/agent-card.json",
    "/.well-known/agent.json",
)


@dataclass
class CloudPart:
    """Lightweight A2A text part that keeps the historical ``.root`` access."""

    text: str = ""
    raw: bytes = b""
    url: str = ""
    metadata: dict[str, Any] | None = None
    filename: str = ""
    media_type: str = ""

    @property
    def root(self) -> "CloudPart":
        return self

    def __str__(self) -> str:
        return self.text


@dataclass
class CloudMessage:
    """VeADK-owned response wrapper for :meth:`CloudApp.message_send`.

    a2a-sdk 1.x exposes a flat Protobuf ``Part`` and no Pydantic ``.root``.
    The official tutorial and the FaaS template use ``parts[0].root.text``,
    so this wrapper exposes both the historical and the new access style:
    ``parts[0].root.text`` and ``parts[0].text``.
    """

    message_id: str = ""
    role: str = "agent"
    parts: list[CloudPart] = field(default_factory=list)
    context_id: str = ""
    task_id: str = ""
    metadata: dict[str, Any] | None = None
    reference_task_ids: list[str] = field(default_factory=list)

    @property
    def messageId(self) -> str:
        return self.message_id

    @property
    def text(self) -> str:
        return "".join(part.text for part in self.parts)

    def __str__(self) -> str:
        return self.text

    @classmethod
    def from_message(cls, message: Message) -> "CloudMessage":
        return cls(
            message_id=message.message_id,
            role="agent" if message.role == Role.ROLE_AGENT else "user",
            parts=[
                CloudPart(
                    text=part.text,
                    raw=part.raw,
                    url=part.url,
                    metadata=(
                        MessageToDict(part.metadata)
                        if part.HasField("metadata")
                        else None
                    ),
                    filename=part.filename,
                    media_type=part.media_type,
                )
                for part in message.parts
            ],
            context_id=message.context_id,
            task_id=message.task_id,
            metadata=(
                MessageToDict(message.metadata)
                if message.HasField("metadata")
                else None
            ),
            reference_task_ids=list(message.reference_task_ids),
        )

    @classmethod
    async def from_stream(
        cls, stream: AsyncIterator[StreamResponse]
    ) -> "CloudMessage | None":
        """Reduce a non-streaming ``StreamResponse`` to the historical shape.

        ``message_send`` has always used non-streaming ``message/send``: a
        ``Message`` is returned directly, while a ``Task`` is reduced to the
        last agent message in its history (or ``None`` when there is none).
        """
        async for chunk in stream:
            if chunk.HasField("message"):
                return cls.from_message(chunk.message)
            if chunk.HasField("task"):
                task = chunk.task
                agent_messages = [
                    msg for msg in reversed(task.history) if msg.role == Role.ROLE_AGENT
                ]
                return cls.from_message(agent_messages[0]) if agent_messages else None
        return None


class CloudApp:
    """Represents a deployed cloud agent application on Volcengine FaaS platform.

    This class facilitates interaction with the deployed agent via A2A protocol,
    supports self-management like update and delete, and handles endpoint resolution.

    It uses HTTP client for async communications.

    Attributes:
        vefaas_application_name (str): Name of the VeFaaS application. Defaults to "".
        vefaas_endpoint (str): URL for accessing the application. Resolved if not provided.
        vefaas_application_id (str): Unique identifier of the application. Defaults to "".
        use_agent_card (bool | None): Card resolution mode. ``None`` (default)
            resolves the card from both well-known paths and lets the SDK pick
            the best interface (preferring 1.0), falling back to the historical
            v0.3-only card when no card is served. ``True`` requires a card;
            ``False`` never fetches one.
        httpx_client (httpx.AsyncClient): Async HTTP client for requests.

    Note:
        At least one of name, endpoint, or ID must be provided during init.
        Agent card mode fetches card from the endpoint's public path.
        Proxies follow the VeFaaS SDK: use the endpoint's HTTP(S) proxy variable,
        preferring uppercase over lowercase. ALL_PROXY, NO_PROXY, and system
        proxy settings are not used.

    Examples:
        ```python
        from veadk.cloud.cloud_app import CloudApp
        app = CloudApp(vefaas_endpoint="https://my-agent.volcengine.com")
        response = await app.message_send("Query", "session-1", "user-123")
        print(response.message_id)
        ```
    """

    def __init__(
        self,
        vefaas_application_name: str = "",
        vefaas_endpoint: str = "",
        vefaas_application_id: str = "",
        use_agent_card: bool | None = None,
        tenant: str = "",
    ):
        """Initializes the CloudApp with VeFaaS application details.

        Sets attributes, validates inputs, resolves endpoint if missing, and creates HTTP client.

        Args:
            vefaas_application_name (str, optional): Application name for lookup. Defaults to "".
            vefaas_endpoint (str, optional): Direct endpoint URL. Defaults to "".
            vefaas_application_id (str, optional): Application ID for lookup. Defaults to "".
            use_agent_card (bool | None): Card resolution mode. ``None`` (default)
                resolves the card and falls back to the historical v0.3-only
                card; ``True`` requires a card; ``False`` never fetches one.
            tenant (str): Optional A2A tenant identifier attached to every
                request. Empty (default) sends no tenant.

        Returns:
            None

        Raises:
            ValueError: If no app identifiers provided or endpoint lacks http/https prefix.

        Note:
            Logs info if agent card mode enabled.
            Endpoint is fetched via _get_vefaas_endpoint if not set.

        Examples:
            ```python
            app = CloudApp(vefaas_application_id="app-123", use_agent_card=True)
            ```
        """
        self.vefaas_endpoint = vefaas_endpoint
        self.vefaas_application_id = vefaas_application_id
        self.vefaas_application_name = vefaas_application_name
        self.use_agent_card = use_agent_card
        self.tenant = tenant
        self._resolved_card: AgentCard | None = None

        # vefaas must be set one of three
        if (
            not vefaas_endpoint
            and not vefaas_application_id
            and not vefaas_application_name
        ):
            raise ValueError(
                "VeFaaS CloudAPP must be set one of endpoint, application_id, or application_name."
            )

        if not vefaas_endpoint:
            self.vefaas_endpoint = self._get_vefaas_endpoint()

        if (
            self.vefaas_endpoint
            and not self.vefaas_endpoint.startswith("http")
            and not self.vefaas_endpoint.startswith("https")
        ):
            raise ValueError(
                f"Invalid endpoint: {vefaas_endpoint}. The endpoint must start with `http` or `https`."
            )

        if use_agent_card:
            logger.info(
                "Use agent card to invoke agent. The agent endpoint will use the `url` in the agent card."
            )

        scheme = httpx.URL(self.vefaas_endpoint).scheme
        proxy = (
            os.getenv(f"{scheme.upper()}_PROXY") or os.getenv(f"{scheme}_proxy") or None
        )
        # An explicit transport prevents HTTPX from loading unrelated proxies
        # while retaining environment-based certificate configuration
        self.httpx_client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(proxy=proxy)
        )

    def _get_vefaas_endpoint(
        self,
        volcengine_ak: str = getenv(
            "VOLCENGINE_ACCESS_KEY", "", allow_false_values=True
        ),
        volcengine_sk: str = getenv(
            "VOLCENGINE_SECRET_KEY", "", allow_false_values=True
        ),
    ) -> str:
        """Fetches the application endpoint from VeFaaS details if not directly provided.

        Uses VeFaaS client to get app info and parse CloudResource JSON for URL.

        Args:
            volcengine_ak (str, optional): Volcengine access key. Defaults to env var.
            volcengine_sk (str, optional): Volcengine secret key. Defaults to env var.

        Returns:
            str: The system URL from CloudResource or empty string on failure.

        Raises:
            ValueError: If application not found by ID or name.

        Note:
            Logs warning if JSON parsing fails; returns empty on error.
            Called during init if endpoint missing.

        Examples:
            ```python
            endpoint = app._get_vefaas_endpoint("custom-ak", "custom-sk")
            ```
        """
        from veadk.integrations.ve_faas.ve_faas import VeFaaS

        vefaas_client = VeFaaS(access_key=volcengine_ak, secret_key=volcengine_sk)

        app = vefaas_client.get_application_details(
            app_id=self.vefaas_application_id,
            app_name=self.vefaas_application_name,
        )

        if not app:
            raise ValueError(
                f"VeFaaS CloudAPP with application_id `{self.vefaas_application_id}` or application_name `{self.vefaas_application_name}` not found."
            )

        try:
            cloud_resource = json.loads(app["CloudResource"])
            vefaas_endpoint = cloud_resource["framework"]["url"]["system_url"]
        except Exception as e:
            logger.warning(f"VeFaaS cloudAPP could not get endpoint. Error: {e}")
            vefaas_endpoint = ""
        return vefaas_endpoint

    def _get_vefaas_application_id_by_name(self) -> str:
        """Retrieves the application ID using the configured name.

        Instantiates VeFaaS client and queries by name.

        Returns:
            str: The found application ID.

        Raises:
            ValueError: If vefaas_application_name is not set.

        Note:
            Uses default environment credentials.
            Internal method for ID resolution.

        Examples:
            ```python
            app.vefaas_application_name = "my-app"
            id = app._get_vefaas_application_id_by_name()
            ```
        """
        if not self.vefaas_application_name:
            raise ValueError(
                "VeFaaS CloudAPP must be set application_name to get application_id."
            )
        from veadk.integrations.ve_faas.ve_faas import VeFaaS

        vefaas_client = VeFaaS(
            access_key=getenv("VOLCENGINE_ACCESS_KEY"),
            secret_key=getenv("VOLCENGINE_SECRET_KEY"),
        )
        vefaas_application_id = vefaas_client.find_app_id_by_name(
            self.vefaas_application_name
        )
        return vefaas_application_id

    def _legacy_v0_3_card(self) -> AgentCard:
        """Return the historical minimal v0.3 card.

        This is the pre-1.4 default-mode card.  It is kept as the fallback so
        endpoints that do not publish an agent card keep working exactly as
        before.
        """
        return AgentCard(
            name="cloud_app",
            description="CloudApp default endpoint",
            version="1.0.0",
            supported_interfaces=[
                AgentInterface(
                    url=self.vefaas_endpoint,
                    protocol_binding="JSONRPC",
                    protocol_version="0.3",
                )
            ],
            capabilities=AgentCapabilities(),
            default_input_modes=["text"],
            default_output_modes=["text"],
            skills=[],
        )

    async def _resolve_agent_card(self) -> AgentCard | None:
        """Resolve the agent card from both well-known paths.

        a2a-sdk 1.x publishes ``/.well-known/agent-card.json`` while 0.3.x
        used ``/.well-known/agent.json``.  Try the current path first, then the
        legacy one, so a v0.3-only peer is still discovered.  A successful
        resolution is cached on the instance; failures are not cached so a
        transient error can recover on the next call.
        """
        if self._resolved_card is not None:
            return self._resolved_card

        resolver = A2ACardResolver(
            httpx_client=self.httpx_client, base_url=self.vefaas_endpoint
        )
        errors: list[str] = []
        for path in _AGENT_CARD_PATHS:
            try:
                card = await resolver.get_agent_card(relative_card_path=path)
            except Exception as e:  # noqa: BLE001 - fall back to the next path
                errors.append(f"{path}: {e}")
                continue
            self._resolved_card = card
            return card

        logger.debug(
            "Agent card resolution failed for %s: %s",
            self.vefaas_endpoint,
            errors,
        )
        return None

    async def _get_a2a_client(self):
        """Constructs an A2A client configured for this cloud app.

        ``use_agent_card`` controls card resolution:

        * ``None`` (default, "auto"): resolve the card from both well-known
          paths and let the SDK select the best interface.  The SDK prefers
          1.0, so a dual-stack or 1.0-only peer is reached over 1.0 while a
          v0.3-only peer is reached over 0.3.  If no card is published, fall
          back to the historical v0.3-only card so existing deployments keep
          working.
        * ``True``: require a card.  Both paths are tried; if neither works a
          ``ValueError`` is raised.
        * ``False``: never fetch a card; always use the historical v0.3-only
          card.

        Returns:
            A ready-to-use a2a client.

        Note:
            The shared ``httpx_client`` is passed through ``ClientConfig``;
            the SDK marks it shared and never closes it.  Callers close it via
            :meth:`aclose` or ``async with``.
        """
        if self.use_agent_card is False:
            card = self._legacy_v0_3_card()
        else:
            card = await self._resolve_agent_card()
            if card is None:
                if self.use_agent_card is True:
                    raise ValueError(
                        "Could not resolve an agent card from "
                        f"{self.vefaas_endpoint}; set use_agent_card=False to "
                        "force the legacy v0.3 card."
                    )
                card = self._legacy_v0_3_card()

        client = ClientFactory(
            ClientConfig(httpx_client=self.httpx_client, streaming=False)
        ).create(card)
        if self.tenant:
            from veadk.a2a.tenant import apply_tenant

            client = apply_tenant(client, self.tenant)
        return client

    def update_self(
        self,
        path: str,
        volcengine_ak: str = getenv(
            "VOLCENGINE_ACCESS_KEY", "", allow_false_values=True
        ),
        volcengine_sk: str = getenv(
            "VOLCENGINE_SECRET_KEY", "", allow_false_values=True
        ),
    ):
        """Updates the configuration of this cloud application.

        Currently a placeholder; implementation pending.

        Args:
            volcengine_ak (str, optional): Access key for VeFaaS. Defaults to env var.
            volcengine_sk (str, optional): Secret key for VeFaaS. Defaults to env var.

        Returns:
            None

        Raises:
            ValueError: If access key or secret key missing.

        Examples:
            ```python
            app.update_self("ak", "sk")
            ```
        """
        if not volcengine_ak or not volcengine_sk:
            raise ValueError("Volcengine access key and secret key must be set.")

        if not self.vefaas_application_id:
            self.vefaas_application_id = self._get_vefaas_application_id_by_name()

        vefaas_client = VeFaaS(access_key=volcengine_ak, secret_key=volcengine_sk)

        try:
            vefaas_application_url, app_id, function_id = (
                vefaas_client._update_function_code(
                    application_name=self.vefaas_application_name,
                    path=path,
                )
            )
            self.vefaas_endpoint = vefaas_application_url
            self.vefaas_application_id = app_id
            logger.info(
                f"Cloud app {self.vefaas_application_name} updated successfully."
            )
        except Exception as e:
            raise ValueError(f"Failed to update cloud app. Error: {e}")

    def delete_self(
        self,
        volcengine_ak: str = getenv(
            "VOLCENGINE_ACCESS_KEY", "", allow_false_values=True
        ),
        volcengine_sk: str = getenv(
            "VOLCENGINE_SECRET_KEY", "", allow_false_values=True
        ),
    ):
        """Deletes this cloud application after interactive confirmation.

        Issues delete to VeFaaS and polls for completion.

        Args:
            volcengine_ak (str, optional): Access key. Defaults to env var.
            volcengine_sk (str, optional): Secret key. Defaults to env var.

        Returns:
            None

        Raises:
            ValueError: If credentials not provided.

        Note:
            Fetches ID if not set using name.
            Polls every 3 seconds until app no longer exists.
            Prints status messages.

        Examples:
            ```python
            app.delete_self()
            ```
        """
        if not volcengine_ak or not volcengine_sk:
            raise ValueError("Volcengine access key and secret key must be set.")

        if not self.vefaas_application_id:
            self.vefaas_application_id = self._get_vefaas_application_id_by_name()

        confirm = input(
            f"Confirm delete cloud app {self.vefaas_application_id}? (y/N): "
        )
        if confirm.lower() != "y":
            print("Delete cancelled.")
            return
        else:
            from veadk.integrations.ve_faas.ve_faas import VeFaaS

            vefaas_client = VeFaaS(access_key=volcengine_ak, secret_key=volcengine_sk)
            vefaas_client.delete(self.vefaas_application_id)
            print(
                f"Cloud app {self.vefaas_application_id} delete request has been sent to VeFaaS"
            )
            while True:
                try:
                    id = self._get_vefaas_application_id_by_name()
                    if not id:
                        break
                    time.sleep(3)
                except Exception as _:
                    break
            print("Delete application done.")

    async def message_send(
        self, message: str, session_id: str, user_id: str, timeout: float = 600.0
    ) -> CloudMessage | None:
        """Sends a user message to the cloud agent and retrieves the response.

        The public signature is unchanged.  The return value is a VeADK-owned
        ``CloudMessage`` wrapper that supports both the historical
        ``parts[0].root.text`` and the a2a 1.x ``parts[0].text`` access.

        Args:
            message (str): Text content of the user message.
            session_id (str): Identifier for the conversation session.
            user_id (str): Identifier for the user.
            timeout (float): Maximum wait time in seconds. Defaults to 600.0.

        Returns:
            CloudMessage | None: Assistant response message or None if an
            error occurs.

        Note:
            Uses a non-streaming ``message/send``.  A ``Task`` response is
            reduced to the last agent message in its history, matching the
            pre-1.4 behavior.

        Examples:
            ```python
            response = await app.message_send("What is AI?", "chat-1", "user-1", timeout=300)
            print(response.parts[0].root.text)
            ```
        """
        try:
            a2a_client = await self._get_a2a_client()
            message_send_request = SendMessageRequest(
                message=Message(
                    message_id=uuid4().hex,
                    role=Role.ROLE_USER,
                    parts=[Part(text=message)],
                ),
                metadata={"user_id": user_id, "session_id": session_id},
            )

            result = await CloudMessage.from_stream(
                a2a_client.send_message(
                    message_send_request,
                    context=ClientCallContext(timeout=timeout),
                )
            )

            logger.debug(
                f"Message sent to cloud app {self.vefaas_application_name} "
                f"with response: {result}"
            )
            return result
        except Exception as e:
            logger.error(f"Failed to send message to cloud app. Error: {e}")
            return None

    async def aclose(self) -> None:
        """Close the shared HTTP client if it is still open."""
        if not self.httpx_client.is_closed:
            await self.httpx_client.aclose()

    async def close(self) -> None:
        """Alias of :meth:`aclose` for callers that use ``close()``."""
        await self.aclose()

    async def __aenter__(self) -> "CloudApp":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()


def get_message_id(message: Message | CloudMessage):
    """Extracts the unique ID from an A2A message or CloudMessage.

    Checks for both the legacy 'messageId' and the current 'message_id'.

    Args:
        message: The A2A message or CloudMessage instance.

    Returns:
        str: The message identifier.
    """
    if getattr(message, "messageId", None):
        # Compatible with the messageId of the old a2a-python version (<0.3.0)
        return message.messageId  # type: ignore
    return message.message_id
