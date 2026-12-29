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

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from veadk.evaluation.types import EvalResultCaseData, EvalResultMetadata

pytest.importorskip("prometheus_client")
from veadk.evaluation.utils import prometheus  # noqa: E402


def _push(name, count):
    cases = [
        EvalResultCaseData(
            id=f"{name}-{i}",
            input="question",
            actual_output="answer",
            expected_output="answer",
            score="1",
            reason="match",
            status="PASSED",
            latency="10",
        )
        for i in range(count)
    ]
    prometheus.push_to_prometheus(
        test_name=name,
        test_cases_total=count,
        test_cases_failure=0,
        test_cases_pass=count,
        test_data_list=cases,
        eval_data=EvalResultMetadata(
            tested_model=f"{name}-{count}", judge_model="judge"
        ),
    )


def _labels(registry, metric):
    return [
        sample.labels["data"]
        for family in registry.collect()
        for sample in family.samples
        if sample.name == metric
    ]


def test_push_replaces_samples_even_when_the_next_run_is_empty(monkeypatch):
    snapshots = []

    def capture(*, registry, **kwargs):
        snapshots.append(
            (_labels(registry, "test_cases_data"), _labels(registry, "eval_data"))
        )

    monkeypatch.setattr(prometheus, "post_pushgateway", capture)
    _push("repeat", 2)
    _push("repeat", 0)

    assert len(snapshots[0][0]) == 2
    assert snapshots[1][0] == []
    assert snapshots[1][1] == [str(EvalResultMetadata("repeat-0", "judge").__dict__)]


def test_overlapping_pushes_collect_their_own_metrics(monkeypatch):
    ready = Barrier(2)
    snapshots = {}

    def capture(*, registry, grouping_key, job_name, **kwargs):
        assert job_name == "veadk_eval_job"
        ready.wait(timeout=10)
        snapshots[grouping_key["test_name"]] = (
            registry.get_sample_value("test_cases_total"),
            _labels(registry, "test_cases_data"),
            _labels(registry, "eval_data"),
        )

    monkeypatch.setattr(prometheus, "post_pushgateway", capture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pushes = [pool.submit(_push, "first", 1), pool.submit(_push, "second", 2)]
        for push in pushes:
            push.result()

    for name, count in [("first", 1), ("second", 2)]:
        total, cases, metadata = snapshots[name]
        assert total == len(cases) == count
        assert all(name in case for case in cases)
        assert metadata == [
            str(EvalResultMetadata(f"{name}-{count}", "judge").__dict__)
        ]
