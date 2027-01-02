# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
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

"""Measurement-level session attribution, independent of recording spans."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import context as context_api
from opentelemetry.util.types import AttributeValue

_SESSION_KEY = context_api.create_key("veadk_metric_session")
# Omitted IDs use the current context; explicit None must never inherit it.
CURRENT_SESSION = object()


def session_metrics_enabled() -> bool:
    """Read the opt-in flag without initializing tracing during module import."""
    # Delay settings import to avoid the config/exporter initialization cycle.
    from veadk.config import settings

    return settings.opentelemetry_config.metrics_session_enabled


def with_metric_session(
    otel_context: context_api.Context, session_id: str | None
) -> context_api.Context:
    """Return ADK's resume context with its own session, including no session."""
    # Setting None masks an outer session when the next run has no session ID.
    return context_api.set_value(_SESSION_KEY, session_id, context=otel_context)


def current_metric_session() -> str | None:
    """Return the nonempty session ID in the active OpenTelemetry context."""
    value = context_api.get_value(_SESSION_KEY)
    return value if isinstance(value, str) and value else None


@contextmanager
def bind_metric_session(session_id: str | None) -> Iterator[None]:
    """Attach a session temporarily and restore the prior context on every exit."""
    token = context_api.attach(
        with_metric_session(context_api.get_current(), session_id)
    )
    try:
        yield
    finally:
        context_api.detach(token)


def metric_attributes(
    attributes: Mapping[str, AttributeValue], *, session_id: object = CURRENT_SESSION
) -> dict[str, AttributeValue]:
    """Copy measurement labels and enrich them when session attribution is enabled."""
    # Recorders can reuse their labels; enrichment must not mutate their input.
    result = dict(attributes)
    if session_metrics_enabled():
        value = (
            current_metric_session() if session_id is CURRENT_SESSION else session_id
        )
        if isinstance(value, str) and value:
            result["session_id"] = value
    return result
