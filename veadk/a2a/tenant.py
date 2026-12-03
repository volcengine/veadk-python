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

"""Client-side tenant routing for A2A."""

from __future__ import annotations

from typing import TypeVar

from a2a.client.transports.tenant_decorator import TenantTransportDecorator

T = TypeVar("T")


def apply_tenant(client: T, tenant: str) -> T:
    """Attach a tenant to every request made by an A2A client.

    ``tenant`` is an opaque routing identifier in A2A 1.0 (spec 4.4.6); the
    server decides how to use it.  An empty tenant leaves the client untouched.
    """
    if not tenant:
        return client
    transport = getattr(client, "_transport", None)
    if transport is None:
        raise ValueError("The A2A client does not expose a transport to decorate")
    # Unwrap any previous decorator so repeated resolution does not nest
    # decorators (the shared client is cached and ``_ensure_resolved`` runs
    # for every invocation).
    base = getattr(transport, "_base", transport)
    client._transport = TenantTransportDecorator(base, tenant)  # noqa: SLF001
    return client
