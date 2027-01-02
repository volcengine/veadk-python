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
from functools import cached_property

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from veadk.auth.veauth.apmplus_veauth import get_apmplus_token
from veadk.consts import (
    DEFAULT_APMPLUS_OTEL_EXPORTER_SERVICE_NAME,
    DEFAULT_COZELOOP_OTEL_EXPORTER_ENDPOINT,
    DEFAULT_COZELOOP_SPACE_NAME,
    DEFAULT_TLS_OTEL_EXPORTER_ENDPOINT,
    DEFAULT_TLS_OTEL_EXPORTER_REGION,
)
from veadk.integrations.ve_cozeloop.ve_cozeloop import VeCozeloop
from veadk.integrations.ve_tls.ve_tls import VeTLS
from veadk.utils.cloud_provider import (
    apmplus_otlp_endpoint,
    cloud_provider_from_env,
    default_region,
)


def _default_apmplus_otel_exporter_endpoint() -> str:
    provider = cloud_provider_from_env()
    return apmplus_otlp_endpoint(default_region(provider))


class OpenTelemetryConfig(BaseSettings):
    metrics_session_enabled: bool = Field(
        default=False,
        alias="OBSERVABILITY_OPENTELEMETRY_METRICS_SESSION_ENABLED",
        description="Add session_id to Portal and native ADK metrics for VeADK runs "
        "(high cardinality).",
    )
    trace_content: bool = Field(
        default=True,
        alias="OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT",
    )
    inmemory_enabled: bool = Field(
        default=True,
        alias="OBSERVABILITY_OPENTELEMETRY_INMEMORY_ENABLED",
    )
    inmemory_max_spans: int = Field(
        default=1024,
        ge=0,
        alias="OBSERVABILITY_OPENTELEMETRY_INMEMORY_MAX_SPANS",
    )
    inmemory_max_bytes: int = Field(
        default=16 * 1024 * 1024,
        ge=0,
        alias="OBSERVABILITY_OPENTELEMETRY_INMEMORY_MAX_BYTES",
    )


class APMPlusConfig(BaseSettings):
    otel_exporter_endpoint: str = Field(
        default_factory=_default_apmplus_otel_exporter_endpoint,
        alias="OBSERVABILITY_OPENTELEMETRY_APMPLUS_ENDPOINT",
    )

    otel_exporter_service_name: str = Field(
        default=DEFAULT_APMPLUS_OTEL_EXPORTER_SERVICE_NAME,
        alias="OBSERVABILITY_OPENTELEMETRY_APMPLUS_SERVICE_NAME",
    )

    @cached_property
    def otel_exporter_api_key(self) -> str:
        return (
            os.getenv("OBSERVABILITY_OPENTELEMETRY_APMPLUS_API_KEY", "").strip()
            or os.getenv("TENANT_APMPLUS_APPKEY", "").strip()
            or get_apmplus_token()
        )


class CozeloopConfig(BaseSettings):
    otel_exporter_endpoint: str = Field(
        default=DEFAULT_COZELOOP_OTEL_EXPORTER_ENDPOINT,
        alias="OBSERVABILITY_OPENTELEMETRY_COZELOOP_ENDPOINT",
    )

    otel_exporter_api_key: str = Field(
        default="", alias="OBSERVABILITY_OPENTELEMETRY_COZELOOP_API_KEY"
    )

    # TODO: auto fetching via AK/SK pair
    # @cached_property
    # def otel_exporter_api_key(self) -> str:
    #     pass

    @cached_property
    def otel_exporter_space_id(self) -> str:
        workspace_id = os.getenv(
            "OBSERVABILITY_OPENTELEMETRY_COZELOOP_SERVICE_NAME", ""
        )

        if not workspace_id:
            # create a default one
            workspace_id = VeCozeloop(self.otel_exporter_api_key).create_workspace(
                workspace_name=DEFAULT_COZELOOP_SPACE_NAME
            )

        return workspace_id


class TLSConfig(BaseSettings):
    otel_exporter_endpoint: str = Field(
        default=DEFAULT_TLS_OTEL_EXPORTER_ENDPOINT,
        alias="OBSERVABILITY_OPENTELEMETRY_TLS_ENDPOINT",
    )

    otel_exporter_region: str = Field(
        default=DEFAULT_TLS_OTEL_EXPORTER_REGION,
        alias="OBSERVABILITY_OPENTELEMETRY_TLS_REGION",
    )

    @cached_property
    def otel_exporter_topic_id(self) -> str:
        _topic_id = (
            os.getenv("OBSERVABILITY_OPENTELEMETRY_TLS_SERVICE_NAME")
            or VeTLS().get_trace_topic_id()
        )
        return _topic_id


class PrometheusConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OBSERVABILITY_PROMETHEUS_")

    pushgateway_url: str = ""

    pushgateway_username: str = ""

    pushgateway_password: str = ""
