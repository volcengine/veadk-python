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

"""Task, event and push-config stores for the VeADK A2A server.

Without ``database_url`` the server uses in-memory stores, which is the
historical single-process behaviour.  With ``database_url`` the server uses the
SDK's versioned SQLAlchemy stores, which give multi-replica task visibility and
cross-replica streaming.  Volcano Engine AIDAP Serverless PostgreSQL is the
default backing service (``postgresql+asyncpg``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from a2a.server.cluster import (
    DatabaseTaskEventStream,
    TaskEventStream,
    VersionedTaskStore,
    VersionedDatabaseTaskStore,
)
from a2a.server.context import ServerCallContext
from a2a.server.owner_resolver import OwnerResolver
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.tasks import (
    DatabasePushNotificationConfigStore,
    InMemoryPushNotificationConfigStore,
    InMemoryTaskStore,
    PushNotificationConfigStore,
    TaskStore,
)
from a2a.types import ListTasksRequest, ListTasksResponse, Task
from starlette.requests import Request

from veadk.a2a.config import A2AServerConfig
from veadk.a2a.push import DefaultingPushNotificationConfigStore
from veadk.utils.logger import get_logger

logger = get_logger(__name__)


def normalize_database_url(url: str) -> str:
    """Normalise an AIDAP connection string for ``asyncpg``.

    AIDAP returns ``...?sslmode=require&channel_binding=require``.  ``asyncpg``
    does not accept ``channel_binding`` and SQLAlchemy expects ``ssl`` rather
    than ``sslmode``, so rewrite both.
    """
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    query = dict(parsed.query)
    query.pop("channel_binding", None)
    if "sslmode" in query:
        query["ssl"] = query.pop("sslmode")
    return parsed.set(query=query).render_as_string(hide_password=False)


def make_owner_resolver(tenant_header: str = "") -> OwnerResolver:
    """Build an owner resolver that scopes tasks by caller and tenant."""

    def resolve(context: ServerCallContext) -> str:
        user = getattr(context.user, "user_name", "") or ""
        tenant = context.tenant or ""
        if not tenant and tenant_header:
            headers = context.state.get("headers") or {}
            tenant = headers.get(tenant_header, "")
        if tenant:
            return f"{user}|{tenant}"
        return user

    return resolve


class VeServerCallContextBuilder(DefaultServerCallContextBuilder):
    """Context builder that falls back to a tenant header.

    JSON-RPC and REST set ``ServerCallContext.tenant`` from the request.  A
    plain header fallback keeps tenant routing available to clients that cannot
    set the field (for example older proxies).
    """

    def __init__(self, tenant_header: str = "") -> None:
        super().__init__()
        self.tenant_header = tenant_header

    def build(self, request: Request) -> ServerCallContext:
        context = super().build(request)
        if not context.tenant and self.tenant_header:
            context.tenant = request.headers.get(self.tenant_header, "")
        return context


class OwnerScopedInMemoryTaskStore(TaskStore):
    """In-memory store that enforces per-owner task isolation.

    ``InMemoryTaskStore`` is a shared dictionary, so without this wrapper any
    caller could read any task.  The owner key is the value returned by the
    configured resolver (user plus tenant); unauthenticated callers all share
    the empty owner, preserving the historical single-tenant behaviour.
    """

    def __init__(self, owner_resolver: OwnerResolver) -> None:
        # The inner store must use the same tenant-aware resolver so it
        # filters by owner *before* paginating.  Filtering after pagination
        # would return an empty first page (with a next-page token) when the
        # caller has more than ``page_size`` tasks in another tenant.
        self._inner = InMemoryTaskStore(owner_resolver=owner_resolver)
        self._owners: dict[str, str] = {}
        self._owner_resolver = owner_resolver

    def _owner(self, context: ServerCallContext | None) -> str:
        if context is None:
            return ""
        return self._owner_resolver(context)

    @staticmethod
    def _context(context: ServerCallContext | None) -> ServerCallContext:
        return context or ServerCallContext()

    async def save(self, task: Task, context: ServerCallContext | None = None) -> None:
        await self._inner.save(task, self._context(context))
        self._owners[task.id] = self._owner(context)

    async def get(
        self, task_id: str, context: ServerCallContext | None = None
    ) -> Task | None:
        owner = self._owner(context)
        if self._owners.get(task_id, owner) != owner:
            return None
        return await self._inner.get(task_id, self._context(context))

    async def list(
        self,
        params: ListTasksRequest,
        context: ServerCallContext | None = None,
    ) -> ListTasksResponse:
        # The inner store already scopes and paginates by owner.
        return await self._inner.list(params, self._context(context))

    async def delete(
        self, task_id: str, context: ServerCallContext | None = None
    ) -> None:
        owner = self._owner(context)
        if self._owners.get(task_id, owner) != owner:
            return
        await self._inner.delete(task_id, self._context(context))
        self._owners.pop(task_id, None)


@dataclass
class A2AStores:
    """Stores required by one ``VeA2AServer`` instance."""

    task_store: TaskStore | VersionedTaskStore
    event_stream: TaskEventStream | None = None
    push_config_store: PushNotificationConfigStore | None = None
    engine: Any | None = None
    _initialized: bool = field(default=False, repr=False)

    async def initialize(self) -> None:
        if self._initialized:
            return
        if self.engine is not None:
            await self.task_store.initialize()
            if self.event_stream is not None:
                await self.event_stream.initialize()
            if self.push_config_store is not None:
                await self.push_config_store.initialize()
        self._initialized = True

    async def close(self) -> None:
        if self.engine is not None:
            await self.engine.dispose()
            self.engine = None


def build_stores(config: A2AServerConfig) -> A2AStores:
    """Build task/event/push stores from config."""
    owner_resolver = make_owner_resolver(config.tenant_header)
    if not config.database_url:
        task_store: TaskStore | VersionedTaskStore = OwnerScopedInMemoryTaskStore(
            owner_resolver
        )
        push_store: PushNotificationConfigStore | None = None
        if config.push_enabled:
            push_store = DefaultingPushNotificationConfigStore(
                InMemoryPushNotificationConfigStore(),
                config.push_webhook_url or "",
            )
        return A2AStores(
            task_store=task_store,
            event_stream=None,
            push_config_store=push_store,
        )

    from veadk.integrations.mpa.managed.database import postgres_engine

    engine = postgres_engine(normalize_database_url(config.database_url))
    task_store = VersionedDatabaseTaskStore(
        engine=engine,
        create_table=True,
        owner_resolver=owner_resolver,
    )
    event_stream: TaskEventStream | None = DatabaseTaskEventStream(
        engine=engine,
        create_table=True,
    )
    push_store = None
    if config.push_enabled:
        push_store = DefaultingPushNotificationConfigStore(
            DatabasePushNotificationConfigStore(
                engine=engine,
                create_table=True,
                encryption_key=config.push_encryption_key,
                owner_resolver=owner_resolver,
            ),
            config.push_webhook_url or "",
        )
    return A2AStores(
        task_store=task_store,
        event_stream=event_stream,
        push_config_store=push_store,
        engine=engine,
    )
