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

from __future__ import annotations

from pathlib import Path

import yaml


WORKFLOW = (
    Path(__file__).parents[1] / ".github/workflows/harness-sidecar-release-gate.yaml"
)


def _run_script(job: dict[str, object]) -> str:
    steps = job.get("steps")
    assert isinstance(steps, list)
    return "\n".join(
        str(step.get("run") or "") for step in steps if isinstance(step, dict)
    )


def test_sidecar_release_gate_requires_sdk_checks() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert jobs["gate"]["needs"] == "backend-gate"
    assert jobs["gate"]["if"] == "${{ always() }}"
    assert 'test "$BACKEND_RESULT" = success' in _run_script(jobs["gate"])
    checks = _run_script(jobs["backend-gate"])
    assert "tests/extensions/harness" in checks
    assert "--fail-under=91" in checks
