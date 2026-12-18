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

import asyncio
import json
import sys
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from opentelemetry import context, metrics, trace
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.metrics._internal import _ProxyMeterProvider
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import SpanLimits, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON

from veadk.knowledgebase import KnowledgeBase
from veadk.knowledgebase.backends import vikingdb_knowledge_backend as viking
from veadk.knowledgebase.backends.base_backend import BaseKnowledgebaseBackend
from veadk.knowledgebase.entry import KnowledgebaseEntry

PROBE = "opentelemetry.instrumentation.volcenginesdk"
KEY = "suppress_viking_knowledge_instrumentation"
CLIENT = "knowledge_search_knowledge"
CLIENT_DURATION = "knowledge.client.operation.duration"
RETRIEVAL_DURATION = "gen_ai.retrieval.duration"


@pytest.fixture
def telemetry(monkeypatch):
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider(
        sampler=ALWAYS_ON,
        span_limits=SpanLimits(
            max_attributes=128,
            max_span_attributes=128,
            max_attribute_length=SpanLimits.UNSET,
            max_span_attribute_length=SpanLimits.UNSET,
        ),
        shutdown_on_exit=False,
    )
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setenv("OTEL_METRICS_EXEMPLAR_FILTER", "trace_based")
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: tracer_provider)
    monkeypatch.setattr(metrics, "get_meter_provider", lambda: meter_provider)
    monkeypatch.delitem(sys.modules, PROBE, raising=False)
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    monkeypatch.setattr(
        viking.VikingDBKnowledgeBackend, "model_post_init", lambda *_: None
    )

    def points():
        data = reader.get_metrics_data()
        rows = [
            (metric.name, point)
            for resource in (data.resource_metrics if data else [])
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in metric.data.data_points
        ]
        assert len(rows) == len(dict(rows)), "Multiple series for one operation"
        return dict(rows)

    yield exporter.get_finished_spans, points
    tracer_provider.shutdown()
    meter_provider.shutdown()


def kb(*, http=False, provider="volcengine"):
    return KnowledgeBase(
        backend="viking",
        backend_config=dict(
            index="actual",
            cloud_provider=provider,
            api_key="test" if http else None,
            volcengine_access_key="test",
            volcengine_secret_key="test",
        ),
    )


def install_probe(monkeypatch, enabled=True, keys=(KEY,)):
    probe = SimpleNamespace(is_instrumented_by_opentelemetry=enabled)
    if keys is not None:
        probe.supported_suppression_keys = frozenset(keys)
    monkeypatch.setitem(
        sys.modules, PROBE, SimpleNamespace(VolcEngineSDKInstrumentor=lambda: probe)
    )


def sdk(monkeypatch, search):
    monkeypatch.setattr(
        viking,
        "VikingKnowledgeBaseService",
        lambda **_: SimpleNamespace(search_knowledge=search),
    )


def http_response(monkeypatch, data, status=200):
    def request(**kwargs):
        assert not context.get_value(KEY)
        return SimpleNamespace(ok=status < 400, status_code=status, json=lambda: data)

    monkeypatch.setattr(viking.requests, "request", request)


def test_http_with_probe_without_suppression_records_separate_layers(
    monkeypatch, telemetry
):
    spans, points = telemetry
    install_probe(monkeypatch, keys=None)
    http_response(
        monkeypatch, {"code": 0, "data": {"result_list": [{"content": "hit"}]}}
    )
    with trace.get_tracer("test").start_as_current_span("tool") as tool:
        assert kb(http=True).search("question", top_k=3)[0].content == "hit"
    client, retrieval, _ = spans()
    assert retrieval.kind == trace.SpanKind.INTERNAL and retrieval.name == "retrieval"
    assert retrieval.parent == tool.get_span_context()
    assert retrieval.attributes["gen_ai.provider.name"] == "volcengine"
    assert retrieval.attributes["gen_ai.retrieval.top_k"] == 3
    assert retrieval.attributes["veadk.retrieval.result_count"] == 1
    assert retrieval.attributes["gen_ai.retrieval.query.text"] == "question"
    assert json.loads(retrieval.attributes["gen_ai.retrieval.documents"]) == [
        {"content": "hit"}
    ]
    assert client.name == CLIENT and client.kind == trace.SpanKind.CLIENT
    assert client.parent == retrieval.context
    assert not {
        "gen_ai.span.kind",
        "gen_ai.client.operation.duration",
        "gen_ai.knowledge.search.query",
        "gen_ai.input",
        "gen_ai.output",
    }.intersection(client.attributes)
    durations = points()
    logical = durations[RETRIEVAL_DURATION]
    assert logical.attributes == {
        "gen_ai.operation.name": "retrieval",
        "veadk.knowledge.backend": "viking",
    }
    assert list(logical.explicit_bounds) == [
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1,
        2.5,
        5,
        10,
        30,
        60,
    ]
    actual = durations[CLIENT_DURATION]
    assert actual.attributes == {
        "gen_ai.system": "viking_knowledge",
        "gen_ai.operation.name": CLIENT,
        "gen_ai.operation.type": "tool",
        "gen_ai.knowledge.collection": "actual",
        "instrumentation_source": "veadk",
    }
    assert list(actual.explicit_bounds) == [0.01 * 2**i for i in range(14)]
    for point, span in [(actual, client), (logical, retrieval)]:
        assert point.count == 1
        assert [e.span_id for e in point.exemplars] == [span.context.span_id]
        assert point.sum == pytest.approx((span.end_time - span.start_time) / 1e9)


@pytest.mark.parametrize(
    "enabled,keys,own,flag",
    [
        (None, None, True, False),
        (False, (KEY,), True, False),
        (True, None, False, False),
        (True, (), False, False),
        (True, ("suppress_viking_memory_instrumentation",), False, False),
        (True, (KEY,), True, True),
    ],
)
def test_sdk_ownership(monkeypatch, telemetry, enabled, keys, own, flag):
    spans, points = telemetry
    if enabled is not None:
        install_probe(monkeypatch, enabled, keys)

    def search(**kwargs):
        assert bool(context.get_value(KEY)) is flag
        assert not context.get_value("suppress_viking_memory_instrumentation")
        return {"result_list": None}

    sdk(monkeypatch, search)
    assert kb().search("question") == []
    assert not context.get_value(KEY)
    assert [s.name for s in spans()] == ([CLIENT] if own else []) + ["retrieval"]
    assert spans()[-1].attributes["veadk.retrieval.result_count"] == 0
    assert json.loads(spans()[-1].attributes["gen_ai.retrieval.documents"]) == []
    assert (CLIENT_DURATION in points()) is own
    if enabled is None:
        assert PROBE not in sys.modules


@pytest.mark.parametrize(
    "provider,expected",
    [
        ("BytePlus", "byteplus"),
        ("volcengine", "volcengine"),
        ("volces", "volcengine"),
        ("unrecognized", None),
        ("", None),
    ],
)
def test_retrieval_uses_known_backend_provider_only(
    monkeypatch, telemetry, provider, expected
):
    spans, points = telemetry
    install_probe(monkeypatch, keys=())
    sdk(monkeypatch, lambda **_: {})
    backend = kb(provider=provider)._backend
    assert KnowledgeBase(backend=backend).search("q") == []
    (retrieval,) = spans()
    assert retrieval.attributes.get("gen_ai.provider.name") == expected
    labels = points()[RETRIEVAL_DURATION].attributes
    assert "gen_ai.provider.name" not in labels
    assert (
        labels["veadk.knowledge.backend"]
        == retrieval.attributes["veadk.knowledge.backend"]
        == "viking"
    )


@pytest.mark.parametrize(
    "tracer,meter",
    [
        (trace.ProxyTracerProvider, _ProxyMeterProvider),
        (trace.NoOpTracerProvider, None),
        (None, metrics.NoOpMeterProvider),
        (trace.ProxyTracerProvider, None),
        (None, _ProxyMeterProvider),
    ],
)
def test_active_probe_keeps_both_signals_if_global_provider_missing(
    monkeypatch, telemetry, tracer, meter
):
    spans, points = telemetry
    install_probe(monkeypatch)
    probe_tracer = trace.get_tracer("test.probe")
    histogram = (
        metrics.get_meter_provider()
        .get_meter("test.probe")
        .create_histogram(CLIENT_DURATION, unit="s")
    )
    if tracer:
        tp = tracer()
        monkeypatch.setattr(trace, "get_tracer_provider", lambda: tp)
    if meter:
        mp = meter()
        monkeypatch.setattr(metrics, "get_meter_provider", lambda: mp)

    def search(**kwargs):
        if not context.get_value(KEY):
            probe_tracer.start_span(CLIENT).end()
            histogram.record(0.01)
        return {}

    sdk(monkeypatch, search)
    assert kb().search("q") == []
    assert [s.instrumentation_scope.name for s in spans() if s.name == CLIENT] == [
        "test.probe"
    ]
    point = points()[CLIENT_DURATION]
    assert point.count == 1 and "instrumentation_source" not in point.attributes
    assert not context.get_value(KEY)


@dataclass(frozen=True)
class BackendFault(Exception):
    status: int


@pytest.mark.parametrize(
    "error", [TimeoutError("sensitive"), asyncio.CancelledError(), BackendFault(503)]
)
def test_sdk_failure_restores_context_and_preserves_original_error(
    monkeypatch, telemetry, error
):
    spans, points = telemetry
    install_probe(monkeypatch)

    def search(**kwargs):
        assert context.get_value(KEY)
        raise error

    sdk(monkeypatch, search)
    parent = trace.get_current_span()
    with pytest.raises(type(error)) as caught:
        kb().search("question")
    assert caught.value is error
    assert trace.get_current_span() is parent and not context.get_value(KEY)
    assert len(spans()) == 2
    for span in spans():
        assert span.status.status_code == trace.StatusCode.ERROR
        assert "sensitive" not in span.to_json()
    assert {k: v.attributes["error.type"] for k, v in points().items()} == {
        CLIENT_DURATION: type(error).__name__,
        RETRIEVAL_DURATION: type(error).__name__,
    }


@pytest.mark.parametrize("disabled", [False, True])
def test_api_key_preserves_transport_override(telemetry, disabled):
    from contextlib import nullcontext

    class LegacyTransport(viking.VikingDBKnowledgeBackend):
        def _do_request(self, body, path, method="POST", auth_mode="ak_sk"):
            assert auth_mode == "api_key"
            return {"data": {"result_list": [{"content": body["query"]}]}}

    knowledge = KnowledgeBase(backend=LegacyTransport(index="test", api_key="test"))
    with suppress_instrumentation() if disabled else nullcontext():
        assert knowledge.search("question")[0].content == "question"


@pytest.mark.parametrize(
    "mode,error_type",
    [
        ("thread", "503"),
        ("timeout", "Timeout"),
        ("cache", None),
        ("cache_in_place", None),
        ("invalid_json", "503"),
    ],
)
def test_http_status_follows_final_transport_outcome(
    monkeypatch, telemetry, mode, error_type
):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    spans, points = telemetry
    timeout = viking.requests.Timeout("retry")
    invalid_json = viking.requests.exceptions.JSONDecodeError("invalid", "<html>", 0)

    def decode():
        if mode == "invalid_json":
            raise invalid_json
        if mode == "cache_in_place":
            return {"data": {"result_list": []}}
        return {"message": "gateway"}

    response = SimpleNamespace(ok=False, status_code=503, json=decode)
    monkeypatch.setattr(viking.requests, "request", lambda **kwargs: response)

    class LegacyTransport(viking.VikingDBKnowledgeBackend):
        def _do_request(self, body, path, method="POST", auth_mode="ak_sk"):
            request = super()._do_request
            args = (body, path, method, auth_mode)
            if mode == "thread":
                with ThreadPoolExecutor(max_workers=1) as pool:
                    return pool.submit(copy_context().run, request, *args).result()
            result = request(*args)
            if mode == "timeout":
                raise timeout
            if mode == "cache_in_place":
                result["data"]["result_list"].append({"content": "cached"})
                return result
            return {"data": {"result_list": [{"content": "cached"}]}}

    knowledge = KnowledgeBase(backend=LegacyTransport(index="test", api_key="test"))
    error = {"timeout": timeout, "invalid_json": invalid_json}.get(mode)
    if error is not None:
        with pytest.raises(type(error)) as caught:
            knowledge.search("q")
        assert caught.value is error
    else:
        hits = knowledge.search("q")
        assert [hit.content for hit in hits] == (
            ["cached"] if mode.startswith("cache") else []
        )

    client, retrieval = spans()
    assert [client.name, retrieval.name] == [CLIENT, "retrieval"]
    for span in (client, retrieval):
        assert span.attributes.get("error.type") == error_type
        assert (span.status.status_code == trace.StatusCode.ERROR) == (
            error_type is not None
        )
    if error_type is None:
        assert retrieval.attributes["veadk.retrieval.result_count"] == 1
    else:
        assert "veadk.retrieval.result_count" not in retrieval.attributes
        assert "gen_ai.retrieval.query.text" not in retrieval.attributes
        assert "veadk.knowledge.viking.request" not in client.attributes
    assert {
        name: (p.count, p.attributes.get("error.type")) for name, p in points().items()
    } == {
        CLIENT_DURATION: (1, error_type),
        RETRIEVAL_DURATION: (1, error_type),
    }


def test_http_status_survives_invalid_hit_metadata(monkeypatch, telemetry):
    spans, points = telemetry
    http_response(
        monkeypatch, {"result_list": [{"doc_info": {"doc_meta": "invalid"}}]}, 503
    )
    with pytest.raises(json.JSONDecodeError):
        kb(http=True).search("q")
    assert [s.attributes["error.type"] for s in spans()] == ["503", "503"]
    assert {p.attributes["error.type"] for p in points().values()} == {"503"}


def test_failure_before_request_and_after_response(monkeypatch, telemetry):
    spans, points = telemetry

    def fail(self):
        raise PermissionError()

    monkeypatch.setattr(viking.VikingDBKnowledgeBackend, "_get_ak_sk_sts", fail)
    with pytest.raises(PermissionError):
        kb().search("question")
    assert [s.name for s in spans()] == ["retrieval"]
    assert set(points()) == {RETRIEVAL_DURATION}
    http_response(monkeypatch, {"result_list": [{"doc_info": {"doc_meta": "invalid"}}]})
    with pytest.raises(json.JSONDecodeError):
        kb(http=True).search("question")
    _, client, retrieval = spans()
    assert "error.type" not in client.attributes
    assert retrieval.attributes["error.type"] == "JSONDecodeError"
    assert client.status.status_code != trace.StatusCode.ERROR


@pytest.mark.parametrize(
    "status,expected", [(503, "503"), (200, "VikingBusinessError")]
)
def test_http_failure_does_not_export_response(
    monkeypatch, telemetry, status, expected
):
    spans, points = telemetry
    # 42 is an arbitrary nonzero code to exercise the API key error path.
    http_response(monkeypatch, {"code": 42, "message": "sensitive"}, status)
    with pytest.raises(ValueError, match="sensitive"):
        kb(http=True).search("question")
    assert {p.attributes["error.type"] for p in points().values()} == {expected}
    assert all(
        s.status.status_code == trace.StatusCode.ERROR
        and "sensitive" not in s.to_json()
        for s in spans()
    )


@pytest.mark.parametrize("payload", [{"message": "sensitive"}, {"code": 0}])
def test_http_failure_without_business_error_marks_both_layers(
    monkeypatch, telemetry, payload
):
    spans, points = telemetry
    http_response(monkeypatch, payload, 503)
    assert kb(http=True).search("question") == []
    client, retrieval = spans()
    for span in (client, retrieval):
        assert span.status.status_code == trace.StatusCode.ERROR
        assert span.attributes["error.type"] == "503"
        assert "question" not in span.to_json()
    assert "veadk.retrieval.result_count" not in retrieval.attributes
    assert "gen_ai.retrieval.documents" not in retrieval.attributes
    assert {name: p.attributes["error.type"] for name, p in points().items()} == {
        CLIENT_DURATION: "503",
        RETRIEVAL_DURATION: "503",
    }
    http_response(monkeypatch, {})
    assert kb(http=True).search("next") == []
    assert "error.type" not in spans()[-1].attributes
    assert spans()[-1].attributes["veadk.retrieval.result_count"] == 0


def test_http_failure_marks_both_metrics_when_tracer_breaks(monkeypatch, telemetry):
    spans, points = telemetry

    def broken(*args, **kwargs):
        raise RuntimeError("tracer unavailable")

    monkeypatch.setattr(trace, "get_tracer", broken)
    http_response(monkeypatch, {}, 503)
    assert kb(http=True).search("question") == []
    assert not spans()
    assert {name: p.attributes.get("error.type") for name, p in points().items()} == {
        CLIENT_DURATION: "503",
        RETRIEVAL_DURATION: "503",
    }


@pytest.mark.parametrize("top_k", ["unexpected text", True, -1, 2**63])
def test_invalid_top_k_is_passed_through_but_never_exported(
    monkeypatch, telemetry, top_k
):
    spans, _ = telemetry
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "false")

    def search(**kwargs):
        assert kwargs["limit"] is top_k
        raise ValueError("invalid limit")

    sdk(monkeypatch, search)
    with pytest.raises(ValueError, match="invalid limit"):
        kb().search("q", top_k=top_k)
    assert "gen_ai.retrieval.top_k" not in spans()[-1].attributes


@pytest.mark.parametrize("hit", [False, True])
def test_successful_retry_replaces_failed_attempt(monkeypatch, telemetry, hit):
    spans, _ = telemetry
    original = viking.VikingDBKnowledgeBackend.search
    hits = [{"content": "hit"}] if hit else []

    def retry(self, **kwargs):
        http_response(monkeypatch, {}, 503)
        assert original(self, **kwargs) == []
        http_response(monkeypatch, {"result_list": hits})
        return original(self, **kwargs)

    monkeypatch.setattr(viking.VikingDBKnowledgeBackend, "search", retry)
    assert len(kb(http=True).search("q")) == len(hits)
    first, second, retrieval = spans()
    assert first.attributes["error.type"] == "503"
    assert "error.type" not in second.attributes
    assert "error.type" not in retrieval.attributes
    assert retrieval.attributes["veadk.retrieval.result_count"] == len(hits)


@pytest.mark.parametrize("mode", ["backend", "nested", "suppressed", "thread"])
def test_forwarded_backend_error_marks_retrieval(monkeypatch, telemetry, mode):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    spans, points = telemetry
    knowledge = kb(http=True)
    inner = knowledge._backend if mode == "backend" else knowledge

    class ForwardingBackend(viking.VikingDBKnowledgeBackend):
        def search(self, **kwargs):
            if mode == "suppressed":
                with suppress_instrumentation():
                    return inner.search(**kwargs)
            if mode == "thread":
                with ThreadPoolExecutor(max_workers=1) as pool:
                    return pool.submit(
                        copy_context().run, inner.search, **kwargs
                    ).result()
            return inner.search(**kwargs)

    http_response(monkeypatch, {"message": "gateway"}, 503)
    outer = KnowledgeBase(backend=ForwardingBackend(index="outer"))
    assert outer.search("q") == []
    assert spans()[-1].attributes["error.type"] == "503"
    assert "gen_ai.retrieval.query.text" not in spans()[-1].attributes
    assert "veadk.retrieval.result_count" not in spans()[-1].attributes
    if mode == "suppressed":
        assert [s.name for s in spans()] == ["retrieval"]
        assert set(points()) == {RETRIEVAL_DURATION}
    if mode in ("backend", "suppressed"):
        assert points()[RETRIEVAL_DURATION].attributes["error.type"] == "503"


@pytest.mark.parametrize(
    "status,body",
    [
        (200, {"documents": []}),
        (503, {"message": "gateway"}),
        (503, {"error": {"message": "gateway"}}),
    ],
)
def test_context_search_distinguishes_empty_from_http_error(
    monkeypatch, telemetry, status, body
):
    from veadk.knowledgebase.backends import context_search_backend

    spans, points = telemetry
    response = SimpleNamespace(ok=status == 200, status_code=status, json=lambda: body)
    monkeypatch.setattr(
        context_search_backend.requests, "post", lambda *a, **kw: response
    )
    backend = context_search_backend.ContextSearchBackend(
        index="1",
        context_search_engine_endpoint="https://example.invalid",
        context_search_engine_apikey="test",
    )
    knowledge = KnowledgeBase(backend=backend)
    if "error" in body:
        with pytest.raises(ValueError, match="gateway"):
            knowledge.search("q")
    else:
        assert knowledge.search("q") == []
    (span,) = spans()
    point = points()[RETRIEVAL_DURATION]
    assert span.attributes["veadk.knowledge.backend"] == "context_search"
    assert point.attributes["veadk.knowledge.backend"] == "context_search"
    if status == 503:
        assert span.status.status_code == trace.StatusCode.ERROR
        assert span.attributes["error.type"] == point.attributes["error.type"] == "503"
        assert "veadk.retrieval.result_count" not in span.attributes
        assert "gen_ai.retrieval.query.text" not in span.attributes
    else:
        assert "error.type" not in point.attributes
        assert span.attributes["veadk.retrieval.result_count"] == 0


@pytest.mark.asyncio
async def test_inherited_context_releases_late_errors(monkeypatch, telemetry):
    import weakref

    from veadk.knowledgebase.telemetry import record_retrieval_error

    release = asyncio.Event()

    async def late_failure():
        await release.wait()
        error = BackendFault(503)
        record_retrieval_error(error, "503")
        return weakref.ref(error)

    def search(**kwargs):
        nonlocal task
        task = asyncio.create_task(late_failure())
        return {}

    task = None
    sdk(monkeypatch, search)
    assert kb().search("q") == []
    release.set()
    error_ref = await task
    assert error_ref() is None


def test_surrogates_preserve_other_hits_on_otlp_wire(monkeypatch, telemetry):
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans

    spans, _ = telemetry
    hits = [
        {"point_id": "bad\ud800", "content": "first", "score": 0.5},
        {"point_id": "ok", "content": "完整"},
        {
            "point_id": "bad\ud800",
            "doc_info": {
                "doc_meta": json.dumps(
                    [{"field_name": "id", "field_value": "original"}]
                )
            },
        },
    ]
    sdk(monkeypatch, lambda **_: {"result_list": hits})
    entries = kb().search("q")
    assert [json.loads(entry.model_dump_json())["metadata"] for entry in entries] == [
        {"score": 0.5},
        {"id": "ok"},
        {"id": "original"},
    ]
    payload = encode_spans(spans())
    client, retrieval = payload.resource_spans[0].scope_spans[0].spans
    attrs = {attr.key: attr.value.string_value for attr in retrieval.attributes}
    docs = json.loads(attrs["gen_ai.retrieval.documents"])
    assert docs == [
        {"content": "first", "score": 0.5},
        {"id": "ok", "content": "完整"},
        {"id": "original"},
    ]
    attrs = {attr.key: attr.value.string_value for attr in client.attributes}
    assert json.loads(attrs["veadk.knowledge.viking.response"])["result_list"][1] == {
        "point_id": "ok"
    }


@pytest.mark.parametrize("extend", [False, True])
def test_backend_fallback_does_not_mark_outer_retrieval_failed(
    monkeypatch, telemetry, extend
):
    spans, points = telemetry
    primary = kb(http=True)._backend
    outer = kb(http=True)
    http_response(monkeypatch, {}, 503)
    original = viking.VikingDBKnowledgeBackend.search

    def search(self, **kwargs):
        if self is primary:
            return original(self, **kwargs)
        results = primary.search(**kwargs)
        if extend:
            results.extend(["fallback"])
            return results
        return results or ["fallback"]

    monkeypatch.setattr(viking.VikingDBKnowledgeBackend, "search", search)
    assert outer.search("q")[0].content == "fallback"
    client, retrieval = spans()
    assert client.attributes["error.type"] == "503"
    assert "error.type" not in retrieval.attributes
    assert "error.type" not in points()[RETRIEVAL_DURATION].attributes
    assert retrieval.attributes["veadk.retrieval.result_count"] == 1


@pytest.mark.parametrize("http", [True, False], ids=["http", "sdk"])
@pytest.mark.parametrize(
    "veadk_content,probe_content,override,capture",
    [
        ("true", "false", False, True),
        ("false", "true", False, False),
        ("false", "false", True, True),
    ],
)
def test_content_follows_veadk_policy(
    monkeypatch, telemetry, http, veadk_content, probe_content, override, capture
):
    spans, points = telemetry
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", veadk_content)
    monkeypatch.setenv("APMPLUS_TRACE_CONTENT", probe_content)
    install_probe(monkeypatch)
    data = {
        "result_list": [
            {
                "content": "a" * 2000,
                "point_id": "p1",
                "score": 0,
                "doc_info": {"id": "private"},
            }
        ],
        "other": "private",
    }
    if http:
        http_response(monkeypatch, data)
    else:
        sdk(monkeypatch, lambda **_: data)
    token = context.attach(
        context.set_value("override_enable_content_tracing", override)
    )
    try:
        entry = kb(http=http).search("q" * 2000, top_k=3)[0]
        assert entry.content == "a" * 2000
        assert entry.metadata == {"id": "p1", "score": 0}
    finally:
        context.detach(token)
    client, retrieval = spans()
    assert "private" not in client.to_json() + retrieval.to_json()
    assert "qqq" not in str(points())
    assert "aaa" not in str(client.attributes)
    if not capture:
        assert "gen_ai.retrieval.query.text" not in retrieval.attributes
        assert "gen_ai.retrieval.documents" not in retrieval.attributes
        assert "veadk.knowledge.viking.request" not in client.attributes
        assert "veadk.knowledge.viking.response" not in client.attributes
        return
    assert retrieval.attributes["gen_ai.retrieval.query.text"] == "q" * 1024
    assert json.loads(retrieval.attributes["gen_ai.retrieval.documents"]) == [
        {"id": "p1", "score": 0, "content": "a" * 1024}
    ]
    assert json.loads(client.attributes["veadk.knowledge.viking.request"]) == {
        "query": "q" * 1024,
        "limit": 3,
    }
    assert json.loads(client.attributes["veadk.knowledge.viking.response"]) == {
        "result_list": [{"point_id": "p1", "score": 0}]
    }


@pytest.mark.parametrize("http", [True, False], ids=["http", "sdk"])
def test_metadata_precedence_and_viking_summary(monkeypatch, telemetry, http):
    spans, _ = telemetry
    hits = [
        {
            "point_id": "p1",
            "score": 0.25,
            "rerank_score": 0.9,
            "chunk_id": 0,
            "content": "hit",
            "doc_info": {
                "doc_id": "d1",
                "doc_meta": json.dumps(
                    [
                        {"field_name": "id", "field_value": "custom"},
                        {"field_name": "source", "field_value": "private"},
                    ]
                ),
            },
        },
        {
            "point_id": "p2",
            "score": 0.5,
            "content": "another",
            "doc_info": {
                "doc_meta": '[{"field_name":"score","field_value":0}]',
            },
        },
        {"content": "last", "point_id": None, "score": None, "rerank_score": 0.7},
    ]
    if http:
        http_response(monkeypatch, {"code": 0, "data": {"result_list": hits}})
    else:
        sdk(monkeypatch, lambda **_: {"result_list": hits})
    entries = kb(http=http).search("question", metadata={"filter": "private"})
    assert [e.metadata for e in entries] == [
        {"id": "custom", "score": 0.25, "source": "private"},
        {"id": "p2", "score": 0},
        {},
    ]
    client, retrieval = spans()
    assert "private" not in client.to_json() + retrieval.to_json()
    assert json.loads(retrieval.attributes["gen_ai.retrieval.documents"]) == [
        {"id": "custom", "score": 0.25, "content": "hit"},
        {"id": "p2", "score": 0, "content": "another"},
        {"content": "last"},
    ]
    assert json.loads(client.attributes["veadk.knowledge.viking.response"]) == {
        "result_list": [
            {
                "point_id": "p1",
                "doc_id": "d1",
                "chunk_id": 0,
                "score": 0.25,
                "rerank_score": 0.9,
            },
            {"point_id": "p2", "score": 0.5},
            {"rerank_score": 0.7},
        ]
    }


def test_preview_limits_preserve_json_and_business_results(monkeypatch, telemetry):
    spans, _ = telemetry
    hits = [{"point_id": f"p{i}", "content": '"北\\京' * 200} for i in range(25)]
    sdk(monkeypatch, lambda **_: {"result_list": hits})
    entries = kb().search("question", top_k=25)
    assert len(entries) == 25 and entries[-1].metadata == {"id": "p24"}
    client, retrieval = spans()
    assert retrieval.attributes["veadk.retrieval.result_count"] == 25
    docs = json.loads(retrieval.attributes["gen_ai.retrieval.documents"])
    summary = json.loads(client.attributes["veadk.knowledge.viking.response"])
    assert len(docs) == len(summary["result_list"]) == 20
    assert docs[-1]["id"] == "p19"
    assert (
        "".join(d.get("content", "") for d in docs) == (hits[0]["content"] * 2)[:1024]
    )


def test_legacy_probe_leaves_retrieval_metadata_available(monkeypatch, telemetry):
    spans, points = telemetry
    install_probe(monkeypatch, keys=())
    hits = [{"point_id": "p1", "score": 0.7, "content": "hit"}]
    sdk(monkeypatch, lambda **_: {"result_list": hits})
    assert kb().search("question")[0].metadata == {"id": "p1", "score": 0.7}
    (retrieval,) = spans()
    assert retrieval.name == "retrieval"
    assert json.loads(retrieval.attributes["gen_ai.retrieval.documents"]) == [
        {"id": "p1", "score": 0.7, "content": "hit"}
    ]
    assert set(points()) == {RETRIEVAL_DURATION}


def test_invalid_hit_fields_are_omitted_from_previews(monkeypatch, telemetry):
    spans, _ = telemetry
    hit = {
        "point_id": "x" * 257,
        "score": float("inf"),
        "rerank_score": False,
        "chunk_id": {"user": "private"},
        "doc_info": {"doc_id": " "},
        "content": "hit",
    }
    sdk(monkeypatch, lambda **_: {"result_list": [hit]})
    assert kb().search("question")[0].metadata == {"id": "x" * 257}
    client, retrieval = spans()
    assert json.loads(client.attributes["veadk.knowledge.viking.response"]) == {
        "result_list": [{}]
    }
    assert json.loads(retrieval.attributes["gen_ai.retrieval.documents"]) == [
        {"content": "hit"}
    ]


@pytest.mark.parametrize("http", [True, False], ids=["http", "sdk"])
def test_metrics_independent_of_trace_sampling(monkeypatch, telemetry, http):
    spans, points = telemetry
    provider = TracerProvider(sampler=ALWAYS_OFF, shutdown_on_exit=False)
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    http_response(monkeypatch, {})
    install_probe(monkeypatch)

    def search(**kwargs):
        assert context.get_value(KEY)
        return {}

    sdk(monkeypatch, search)
    assert kb(http=http).search("question") == []
    assert not spans()
    assert set(points()) == {CLIENT_DURATION, RETRIEVAL_DURATION}
    provider.shutdown()


def test_global_suppression_stops_spans_and_metrics(monkeypatch, telemetry):
    spans, points = telemetry
    http_response(monkeypatch, {})
    with suppress_instrumentation():
        assert kb(http=True).search("question") == []
    assert not spans() and not points()


@pytest.mark.parametrize("http", [True, False], ids=["http", "sdk"])
def test_probe_metrics_setting_does_not_disable_veadk(monkeypatch, telemetry, http):
    _, points = telemetry
    monkeypatch.setenv("APMPLUS_METRICS_ENABLED", "false")
    install_probe(monkeypatch)
    http_response(monkeypatch, {})
    sdk(monkeypatch, lambda **_: {})
    assert kb(http=http).search("question") == []
    assert {name: p.count for name, p in points().items()} == {
        RETRIEVAL_DURATION: 1,
        CLIENT_DURATION: 1,
    }


def test_custom_backend_only_records_retrieval(telemetry):
    class CustomBackend(BaseKnowledgebaseBackend):
        # The application's module may share a name with a built-in backend.
        __module__ = "redis_backend"

        def precheck_index_naming(self):
            pass

        def add_from_directory(self, *args, **kwargs):
            return True

        add_from_files = add_from_text = add_from_directory

        def search(self, **kwargs):
            return [
                "hit",
                None,
                KnowledgebaseEntry(
                    content="custom", metadata={"score": 0.8, "uri": "private"}
                ),
                KnowledgebaseEntry(
                    content="bad", metadata={"id": {}, "score": float("nan")}
                ),
                KnowledgebaseEntry(
                    content="other", metadata={"id": "x" * 257, "score": False}
                ),
            ]

    spans, points = telemetry
    result = KnowledgeBase(backend=CustomBackend(index="private"), top_k=7).search(
        "question"
    )
    assert len(result) == 4
    assert [s.name for s in spans()] == ["retrieval"]
    assert spans()[0].attributes["gen_ai.retrieval.top_k"] == 7
    assert "gen_ai.provider.name" not in spans()[0].attributes
    assert spans()[0].attributes["veadk.retrieval.result_count"] == 4
    assert json.loads(spans()[0].attributes["gen_ai.retrieval.documents"]) == [
        {"content": "hit"},
        {"content": "custom", "score": 0.8},
        {"content": "bad"},
        {"content": "other"},
    ]
    assert (
        points()[RETRIEVAL_DURATION].attributes["veadk.knowledge.backend"] == "custom"
    )


def test_telemetry_failure_never_retries_or_replaces_business_call(
    monkeypatch, telemetry
):
    seen = []

    def broken(*args, **kwargs):
        raise RuntimeError("instrumentation")

    monkeypatch.setattr(trace, "get_tracer", broken)
    monkeypatch.setattr(metrics, "get_meter_provider", broken)

    def search(**kwargs):
        seen.append(kwargs["query"])
        if len(seen) > 1:
            raise LookupError("original")
        return {"result_list": [{"content": "hit"}]}

    sdk(monkeypatch, search)
    assert kb().search("ok")[0].content == "hit"
    with pytest.raises(LookupError, match="original"):
        kb().search("fail")
    assert seen == ["ok", "fail"]


@pytest.mark.parametrize(
    "failure",
    [
        "get_tracer",
        "start_span",
        "no_readers",
        "subclass_no_readers",
        "disabled_trace",
        "disabled_metrics",
        "create_histogram",
        "invalid_span",
    ],
)
def test_active_probe_keeps_both_signals_if_takeover_fails(
    monkeypatch, telemetry, failure, request
):
    spans, points = telemetry
    install_probe(monkeypatch)
    probe_tracer = trace.get_tracer("test.probe")
    instrument = (
        metrics.get_meter_provider()
        .get_meter("test.probe")
        .create_histogram(CLIENT_DURATION, unit="s")
    )
    calls = []

    def search(**kwargs):
        calls.append(kwargs["query"])
        if not context.get_value(KEY):
            probe_tracer.start_span(CLIENT).end()
            instrument.record(0.01)
        return {}

    def broken(*args, **kwargs):
        raise RuntimeError("tracer unavailable")

    sdk(monkeypatch, search)
    if failure == "get_tracer":
        monkeypatch.setattr(trace, "get_tracer", broken)
    elif failure == "start_span":
        tracer = SimpleNamespace(start_span=broken)
        monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: tracer)
    elif failure == "invalid_span":
        tracer = SimpleNamespace(
            start_span=lambda *a, **kw: trace.NonRecordingSpan(
                trace.INVALID_SPAN_CONTEXT
            )
        )
        monkeypatch.setattr(trace, "get_tracer", lambda *a, **kw: tracer)
    elif failure == "create_histogram":
        meter = SimpleNamespace(create_histogram=broken)
        monkeypatch.setattr(
            metrics.get_meter_provider(), "get_meter", lambda *a, **kw: meter
        )
    elif failure.startswith("disabled"):
        with monkeypatch.context() as env:
            env.setenv("OTEL_SDK_DISABLED", "true")
            if failure == "disabled_trace":
                provider = TracerProvider(shutdown_on_exit=False)
                monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
            else:
                provider = MeterProvider(
                    metric_readers=[InMemoryMetricReader()], shutdown_on_exit=False
                )
                monkeypatch.setattr(metrics, "get_meter_provider", lambda: provider)
        request.addfinalizer(provider.shutdown)
    else:

        class DerivedProvider(MeterProvider):
            pass

        cls = DerivedProvider if failure == "subclass_no_readers" else MeterProvider
        provider = cls(metric_readers=[], shutdown_on_exit=False)
        request.addfinalizer(provider.shutdown)
        monkeypatch.setattr(metrics, "get_meter_provider", lambda: provider)

    assert kb().search("question") == []
    assert calls == ["question"]
    assert not context.get_value(KEY)
    assert [s.instrumentation_scope.name for s in spans() if s.name == CLIENT] == [
        "test.probe"
    ]
    point = points()[CLIENT_DURATION]
    assert point.count == 1 and "instrumentation_source" not in point.attributes


def test_takeover_retains_histogram_acquired_before_request(monkeypatch, telemetry):
    _, points = telemetry
    install_probe(monkeypatch)

    def search(**kwargs):
        assert context.get_value(KEY)
        monkeypatch.setattr(metrics, "get_meter_provider", metrics.NoOpMeterProvider)
        return {}

    sdk(monkeypatch, search)
    assert kb().search("q") == []
    assert points()[CLIENT_DURATION].count == 1


@pytest.mark.asyncio
async def test_concurrent_worker_search_contexts(monkeypatch, telemetry):
    from threading import Barrier

    spans, points = telemetry
    install_probe(monkeypatch)
    barrier = Barrier(2, timeout=5)

    def search(**kwargs):
        barrier.wait()
        assert context.get_value(KEY) is True
        return {"result_list": [{"content": kwargs["query"]}]}

    sdk(monkeypatch, search)

    def worker(query):
        parent = trace.get_current_span()
        result = kb().search(query)
        assert trace.get_current_span() is parent and not context.get_value(KEY)
        return result[0].content

    async def run(query):
        with trace.get_tracer("test").start_as_current_span(query):
            return await asyncio.to_thread(worker, query)

    assert await asyncio.gather(run("one"), run("two")) == ["one", "two"]
    by_id = {s.context.span_id: s for s in spans()}
    for client in (s for s in spans() if s.name == CLIENT):
        retrieval = by_id[client.parent.span_id]
        assert retrieval.name == "retrieval"
        request = json.loads(client.attributes["veadk.knowledge.viking.request"])
        assert by_id[retrieval.parent.span_id].name == request["query"]
        assert request["query"] == retrieval.attributes["gen_ai.retrieval.query.text"]
    assert len(by_id) == 6
    assert points()[CLIENT_DURATION].count == points()[RETRIEVAL_DURATION].count == 2


def test_preexisting_sdk_flag_does_not_suppress_http(monkeypatch, telemetry):
    spans, points = telemetry
    install_probe(monkeypatch)
    sdk(monkeypatch, lambda **_: {})
    monkeypatch.setattr(
        viking.VikingDBKnowledgeBackend, "_do_request", lambda *args, **kwargs: {}
    )
    token = context.attach(context.set_value(KEY, True))
    try:
        assert kb().search("sdk") == kb(http=True).search("http") == []
        assert context.get_value(KEY) is True
    finally:
        context.detach(token)
    assert [s.name for s in spans()] == ["retrieval", CLIENT, "retrieval"]
    assert points()[CLIENT_DURATION].count == 1


def test_unavailable_instrumentation_context_does_not_block_search(
    monkeypatch, telemetry
):
    from veadk.knowledgebase import telemetry as kb_telemetry

    def broken():
        raise RuntimeError("context unavailable")

    monkeypatch.setattr(kb_telemetry, "is_instrumentation_enabled", broken)
    sdk(monkeypatch, lambda **_: {"result_list": [{"content": "hit"}]})
    assert kb().search("question")[0].content == "hit"


@pytest.mark.parametrize("mode", ["noop", "invalid", "unsampled"])
def test_backend_sees_parent_only_when_no_new_span_context(
    monkeypatch, telemetry, mode, request
):
    caller = trace.get_tracer("caller")
    if mode == "invalid":
        tracer = SimpleNamespace(
            start_span=lambda *a, **kw: trace.NonRecordingSpan(
                trace.INVALID_SPAN_CONTEXT
            )
        )
        provider = SimpleNamespace(get_tracer=lambda *a, **kw: tracer)
    elif mode == "noop":
        provider = trace.NoOpTracerProvider()
    else:
        provider = TracerProvider(sampler=ALWAYS_OFF, shutdown_on_exit=False)
        request.addfinalizer(provider.shutdown)
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)

    def search(**kwargs):
        current = trace.get_current_span()
        child_ctx = current.get_span_context()
        parent_ctx = parent.get_span_context()
        if mode != "unsampled":
            assert current is parent
        else:
            assert not current.is_recording()
            assert child_ctx.trace_id == parent_ctx.trace_id
            assert child_ctx.span_id != parent_ctx.span_id
        current.add_event("backend")
        return {}

    sdk(monkeypatch, search)
    with caller.start_as_current_span("parent") as parent:
        assert kb().search("q") == []
        assert trace.get_current_span() is parent
    assert [event.name for event in parent.events] == (
        ["backend"] if mode != "unsampled" else []
    )


def test_unhashable_meter_provider_records_both_durations(monkeypatch, telemetry):
    @dataclass
    class ForwardingProvider(metrics.MeterProvider):
        delegate: metrics.MeterProvider

        def get_meter(self, *args, **kwargs):
            return self.delegate.get_meter(*args, **kwargs)

    _, points = telemetry
    provider = ForwardingProvider(metrics.get_meter_provider())
    monkeypatch.setattr(metrics, "get_meter_provider", lambda: provider)
    sdk(monkeypatch, lambda **_: {})
    assert kb().search("q") == []
    assert {name: p.count for name, p in points().items()} == {
        CLIENT_DURATION: 1,
        RETRIEVAL_DURATION: 1,
    }


@pytest.mark.parametrize("threaded", [False, True])
def test_sdk_routes_each_search_to_its_own_endpoint(monkeypatch, telemetry, threaded):
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlsplit

    from opentelemetry.sdk.trace import SpanProcessor
    from requests import Response, Session

    monkeypatch.delenv("HOME", raising=False)
    sent = []
    closed = []
    original_close = Session.close

    def send(session, request, **kwargs):
        # Exercise the real SDK initialization, signing and URL construction.
        url = urlsplit(request.url)
        if url.path.endswith("/search_knowledge"):
            name = json.loads(request.body)["query"]
            signed = (
                f"sample-{name}/" in request.headers["Authorization"]
                and request.headers.get("X-Security-Token") == f"session-{name}"
            )
            sent.append((name, url.hostname, request.headers["Host"], signed))
        response = Response()
        response.status_code = 200
        response._content = b'{"code":0,"data":{"result_list":[]}}'
        return response

    def close(session):
        closed.append(session)
        original_close(session)

    def knowledge(name):
        return KnowledgeBase(
            backend="viking",
            backend_config=dict(
                index=name,
                host=f"{name}.invalid",
                api_key=None,
                volcengine_access_key=f"sample-{name}",
                volcengine_secret_key="sample",
                session_token=f"session-{name}",
            ),
        )

    monkeypatch.setattr(Session, "send", send)
    monkeypatch.setattr(Session, "close", close)
    outer, inner = knowledge("outer"), knowledge("inner")

    class ReentrantProcessor(SpanProcessor):
        def on_start(self, span, parent_context=None):
            if (
                span.name != CLIENT
                or span.attributes.get("gen_ai.knowledge.collection") != "outer"
            ):
                return
            if threaded:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(inner.search, "inner").result()
            else:
                inner.search("inner")

    trace.get_tracer_provider().add_span_processor(ReentrantProcessor())
    assert outer.search("outer") == []
    assert sent == [
        ("inner", "inner.invalid", "inner.invalid", True),
        ("outer", "outer.invalid", "outer.invalid", True),
    ]
    assert len(set(closed)) == 2


@pytest.mark.parametrize("fail_ping", [True, False])
def test_sdk_session_is_closed_on_failure(monkeypatch, telemetry, fail_ping):
    from requests import Response, Session
    from volcengine.viking_knowledgebase.exception import VikingKnowledgeBaseException

    monkeypatch.delenv("HOME", raising=False)
    sessions = set()
    closed = set()

    def send(session, request, **kwargs):
        sessions.add(session)
        response = Response()
        response.status_code = 503 if fail_ping or request.method == "POST" else 200
        response._content = b'{"code":42,"message":"unavailable"}'
        return response

    monkeypatch.setattr(Session, "send", send)
    monkeypatch.setattr(Session, "close", lambda session: closed.add(session))
    knowledge = kb()
    knowledge._backend.host = "failure.invalid"
    knowledge._backend.session_token = ""
    with pytest.raises(VikingKnowledgeBaseException):
        knowledge.search("q")
    assert len(sessions) == 1 and sessions == closed


@pytest.mark.parametrize("mode", ["success", "start_failure", "external"])
def test_nested_sdk_search_owns_only_its_call(monkeypatch, telemetry, mode):
    spans, points = telemetry
    install_probe(monkeypatch)
    probe = trace.get_tracer("test.probe")
    inner = kb()
    inner._backend.index = "other"
    calls = []

    def broken(*args, **kwargs):
        raise RuntimeError("inner tracer unavailable")

    def search(**kwargs):
        calls.append(kwargs["collection_name"])
        if not context.get_value(KEY):
            probe.start_span(CLIENT).end()
        if kwargs["query"] == "outer":
            with monkeypatch.context() as nested:
                if mode == "start_failure":
                    nested.setattr(
                        trace,
                        "get_tracer",
                        lambda *a, **kw: SimpleNamespace(start_span=broken),
                    )
                assert inner.search("inner") == []
            assert context.get_value(KEY)
        return {}

    sdk(monkeypatch, search)
    token = context.attach(context.set_value(KEY, True)) if mode == "external" else None
    try:
        assert kb().search("outer") == []
        assert bool(context.get_value(KEY)) == (mode == "external")
    finally:
        if token is not None:
            context.detach(token)
    assert calls == ["actual", "other"]
    clients = [s for s in spans() if s.name == CLIENT]
    if mode == "external":
        assert not clients and CLIENT_DURATION not in points()
    else:
        assert len(clients) == 2
        assert (clients[0].instrumentation_scope.name == "test.probe") == (
            mode == "start_failure"
        )
        assert clients[-1].attributes["gen_ai.knowledge.collection"] == "actual"


def test_head_sampler_sees_retrieval_limit(monkeypatch, telemetry):
    seen = []

    def sample(context, trace_id, name, kind, attributes, links):
        if name == "retrieval":
            seen.append(attributes.get("gen_ai.retrieval.top_k"))
        return ALWAYS_ON.should_sample(context, trace_id, name, kind, attributes, links)

    monkeypatch.setattr(
        trace.get_tracer_provider(), "sampler", SimpleNamespace(should_sample=sample)
    )
    sdk(monkeypatch, lambda **_: {})
    assert kb().search("q", top_k=7) == []
    assert seen == [7]
