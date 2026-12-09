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

import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def _load_agentkit_module():
    module_path = (
        Path(__file__).resolve().parents[3]
        / "veadk"
        / "tools"
        / "builtin_tools"
        / "_agentkit.py"
    )

    fake_veadk = types.ModuleType("veadk")
    fake_veadk.__path__ = []  # type: ignore[attr-defined]
    fake_auth = types.ModuleType("veadk.auth")
    fake_auth.__path__ = []  # type: ignore[attr-defined]
    fake_veauth = types.ModuleType("veadk.auth.veauth")
    fake_veauth.__path__ = []  # type: ignore[attr-defined]
    fake_veauth_utils = types.ModuleType("veadk.auth.veauth.utils")
    fake_config = types.ModuleType("veadk.config")
    fake_utils = types.ModuleType("veadk.utils")
    fake_utils.__path__ = []  # type: ignore[attr-defined]
    fake_logger = types.ModuleType("veadk.utils.logger")
    fake_sign = types.ModuleType("veadk.utils.volcengine_sign")

    def fake_getenv(env_name, default_value="", allow_false_values=False):
        value = os.getenv(env_name, default_value)
        if allow_false_values:
            return value
        if value:
            return value
        raise ValueError(
            f"The environment variable `{env_name}` not exists. Please set this in your environment variable or config.yaml."
        )

    class _FakeCredential:
        access_key_id = "ak"
        secret_access_key = "sk"
        session_token = "token"

    class _FakeLogger:
        def debug(self, *_args, **_kwargs):
            return None

        def warning(self, *_args, **_kwargs):
            return None

        def error(self, *_args, **_kwargs):
            return None

    fake_veauth_utils.get_credential_from_vefaas_iam = lambda: _FakeCredential()
    fake_config.getenv = fake_getenv
    fake_logger.get_logger = lambda _name: _FakeLogger()
    fake_sign.ve_request = lambda **_kwargs: {"Result": {"AccountId": "test-account"}}

    stub_modules = {
        "veadk": fake_veadk,
        "veadk.auth": fake_auth,
        "veadk.auth.veauth": fake_veauth,
        "veadk.auth.veauth.utils": fake_veauth_utils,
        "veadk.config": fake_config,
        "veadk.utils": fake_utils,
        "veadk.utils.logger": fake_logger,
        "veadk.utils.volcengine_sign": fake_sign,
    }

    with patch.dict(sys.modules, stub_modules):
        spec = importlib.util.spec_from_file_location(
            "test_agentkit_module", module_path
        )
        module = importlib.util.module_from_spec(spec)
        assert spec is not None
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module


class TestResolveAgentkitToolId(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agentkit_module = _load_agentkit_module()

    def setUp(self):
        self.env_patcher = patch.dict(
            os.environ,
            {},
            clear=False,
        )
        self.env_patcher.start()
        for env_name in [
            "AGENTKIT_TOOL_ID",
            "AGENTKIT_TOOL_ID_SCRIPT",
            "AGENTKIT_TOOL_ID_SKILLS",
            "AGENTKIT_TOOL_ID_OPENCODE",
            "AGENTKIT_ENVIRONMENT_ID",
            "AGENTKIT_ENVIRONMENT_REGION",
            "AGENTKIT_ENVIRONMENT_HOST",
            "AGENTKIT_OPENAPI_HOST",
            "AGENTKIT_TOOL_REGION",
            "AGENTKIT_TOOL_HOST",
            "AGENTKIT_TOOL_SERVICE_CODE",
            "AGENTKIT_TOOL_SCHEME",
            "CLOUD_PROVIDER",
            "REGION",
            "VOLCENGINE_ACCESS_KEY",
            "VOLCENGINE_SECRET_KEY",
            "VOLCENGINE_SESSION_TOKEN",
            "BYTEPLUS_SESSION_TOKEN",
        ]:
            os.environ.pop(env_name, None)
        self.agentkit_module.clear_agentkit_environment_cache()

    def tearDown(self):
        self.env_patcher.stop()

    def test_resolve_prefers_script_tool_id(self):
        os.environ["AGENTKIT_TOOL_ID_SCRIPT"] = "script-tool"
        os.environ["AGENTKIT_TOOL_ID"] = "default-tool"

        tool_id = self.agentkit_module.resolve_agentkit_tool_id(
            "AGENTKIT_TOOL_ID_SCRIPT"
        )

        self.assertEqual(tool_id, "script-tool")

    def test_resolve_prefers_skills_tool_id(self):
        os.environ["AGENTKIT_TOOL_ID_SKILLS"] = "skills-tool"
        os.environ["AGENTKIT_TOOL_ID"] = "default-tool"

        tool_id = self.agentkit_module.resolve_agentkit_tool_id(
            "AGENTKIT_TOOL_ID_SKILLS"
        )

        self.assertEqual(tool_id, "skills-tool")

    def test_resolve_prefers_opencode_tool_id(self):
        os.environ["AGENTKIT_TOOL_ID_OPENCODE"] = "opencode-tool"
        os.environ["AGENTKIT_TOOL_ID"] = "default-tool"

        tool_id = self.agentkit_module.resolve_agentkit_tool_id(
            "AGENTKIT_TOOL_ID_OPENCODE"
        )

        self.assertEqual(tool_id, "opencode-tool")

    def test_resolve_falls_back_to_default_tool_id(self):
        os.environ["AGENTKIT_TOOL_ID"] = "default-tool"

        tool_id = self.agentkit_module.resolve_agentkit_tool_id()

        self.assertEqual(tool_id, "default-tool")

    def test_resolve_raises_when_all_tool_ids_missing(self):
        with self.assertRaisesRegex(
            ValueError, "AGENTKIT_TOOL_ID.*AGENTKIT_ENVIRONMENT_ID"
        ):
            self.agentkit_module.resolve_agentkit_tool_id("AGENTKIT_TOOL_ID_SCRIPT")

    def test_resolve_prefers_tool_id_over_environment_id(self):
        os.environ["AGENTKIT_TOOL_ID"] = "default-tool"
        os.environ["AGENTKIT_ENVIRONMENT_ID"] = "env-123"

        with patch.object(self.agentkit_module, "ve_request") as ve_request:
            tool_id = self.agentkit_module.resolve_agentkit_tool_id(
                "AGENTKIT_TOOL_ID_SCRIPT"
            )

        self.assertEqual(tool_id, "default-tool")
        ve_request.assert_not_called()

    def test_resolve_from_environment_id_uses_control_plane_and_caches(self):
        os.environ["AGENTKIT_ENVIRONMENT_ID"] = "env-123"
        os.environ["AGENTKIT_ENVIRONMENT_REGION"] = "cn-shanghai"
        os.environ["VOLCENGINE_ACCESS_KEY"] = "env-ak"
        os.environ["VOLCENGINE_SECRET_KEY"] = "env-sk"

        with patch.object(
            self.agentkit_module,
            "ve_request",
            return_value={
                "Result": {
                    "EnvironmentId": "env-123",
                    "Status": "Active",
                    "ToolId": "t-from-env",
                    "Config": {"Type": "Cloud"},
                }
            },
        ) as ve_request:
            first = self.agentkit_module.resolve_agentkit_tool_id(
                "AGENTKIT_TOOL_ID_SCRIPT"
            )
            second = self.agentkit_module.resolve_agentkit_tool_id()

        self.assertEqual(first, "t-from-env")
        self.assertEqual(second, "t-from-env")
        ve_request.assert_called_once()
        kwargs = ve_request.call_args.kwargs
        self.assertEqual(kwargs["action"], "GetEnvironment")
        self.assertEqual(kwargs["request_body"], {"EnvironmentId": "env-123"})
        self.assertEqual(kwargs["service"], "agentkit")
        self.assertEqual(kwargs["version"], "2025-10-30")
        self.assertEqual(kwargs["region"], "cn-shanghai")
        self.assertEqual(kwargs["host"], "agentkit.cn-shanghai.volcengineapi.com")
        self.assertEqual(kwargs["ak"], "env-ak")
        self.assertEqual(kwargs["sk"], "env-sk")

    def test_resolve_from_environment_id_uses_tool_state_credentials_and_scopes_cache(
        self,
    ):
        os.environ["AGENTKIT_ENVIRONMENT_ID"] = "env-123"

        with patch.object(
            self.agentkit_module,
            "ve_request",
            side_effect=[
                {"Result": {"ToolId": "t-state-1", "Config": {"Type": "Cloud"}}},
                {"Result": {"ToolId": "t-state-2", "Config": {"Type": "Cloud"}}},
            ],
        ) as ve_request:
            first = self.agentkit_module.resolve_agentkit_tool_id(
                tool_state={
                    "VOLCENGINE_ACCESS_KEY": "ak-1",
                    "VOLCENGINE_SECRET_KEY": "sk-1",
                }
            )
            second = self.agentkit_module.resolve_agentkit_tool_id(
                tool_state={
                    "VOLCENGINE_ACCESS_KEY": "ak-2",
                    "VOLCENGINE_SECRET_KEY": "sk-2",
                }
            )

        self.assertEqual(first, "t-state-1")
        self.assertEqual(second, "t-state-2")
        self.assertEqual(ve_request.call_count, 2)
        self.assertEqual(ve_request.call_args_list[0].kwargs["ak"], "ak-1")
        self.assertEqual(ve_request.call_args_list[1].kwargs["ak"], "ak-2")

    def test_resolve_from_environment_id_forwards_sts_session_token(self):
        os.environ["AGENTKIT_ENVIRONMENT_ID"] = "env-sts"
        os.environ["VOLCENGINE_ACCESS_KEY"] = "sts-ak"
        os.environ["VOLCENGINE_SECRET_KEY"] = "sts-sk"
        os.environ["VOLCENGINE_SESSION_TOKEN"] = "sts-token"

        with patch.object(
            self.agentkit_module,
            "ve_request",
            return_value={
                "Result": {
                    "EnvironmentId": "env-sts",
                    "Status": "Active",
                    "ToolId": "t-sts",
                    "Config": {"Type": "Cloud"},
                }
            },
        ) as ve_request:
            tool_id = self.agentkit_module.resolve_agentkit_tool_id()

        self.assertEqual(tool_id, "t-sts")
        kwargs = ve_request.call_args.kwargs
        self.assertEqual(kwargs["ak"], "sts-ak")
        self.assertEqual(kwargs["sk"], "sts-sk")
        self.assertEqual(kwargs["header"], {"X-Security-Token": "sts-token"})

    def test_get_credentials_forwards_session_token_from_tool_state(self):
        ak, sk, header = self.agentkit_module.get_agentkit_credentials(
            tool_state={
                "VOLCENGINE_ACCESS_KEY": "state-ak",
                "VOLCENGINE_SECRET_KEY": "state-sk",
                "VOLCENGINE_SESSION_TOKEN": "state-token",
            }
        )

        self.assertEqual(ak, "state-ak")
        self.assertEqual(sk, "state-sk")
        self.assertEqual(header, {"X-Security-Token": "state-token"})

    def test_resolve_from_self_hosted_environment_raises_and_does_not_cache(self):
        os.environ["AGENTKIT_ENVIRONMENT_ID"] = "env-selfhosted"

        with patch.object(
            self.agentkit_module,
            "ve_request",
            return_value={
                "Result": {
                    "EnvironmentId": "env-selfhosted",
                    "Status": "Active",
                    "Config": {"Type": "SelfHosted"},
                }
            },
        ) as ve_request:
            with self.assertRaisesRegex(ValueError, "SelfHosted"):
                self.agentkit_module.resolve_agentkit_tool_id()
            with self.assertRaisesRegex(ValueError, "SelfHosted"):
                self.agentkit_module.resolve_agentkit_tool_id()

        self.assertEqual(ve_request.call_count, 2)

    def test_resolve_from_environment_error_response_raises_and_does_not_cache(self):
        os.environ["AGENTKIT_ENVIRONMENT_ID"] = "env-missing"

        with patch.object(
            self.agentkit_module,
            "ve_request",
            return_value={
                "ResponseMetadata": {
                    "Error": {
                        "Code": "InvalidEnvironment.NotFound",
                        "Message": "environment not found",
                    }
                }
            },
        ) as ve_request:
            with self.assertRaisesRegex(RuntimeError, "InvalidEnvironment.NotFound"):
                self.agentkit_module.resolve_agentkit_tool_id()
            with self.assertRaisesRegex(RuntimeError, "InvalidEnvironment.NotFound"):
                self.agentkit_module.resolve_agentkit_tool_id()

        self.assertEqual(ve_request.call_count, 2)

    def test_resolve_from_environment_missing_tool_id_raises(self):
        os.environ["AGENTKIT_ENVIRONMENT_ID"] = "env-pending"

        with patch.object(
            self.agentkit_module,
            "ve_request",
            return_value={
                "Result": {
                    "EnvironmentId": "env-pending",
                    "Status": "Active",
                    "Config": {"Type": "Cloud"},
                }
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "did not return a ToolId"):
                self.agentkit_module.resolve_agentkit_tool_id()


class TestAgentkitEndpointConfig(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agentkit_module = _load_agentkit_module()

    def setUp(self):
        self.env_patcher = patch.dict(os.environ, {}, clear=False)
        self.env_patcher.start()
        for env_name in [
            "AGENTKIT_TOOL_REGION",
            "AGENTKIT_ENVIRONMENT_REGION",
            "AGENTKIT_ENVIRONMENT_HOST",
            "AGENTKIT_OPENAPI_HOST",
            "AGENTKIT_TOOL_HOST",
            "AGENTKIT_TOOL_SERVICE_CODE",
            "AGENTKIT_TOOL_SCHEME",
            "CLOUD_PROVIDER",
            "REGION",
        ]:
            os.environ.pop(env_name, None)

    def tearDown(self):
        self.env_patcher.stop()

    def test_uses_region_env_as_fallback(self):
        os.environ["REGION"] = "cn-shanghai"

        service, region, host, scheme = (
            self.agentkit_module.get_agentkit_endpoint_config()
        )

        self.assertEqual(service, "agentkit")
        self.assertEqual(region, "cn-shanghai")
        self.assertEqual(host, "agentkit.cn-shanghai.volces.com")
        self.assertEqual(scheme, "https")

    def test_agentkit_tool_region_wins_over_region_env(self):
        os.environ["AGENTKIT_TOOL_REGION"] = "cn-beijing"
        os.environ["REGION"] = "cn-shanghai"

        _, region, host, _ = self.agentkit_module.get_agentkit_endpoint_config()

        self.assertEqual(region, "cn-beijing")
        self.assertEqual(host, "agentkit.cn-beijing.volces.com")

    def test_byteplus_ignores_region_env_fallback(self):
        os.environ["CLOUD_PROVIDER"] = "byteplus"
        os.environ["REGION"] = "cn-shanghai"

        _, region, host, _ = self.agentkit_module.get_agentkit_endpoint_config()

        self.assertEqual(region, "ap-southeast-1")
        self.assertEqual(host, "agentkit.ap-southeast-1.bytepluses.com")

    def test_endpoint_config_falls_back_to_environment_region(self):
        os.environ["AGENTKIT_ENVIRONMENT_REGION"] = "cn-shanghai"

        _, region, host, _ = self.agentkit_module.get_agentkit_endpoint_config()

        self.assertEqual(region, "cn-shanghai")
        self.assertEqual(host, "agentkit.cn-shanghai.volces.com")

    def test_control_endpoint_config_defaults_and_byteplus(self):
        service, region, host, scheme = (
            self.agentkit_module.get_agentkit_control_endpoint_config()
        )
        self.assertEqual(service, "agentkit")
        self.assertEqual(region, "cn-beijing")
        self.assertEqual(host, "agentkit.cn-beijing.volcengineapi.com")
        self.assertEqual(scheme, "https")

        os.environ["CLOUD_PROVIDER"] = "byteplus"
        _, bp_region, bp_host, _ = (
            self.agentkit_module.get_agentkit_control_endpoint_config()
        )
        self.assertEqual(bp_region, "ap-southeast-1")
        self.assertEqual(bp_host, "agentkit.ap-southeast-1.byteplusapi.com")

    def test_control_endpoint_config_prefers_environment_region_and_host_override(self):
        os.environ["AGENTKIT_TOOL_REGION"] = "cn-beijing"
        os.environ["AGENTKIT_ENVIRONMENT_REGION"] = "cn-shanghai"
        os.environ["AGENTKIT_ENVIRONMENT_HOST"] = "custom.top.internal"

        _, region, host, _ = self.agentkit_module.get_agentkit_control_endpoint_config()

        self.assertEqual(region, "cn-shanghai")
        self.assertEqual(host, "custom.top.internal")


class TestInvokeAgentkitExecBash(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agentkit_module = _load_agentkit_module()

    def test_builds_exec_bash_invoke_tool_request(self):
        with patch.object(
            self.agentkit_module,
            "ve_request",
            return_value={"Result": {"Result": "shell output"}},
        ) as ve_request:
            result = self.agentkit_module.invoke_agentkit_exec_bash(
                tool_id="shell-tool",
                tool_user_session_id="kk",
                command="echo hello",
                exec_dir="/tmp",
                env={"DEMO_ENV": "from-invoke-tool"},
                timeout=120,
                hard_timeout=300,
                max_output_length=30000,
                ttl=1800,
            )

        self.assertEqual(result, {"Result": {"Result": "shell output"}})
        request_body = ve_request.call_args.kwargs["request_body"]
        self.assertEqual(request_body["ToolId"], "shell-tool")
        self.assertEqual(request_body["OperationType"], "ExecBash")
        self.assertEqual(request_body["UserSessionId"], "kk")
        self.assertEqual(request_body["Ttl"], 1800)
        self.assertEqual(
            json.loads(request_body["OperationPayload"]),
            {
                "command": "echo hello",
                "exec_dir": "/tmp",
                "env": {"DEMO_ENV": "from-invoke-tool"},
                "timeout": 120,
                "hard_timeout": 300,
                "max_output_length": 30000,
            },
        )
        self.assertEqual(ve_request.call_args.kwargs["timeout"], (10.0, 330.0))


class TestInvokeAgentkitRunCode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agentkit_module = _load_agentkit_module()

    def test_request_timeout_covers_code_execution_timeout(self):
        with patch.object(
            self.agentkit_module,
            "ve_request",
            return_value={"Result": {"Result": "code output"}},
        ) as ve_request:
            result = self.agentkit_module.invoke_agentkit_run_code(
                tool_id="code-tool",
                tool_user_session_id="kk",
                code="print('hello')",
                timeout=120,
                kernel_name="python3",
            )

        self.assertEqual(result, {"Result": {"Result": "code output"}})
        self.assertEqual(ve_request.call_args.kwargs["timeout"], (10.0, 150.0))


class TestEnsureAgentkitSessionEndpoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agentkit_module = _load_agentkit_module()

    def test_creates_session_and_prefers_public_endpoint(self):
        captured = {}

        class FakeCreateSessionRequest:
            def __init__(self, **kwargs):
                captured["create_request"] = kwargs

        class FakeGetSessionRequest:
            def __init__(self, **kwargs):
                captured["get_request"] = kwargs

        class FakeClient:
            def __init__(self, **kwargs):
                captured["client"] = kwargs

            def create_session(self, _request):
                return types.SimpleNamespace(session_id="session-1")

            def get_session(self, _request):
                return types.SimpleNamespace(
                    endpoint="https://public.example",
                    internal_endpoint="http://internal.example",
                    status="Ready",
                )

        fake_tools_types = types.ModuleType("agentkit.sdk.tools.types")
        fake_tools_types.CreateSessionRequest = FakeCreateSessionRequest
        fake_tools_types.GetSessionRequest = FakeGetSessionRequest
        fake_tools_client = types.ModuleType("agentkit.sdk.tools.client")
        fake_tools_client.AgentkitToolsClient = FakeClient
        fake_tools_package = types.ModuleType("agentkit.sdk.tools")
        fake_tools_package.types = fake_tools_types
        fake_sdk_package = types.ModuleType("agentkit.sdk")
        fake_agentkit_package = types.ModuleType("agentkit")

        with patch.dict(
            sys.modules,
            {
                "agentkit": fake_agentkit_package,
                "agentkit.sdk": fake_sdk_package,
                "agentkit.sdk.tools": fake_tools_package,
                "agentkit.sdk.tools.types": fake_tools_types,
                "agentkit.sdk.tools.client": fake_tools_client,
            },
        ):
            with (
                patch.object(
                    self.agentkit_module,
                    "get_agentkit_endpoint_config",
                    return_value=("agentkit", "cn-beijing", "host", "https"),
                ),
                patch.object(
                    self.agentkit_module,
                    "get_agentkit_credentials",
                    return_value=("ak", "sk", {"X-Security-Token": "token"}),
                ),
            ):
                endpoint = self.agentkit_module.ensure_agentkit_session_endpoint(
                    tool_id="tool-1",
                    tool_user_session_id="user-session-1",
                    tool_state={"state": "value"},
                    ttl=900,
                )

        self.assertEqual(endpoint, "https://public.example")
        self.assertEqual(
            captured["client"],
            {
                "access_key": "ak",
                "secret_key": "sk",
                "region": "cn-beijing",
                "session_token": "token",
            },
        )
        self.assertEqual(
            captured["create_request"],
            {
                "ToolId": "tool-1",
                "UserSessionId": "user-session-1",
                "Ttl": 900,
            },
        )
        self.assertEqual(
            captured["get_request"],
            {
                "ToolId": "tool-1",
                "SessionId": "session-1",
            },
        )

    def test_create_session_injects_compact_skill_space_policy(self):
        captured = {}

        class FakeClient:
            def list_sessions(self, _request):
                return types.SimpleNamespace(session_infos=[])

            def create_session(self, request):
                captured["request"] = request
                return types.SimpleNamespace(session_id="session-1")

        with patch.dict(
            os.environ,
            {
                "SKILL_SPACE_POLICY": (
                    '{"mode": "deny", "ids": ["skill-2", "skill-1", "skill-2"]}'
                )
            },
        ):
            self.agentkit_module._get_or_create_agentkit_session(
                client=FakeClient(),
                tool_id="tool-1",
                tool_user_session_id="user-session-1",
                ttl=900,
            )

        request = captured["request"]
        assert len(request.envs) == 1
        assert request.envs[0].key == "SKILL_SPACE_POLICY"
        assert request.envs[0].value == '{"mode":"deny","ids":["skill-1","skill-2"]}'

    def test_create_session_rejects_unsupported_skill_space_policy(self):
        class FakeClient:
            def list_sessions(self, _request):
                return types.SimpleNamespace(session_infos=[])

            def create_session(self, _request):
                raise AssertionError("invalid policy must not reach CreateSession")

        with patch.dict(
            os.environ,
            {"SKILL_SPACE_POLICY": '{"mode":"allow","ids":[],"ref":"x"}'},
        ):
            with self.assertRaisesRegex(ValueError, "exactly 'mode' and 'ids'"):
                self.agentkit_module._get_or_create_agentkit_session(
                    client=FakeClient(),
                    tool_id="tool-1",
                    tool_user_session_id="user-session-1",
                    ttl=900,
                )

    def test_uses_create_session_endpoint_without_waiting_by_default(self):
        captured = {"get_calls": 0}

        class FakeCreateSessionRequest:
            def __init__(self, **_kwargs):
                pass

        class FakeGetSessionRequest:
            def __init__(self, **_kwargs):
                pass

        class FakeClient:
            def __init__(self, **_kwargs):
                pass

            def create_session(self, _request):
                return types.SimpleNamespace(
                    session_id="session-1",
                    endpoint="https://public.example",
                    internal_endpoint="http://internal.example",
                )

            def get_session(self, _request):
                captured["get_calls"] += 1
                raise AssertionError(
                    "get_session should not be called when waiting is disabled"
                )

        fake_tools_types = types.ModuleType("agentkit.sdk.tools.types")
        fake_tools_types.CreateSessionRequest = FakeCreateSessionRequest
        fake_tools_types.GetSessionRequest = FakeGetSessionRequest
        fake_tools_client = types.ModuleType("agentkit.sdk.tools.client")
        fake_tools_client.AgentkitToolsClient = FakeClient
        fake_tools_package = types.ModuleType("agentkit.sdk.tools")
        fake_tools_package.types = fake_tools_types

        with patch.dict(
            sys.modules,
            {
                "agentkit": types.ModuleType("agentkit"),
                "agentkit.sdk": types.ModuleType("agentkit.sdk"),
                "agentkit.sdk.tools": fake_tools_package,
                "agentkit.sdk.tools.types": fake_tools_types,
                "agentkit.sdk.tools.client": fake_tools_client,
            },
        ):
            with (
                patch.object(
                    self.agentkit_module,
                    "get_agentkit_endpoint_config",
                    return_value=("agentkit", "cn-beijing", "host", "https"),
                ),
                patch.object(
                    self.agentkit_module,
                    "get_agentkit_credentials",
                    return_value=("ak", "sk", {}),
                ),
            ):
                endpoint = self.agentkit_module.ensure_agentkit_session_endpoint(
                    tool_id="tool-1",
                    tool_user_session_id="user-session-1",
                )

        self.assertEqual(endpoint, "https://public.example")
        self.assertEqual(captured["get_calls"], 0)

    def test_polls_until_session_is_ready(self):
        statuses = iter(["Starting", "Ready"])

        class FakeRequest:
            def __init__(self, **_kwargs):
                pass

        class FakeClient:
            def __init__(self, **_kwargs):
                pass

            def create_session(self, _request):
                return types.SimpleNamespace(session_id="session-1")

            def get_session(self, _request):
                return types.SimpleNamespace(
                    status=next(statuses),
                    endpoint="https://public.example",
                    internal_endpoint=None,
                )

        fake_tools_types = types.ModuleType("agentkit.sdk.tools.types")
        fake_tools_types.CreateSessionRequest = FakeRequest
        fake_tools_types.GetSessionRequest = FakeRequest
        fake_tools_client = types.ModuleType("agentkit.sdk.tools.client")
        fake_tools_client.AgentkitToolsClient = FakeClient
        fake_tools_package = types.ModuleType("agentkit.sdk.tools")
        fake_tools_package.types = fake_tools_types

        with patch.dict(
            sys.modules,
            {
                "agentkit": types.ModuleType("agentkit"),
                "agentkit.sdk": types.ModuleType("agentkit.sdk"),
                "agentkit.sdk.tools": fake_tools_package,
                "agentkit.sdk.tools.types": fake_tools_types,
                "agentkit.sdk.tools.client": fake_tools_client,
            },
        ):
            with (
                patch.object(
                    self.agentkit_module,
                    "get_agentkit_endpoint_config",
                    return_value=("agentkit", "cn-beijing", "host", "https"),
                ),
                patch.object(
                    self.agentkit_module,
                    "get_agentkit_credentials",
                    return_value=("ak", "sk", {}),
                ),
                patch.object(self.agentkit_module.time, "sleep") as sleep,
            ):
                endpoint = self.agentkit_module.ensure_agentkit_session_endpoint(
                    tool_id="tool-1",
                    tool_user_session_id="user-session-1",
                    wait_until_ready=True,
                )

        self.assertEqual(endpoint, "https://public.example")
        sleep.assert_called_once_with(1.0)

    def test_raises_when_session_enters_failed_status(self):
        class FakeRequest:
            def __init__(self, **_kwargs):
                pass

        class FakeClient:
            def __init__(self, **_kwargs):
                pass

            def create_session(self, _request):
                return types.SimpleNamespace(session_id="session-1")

            def get_session(self, _request):
                return types.SimpleNamespace(status="Failed")

        fake_tools_types = types.ModuleType("agentkit.sdk.tools.types")
        fake_tools_types.CreateSessionRequest = FakeRequest
        fake_tools_types.GetSessionRequest = FakeRequest
        fake_tools_client = types.ModuleType("agentkit.sdk.tools.client")
        fake_tools_client.AgentkitToolsClient = FakeClient
        fake_tools_package = types.ModuleType("agentkit.sdk.tools")
        fake_tools_package.types = fake_tools_types

        with patch.dict(
            sys.modules,
            {
                "agentkit": types.ModuleType("agentkit"),
                "agentkit.sdk": types.ModuleType("agentkit.sdk"),
                "agentkit.sdk.tools": fake_tools_package,
                "agentkit.sdk.tools.types": fake_tools_types,
                "agentkit.sdk.tools.client": fake_tools_client,
            },
        ):
            with (
                patch.object(
                    self.agentkit_module,
                    "get_agentkit_endpoint_config",
                    return_value=("agentkit", "cn-beijing", "host", "https"),
                ),
                patch.object(
                    self.agentkit_module,
                    "get_agentkit_credentials",
                    return_value=("ak", "sk", {}),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "terminal status Failed"):
                    self.agentkit_module.ensure_agentkit_session_endpoint(
                        tool_id="tool-1",
                        tool_user_session_id="user-session-1",
                        wait_until_ready=True,
                    )


if __name__ == "__main__":
    unittest.main()
