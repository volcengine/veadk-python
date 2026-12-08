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

"""Unit tests for ve_identity auth_config module."""

from unittest import mock

import pytest
from veadk.configs.auth_configs import VeIdentityConfig
from veadk.integrations.ve_identity.auth_config import (
    api_key_auth,
    oauth2_auth,
    workload_auth,
    ApiKeyAuthConfig,
    OAuth2AuthConfig,
    WorkloadAuthConfig,
)
from veadk.integrations.ve_identity.identity_client import IdentityClient


def test_identity_client_uses_explicit_endpoint(monkeypatch):
    monkeypatch.delenv("IDENTITY_OPENAPI_HOST", raising=False)
    monkeypatch.delenv("IDENTITY_OPENAPI_SCHEME", raising=False)

    client = IdentityClient(endpoint="https://id.stg.volces.com")

    assert client._api_client.api_client.configuration.host == (
        "https://id.stg.volces.com"
    )


def test_veidentity_config_passes_endpoint_to_client(monkeypatch):
    monkeypatch.delenv("IDENTITY_OPENAPI_HOST", raising=False)
    monkeypatch.delenv("IDENTITY_OPENAPI_SCHEME", raising=False)

    config = VeIdentityConfig(endpoint="https://id.stg.volces.com")
    client = config.get_identity_client()

    assert client._api_client.api_client.configuration.host == (
        "https://id.stg.volces.com"
    )


def test_identity_client_get_workload_access_token_with_project_name(monkeypatch):
    monkeypatch.delenv("IDENTITY_OPENAPI_HOST", raising=False)
    client = IdentityClient(enable_vefaas_iam_fallback=False)
    client._api_client.api_client.call_api = mock.Mock(
        return_value={
            "Result": {
                "WorkloadAccessToken": "wat",
                "ExpiresAt": "2026-12-08T10:00:00Z",
            }
        }
    )

    token = client.get_workload_access_token(
        workload_name="runtime-1",
        project_name="default",
    )

    assert token.workload_access_token == "wat"
    assert token.expires_at > 0
    client._api_client.api_client.call_api.assert_called_once()
    args, kwargs = client._api_client.api_client.call_api.call_args
    assert args[:3] == (
        "/GetWorkloadAccessToken/2025-10-30/agentkit/post/application_json/",
        "POST",
        {},
    )
    assert kwargs["body"] == {
        "ProjectName": "default",
        "AgentId": "runtime-1",
    }


def test_identity_client_get_api_key_with_project_name(monkeypatch):
    monkeypatch.delenv("IDENTITY_OPENAPI_HOST", raising=False)
    client = IdentityClient(enable_vefaas_iam_fallback=False)
    client._api_client.api_client.call_api = mock.Mock(
        return_value={"Result": {"ApiKey": "sk-identity"}}
    )

    api_key = client.get_api_key(
        provider_name="ark-apikey-agent",
        agent_identity_token="wat",
        project_name="default",
    )

    assert api_key == "sk-identity"
    client._api_client.api_client.call_api.assert_called_once()
    args, kwargs = client._api_client.api_client.call_api.call_args
    assert args[:3] == (
        "/GetResourceApiKey/2025-10-30/agentkit/post/application_json/",
        "POST",
        {},
    )
    assert kwargs["body"] == {
        "ProjectName": "default",
        "ProviderName": "ark-apikey-agent",
        "IdentityToken": "wat",
    }


def test_identity_client_agentkit_service_can_use_stg(monkeypatch):
    monkeypatch.delenv("IDENTITY_OPENAPI_HOST", raising=False)
    monkeypatch.setenv("VOLCENGINE_AGENTKIT_SERVICE", "agentkit_stg")
    client = IdentityClient(enable_vefaas_iam_fallback=False)
    client._api_client.api_client.call_api = mock.Mock(
        return_value={
            "Result": {
                "WorkloadAccessToken": "wat",
                "ExpiresAt": "2026-12-08T10:00:00Z",
            }
        }
    )

    client.get_workload_access_token(
        workload_name="runtime-1",
        project_name="default",
    )

    args, _ = client._api_client.api_client.call_api.call_args
    assert args[0] == (
        "/GetWorkloadAccessToken/2025-10-30/agentkit_stg/post/application_json/"
    )


class TestApiKeyAuth:
    """Tests for api_key_auth factory function."""

    def test_api_key_auth_basic(self):
        """Test creating basic API key auth config."""
        config = api_key_auth("test-provider")

        assert isinstance(config, ApiKeyAuthConfig)
        assert config.provider_name == "test-provider"
        assert config.auth_type == "api_key"
        assert config.region == "cn-beijing"
        assert config.identity_client is None

    def test_api_key_auth_with_region(self):
        """Test creating API key auth config with custom region."""
        config = api_key_auth("test-provider", region="us-east-1")

        assert config.provider_name == "test-provider"
        assert config.region == "us-east-1"
        assert config.auth_type == "api_key"

    def test_api_key_auth_uses_region_env_fallback(self, monkeypatch):
        """Test REGION is used only when no auth region is configured."""
        monkeypatch.delenv("VEIDENTITY_REGION", raising=False)
        monkeypatch.delenv("CLOUD_PROVIDER", raising=False)
        monkeypatch.delenv("AGENTKIT_CLOUD_PROVIDER", raising=False)
        monkeypatch.setenv("REGION", "cn-shanghai")

        config = api_key_auth("test-provider")

        assert config.region == "cn-shanghai"

    def test_byteplus_api_key_auth_ignores_region_env_fallback(self, monkeypatch):
        """Test BytePlus auth defaults are not changed by REGION."""
        monkeypatch.delenv("VEIDENTITY_REGION", raising=False)
        monkeypatch.setenv("CLOUD_PROVIDER", "byteplus")
        monkeypatch.setenv("AGENTKIT_CLOUD_PROVIDER", "byteplus")
        monkeypatch.setenv("REGION", "cn-shanghai")

        config = api_key_auth("test-provider")

        assert config.region == "cn-beijing"

    def test_api_key_auth_empty_provider_name(self):
        """Test that empty provider_name raises ValueError."""
        with pytest.raises(ValueError, match="provider_name cannot be empty"):
            api_key_auth("")

    def test_api_key_auth_whitespace_provider_name(self):
        """Test that whitespace-only provider_name raises ValueError."""
        with pytest.raises(ValueError, match="provider_name cannot be empty"):
            api_key_auth("   ")


class TestOAuth2Auth:
    """Tests for oauth2_auth factory function."""

    def test_oauth2_auth_basic(self):
        """Test creating basic OAuth2 auth config."""
        config = oauth2_auth(
            provider_name="github", scopes=["repo", "user"], auth_flow="M2M"
        )

        assert isinstance(config, OAuth2AuthConfig)
        assert config.provider_name == "github"
        assert config.scopes == ["repo", "user"]
        assert config.auth_flow == "M2M"
        assert config.auth_type == "oauth2"
        assert config.force_authentication is False
        assert config.callback_url is None

    def test_oauth2_auth_with_all_params(self):
        """Test creating OAuth2 auth config with all parameters."""

        def on_auth_url_callback(url: str):
            pass

        config = oauth2_auth(
            provider_name="github",
            scopes=["repo", "user"],
            auth_flow="USER_FEDERATION",
            callback_url="https://example.com/callback",
            force_authentication=True,
            response_for_auth_required="Please authorize",
            on_auth_url=on_auth_url_callback,
            region="us-west-2",
        )

        assert config.provider_name == "github"
        assert config.scopes == ["repo", "user"]
        assert config.auth_flow == "USER_FEDERATION"
        assert config.callback_url == "https://example.com/callback"
        assert config.force_authentication is True
        assert config.response_for_auth_required == "Please authorize"
        assert config.on_auth_url == on_auth_url_callback
        assert config.region == "us-west-2"

    def test_oauth2_auth_empty_scopes(self):
        """Test that empty scopes raises ValueError."""
        with pytest.raises(ValueError, match="scopes cannot be an empty list"):
            oauth2_auth(provider_name="github", scopes=[], auth_flow="M2M")

    def test_oauth2_auth_empty_scope_value(self):
        """Test that empty scope value raises ValueError."""
        with pytest.raises(ValueError, match="scope values cannot be empty"):
            oauth2_auth(provider_name="github", scopes=["repo", ""], auth_flow="M2M")

    def test_oauth2_auth_duplicate_scopes_removed(self):
        """Test that duplicate scopes are removed."""
        config = oauth2_auth(
            provider_name="github",
            scopes=["repo", "user", "repo", "user"],
            auth_flow="M2M",
        )

        assert config.scopes == ["repo", "user"]

    def test_oauth2_auth_invalid_callback_url(self):
        """Test that invalid callback URL raises ValueError."""
        with pytest.raises(
            ValueError, match="callback_url must be a valid HTTP/HTTPS URL"
        ):
            oauth2_auth(
                provider_name="github",
                scopes=["repo"],
                auth_flow="M2M",
                callback_url="invalid-url",
            )

    def test_oauth2_auth_valid_https_callback_url(self):
        """Test that valid HTTPS callback URL is accepted."""
        config = oauth2_auth(
            provider_name="github",
            scopes=["repo"],
            auth_flow="M2M",
            callback_url="https://example.com/callback",
        )

        assert config.callback_url == "https://example.com/callback"

    def test_oauth2_auth_valid_http_callback_url(self):
        """Test that valid HTTP callback URL is accepted."""
        config = oauth2_auth(
            provider_name="github",
            scopes=["repo"],
            auth_flow="M2M",
            callback_url="http://localhost:8080/callback",
        )

        assert config.callback_url == "http://localhost:8080/callback"


class TestWorkloadAuth:
    """Tests for workload_auth factory function."""

    def test_workload_auth_basic(self):
        """Test creating basic workload auth config."""
        config = workload_auth("test-provider")

        assert isinstance(config, WorkloadAuthConfig)
        assert config.provider_name == "test-provider"
        assert config.auth_type == "workload"
        assert config.region == "cn-beijing"
        assert config.identity_client is None

    def test_workload_auth_with_region(self):
        """Test creating workload auth config with custom region."""
        config = workload_auth("test-provider", region="eu-west-1")

        assert config.provider_name == "test-provider"
        assert config.region == "eu-west-1"
        assert config.auth_type == "workload"

    def test_workload_auth_empty_provider_name(self):
        """Test that empty provider_name raises ValueError."""
        with pytest.raises(ValueError, match="provider_name cannot be empty"):
            workload_auth("")
