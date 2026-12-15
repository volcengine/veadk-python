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

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader
from opentelemetry.sdk.resources import Resource
from requests.structures import CaseInsensitiveDict


def public_header_tags(headers: dict) -> dict[str, str]:
    effective_headers = CaseInsensitiveDict(headers)
    # Only these public headers may become searchable telemetry attributes.
    return {
        key: effective_headers[key]
        for key in (
            "veadk-source",
            "veadk-version",
            "User-Agent",
            "X-Client-Request-Id",
            "x-is-encrypted",
        )
        if key in effective_headers
    }


def metric_header_attributes(headers: dict) -> dict[str, str]:
    return {
        key.lower().replace("-", "_"): value
        for key, value in public_header_tags(headers).items()
    }


class VeADKMeterProvider(MeterProvider):
    """Retain resolved exporter dimensions for measurements recorded before export."""

    def __init__(
        self,
        reader: MetricReader,
        resource: Resource,
        metric_attributes: dict[str, str],
    ) -> None:
        self.metric_attributes = metric_attributes
        super().__init__(metric_readers=[reader], resource=resource)
