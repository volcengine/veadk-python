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

import pytest

from veadk import Agent
from veadk.config import settings
from veadk.configs.model_api_key import resolve_model_api_key


def _first_env(names: tuple[str, ...]) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


@pytest.mark.identity_smoke
def test_identity_resolves_model_api_key_from_stg(monkeypatch):
    if os.getenv("VEADK_IDENTITY_STG_SMOKE") != "1":
        pytest.skip("set VEADK_IDENTITY_STG_SMOKE=1 with STG Identity env vars to run")

    missing = []
    if not _first_env(("MODEL_API_KEY_PROVIDER_NAME", "PROVIDER_NAME", "ProviderName")):
        missing.append("MODEL_API_KEY_PROVIDER_NAME")
    if not _first_env(("AGENTKIT_RUNTIME_ID", "RUNTIME_ID", "RuntimeId")):
        missing.append("AGENTKIT_RUNTIME_ID")
    if not (
        os.getenv("VEIDENTITY_ENDPOINT")
        or os.getenv("IDENTITY_OPENAPI_HOST")
        or os.getenv("VEADK_IDENTITY_STG_ALLOW_DEFAULT_ENDPOINT") == "1"
    ):
        missing.append("VEIDENTITY_ENDPOINT or IDENTITY_OPENAPI_HOST")
    if not (os.getenv("VOLCENGINE_ACCESS_KEY") and os.getenv("VOLCENGINE_SECRET_KEY")):
        missing.append("VOLCENGINE_ACCESS_KEY/VOLCENGINE_SECRET_KEY")

    if missing:
        pytest.skip("missing STG Identity env vars: " + ", ".join(missing))

    monkeypatch.delenv("MODEL_AGENT_API_KEY", raising=False)
    settings.veidentity._identity_client = None

    api_key = resolve_model_api_key()

    assert isinstance(api_key, str)
    assert api_key

    agent = Agent(name="identity_smoke")

    assert agent.model_api_key == api_key
