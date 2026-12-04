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

"""Plugin manager wiring for the VeADK A2A server."""

from __future__ import annotations

from a2a.plugins import PluginManager, SequentialPluginManager
from a2a.plugins.otel import OpenTelemetryPlugin

from veadk.a2a.config import A2AServerConfig
from veadk.utils.logger import get_logger

logger = get_logger(__name__)


def build_plugin_manager(config: A2AServerConfig) -> PluginManager | None:
    """Build the A2A plugin manager.

    Only the OpenTelemetry plugin is wired today; the manager is the extension
    point for future request/task hooks.  The application owns the OTel tracer
    provider and exporter; the plugin only creates spans.
    """
    if not config.otel_enabled:
        return None
    logger.info("A2A OpenTelemetry plugin enabled")
    return SequentialPluginManager(OpenTelemetryPlugin())
