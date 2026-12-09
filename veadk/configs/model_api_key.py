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

import os
from typing import Final

MODEL_API_KEY_PROVIDER_NAME_ENV: Final[str] = "MODEL_API_KEY_PROVIDER_NAME"
_PROVIDER_NAME_ENV_ALIASES: Final[tuple[str, ...]] = (
    MODEL_API_KEY_PROVIDER_NAME_ENV,
    "PROVIDER_NAME",
    "ProviderName",
)
_RUNTIME_ID_ENV_ALIASES: Final[tuple[str, ...]] = (
    "AGENTKIT_RUNTIME_ID",
    "RUNTIME_ID",
    "RuntimeId",
)
_PROJECT_NAME_ENV_ALIASES: Final[tuple[str, ...]] = (
    "PROJECT_NAME",
    "ProjectName",
)


def _first_env_value(names: tuple[str, ...]) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def get_model_api_key_provider_name() -> str:
    return _first_env_value(_PROVIDER_NAME_ENV_ALIASES)


def get_runtime_identity_name() -> str:
    return _first_env_value(_RUNTIME_ID_ENV_ALIASES)


def get_project_name() -> str:
    return _first_env_value(_PROJECT_NAME_ENV_ALIASES)


def resolve_model_api_key(
    *,
    explicit_api_key: str = "",
    api_key_name: str = "",
    use_settings_fallback: bool = True,
) -> str:
    if explicit_api_key:
        return explicit_api_key

    provider_name = get_model_api_key_provider_name()
    if provider_name:
        return _resolve_model_api_key_from_identity(provider_name=provider_name)

    if env_key := os.getenv("MODEL_AGENT_API_KEY"):
        return env_key

    if api_key_name:
        from veadk.auth.veauth.ark_veauth import get_ark_token

        return get_ark_token(api_key_name=api_key_name)

    if use_settings_fallback:
        from veadk.config import settings

        return settings.model.api_key

    from veadk.auth.veauth.ark_veauth import get_ark_token

    return get_ark_token()


def _resolve_model_api_key_from_identity(*, provider_name: str) -> str:
    workload_name = get_runtime_identity_name()
    if not workload_name:
        raise RuntimeError(
            "MODEL_API_KEY_PROVIDER_NAME is set but runtime identity is missing; "
            "set AGENTKIT_RUNTIME_ID or RuntimeId."
        )

    try:
        from veadk.config import settings

        identity_client = settings.veidentity.get_identity_client()
        project_name = get_project_name()
        workload_token = identity_client.get_workload_access_token(
            workload_name=workload_name,
            project_name=project_name,
        )
        token = workload_token.workload_access_token
        if not token:
            raise RuntimeError(
                "Identity provider returned an empty workload access token."
            )
        api_key = identity_client.get_api_key(
            provider_name=provider_name,
            agent_identity_token=token,
            project_name=project_name,
        )
    except Exception as exc:
        raise RuntimeError(
            "Failed to resolve model API key from Identity provider "
            f"{provider_name!r} configured by MODEL_API_KEY_PROVIDER_NAME: {exc}"
        ) from exc

    if not api_key:
        raise RuntimeError(
            f"Identity provider {provider_name!r} returned an empty model API key."
        )
    return api_key
