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

from unittest.mock import Mock, patch
from types import SimpleNamespace

from veadk import Agent


def test_explicit_key_beats_name(monkeypatch):
    """A key value passed explicitly wins over a key name (no lookup happens)."""
    monkeypatch.delenv("MODEL_AGENT_API_KEY", raising=False)
    with patch("veadk.auth.veauth.ark_veauth.get_ark_token") as g:
        agent = Agent(
            name="a", model_api_key="sk-EXPLICIT", model_api_key_name="some-name"
        )
        assert agent.model_api_key == "sk-EXPLICIT"
        g.assert_not_called()


def test_env_key_beats_name(monkeypatch):
    """MODEL_AGENT_API_KEY wins over a key name (no lookup happens)."""
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "sk-ENV")
    with patch("veadk.auth.veauth.ark_veauth.get_ark_token") as g:
        agent = Agent(name="b", model_api_key_name="some-name")
        assert agent.model_api_key == "sk-ENV"
        g.assert_not_called()


def test_identity_provider_beats_env_key(monkeypatch):
    """Identity provider name resolves the model API key before legacy env key."""
    monkeypatch.setenv("MODEL_API_KEY_PROVIDER_NAME", "ark-apikey-agent")
    monkeypatch.setenv("AGENTKIT_RUNTIME_ID", "runtime-1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "sk-ENV")
    client = Mock()
    client.get_workload_access_token.return_value = SimpleNamespace(
        workload_access_token="wat"
    )
    client.get_api_key.return_value = "sk-IDENTITY"

    with (
        patch(
            "veadk.configs.auth_configs.VeIdentityConfig.get_identity_client",
            return_value=client,
        ) as get_identity_client,
        patch("veadk.auth.veauth.ark_veauth.get_ark_token") as get_ark_token,
    ):
        agent = Agent(name="identity")

    assert agent.model_api_key == "sk-IDENTITY"
    get_identity_client.assert_called_once_with()
    client.get_workload_access_token.assert_called_once_with(
        workload_name="runtime-1",
        project_name="",
    )
    client.get_api_key.assert_called_once_with(
        provider_name="ark-apikey-agent",
        agent_identity_token="wat",
        project_name="",
    )
    get_ark_token.assert_not_called()


def test_identity_provider_accepts_runtime_env_aliases(monkeypatch):
    """ProviderName and RuntimeId match the runtime contract field names."""
    monkeypatch.setenv("ProviderName", "ark-apikey-agent")
    monkeypatch.setenv("RuntimeId", "runtime-1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "sk-ENV")
    client = Mock()
    client.get_workload_access_token.return_value = SimpleNamespace(
        workload_access_token="wat"
    )
    client.get_api_key.return_value = "sk-IDENTITY"

    with patch(
        "veadk.configs.auth_configs.VeIdentityConfig.get_identity_client",
        return_value=client,
    ):
        agent = Agent(name="identity")

    assert agent.model_api_key == "sk-IDENTITY"
    client.get_workload_access_token.assert_called_once_with(
        workload_name="runtime-1",
        project_name="",
    )


def test_identity_provider_passes_project_name(monkeypatch):
    """ProjectName is part of the AgentKit runtime Identity contract."""
    monkeypatch.setenv("MODEL_API_KEY_PROVIDER_NAME", "ark-apikey-agent")
    monkeypatch.setenv("RuntimeId", "runtime-1")
    monkeypatch.setenv("ProjectName", "default")
    client = Mock()
    client.get_workload_access_token.return_value = SimpleNamespace(
        workload_access_token="wat"
    )
    client.get_api_key.return_value = "sk-IDENTITY"

    with patch(
        "veadk.configs.auth_configs.VeIdentityConfig.get_identity_client",
        return_value=client,
    ):
        agent = Agent(name="identity")

    assert agent.model_api_key == "sk-IDENTITY"
    client.get_workload_access_token.assert_called_once_with(
        workload_name="runtime-1",
        project_name="default",
    )
    client.get_api_key.assert_called_once_with(
        provider_name="ark-apikey-agent",
        agent_identity_token="wat",
        project_name="default",
    )


def test_explicit_key_beats_identity_provider(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY_PROVIDER_NAME", "ark-apikey-agent")
    monkeypatch.setenv("AGENTKIT_RUNTIME_ID", "runtime-1")

    with patch(
        "veadk.configs.auth_configs.VeIdentityConfig.get_identity_client"
    ) as get_identity_client:
        agent = Agent(name="explicit", model_api_key="sk-EXPLICIT")

    assert agent.model_api_key == "sk-EXPLICIT"
    get_identity_client.assert_not_called()


def test_identity_provider_failure_does_not_fallback(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY_PROVIDER_NAME", "ark-apikey-agent")
    monkeypatch.setenv("AGENTKIT_RUNTIME_ID", "runtime-1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "sk-ENV")
    client = Mock()
    client.get_workload_access_token.side_effect = RuntimeError("identity down")

    with (
        patch(
            "veadk.configs.auth_configs.VeIdentityConfig.get_identity_client",
            return_value=client,
        ),
        patch("veadk.auth.veauth.ark_veauth.get_ark_token") as get_ark_token,
    ):
        try:
            Agent(name="fail_closed")
        except RuntimeError as exc:
            assert "MODEL_API_KEY_PROVIDER_NAME" in str(exc)
            assert "ark-apikey-agent" in str(exc)
        else:
            raise AssertionError("expected identity resolution to fail")

    get_ark_token.assert_not_called()


def test_identity_provider_empty_workload_token_does_not_fetch_key(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY_PROVIDER_NAME", "ark-apikey-agent")
    monkeypatch.setenv("AGENTKIT_RUNTIME_ID", "runtime-1")
    client = Mock()
    client.get_workload_access_token.return_value = SimpleNamespace(
        workload_access_token=""
    )

    with patch(
        "veadk.configs.auth_configs.VeIdentityConfig.get_identity_client",
        return_value=client,
    ):
        try:
            Agent(name="empty_token")
        except RuntimeError as exc:
            assert "workload access token" in str(exc)
        else:
            raise AssertionError("expected empty workload token to fail")

    client.get_api_key.assert_not_called()


def test_name_resolves_when_no_key(monkeypatch):
    """With no key set, the value is resolved from the name."""
    monkeypatch.delenv("MODEL_AGENT_API_KEY", raising=False)
    with patch(
        "veadk.auth.veauth.ark_veauth.get_ark_token", return_value="sk-BY-NAME"
    ) as g:
        agent = Agent(name="c", model_api_key_name="my-key")
        assert agent.model_api_key == "sk-BY-NAME"
        g.assert_called_once_with(api_key_name="my-key")
