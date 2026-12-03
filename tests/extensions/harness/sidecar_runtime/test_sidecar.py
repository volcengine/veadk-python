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

import gc
import json
import stat
import subprocess
import sys
import textwrap
import threading
import time
import urllib.request
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe

import pytest

from veadk.extensions.harness.sidecar_runtime.sidecar import (
    _configure_structured_mcp_upstreams,
    _terminate_process,
    HarnessSidecarError,
    HarnessSidecarRuntimeUnavailable,
    doctor_harness_sidecar,
    run_with_harness_sidecar,
    start_harness_sidecar,
)
from veadk.extensions.harness.sidecar_runtime.sidecar_config import (
    HarnessSidecarConfig,
    SidecarBindingSpec,
)


def test_zero_structured_mcp_is_valid_and_does_not_reactivate_legacy_upstream() -> None:
    config = HarnessSidecarConfig(
        profile="ops",
        model_proxy={"enabled": False},
        mcp_gateway={"enabled": True},
    )
    runtime_env = {
        "MCP_SERVERS_JSON": "[]",
        "MCP_URLS": "https://stale-mcp.example.com/mcp",
        "MCP_API_KEY": "stale-test-key",
    }

    resolved, relays = _configure_structured_mcp_upstreams(config, runtime_env)

    assert resolved is config
    assert relays == []
    assert "MCP_SERVERS_JSON" not in runtime_env
    assert "MCP_URLS" not in runtime_env
    assert "MCP_API_KEY" not in runtime_env


@pytest.fixture
def fake_runtime(tmp_path: Path) -> Path:
    path = tmp_path / "fake_runtime.py"
    path.write_text(
        textwrap.dedent(
            """
            import json
            import signal
            import sys
            import time

            if sys.argv[1] == "doctor":
                print(json.dumps({"status": "ok", "internal_kernel": True}))
                raise SystemExit(0)

            config_path = sys.argv[sys.argv.index("--config") + 1]
            config = json.load(open(config_path, encoding="utf-8"))
            capture = __import__("os").environ.get("FAKE_RUNTIME_CAPTURE")
            if capture:
                open(capture, "w", encoding="utf-8").write(json.dumps(config))
            env_capture = __import__("os").environ.get("FAKE_RUNTIME_ENV_CAPTURE")
            if env_capture:
                keys = (
                    "ENABLE_APMPLUS",
                    "ENABLE_COZELOOP",
                    "ENABLE_TLS",
                    "OTEL_SDK_DISABLED",
                    "UNRELATED_RUNTIME_ENV",
                )
                values = {key: __import__("os").environ.get(key) for key in keys}
                mcp_key_env = config["mcp_gateway"].get("upstream_api_key_env", "")
                values["MCP_RELAY_KEY_CONFIGURED"] = bool(
                    mcp_key_env and __import__("os").environ.get(mcp_key_env)
                )
                open(env_capture, "w", encoding="utf-8").write(json.dumps(values))
            model_enabled = config["model_proxy"]["enabled"]
            mcp_enabled = config["mcp_gateway"]["enabled"]
            configured_mcp_urls = config["mcp_gateway"].get("upstreams") or []
            mcp_urls = [
                "http://127.0.0.1:18899/" + url.rstrip("/").rsplit("/", 1)[-1]
                for url in configured_mcp_urls
            ] or [
                __import__("os").environ.get(
                    "FAKE_RUNTIME_MCP_URL",
                    "http://127.0.0.1:18899/metrics",
                )
            ]
            discovery = {
                "schema_version": "1",
                "status": "ok",
                "profile": config["profile"],
                "model_proxy": (
                    {"url": "http://127.0.0.1:18787/api/v3"}
                    if model_enabled else {}
                ),
                "mcp_gateway": (
                    {"urls": mcp_urls}
                    if mcp_enabled else {}
                ),
                "env": {
                    "HARNESS_SIDECAR_ENABLED": "true",
                    "HARNESS_PROFILE": config["profile"],
                },
                "diagnostics": [],
            }
            if model_enabled:
                discovery["env"]["MODEL_AGENT_API_BASE"] = (
                    "http://127.0.0.1:18787/api/v3"
                )
            if mcp_enabled:
                discovery["env"]["MCP_URLS"] = ",".join(mcp_urls)
            print(json.dumps(discovery), flush=True)
            if __import__("os").environ.get("FAKE_RUNTIME_EXIT_AFTER_DISCOVERY"):
                time.sleep(0.1)
                raise SystemExit(23)
            running = True
            def stop(*_args):
                global running
                running = False
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            while running:
                time.sleep(0.05)
            """
        ),
        encoding="utf-8",
    )
    return path


def _config(fake_runtime: Path) -> HarnessSidecarConfig:
    return HarnessSidecarConfig(
        profile="ops", runtime_command=[sys.executable, str(fake_runtime)]
    )


def test_start_applies_and_restores_binding_env(
    fake_runtime: Path, tmp_path: Path
) -> None:
    capture = tmp_path / "runtime-config.json"
    environ = {
        "MODEL_AGENT_API_BASE": "https://real-model/api/v3",
        "MCP_URLS": "https://real-mcp/metrics",
        "FAKE_RUNTIME_CAPTURE": str(capture),
    }
    binding = start_harness_sidecar(
        _config(fake_runtime), apply_env=True, environ=environ
    )
    try:
        assert binding.process is not None and binding.process.poll() is None
        assert environ["MODEL_AGENT_API_BASE"].startswith("http://127.0.0.1")
        assert environ["MCP_URLS"].endswith("/metrics")
        assert stat.S_IMODE(binding.config_path.stat().st_mode) == 0o600
        runtime_config = json.loads(capture.read_text(encoding="utf-8"))
        assert runtime_config["profile"] == "ops"
        assert "runtime_command" not in runtime_config
    finally:
        binding.stop()
    assert environ["MODEL_AGENT_API_BASE"] == "https://real-model/api/v3"
    assert environ["MCP_URLS"] == "https://real-mcp/metrics"
    assert binding.config_path.exists() is False


def test_runtime_process_env_is_separate_from_binding_target(
    fake_runtime: Path, tmp_path: Path
) -> None:
    capture = tmp_path / "runtime-env.json"
    target_env = {
        "ORIGINAL": "target",
        "ENABLE_APMPLUS": "true",
        "OTEL_SDK_DISABLED": "false",
    }
    runtime_env = {
        "ORIGINAL": "runtime",
        "ENABLE_APMPLUS": "true",
        "ENABLE_COZELOOP": "true",
        "ENABLE_TLS": "true",
        "OTEL_SDK_DISABLED": "false",
        "UNRELATED_RUNTIME_ENV": "preserved",
        "FAKE_RUNTIME_ENV_CAPTURE": str(capture),
    }

    binding = start_harness_sidecar(
        _config(fake_runtime),
        apply_env=True,
        environ=target_env,
        process_env=runtime_env,
    )
    try:
        assert target_env["ORIGINAL"] == "target"
        assert target_env["ENABLE_APMPLUS"] == "true"
        assert target_env["OTEL_SDK_DISABLED"] == "false"
        assert target_env["MODEL_AGENT_API_BASE"].startswith("http://127.0.0.1")
        child_env = json.loads(capture.read_text(encoding="utf-8"))
        assert child_env == {
            "ENABLE_APMPLUS": "false",
            "ENABLE_COZELOOP": "false",
            "ENABLE_TLS": "false",
            "OTEL_SDK_DISABLED": "true",
            "UNRELATED_RUNTIME_ENV": "preserved",
            "MCP_RELAY_KEY_CONFIGURED": False,
        }
    finally:
        binding.stop()


def test_structured_mcp_configuration_is_converted_for_private_runtime(
    fake_runtime: Path, tmp_path: Path
) -> None:
    config_capture = tmp_path / "runtime-config.json"
    env_capture = tmp_path / "runtime-env.json"
    environ = {
        "MCP_SERVERS_JSON": json.dumps(
            [
                {
                    "name": "public",
                    "url": "https://mcp.example.test/public/mcp",
                },
                {
                    "name": "orders",
                    "url": "https://mcp.example.test/orders/mcp",
                    "headers": {"Authorization": "Bearer orders-test-token"},
                },
            ]
        ),
        "HARNESS_SIDECAR_APIG_ENDPOINT": "http://127.0.0.1:9",
        "HARNESS_SIDECAR_APIG_API_KEY": "runtime-gateway-test-marker",
        "FAKE_RUNTIME_CAPTURE": str(config_capture),
        "FAKE_RUNTIME_ENV_CAPTURE": str(env_capture),
    }
    config = HarnessSidecarConfig(
        profile="default",
        fail_open=False,
        transport="apig_runtime_port",
        runtime_command=[sys.executable, str(fake_runtime)],
        model_proxy={"enabled": False},
        mcp_gateway={
            "enabled": True,
            "host": "0.0.0.0",
            "port": 18788,
            "prefer_configured_upstream_api_key": True,
            "fail_open": False,
        },
    )

    binding = start_harness_sidecar(
        config,
        apply_env=True,
        environ=environ,
        process_env=environ,
    )
    try:
        runtime_config = json.loads(config_capture.read_text(encoding="utf-8"))
        upstreams = runtime_config["mcp_gateway"]["upstreams"]
        assert len(upstreams) == 2
        assert all(url.startswith("http://127.0.0.1:") for url in upstreams)
        assert upstreams[0].endswith("/mcp-public-1")
        assert upstreams[1].endswith("/mcp-orders-2")
        assert runtime_config["mcp_gateway"]["prefer_configured_upstream_api_key"]
        assert runtime_config["mcp_gateway"]["upstream_api_key_env"] == (
            "VEADK_HARNESS_MCP_RELAY_API_KEY"
        )
        child_env = json.loads(env_capture.read_text(encoding="utf-8"))
        assert child_env["MCP_RELAY_KEY_CONFIGURED"] is True
        assert len(binding._upstream_relays) == 2
        assert len(binding.spec.mcp_urls) == 2
        assert environ["MCP_API_KEY"] == "runtime-gateway-test-marker"
    finally:
        binding.stop()


def test_apig_runtime_port_relay_replaces_gateway_authorization(
    fake_runtime: Path,
) -> None:
    observed: dict[str, str] = {}

    class GatewayHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length:
                self.rfile.read(length)
            observed["authorization"] = self.headers.get("Authorization", "")
            observed["port"] = self.headers.get("X-Faas-Proxy-Port", "")
            observed["path"] = self.path
            payload = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
    gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    gateway_thread.start()
    host, port = gateway.server_address[:2]
    gateway_url = f"http://{host}:{port}"
    original_model_url = "https://model.example/api/v3"
    gateway_marker = token_urlsafe(24)
    environ = {
        "MODEL_AGENT_API_BASE": original_model_url,
        "HARNESS_SIDECAR_APIG_ENDPOINT": gateway_url,
        "HARNESS_SIDECAR_APIG_API_KEY": gateway_marker,
    }
    config = HarnessSidecarConfig(
        profile="default",
        fail_open=False,
        transport="apig_runtime_port",
        runtime_command=[sys.executable, str(fake_runtime)],
        model_proxy={
            "enabled": True,
            "host": "0.0.0.0",
            "port": 18787,
            "upstream_base_url": original_model_url,
            "prefer_configured_upstream_api_key": True,
        },
        mcp_gateway={"enabled": False},
    )
    binding = start_harness_sidecar(
        config,
        apply_env=True,
        environ=environ,
        process_env=environ,
    )
    try:
        request = urllib.request.Request(
            f"{environ['MODEL_AGENT_API_BASE']}/chat/completions",
            data=b"{}",
            headers={"Authorization": "Bearer model-upstream-sentinel"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
        assert observed == {
            "authorization": f"Bearer {gateway_marker}",
            "port": "18787",
            "path": "/api/v3/chat/completions",
        }
    finally:
        binding.stop()
        gateway.shutdown()
        gateway.server_close()
        gateway_thread.join(timeout=5)

    assert environ["MODEL_AGENT_API_BASE"] == original_model_url


def test_apig_runtime_port_uses_stable_proxy_free_mcp_loopback(
    fake_runtime: Path,
) -> None:
    gateway_requests: list[str] = []
    sidecar_requests: list[dict[str, str]] = []

    class GatewayHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            gateway_requests.append(self.path)
            payload = b'{"error":"application must not hairpin through APIG"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    class SidecarHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length:
                self.rfile.read(length)
            sidecar_requests.append(
                {
                    "authorization": self.headers.get("Authorization", ""),
                    "path": self.path,
                }
            )
            payload = b'{"jsonrpc":"2.0","id":1,"result":{"tools":[]}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
    gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    gateway_thread.start()
    host, port = gateway.server_address[:2]
    sidecar = ThreadingHTTPServer(("127.0.0.1", 0), SidecarHandler)
    sidecar_thread = threading.Thread(target=sidecar.serve_forever, daemon=True)
    sidecar_thread.start()
    _, sidecar_port = sidecar.server_address[:2]
    original_toolset_url = "https://toolset.example/metrics"
    toolset_marker = token_urlsafe(24)
    gateway_marker = token_urlsafe(24)
    environ = {
        "FAKE_RUNTIME_MCP_URL": f"http://0.0.0.0:{sidecar_port}/metrics",
        "TOOL_MCP_ROUTER_URL": original_toolset_url,
        "TOOL_MCP_ROUTER_API_KEY": toolset_marker,
        "HARNESS_SIDECAR_APIG_ENDPOINT": f"http://{host}:{port}",
        "HARNESS_SIDECAR_APIG_API_KEY": gateway_marker,
    }
    config = HarnessSidecarConfig(
        profile="default",
        fail_open=False,
        transport="apig_runtime_port",
        runtime_command=[sys.executable, str(fake_runtime)],
        model_proxy={
            "enabled": False,
        },
        mcp_gateway={
            "enabled": True,
            "host": "0.0.0.0",
            "port": 18788,
            "upstreams_env": "TOOL_MCP_ROUTER_URL",
            "upstream_api_key_env": "TOOL_MCP_ROUTER_API_KEY",
            "prefer_configured_upstream_api_key": True,
            "fail_open": False,
        },
    )
    binding = start_harness_sidecar(
        config,
        apply_env=True,
        environ=environ,
        process_env=environ,
    )
    try:
        sidecar_url = environ["MCP_URLS"]
        assert sidecar_url.startswith("http://127.0.0.1:")
        assert sidecar_url.endswith("/metrics")
        assert sidecar_url != f"http://127.0.0.1:{sidecar_port}/metrics"
        assert len(binding._relays) == 1
        assert type(binding._relays[0]).__name__ == "SidecarMcpHttpRelay"
        assert environ["MCP_API_KEY"] == gateway_marker
        assert environ["TOOL_MCP_ROUTER_URL"] == original_toolset_url
        assert environ["TOOL_MCP_ROUTER_API_KEY"] == toolset_marker
        request = urllib.request.Request(
            sidecar_url,
            data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
            headers={"Authorization": f"Bearer {environ['MCP_API_KEY']}"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
        assert sidecar_requests == [
            {
                "authorization": f"Bearer {gateway_marker}",
                "path": "/metrics",
            }
        ]
        assert gateway_requests == []
    finally:
        binding.stop()
        sidecar.shutdown()
        sidecar.server_close()
        sidecar_thread.join(timeout=5)
        gateway.shutdown()
        gateway.server_close()
        gateway_thread.join(timeout=5)

    assert environ["TOOL_MCP_ROUTER_URL"] == original_toolset_url
    assert environ["TOOL_MCP_ROUTER_API_KEY"] == toolset_marker
    assert "MODEL_AGENT_API_BASE" not in environ
    assert "MCP_URLS" not in environ
    assert "MCP_API_KEY" not in environ


def test_runtime_exit_switches_stable_model_url_to_direct_upstream(
    fake_runtime: Path,
) -> None:
    requests: list[str] = []

    class DirectHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            requests.append(self.path)
            payload = b"direct-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    direct = ThreadingHTTPServer(("127.0.0.1", 0), DirectHandler)
    direct_thread = threading.Thread(target=direct.serve_forever, daemon=True)
    direct_thread.start()
    host, port = direct.server_address[:2]
    direct_url = f"http://{host}:{port}/api/v3"
    environ = {"MODEL_AGENT_API_BASE": direct_url}
    config = HarnessSidecarConfig(
        profile="default",
        runtime_command=[sys.executable, str(fake_runtime)],
        model_proxy={"enabled": True, "upstream_base_url": direct_url},
        mcp_gateway={"enabled": False},
    )
    binding = start_harness_sidecar(
        config,
        apply_env=True,
        environ=environ,
        process_env={"FAKE_RUNTIME_EXIT_AFTER_DISCOVERY": "1"},
    )
    stable_url = environ["MODEL_AGENT_API_BASE"]

    try:
        deadline = time.monotonic() + 5
        while binding.spec.status != "degraded" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert binding.spec.status == "degraded"
        assert stable_url.startswith("http://127.0.0.1:")
        assert stable_url != direct_url
        assert environ["MODEL_AGENT_API_BASE"] == stable_url
        assert "HARNESS_SIDECAR_ENABLED" not in environ
        with urllib.request.urlopen(
            f"{stable_url}/chat/completions", timeout=5
        ) as response:
            assert response.read() == b"direct-ok"
        assert binding.spec.diagnostics[-1]["status"] == "degraded"
    finally:
        binding.stop()
        direct.shutdown()
        direct.server_close()
        direct_thread.join(timeout=5)

    assert environ["MODEL_AGENT_API_BASE"] == direct_url
    assert requests == ["/api/v3/chat/completions"]


def test_runtime_exit_switches_stable_mcp_url_to_env_upstream(
    fake_runtime: Path,
) -> None:
    requests: list[str] = []

    class DirectHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            requests.append(self.path)
            payload = b"direct-mcp-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    direct = ThreadingHTTPServer(("127.0.0.1", 0), DirectHandler)
    direct_thread = threading.Thread(target=direct.serve_forever, daemon=True)
    direct_thread.start()
    host, port = direct.server_address[:2]
    direct_url = f"http://{host}:{port}/metrics"
    environ = {"MCP_URLS": direct_url}
    config = HarnessSidecarConfig(
        profile="default",
        runtime_command=[sys.executable, str(fake_runtime)],
        model_proxy={"enabled": False},
        mcp_gateway={"enabled": True, "upstreams_env": "MCP_URLS"},
    )
    binding = start_harness_sidecar(
        config,
        apply_env=True,
        environ=environ,
        process_env={
            "FAKE_RUNTIME_EXIT_AFTER_DISCOVERY": "1",
            "MCP_URLS": direct_url,
        },
    )
    stable_url = environ["MCP_URLS"]

    try:
        deadline = time.monotonic() + 5
        while binding.spec.status != "degraded" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert binding.spec.status == "degraded"
        assert stable_url.startswith("http://127.0.0.1:")
        assert stable_url != direct_url
        assert environ["MCP_URLS"] == stable_url
        request = urllib.request.Request(
            f"{stable_url}/tools/call", data=b"{}", method="POST"
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.read() == b"direct-mcp-ok"
    finally:
        binding.stop()
        direct.shutdown()
        direct.server_close()
        direct_thread.join(timeout=5)

    assert environ["MCP_URLS"] == direct_url
    assert requests == ["/metrics/tools/call"]


def test_run_wraps_child_with_sidecar_environment(
    fake_runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "MODEL_AGENT_API_BASE", "https://parent-model.example.test/api/v3"
    )
    monkeypatch.setenv("MCP_URLS", "https://parent-mcp.example.test/metrics")
    output = tmp_path / "child-env.json"
    child = tmp_path / "child.py"
    child.write_text(
        "import json, os, sys; "
        "json.dump({'model': os.getenv('MODEL_AGENT_API_BASE'), "
        "'mcp': os.getenv('MCP_URLS')}, open(sys.argv[1], 'w'))",
        encoding="utf-8",
    )

    exit_code = run_with_harness_sidecar(
        _config(fake_runtime), [sys.executable, str(child), str(output)], env={}
    )

    assert exit_code == 0
    values = json.loads(output.read_text(encoding="utf-8"))
    assert values["model"] == "http://127.0.0.1:18787/api/v3"
    assert values["mcp"] == "http://127.0.0.1:18899/metrics"


def test_doctor_uses_product_runtime_entrypoint(fake_runtime: Path) -> None:
    report = doctor_harness_sidecar(_config(fake_runtime))

    assert report == {"status": "ok", "internal_kernel": True}


def test_missing_runtime_has_customer_facing_install_hint(monkeypatch) -> None:
    monkeypatch.delenv("AGENTKIT_HARNESS_RUNTIME_COMMAND", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    with pytest.raises(
        HarnessSidecarRuntimeUnavailable,
        match="private Runtime is cloud-only",
    ):
        start_harness_sidecar({"profile": "ops"})


def test_run_fails_open_to_direct_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = tmp_path / "direct.txt"
    monkeypatch.delenv("AGENTKIT_HARNESS_RUNTIME_COMMAND", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    with pytest.warns(RuntimeWarning, match="running command directly"):
        exit_code = run_with_harness_sidecar(
            {"profile": "ops", "fail_open": True},
            [sys.executable, "-c", f"open({str(output)!r}, 'w').write('ok')"],
        )

    assert exit_code == 0
    assert output.read_text(encoding="utf-8") == "ok"


def test_run_fails_open_when_runtime_discovery_is_invalid(tmp_path: Path) -> None:
    runtime = tmp_path / "invalid-runtime.py"
    runtime.write_text("print('not-json', flush=True)", encoding="utf-8")
    output = tmp_path / "direct-after-invalid-runtime.txt"

    with pytest.warns(RuntimeWarning, match="running command directly"):
        exit_code = run_with_harness_sidecar(
            {
                "profile": "ops",
                "fail_open": True,
                "runtime_command": [sys.executable, str(runtime)],
            },
            [sys.executable, "-c", f"open({str(output)!r}, 'w').write('ok')"],
        )

    assert exit_code == 0
    assert output.read_text(encoding="utf-8") == "ok"


def test_doctor_has_a_bounded_timeout(tmp_path: Path) -> None:
    runtime = tmp_path / "slow-runtime.py"
    runtime.write_text("import time; time.sleep(30)", encoding="utf-8")

    with pytest.raises(HarnessSidecarError, match="doctor timed out"):
        doctor_harness_sidecar(
            {
                "runtime_command": [sys.executable, str(runtime)],
                "startup_timeout_seconds": 0.1,
            }
        )


def test_discovery_v2_reports_product_activation_state() -> None:
    spec = SidecarBindingSpec.from_discovery(
        {
            "schema_version": "agentkit.harness-sidecar.discovery/v2",
            "status": "degraded",
            "profile": "ops",
            "requested_components": ["context_engine", "verifier"],
            "effective_components": ["context_engine", "verifier"],
            "active_components": ["context_engine"],
            "failed_components": ["verifier"],
            "endpoints": {"model_proxy_url": "http://127.0.0.1:18787/api/v3"},
            "runtime": {
                "installed_internal_components": [
                    "runtime_core",
                    "ops",
                    "goal_runtime",
                    "model_proxy",
                ]
            },
            "plan_hash": "sha256:test",
        }
    )

    assert spec.model_proxy_url == "http://127.0.0.1:18787/api/v3"
    assert spec.requested_components == ["context_engine", "verifier"]
    assert spec.effective_components == ["context_engine", "verifier"]
    assert spec.active_components == ["context_engine"]
    assert spec.failed_components == ["verifier"]
    assert spec.runtime_components == [
        "runtime_core",
        "ops",
        "goal_runtime",
        "model_proxy",
    ]
    assert spec.plan_hash == "sha256:test"


def test_stop_closes_process_streams_and_releases_binding_references(
    fake_runtime: Path,
) -> None:
    binding = start_harness_sidecar(_config(fake_runtime))
    process = binding.process
    assert process is not None
    binding_ref = weakref.ref(binding)
    process_ref = weakref.ref(process)

    binding.stop()

    assert process.stdout is not None and process.stderr is not None
    assert process.stdout.closed
    assert process.stderr.closed
    assert binding.process is None
    # Stopping twice must stay an idempotent no-op.
    binding.stop()

    del binding
    del process
    gc.collect()
    # The atexit callback must not keep the binding, Popen, or pipes alive.
    assert binding_ref() is None
    assert process_ref() is None


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="/proc/self/fd is Linux-specific",
)
def test_repeated_start_stop_returns_file_descriptors_to_baseline(
    fake_runtime: Path,
) -> None:
    fd_directory = Path("/proc/self/fd")

    def open_fd_count() -> int:
        return len(list(fd_directory.iterdir()))

    baseline = open_fd_count()
    for _ in range(3):
        binding = start_harness_sidecar(_config(fake_runtime))
        binding.stop()
    gc.collect()

    assert open_fd_count() == baseline


def test_terminate_process_closes_streams_for_running_and_exited_children() -> None:
    cases = (
        [sys.executable, "-c", "import time; time.sleep(30)"],
        [sys.executable, "-c", "pass"],
    )
    for command in cases:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if command[-1] == "pass":
            process.wait(timeout=5)

        _terminate_process(process)

        assert process.stdout is not None and process.stderr is not None
        assert process.stdout.closed
        assert process.stderr.closed
