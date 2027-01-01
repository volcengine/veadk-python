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

"""Regression tests for the Studio release workflow."""

from pathlib import Path
from typing import Any

import yaml


def test_fork_pr_runs_validation_without_enabling_release_side_effects() -> None:
    workflow = yaml.safe_load(
        (
            Path(__file__).parents[1] / ".github/workflows/publish-studio-release.yaml"
        ).read_text(encoding="utf-8")
    )
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert jobs["harness-sidecar-release-gate"]["if"] == (
        "github.event_name == 'pull_request'"
    )
    assert jobs["verify"]["if"] == (
        "github.event_name == 'pull_request' || "
        "(github.repository == 'volcengine/veadk-python' && "
        "github.ref == 'refs/heads/main')"
    )
    for name in ("release-context", "publish", "notify"):
        assert jobs[name]["if"] == (
            "github.event_name == 'workflow_dispatch' && "
            "github.repository == 'volcengine/veadk-python' && "
            "github.ref == 'refs/heads/main'"
        )


def _publish_job() -> dict[str, Any]:
    workflow_path = (
        Path(__file__).parents[1]
        / ".github"
        / "workflows"
        / "publish-studio-release.yaml"
    )
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    return workflow["jobs"]["publish"]


def test_thin_bundle_input_is_scoped_to_supported_provider() -> None:
    publish = _publish_job()
    providers = {
        entry["provider"]: entry for entry in publish["strategy"]["matrix"]["include"]
    }

    assert providers["volcengine"]["thin_bundles"] == "${{ inputs.thin_bundles }}"
    assert providers["byteplus"]["thin_bundles"] is False
    assert publish["env"]["RELEASE_THIN_BUNDLES"] == "${{ matrix.thin_bundles }}"


def _smoke_script() -> str:
    workflow_path = (
        Path(__file__).parents[1]
        / ".github"
        / "workflows"
        / "publish-studio-release.yaml"
    )
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    step = next(
        step
        for step in workflow["jobs"]["verify"]["steps"]
        if step.get("name") == "Simulate customer update and smoke-test Studio"
    )
    return step["run"]


def test_smoke_gate_is_fresh_amd64_and_runs_before_import_validation() -> None:
    script = _smoke_script()

    assert 'test "$(uname -s)" = "Linux"' in script
    assert 'test "$(uname -m)" = "x86_64"' in script
    assert "COLD_START_DEADLINE_SECONDS=60" in script
    assert "COLD_START_DEADLINE_SECONDS=90" not in script
    assert "STUDIO_MAX_BUNDLE_BYTES=$((256 * 1024 * 1024))" in script
    assert script.index("smoke_studio byteplus") < script.index("import frontend")
    assert script.index("smoke_studio volcengine") < script.index("import frontend")
    assert 'runtime_venv="$RUNNER_TEMP/studio-release-runtime-${provider}"' in script


def test_smoke_gate_executes_bundle_as_low_privilege_user() -> None:
    script = _smoke_script()

    assert 'permission_probe_root="$(mktemp -d)"' in script
    assert 'permission_probe="$permission_probe_root/package"' in script
    assert 'sudo chown nobody "$permission_probe_state"' in script
    assert 'unzip -q "${bundle[0]}" -d "$permission_probe"' in script
    assert 'test "$(stat -c %a "$permission_probe/run.sh")" = "755"' in script
    assert (
        'test "$(stat -c %a "$permission_probe/agentkit-linux-x64.tar.gz")" = "644"'
        in script
    )
    assert "sudo -u nobody -H env" in script
    assert '"$permission_probe/run.sh"' in script


def test_smoke_gate_sets_state_mode_before_transferring_ownership() -> None:
    script = _smoke_script()

    chmod_state = script.index('chmod 700 "$permission_probe_state"')
    chown_state = script.index('sudo chown nobody "$permission_probe_state"')

    assert chmod_state < chown_state


def test_smoke_gate_survives_platform_entrypoint_mode_normalization() -> None:
    script = _smoke_script()

    assert 'chmod 644 "$permission_probe/run.sh"' in script
    assert 'bash "$permission_probe/run.sh"' in script


def test_smoke_gate_requires_unexpected_studio_exit_to_fail_closed() -> None:
    script = _smoke_script()

    assert "if sudo -u nobody -H env \\\n" in script
    assert 'direct_stderr="$permission_probe_root/direct.stderr"' in script
    assert 'normalized_stderr="$permission_probe_root/normalized.stderr"' in script
    assert "permission_probe_state/direct.stderr" not in script
    assert "permission_probe_state/normalized.stderr" not in script
    assert script.count('grep -qx "studio_process_exited_unexpectedly"') == 2
    assert 'echo "entrypoint accepted an unexpected Studio exit" >&2' in script
    assert (
        'echo "normalized entrypoint accepted an unexpected Studio exit" >&2' in script
    )
