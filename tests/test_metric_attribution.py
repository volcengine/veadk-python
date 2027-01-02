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

"""VeADK metric identity through an unchanged standard OTLP exporter."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from opentelemetry import metrics as metrics_api
from opentelemetry.exporter.otlp.proto.common.metrics_encoder import encode_metrics
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import _internal as metrics_internal
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceResponse,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, MetricExportResult
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.util._once import Once

from veadk.consts import default_request_headers
from veadk.tracing.telemetry import portal_metrics
from veadk.tracing.telemetry.metric_session import bind_metric_session
from veadk.tracing.telemetry.portal_metrics import PortalMetricRecorder


@pytest.fixture
def fresh_meter_provider(monkeypatch):
    proxy = metrics_internal._PROXY_METER_PROVIDER
    monkeypatch.setattr(metrics_internal, "_METER_PROVIDER", None)
    monkeypatch.setattr(metrics_internal, "_METER_PROVIDER_SET_ONCE", Once())
    monkeypatch.setattr(proxy, "_real_meter_provider", None)
    monkeypatch.setattr(proxy, "_meters", [])
    yield
    provider = metrics_internal._METER_PROVIDER
    if isinstance(provider, MeterProvider):
        provider.shutdown()


@pytest.fixture(params=[False, True])
def session_attribution(request, monkeypatch):
    from veadk.config import settings

    monkeypatch.setattr(
        settings.opentelemetry_config, "metrics_session_enabled", request.param
    )
    with bind_metric_session("ambient-session"):
        yield request.param


@pytest.mark.parametrize("late_provider", [False, True])
@pytest.mark.parametrize(
    "operation",
    ["llm", "tool", "skill", "download", "load", "ttft", "tpot", "generation"],
)
def test_labels_reach_standard_otlp_exporter(
    fresh_meter_provider, session_attribution, monkeypatch, late_provider, operation
):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    if not late_provider:
        metrics_api.set_meter_provider(provider)
    recorder = PortalMetricRecorder(name="test-standard-labels")
    if late_provider:
        metrics_api.set_meter_provider(provider)
    attributes = {
        "model": "test-model",
        "veadk_source": "old",
        "veadk_version": 1,
        "user_agent": False,
    }
    original_attributes = attributes.copy()
    span = TracerProvider().get_tracer("test").start_span("test-operation")
    span.set_attributes({"gen_ai.tool.input": "abcd", "gen_ai.tool.output": "abcdefgh"})
    monkeypatch.setattr(
        portal_metrics.trace, "get_current_span", lambda *args, **kwargs: span
    )
    if operation == "llm":
        recorder.record_call_llm(
            SimpleNamespace(
                agent=SimpleNamespace(model_api_base="https://example.test"),
                run_config=None,
                session=SimpleNamespace(id="producer-session"),
            ),
            "event",
            LlmRequest(model="test-model"),
            LlmResponse(
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=11,
                    candidates_token_count=7,
                    cached_content_token_count=3,
                    total_token_count=18,
                )
            ),
        )
    elif operation == "tool":
        recorder.record_tool_call(
            SimpleNamespace(name="test-tool", custom_metadata={}), {}, None
        )
    elif operation == "skill":
        recorder.record_skill_call(span, "test-skill", "test-tool", None, "ok")
    elif operation == "download":
        recorder.record_skill_download(attributes)
    elif operation == "load":
        recorder.record_skill_load(attributes)
    elif operation == "ttft":
        recorder.record_model_ttft(0.1, model="test-model")
    elif operation == "tpot":
        recorder.record_model_tpot(0.2, model="test-model")
    else:
        recorder.record_model_generation_duration(
            0.3, model="test-model", session_id="producer-session"
        )

    data = reader.get_metrics_data()
    if operation == "generation" and not session_attribution:
        assert data is None
        return
    assert data is not None
    headers = default_request_headers()
    expected = {
        "veadk_source": headers["veadk-source"],
        "veadk_version": headers["veadk-version"],
        "user_agent": headers["User-Agent"],
    }
    if session_attribution:
        expected["session_id"] = (
            "producer-session"
            if operation in ("llm", "generation")
            else "ambient-session"
        )
    metrics = [
        m for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics
    ]
    assert metrics
    for metric in metrics:
        for point in metric.data.data_points:
            assert {k: point.attributes.get(k) for k in expected} == expected
            if not session_attribution:
                assert "session_id" not in point.attributes
            assert not any(
                k in point.attributes
                for k in ("x-byteapm-appkey", "X-Client-Request-Id", "x-is-encrypted")
            )
    if operation == "llm":
        tokens = next(m for m in metrics if m.name == "gen_ai.client.token.usage")
        assert {
            p.attributes["gen_ai_token_type"]: p.sum for p in tokens.data.data_points
        } == {"input": 11, "output": 7, "cache_read": 3}
    if operation in ("download", "load"):
        assert all(
            p.attributes["model"] == "test-model"
            for m in metrics
            for p in m.data.data_points
        )
    assert attributes == original_attributes
    assert metrics_api.get_meter_provider() is provider
    assert list(provider._sdk_config.metric_readers) == [reader]

    exporter = OTLPMetricExporter(endpoint="http://localhost:4319", insecure=True)
    try:
        with patch.object(
            exporter._client, "Export", return_value=ExportMetricsServiceResponse()
        ) as send:
            assert exporter.export(data) is MetricExportResult.SUCCESS
        assert send.call_args.kwargs["request"] == encode_metrics(data)
        assert type(exporter) is OTLPMetricExporter
    finally:
        exporter.shutdown()


def test_other_instrumentation_keeps_its_attributes(fresh_meter_provider):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    metrics_api.set_meter_provider(provider)
    PortalMetricRecorder(name="test-veadk")
    metrics_api.get_meter("google.adk").create_counter("other.library.count").add(
        2, {"keep": "value"}
    )
    data = reader.get_metrics_data()
    points = [
        p
        for r in data.resource_metrics
        for s in r.scope_metrics
        for m in s.metrics
        for p in m.data.data_points
    ]
    assert [(dict(p.attributes), p.value) for p in points] == [({"keep": "value"}, 2)]
