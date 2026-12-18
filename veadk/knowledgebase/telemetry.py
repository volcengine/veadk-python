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

"""Observe a logical retrieval and its Viking request independently."""

from __future__ import annotations

import json
import sys
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from functools import lru_cache

from opentelemetry import context, metrics, trace
from opentelemetry.instrumentation.utils import is_instrumentation_enabled
from opentelemetry.metrics._internal import _ProxyMeterProvider
from opentelemetry.sdk.metrics import MeterProvider as SDKMeterProvider

from veadk.knowledgebase.entry import KnowledgebaseEntry, _is_score
from veadk.tracing.telemetry.content_tracing import should_trace_content
from veadk.utils.cloud_provider import normalize_cloud_provider
from veadk.version import VERSION

_SCOPE = "veadk.knowledgebase"
_RETRIEVAL = context.create_key("veadk.knowledge.retrieval")
_SUPPRESS_VIKING = "suppress_viking_knowledge_instrumentation"
_CLIENT = "knowledge_search_knowledge"
_CONTENT_LIMIT = 1024
_HIT_LIMIT = 20
_ID_LIMIT = 256
_RETRIEVAL_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)
# Match the Viking SDK probe so both sources can contribute to the same P90.
_CLIENT_BUCKETS = tuple(0.01 * 2**i for i in range(14))


def _probe_support() -> bool | None:
    """None for inactive, True for takeover, False to leave SDK collection alone."""
    try:
        if context.get_value(_SUPPRESS_VIKING):
            return False
        module = sys.modules.get("opentelemetry.instrumentation.volcenginesdk")
        cls = getattr(module, "VolcEngineSDKInstrumentor", None)
        if cls is None:
            return None
        probe = cls()
        if not probe.is_instrumented_by_opentelemetry:
            return None
        if _SUPPRESS_VIKING not in getattr(probe, "supported_suppression_keys", ()):
            return False
        # A single key suppresses both signals. An active probe can have its own
        # providers even if the global providers still point at no-ops.
        if isinstance(
            trace.get_tracer_provider(),
            (trace.ProxyTracerProvider, trace.NoOpTracerProvider),
        ):
            return False
        provider = metrics.get_meter_provider()
        if isinstance(provider, (_ProxyMeterProvider, metrics.NoOpMeterProvider)):
            return False
        # Auto-configuration can install a real SDK provider with no readers.
        # The public MeterProvider API has no reader discovery method.
        if type(provider) is SDKMeterProvider:
            return bool(provider._sdk_config.metric_readers)
        return True
    except Exception:
        # A broken capability check must not turn into a second SDK measurement.
        return False


def _create_histogram(
    provider: metrics.MeterProvider, client: bool
) -> metrics.Histogram:
    meter = provider.get_meter(_SCOPE, VERSION)
    return meter.create_histogram(
        "knowledge.client.operation.duration"
        if client
        else "gen_ai.retrieval.duration",
        unit="s",
        explicit_bucket_boundaries_advisory=_CLIENT_BUCKETS
        if client
        else _RETRIEVAL_BUCKETS,
    )


_cached_histogram = lru_cache(maxsize=4)(_create_histogram)


def _histogram(provider: metrics.MeterProvider, client: bool) -> metrics.Histogram:
    # Forwarding providers can be unhashable or implement value-based equality.
    if type(provider).__hash__ is object.__hash__:
        return _cached_histogram(provider, client)
    return _create_histogram(provider, client)


def _safe_text(value: str) -> str:
    # Escape lone surrogates so OTLP can encode the rest of the attribute.
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _valid_top_k(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _json(value: object) -> str:
    # The Python trace SDK rejects arrays of objects in span attributes.
    return _safe_text(
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    )


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and len(value) <= _ID_LIMIT and bool(value.strip())


def _documents(entries: list[KnowledgebaseEntry]) -> list[dict]:
    remaining = _CONTENT_LIMIT
    documents = []
    for entry in entries[:_HIT_LIMIT]:
        metadata = entry.metadata or {}
        document = {}
        if _valid_id(metadata.get("id")):
            document["id"] = metadata["id"]
        if _is_score(metadata.get("score")):
            document["score"] = metadata["score"]
        if remaining and entry.content:
            content = entry.content[:remaining]
            document["content"] = content
            remaining -= len(content)
        documents.append(document)
    return documents


def _viking_hit(hit: dict) -> dict:
    # Only include the identifiers and scores needed to inspect a Viking hit.
    summary = {}
    doc_info = hit.get("doc_info")
    if isinstance(doc_info, dict) and _valid_id(doc_info.get("doc_id")):
        summary["doc_id"] = doc_info["doc_id"]
    if _valid_id(hit.get("point_id")):
        summary["point_id"] = hit["point_id"]
    chunk = hit.get("chunk_id")
    if _valid_id(chunk) or (type(chunk) is int and chunk.bit_length() <= 64):
        summary["chunk_id"] = chunk
    for key in ("score", "rerank_score"):
        if _is_score(hit.get(key)):
            summary[key] = hit[key]
    return summary


def record_retrieval_error(outcome: object, error_type: str) -> None:
    """Associate an HTTP failure with the actual return value or exception."""
    with suppress(Exception):
        failures = context.get_value(_RETRIEVAL)
        if failures is not None:
            failures.append((outcome, error_type))


@dataclass
class SearchObservation:
    entries: list[KnowledgebaseEntry] | None = None
    response: dict | None = None
    error_type: str | None = None

    failures: list[tuple[object, str]] = field(default_factory=list, repr=False)

    def match_outcome(self, outcome: object) -> None:
        # A retry or fallback can return another, equally empty list. Only an
        # exact pass-through should inherit a failed attempt's status.
        for failed, error_type in self.failures:
            if failed is outcome:
                self.error_type = error_type
                break

    def record_content(self, span: trace.Span, query: str, top_k: int) -> None:
        if self.error_type or not span.is_recording() or not should_trace_content():
            return
        text = query[:_CONTENT_LIMIT]
        if self.entries is not None:
            span.set_attribute("gen_ai.retrieval.query.text", _safe_text(text))
            span.set_attribute(
                "gen_ai.retrieval.documents", _json(_documents(self.entries))
            )
        elif self.response is not None:
            request: dict[str, str | int] = {"query": text}
            if _valid_top_k(top_k):
                request["limit"] = top_k
            span.set_attribute("veadk.knowledge.viking.request", _json(request))
            hits = self.response.get("result_list") or []
            if isinstance(hits, list):
                summaries = [
                    _viking_hit(hit)
                    for hit in hits[:_HIT_LIMIT]
                    if isinstance(hit, dict)
                ]
                span.set_attribute(
                    "veadk.knowledge.viking.response",
                    _json({"result_list": summaries}),
                )


@dataclass
class _SearchScope:
    """Keep backend exceptions out of generator context managers."""

    name: str
    labels: dict[str, str]
    query: str
    top_k: int
    backend: object | None = None
    suppress_probe: bool = False

    def __enter__(self) -> SearchObservation:
        self.observation = SearchObservation()
        self.span = trace.INVALID_SPAN
        self.token = self.probe_token = None
        self.enabled = False
        try:
            if not is_instrumentation_enabled():
                return self.observation
            if self.suppress_probe:
                # If attachment fails the active probe still owns both signals.
                self.probe_token = context.attach(
                    context.set_value(_SUPPRESS_VIKING, True)
                )
                if self.probe_token is None:
                    return self.observation
        except Exception:
            return self.observation
        self.enabled = True

        self.labels["gen_ai.operation.name"] = self.name
        self.start = time.time_ns()
        self.tick = time.perf_counter_ns()
        attributes = self.labels.copy()
        if self.backend is not None:
            with suppress(Exception):
                provider = getattr(self.backend, "cloud_provider", None)
                if isinstance(provider, str) and provider.strip():
                    attributes["gen_ai.provider.name"] = normalize_cloud_provider(
                        provider
                    )
        try:
            self.span = trace.get_tracer(_SCOPE, VERSION).start_span(
                self.name,
                kind=trace.SpanKind.CLIENT
                if self.name == _CLIENT
                else trace.SpanKind.INTERNAL,
                attributes=attributes,
                start_time=self.start,
            )
        except Exception:
            # Revoke takeover before the SDK runs. A sampling decision, unlike
            # an exception, still returns a span and must keep ownership.
            if self.probe_token is not None:
                self.enabled = False
                with suppress(Exception):
                    context.detach(self.probe_token)
                return self.observation
        # Failure reporting for metrics must work even when span creation fails.
        with suppress(Exception):
            ctx = context.get_current()
            if self.backend is not None:
                ctx = context.set_value(_RETRIEVAL, self.observation.failures, ctx)
            # A no-op tracer can return a non-recording copy of a live parent.
            # Propagate unsampled children that have their own span ID.
            if self.span is not trace.INVALID_SPAN and (
                self.span.is_recording()
                or self.span.get_span_context()
                != trace.get_current_span(ctx).get_span_context()
            ):
                ctx = trace.set_span_in_context(self.span, ctx)
            self.token = context.attach(ctx)
        return self.observation

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.enabled:
            return
        elapsed = time.perf_counter_ns() - self.tick
        try:
            observation = self.observation
            if exc_type is not None:
                observation.match_outcome(exc)
                observation.error_type = observation.error_type or exc_type.__qualname__
            if observation.error_type:
                self.labels["error.type"] = observation.error_type
                with suppress(Exception):
                    self.span.set_attribute("error.type", observation.error_type)
                    self.span.set_status(trace.StatusCode.ERROR)
            with suppress(Exception):
                if self.backend is not None:
                    if _valid_top_k(self.top_k):
                        self.span.set_attribute("gen_ai.retrieval.top_k", self.top_k)
                    if not observation.error_type and observation.entries is not None:
                        self.span.set_attribute(
                            "veadk.retrieval.result_count", len(observation.entries)
                        )
                observation.record_content(self.span, self.query, self.top_k)
            # Record while this span is current so exemplars link to the measured call.
            with suppress(Exception):
                _histogram(metrics.get_meter_provider(), self.name == _CLIENT).record(
                    elapsed / 1e9, self.labels
                )
        finally:
            self.observation.failures.clear()
            for token in (self.token, self.probe_token):
                if token is not None:
                    with suppress(Exception):
                        context.detach(token)
            # Forward the exact outcome to an enclosing retrieval after detaching
            # this scope. KnowledgeBase.search normalizes hits into a new list.
            outcome = exc if exc is not None else self.observation.entries
            if self.observation.error_type and outcome is not None:
                record_retrieval_error(outcome, self.observation.error_type)
            with suppress(Exception):
                self.span.end(end_time=self.start + elapsed)


# Classify directly supplied built-ins without importing optional dependencies.
_BACKEND_NAMES = {
    "veadk.knowledgebase.backends.in_memory_backend": "local",
    "veadk.knowledgebase.backends.opensearch_backend": "opensearch",
    "veadk.knowledgebase.backends.redis_backend": "redis",
    "veadk.knowledgebase.backends.milvus_backend": "milvus",
    "veadk.knowledgebase.backends.tos_vector_backend": "tos_vector",
    "veadk.knowledgebase.backends.vikingdb_knowledge_backend": "viking",
    "veadk.knowledgebase.backends.context_search_backend": "context_search",
    "veadk.knowledgebase.backends.openviking_backend": "openviking",
}


def retrieval(backend: object, instance: object, query: str, top_k: int):
    if not isinstance(backend, str):
        backend = _BACKEND_NAMES.get(type(instance).__module__, "custom")
    return _SearchScope(
        "retrieval",
        {"veadk.knowledge.backend": backend},
        query,
        top_k,
        backend=instance,
    )


def viking_search(collection: str, query: str, top_k: int, *, sdk: bool):
    support = _probe_support() if sdk else None
    if support is False:
        return nullcontext(SearchObservation())
    return _SearchScope(
        _CLIENT,
        {
            "gen_ai.system": "viking_knowledge",
            "gen_ai.operation.type": "tool",
            "gen_ai.knowledge.collection": collection,
            "instrumentation_source": "veadk",
        },
        query,
        top_k,
        suppress_probe=support is True,
    )
