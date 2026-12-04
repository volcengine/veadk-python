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

"""Push-notification delivery for the VeADK A2A server.

The A2A spec marks push-URL screening as SHOULD: a client can ask the server to
POST to an arbitrary URL, so the default validator rejects loopback, private
and link-local targets.  Set ``push_allow_private_url`` only in tests.
"""

from __future__ import annotations


import httpx
from a2a.plugins.manager import PluginManager
from a2a.server.context import ServerCallContext
from a2a.server.tasks import (
    BasePushNotificationSender,
    PushNotificationConfigStore,
)
from a2a.types import TaskPushNotificationConfig
from a2a.utils.push_url_validator import validate_push_notification_url

from veadk.a2a.config import A2AServerConfig
from veadk.utils.logger import get_logger

logger = get_logger(__name__)

_PUSH_TIMEOUT_SECONDS = 10.0


def build_push_url_validator(config: A2AServerConfig):
    """Build the async push-URL validator.

    The SDK ships an RFC-6598-aware SSRF screen.  ``push_allow_private_url``
    disables it so local webhook receivers can be used in tests; production
    should leave it off.
    """
    if not config.push_enabled:
        return None
    if config.push_allow_private_url:
        return None
    return validate_push_notification_url


class DefaultingPushNotificationConfigStore(PushNotificationConfigStore):
    """Wrap a config store and add a server-wide default webhook.

    A2A clients normally register one webhook per task.  VeADK deployments
    usually want every task delivered to one operations endpoint, so this
    wrapper returns the default config when the task has no explicit one.
    Explicit per-task configs always win.
    """

    def __init__(
        self,
        inner: PushNotificationConfigStore,
        default_url: str,
        token: str = "",
    ) -> None:
        self._inner = inner
        self._default_url = default_url
        self._token = token

    async def initialize(self) -> None:
        """Initialize the wrapped store when it supports initialization."""
        initializer = getattr(self._inner, "initialize", None)
        if initializer is not None:
            await initializer()

    async def set_info(
        self,
        task_id: str,
        notification_config: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig | None:
        return await self._inner.set_info(task_id, notification_config, context)

    async def get_info(
        self, task_id: str, context: ServerCallContext
    ) -> list[TaskPushNotificationConfig]:
        return await self._inner.get_info(task_id, context)

    async def get_info_for_dispatch(
        self, task_id: str
    ) -> list[TaskPushNotificationConfig]:
        infos = await self._inner.get_info_for_dispatch(task_id)
        if infos:
            return infos
        if not self._default_url:
            return []
        return [
            TaskPushNotificationConfig(
                id=f"veadk-default-{task_id[:8]}",
                task_id=task_id,
                url=self._default_url,
                token=self._token,
            )
        ]

    async def delete_info(
        self,
        task_id: str,
        context: ServerCallContext,
        config_id: str | None = None,
    ) -> None:
        await self._inner.delete_info(task_id, context, config_id)


def build_push_sender(
    config: A2AServerConfig,
    config_store: PushNotificationConfigStore | None,
    plugins: PluginManager | None,
) -> BasePushNotificationSender | None:
    """Build the SDK push sender, or ``None`` when push is off."""
    if not config.push_enabled or config_store is None:
        return None
    client = httpx.AsyncClient(
        timeout=_PUSH_TIMEOUT_SECONDS,
        follow_redirects=False,
    )
    return BasePushNotificationSender(
        httpx_client=client,
        config_store=config_store,
        push_url_validator=build_push_url_validator(config),
        plugins=plugins,
    )
