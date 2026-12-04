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

"""Unit and contract tests for the a2a-sdk 1.4.0 migration."""

from __future__ import annotations

import asyncio
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from a2a.types import (
    AgentCard,
    AgentCapabilities,
    AgentInterface,
    AgentSkill,
    ListTasksRequest,
    Message,
    Part,
    Role,
    StreamResponse,
    Task,
    TaskStatus,
    TaskStatusUpdateEvent,
    TaskState,
)
from fastapi.testclient import TestClient
from google.adk.agents import BaseAgent
from google.adk.events import Event
from google.genai import types

from veadk.a2a.agent_card import get_agent_card
from veadk.a2a.hub.a2a_hub_client import A2AHubClient
from veadk.a2a.remote_ve_agent import (
    RemoteVeAgent,
    _convert_agent_card_dict_to_obj,
    _rewrite_interface_urls,
)
from veadk.a2a.utils.agent_to_a2a import (
    _augment_agent_card,
    _load_agent_card,
    to_a2a,
)
from veadk.a2a.ve_a2a_server import (
    A2AServerConfig,
    VeA2AServer,
    _resolve_public_url,
    init_app,
)
from veadk.a2a.ve_task_store import VeTaskStore
from veadk.cloud.cloud_app import CloudApp, CloudMessage, CloudPart, get_message_id


class EchoAgent(BaseAgent):
    async def _run_async_impl(self, context):
        yield Event(
            author=self.name,
            content=types.Content(role="model", parts=[types.Part(text="pong")]),
        )


class FakeExecutor:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class FakeRunner:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def _agent(name="agent", description="description"):
    return SimpleNamespace(name=name, description=description)


def _card(url="https://example.com", versions=("0.3", "1.0")):
    return AgentCard(
        name="card",
        description="card",
        version="1.0.0",
        capabilities=AgentCapabilities(),
        default_input_modes=["text"],
        default_output_modes=["text"],
        skills=[AgentSkill(id="0", name="chat", description="chat", tags=["chat"])],
        supported_interfaces=[
            AgentInterface(
                url=url, protocol_binding="JSONRPC", protocol_version=version
            )
            for version in versions
        ],
    )


# ---------------------------------------------------------------------------
# agent_card
# ---------------------------------------------------------------------------


def test_get_agent_card_is_dual_stack_by_default():
    card = get_agent_card(_agent(), "https://example.com/")
    assert [i.protocol_version for i in card.supported_interfaces] == ["0.3", "1.0"]
    assert card.supported_interfaces[0].url == "https://example.com"
    assert card.skills[0].id == "0"
    assert card.capabilities.streaming is True


def test_get_agent_card_can_disable_v0_3():
    card = get_agent_card(_agent(), "https://example.com", compat_v0_3=False)
    assert [i.protocol_version for i in card.supported_interfaces] == ["1.0"]


def test_get_agent_card_warns_on_bind_address(caplog):
    with caplog.at_level("WARNING"):
        card = get_agent_card(_agent(), "0.0.0.0:8000")
    assert card.supported_interfaces[0].url == "0.0.0.0:8000"
    assert "bind address" in caplog.text


# ---------------------------------------------------------------------------
# ve_a2a_server
# ---------------------------------------------------------------------------


def test_resolve_public_url_prefers_server_url():
    assert _resolve_public_url("https://direct.example") == "https://direct.example"


def test_resolve_public_url_falls_back_to_veadk_env(monkeypatch):
    monkeypatch.setenv("VEADK_A2A_PUBLIC_URL", "https://env.example/")
    monkeypatch.delenv("A2A_PUBLIC_URL", raising=False)
    assert _resolve_public_url("0.0.0.0") == "https://env.example"


def test_resolve_public_url_falls_back_to_legacy_env(monkeypatch):
    monkeypatch.delenv("VEADK_A2A_PUBLIC_URL", raising=False)
    monkeypatch.setenv("A2A_PUBLIC_URL", "https://legacy.example/")
    assert _resolve_public_url("0.0.0.0") == "https://legacy.example"


def test_resolve_public_url_warns_when_unavailable(monkeypatch, caplog):
    monkeypatch.delenv("VEADK_A2A_PUBLIC_URL", raising=False)
    monkeypatch.delenv("A2A_PUBLIC_URL", raising=False)
    with caplog.at_level("WARNING"):
        assert _resolve_public_url("0.0.0.0") == "0.0.0.0"
    assert "empty or 0.0.0.0" in caplog.text


def _patch_server_dependencies(monkeypatch):
    monkeypatch.setattr("veadk.a2a.ve_a2a_server.A2aAgentExecutor", FakeExecutor)
    monkeypatch.setattr("veadk.a2a.ve_a2a_server.Runner", FakeRunner)


def test_ve_a2a_server_serves_both_card_paths(monkeypatch):
    _patch_server_dependencies(monkeypatch)
    server = VeA2AServer(
        agent=_agent(),
        url="https://example.com",
        app_name="app",
        short_term_memory=object(),
    )
    client = TestClient(server.build())
    for path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
        response = client.get(path)
        assert response.status_code == 200
        payload = response.json()
        assert payload["capabilities"]["streaming"] is True
        assert [
            interface["protocolVersion"] for interface in payload["supportedInterfaces"]
        ] == ["0.3", "1.0"]


def test_ve_a2a_server_standard_card_is_a2a_center_compatible(monkeypatch):
    _patch_server_dependencies(monkeypatch)
    server = VeA2AServer(
        agent=_agent(),
        url="https://example.com",
        app_name="app",
        short_term_memory=object(),
    )
    client = TestClient(server.build())

    # AgentKit A2A Center rejects a card that carries both the legacy
    # top-level protocolVersion and the 1.x supportedInterfaces.
    standard = client.get("/.well-known/agent-card.json")
    assert standard.status_code == 200
    payload = standard.json()
    assert "protocolVersion" not in payload
    assert {i["protocolVersion"] for i in payload["supportedInterfaces"]} == {
        "0.3",
        "1.0",
    }
    assert payload["url"] == "https://example.com"

    # 0.3 clients keep the historical shape on the legacy path.
    legacy = client.get("/.well-known/agent.json")
    assert legacy.status_code == 200
    assert legacy.json()["protocolVersion"] == "0.3"


def test_ve_a2a_server_can_override_card_version(monkeypatch):
    _patch_server_dependencies(monkeypatch)
    server = VeA2AServer(
        agent=_agent(),
        url="https://example.com",
        app_name="app",
        short_term_memory=object(),
        config=A2AServerConfig(card_version="1.2.3"),
    )
    client = TestClient(server.build())
    assert client.get("/.well-known/agent-card.json").json()["version"] == "1.2.3"
    assert client.get("/.well-known/agent.json").json()["version"] == "1.2.3"


def test_ve_a2a_server_can_disable_v0_3(monkeypatch):
    _patch_server_dependencies(monkeypatch)
    server = VeA2AServer(
        agent=_agent(),
        url="https://example.com",
        app_name="app",
        short_term_memory=object(),
        config=A2AServerConfig(compat_v0_3=False),
    )
    client = TestClient(server.build())
    assert client.get("/.well-known/agent-card.json").status_code == 200
    assert client.get("/.well-known/agent.json").status_code == 404


def test_ve_a2a_server_can_enable_openapi(monkeypatch):
    _patch_server_dependencies(monkeypatch)
    server = VeA2AServer(
        agent=_agent(),
        url="https://example.com",
        app_name="app",
        short_term_memory=object(),
        config=A2AServerConfig(docs_enabled=True),
    )
    client = TestClient(server.build())
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert "/.well-known/agent-card.json" in response.json()["paths"]


def test_init_app_uses_env_public_url(monkeypatch):
    captured = {}

    class FakeServer:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def build(self):
            return "app"

    monkeypatch.setattr("veadk.a2a.ve_a2a_server.VeA2AServer", FakeServer)
    monkeypatch.setenv("VEADK_A2A_PUBLIC_URL", "https://env.example")
    app = init_app("0.0.0.0", "app", _agent(), object())
    assert app == "app"
    assert captured["url"] == "https://env.example"


# ---------------------------------------------------------------------------
# ve_task_store
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ve_task_store_implements_all_abstract_methods():
    store = VeTaskStore()
    assert await store.save(object(), None) is None
    assert await store.get("missing", None) is None
    assert await store.list(ListTasksRequest(), None) is not None
    assert await store.delete("missing", None) is None


@pytest.mark.asyncio
async def test_ve_task_store_allows_omitted_context():
    store = VeTaskStore()
    assert await store.save(object()) is None
    assert await store.get("missing") is None
    assert await store.delete("missing") is None
    assert await store.list(ListTasksRequest()) is not None


# ---------------------------------------------------------------------------
# agent_to_a2a
# ---------------------------------------------------------------------------


def test_augment_agent_card_adds_v0_3_to_v1_only_card():
    card = _card(versions=("1.0",))
    augmented = _augment_agent_card(card, "https://fallback.example")
    assert [i.protocol_version for i in augmented.supported_interfaces] == [
        "0.3",
        "1.0",
    ]
    assert augmented.supported_interfaces[0].url == "https://example.com"
    # The caller's card is not mutated.
    assert [i.protocol_version for i in card.supported_interfaces] == ["1.0"]


def test_augment_agent_card_adds_v1_to_v0_3_only_card():
    card = _card(versions=("0.3",))
    augmented = _augment_agent_card(card, "https://fallback.example")
    assert [i.protocol_version for i in augmented.supported_interfaces] == [
        "0.3",
        "1.0",
    ]


def test_augment_agent_card_keeps_existing_both():
    card = _card(versions=("0.3", "1.0"))
    augmented = _augment_agent_card(card, "https://fallback.example")
    assert [i.protocol_version for i in augmented.supported_interfaces] == [
        "0.3",
        "1.0",
    ]


def test_load_agent_card_from_path(tmp_path):
    path = tmp_path / "card.json"
    path.write_text(
        json.dumps(
            {
                "name": "legacy",
                "description": "legacy",
                "version": "1",
                "url": "https://legacy.example",
                "preferredTransport": "JSONRPC",
                "protocolVersion": "0.3",
                "capabilities": {},
                "skills": [],
            }
        )
    )
    card = _load_agent_card(str(path))
    assert card.supported_interfaces[0].protocol_version == "0.3"


def test_load_agent_card_passes_through_object():
    card = _card()
    assert _load_agent_card(card) is card


def test_to_a2a_serves_dual_stack_card():
    app = to_a2a(EchoAgent(name="echo"), host="127.0.0.1", port=8000)
    with TestClient(app) as client:
        standard = client.get("/.well-known/agent-card.json")
        assert standard.status_code == 200
        body = standard.json()
        assert {i["protocolVersion"] for i in body["supportedInterfaces"]} == {
            "0.3",
            "1.0",
        }
        assert body["url"] == "http://127.0.0.1:8000"

        # AgentKit A2A Center rejects a card that carries both the legacy
        # top-level protocolVersion and the 1.x supportedInterfaces.
        assert "protocolVersion" not in body

        legacy = client.get("/.well-known/agent.json")
        assert legacy.status_code == 200
        assert legacy.json()["protocolVersion"] == "0.3"


def test_to_a2a_accepts_custom_v0_3_card(tmp_path):
    path = tmp_path / "card.json"
    path.write_text(
        json.dumps(
            {
                "name": "custom",
                "description": "custom",
                "version": "1.2.3",
                "url": "https://custom.example/a2a",
                "preferredTransport": "JSONRPC",
                "protocolVersion": "0.3",
                "capabilities": {},
                "skills": [],
            }
        )
    )
    app = to_a2a(
        EchoAgent(name="echo"), host="127.0.0.1", port=8000, agent_card=str(path)
    )
    with TestClient(app) as client:
        body = client.get("/.well-known/agent-card.json").json()
        assert body["version"] == "1.2.3"
        assert {i["protocolVersion"] for i in body["supportedInterfaces"]} == {
            "0.3",
            "1.0",
        }


# ---------------------------------------------------------------------------
# CloudMessage / CloudApp
# ---------------------------------------------------------------------------


def _message(text="pong", role=Role.ROLE_AGENT):
    return Message(message_id="m-1", role=role, parts=[Part(text=text)])


def test_cloud_message_supports_root_and_flat_access():
    message = CloudMessage.from_message(_message("pong"))
    assert message.parts[0].root.text == "pong"
    assert message.parts[0].text == "pong"
    assert message.messageId == "m-1"
    assert message.message_id == "m-1"
    assert str(message) == "pong"


def test_cloud_message_role_is_user():
    message = CloudMessage.from_message(_message("hi", Role.ROLE_USER))
    assert message.role == "user"


@pytest.mark.asyncio
async def test_cloud_message_from_stream_returns_message():
    async def stream():
        yield StreamResponse(message=_message("pong"))

    result = await CloudMessage.from_stream(stream())
    assert result is not None
    assert result.text == "pong"


@pytest.mark.asyncio
async def test_cloud_message_from_stream_extracts_task_history():
    task = Task(
        id="t-1",
        context_id="c-1",
        status={"state": TaskState.TASK_STATE_COMPLETED},
        history=[_message("user", Role.ROLE_USER), _message("agent")],
    )

    async def stream():
        yield StreamResponse(task=task)

    result = await CloudMessage.from_stream(stream())
    assert result is not None
    assert result.text == "agent"


@pytest.mark.asyncio
async def test_cloud_message_from_stream_returns_none_without_agent_history():
    task = Task(
        id="t-1",
        context_id="c-1",
        status={"state": TaskState.TASK_STATE_COMPLETED},
        history=[_message("user", Role.ROLE_USER)],
    )

    async def stream():
        yield StreamResponse(task=task)

    assert await CloudMessage.from_stream(stream()) is None


@pytest.mark.asyncio
async def test_cloud_message_from_stream_returns_none_on_empty_stream():
    async def stream():
        return
        yield  # pragma: no cover

    assert await CloudMessage.from_stream(stream()) is None


def test_get_message_id_supports_both_api_shapes():
    assert get_message_id(CloudMessage(message_id="abc")) == "abc"
    assert get_message_id(Message(message_id="def")) == "def"


class _FakeClientFactory:
    """Capture the card handed to ClientFactory and return a sentinel client."""

    def __init__(self, config):
        self.config = config
        self.captured = None

    def create(self, card):
        self.captured = card
        return "client"


def _patch_card_resolution(monkeypatch, resolver):
    factory_holder = {}

    def factory(config):
        factory_holder["factory"] = _FakeClientFactory(config)
        return factory_holder["factory"]

    monkeypatch.setattr("veadk.cloud.cloud_app.ClientFactory", factory)
    monkeypatch.setattr("veadk.cloud.cloud_app.A2ACardResolver", lambda **kw: resolver)
    return factory_holder


@pytest.mark.asyncio
async def test_cloud_app_auto_mode_resolves_card_from_new_path(monkeypatch):
    card = _card()
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=card)
    holder = _patch_card_resolution(monkeypatch, resolver)

    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")
    client = await app._get_a2a_client()
    await app.aclose()

    assert client == "client"
    assert holder["factory"].captured is card
    resolver.get_agent_card.assert_awaited_once_with(
        relative_card_path="/.well-known/agent-card.json"
    )


@pytest.mark.asyncio
async def test_cloud_app_auto_mode_falls_back_to_legacy_card_path(monkeypatch):
    card = _card()
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(side_effect=[RuntimeError("404"), card])
    holder = _patch_card_resolution(monkeypatch, resolver)

    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")
    client = await app._get_a2a_client()
    await app.aclose()

    assert client == "client"
    assert holder["factory"].captured is card
    assert [
        call.kwargs["relative_card_path"]
        for call in resolver.get_agent_card.await_args_list
    ] == ["/.well-known/agent-card.json", "/.well-known/agent.json"]


@pytest.mark.asyncio
async def test_cloud_app_auto_mode_falls_back_to_synthetic_v0_3_card(monkeypatch):
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(side_effect=RuntimeError("404"))
    holder = _patch_card_resolution(monkeypatch, resolver)

    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")
    client = await app._get_a2a_client()
    await app.aclose()

    assert client == "client"
    assert [
        interface.protocol_version
        for interface in holder["factory"].captured.supported_interfaces
    ] == ["0.3"]


@pytest.mark.asyncio
async def test_cloud_app_auto_mode_caches_resolved_card(monkeypatch):
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=_card())
    _patch_card_resolution(monkeypatch, resolver)

    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")
    await app._get_a2a_client()
    await app._get_a2a_client()
    await app.aclose()

    resolver.get_agent_card.assert_awaited_once()


@pytest.mark.asyncio
async def test_cloud_app_explicit_false_never_fetches_card(monkeypatch):
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(side_effect=AssertionError("should not fetch"))
    holder = _patch_card_resolution(monkeypatch, resolver)

    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1", use_agent_card=False)
    client = await app._get_a2a_client()
    await app.aclose()

    assert client == "client"
    assert [
        interface.protocol_version
        for interface in holder["factory"].captured.supported_interfaces
    ] == ["0.3"]


@pytest.mark.asyncio
async def test_cloud_app_card_mode_raises_when_no_card(monkeypatch):
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(side_effect=RuntimeError("404"))
    _patch_card_resolution(monkeypatch, resolver)

    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1", use_agent_card=True)
    with pytest.raises(ValueError, match="Could not resolve an agent card"):
        await app._get_a2a_client()
    await app.aclose()


@pytest.mark.asyncio
async def test_cloud_app_message_send_returns_cloud_message(monkeypatch):
    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")

    async def stream(*args, **kwargs):
        yield StreamResponse(message=_message("pong"))

    client = MagicMock()
    client.send_message = stream
    monkeypatch.setattr(app, "_get_a2a_client", AsyncMock(return_value=client))

    result = await app.message_send("ping", "s", "u")
    await app.aclose()

    assert result is not None
    assert result.parts[0].root.text == "pong"


@pytest.mark.asyncio
async def test_cloud_app_message_send_passes_timeout(monkeypatch):
    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")
    captured = {}

    async def stream(*args, **kwargs):
        captured["context"] = kwargs.get("context")
        yield StreamResponse(message=_message("pong"))

    client = MagicMock()
    client.send_message = stream
    monkeypatch.setattr(app, "_get_a2a_client", AsyncMock(return_value=client))

    await app.message_send("ping", "s", "u", timeout=12.5)
    await app.aclose()

    assert captured["context"].timeout == 12.5


@pytest.mark.asyncio
async def test_cloud_app_message_send_returns_none_on_error(monkeypatch):
    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")
    monkeypatch.setattr(
        app, "_get_a2a_client", AsyncMock(side_effect=RuntimeError("boom"))
    )
    assert await app.message_send("ping", "s", "u") is None
    await app.aclose()


@pytest.mark.asyncio
async def test_cloud_app_context_manager_closes_client():
    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")
    async with app as entered:
        assert entered is app
    assert app.httpx_client.is_closed


# ---------------------------------------------------------------------------
# RemoteVeAgent
# ---------------------------------------------------------------------------


def test_convert_agent_card_dict_parses_v0_3_card():
    card = _convert_agent_card_dict_to_obj(
        {
            "name": "legacy",
            "description": "legacy",
            "version": "1",
            "url": "https://legacy.example",
            "preferredTransport": "JSONRPC",
            "protocolVersion": "0.3",
            "capabilities": {},
            "skills": [],
        }
    )
    assert card.supported_interfaces[0].protocol_version == "0.3"


def test_rewrite_interface_urls_preserves_caller_query():
    card = _card(url="http://card.example/a2a")
    rewritten = _rewrite_interface_urls(card, "https://caller.example/base?token=1")
    assert rewritten.supported_interfaces[0].url == (
        "https://caller.example/a2a?token=1"
    )


def test_rewrite_interface_urls_leaves_non_http_interfaces():
    card = AgentCard(
        name="x",
        description="x",
        version="1",
        skills=[],
        supported_interfaces=[
            AgentInterface(url="grpc://card.example:443", protocol_binding="GRPC")
        ],
    )
    rewritten = _rewrite_interface_urls(card, "https://caller.example")
    assert rewritten.supported_interfaces[0].url == "grpc://card.example:443"


# ---------------------------------------------------------------------------
# A2AHubClient
# ---------------------------------------------------------------------------


def test_a2a_hub_client_registers_card_as_camel_case_dict():
    with (
        patch(
            "veadk.a2a.hub.a2a_hub_client.requests.get",
            return_value=MagicMock(status_code=200),
        ),
        patch(
            "veadk.a2a.hub.a2a_hub_client.requests.post",
            return_value=MagicMock(status_code=200),
        ) as post,
    ):
        client = A2AHubClient("hub.example", 8000)
        client.register_agent("group", "agent", _card())
    payload = post.call_args.kwargs["json"]["agent_card"]
    assert payload["supportedInterfaces"][0]["protocolVersion"] == "0.3"
    assert payload["url"] == "https://example.com"


# ---------------------------------------------------------------------------
# auth_processor changed lines
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_processor_updates_task_with_working_state():
    from veadk.integrations.ve_identity.auth_processor import AuthRequestProcessor
    from veadk.integrations.ve_identity.models import AuthRequestConfig

    oauth2 = SimpleNamespace(
        auth_uri="https://auth.example",
        __pydantic_fields__={"access_token": None},
        __dict__={"access_token": None},
    )
    auth_config = SimpleNamespace(
        exchanged_auth_credential=SimpleNamespace(oauth2=oauth2, resource_ref=None),
        model_dump=MagicMock(return_value={"exchanged_auth_credential": {}}),
    )
    poller = SimpleNamespace(
        poll_for_auth=AsyncMock(return_value=SimpleNamespace(access_token="token"))
    )
    config = AuthRequestConfig(
        oauth2_auth_poller=lambda uri, request_dict: poller,
        identity_client=MagicMock(),
    )
    processor = AuthRequestProcessor(config=config)
    task_updater = AsyncMock()

    result = await processor.process_auth_request("event-1", auth_config, task_updater)

    assert result is not None
    task_updater.update_status.assert_awaited_once()
    state = task_updater.update_status.await_args.args[0]
    message = task_updater.update_status.await_args.kwargs["message"]
    assert state == TaskState.TASK_STATE_WORKING
    assert message.parts[0].text == "Authorization received, continuing..."


# ---------------------------------------------------------------------------
# extra branch coverage for changed lines
# ---------------------------------------------------------------------------


def test_get_agent_card_accepts_empty_url():
    card = get_agent_card(_agent(), "")
    assert [interface.url for interface in card.supported_interfaces] == ["", ""]


def test_runner_run_async_signature_is_introspectable():
    """ADK 2.14.x's A2A executor calls inspect.signature on the bound method."""
    from veadk import Runner

    runner = Runner(agent=EchoAgent(name="echo"), app_name="app", user_id="u")
    params = inspect.signature(runner.run_async).parameters
    assert any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in params.values()
    )


@pytest.mark.asyncio
async def test_runner_run_async_interceptor_executes():
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    from veadk import Runner

    sessions = InMemorySessionService()
    await sessions.create_session(app_name="app", user_id="u", session_id="s")
    runner = Runner(
        agent=EchoAgent(name="echo"),
        app_name="app",
        session_service=sessions,
        user_id="u",
    )
    events = [
        event
        async for event in runner.run_async(
            user_id="u",
            session_id="s",
            new_message=types.Content(role="user", parts=[types.Part(text="ping")]),
        )
    ]
    assert events[-1].content.parts[0].text == "pong"


def test_cloud_part_str_returns_text():
    assert str(CloudPart(text="hello")) == "hello"


@pytest.mark.asyncio
async def test_cloud_app_close_alias_closes_client():
    app = CloudApp(vefaas_endpoint="http://127.0.0.1:1")
    await app.close()
    assert app.httpx_client.is_closed


def test_rewrite_interface_urls_skips_empty_interface_url():
    card = _card()
    card.supported_interfaces[0].url = ""
    rewritten = _rewrite_interface_urls(card, "https://caller.example/base?token=1")
    assert rewritten.supported_interfaces[0].url == ""


def test_remote_ve_agent_rewrites_fetched_card_interfaces(monkeypatch):
    payload = {
        "name": "remote",
        "description": "d",
        "version": "1",
        "supportedInterfaces": [
            {"url": "", "protocolBinding": "JSONRPC", "protocolVersion": "0.3"},
            {
                "url": "http://card.example/a2a",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            },
        ],
        "capabilities": {"streaming": False},
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "skills": [],
    }
    monkeypatch.setattr(
        "veadk.a2a.remote_ve_agent.requests.get",
        lambda *args, **kwargs: MagicMock(json=lambda: payload),
    )
    agent = RemoteVeAgent(name="remote", url="https://caller.example/base?token=1")
    try:
        interfaces = agent._agent_card.supported_interfaces
        assert interfaces[0].url == ""
        assert interfaces[1].url == "https://caller.example/a2a?token=1"
    finally:
        asyncio.run(agent._httpx_client.aclose())


@pytest.mark.asyncio
async def test_ve_agent_executor_enqueues_final_output(monkeypatch):
    from veadk.a2a.ve_agent_executor import VeAgentExecutor

    monkeypatch.setattr("veadk.a2a.ve_agent_executor.Runner", FakeRunner)
    executor = VeAgentExecutor(
        app_name="app", agent=_agent(), short_term_memory=object()
    )
    executor.runner = SimpleNamespace(user_id="", run=AsyncMock(return_value="final"))
    context = SimpleNamespace(
        metadata={"user_id": "u", "session_id": "s"}, get_user_input=lambda: "hi"
    )
    queue = SimpleNamespace(enqueue_event=AsyncMock())

    await executor.execute(context, queue)

    message = queue.enqueue_event.await_args.args[0]
    assert message.parts[0].text == "final"
    assert await executor.cancel(context, queue) is None


def _skill_card_payload():
    return {
        "name": "skill",
        "description": "d",
        "version": "1",
        "supportedInterfaces": [
            {"url": "", "protocolBinding": "JSONRPC", "protocolVersion": "0.3"},
            {
                "url": "http://127.0.0.1:1/a2a",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            },
        ],
        "capabilities": {"streaming": False},
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "skills": [],
    }


def _patch_skill_transport(monkeypatch, client):
    from veadk.agents._remote_sandbox import skill as skill_module

    class FakeHttp:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url):
            return SimpleNamespace(status_code=200, json=lambda: _skill_card_payload())

    class FakeFactory:
        def __init__(self, config):
            self.config = config

        def create(self, card):
            return client

    monkeypatch.setattr(
        skill_module,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: FakeHttp(),
            Timeout=httpx.Timeout,
            URL=httpx.URL,
            TransportError=httpx.TransportError,
        ),
    )
    monkeypatch.setattr(skill_module, "ClientFactory", FakeFactory)
    return skill_module


def _skill_arguments():
    agent = SimpleNamespace(
        name="sandbox", ready_timeout=5, request_timeout=5, expiry_buffer=0
    )
    ctx = SimpleNamespace(
        user_id="u",
        session=SimpleNamespace(id="s"),
        invocation_id="inv",
        branch=None,
    )
    return dict(
        agent=agent,
        ctx=ctx,
        endpoint="http://127.0.0.1:1/?route=fixture",
        headers={},
        binding=None,
        turn_key="turn-1",
        task="ping",
        context={},
        lease=None,
    )


@pytest.mark.asyncio
async def test_skill_events_consumes_status_message_and_empty_chunks(monkeypatch):
    from veadk.agents.agentkit_remote_sandbox_agent import SandboxAgentError  # noqa: F401

    chunks = [
        StreamResponse(
            status_update=TaskStatusUpdateEvent(
                task_id="t-1",
                context_id="ctx-1",
                status=TaskStatus(
                    state=TaskState.TASK_STATE_COMPLETED,
                    message=_message("done"),
                ),
            )
        ),
        StreamResponse(
            message=Message(
                message_id="m-1",
                role=Role.ROLE_AGENT,
                parts=[Part(text="hello")],
                context_id="ctx-1",
            )
        ),
        StreamResponse(),
    ]

    class FakeClient:
        def __init__(self):
            self.closed = False

        async def send_message(self, request):
            for chunk in chunks:
                yield chunk

        async def close(self):
            self.closed = True

        async def cancel_task(self, request):
            return None

    client = FakeClient()
    skill_module = _patch_skill_transport(monkeypatch, client)

    events = [event async for event in skill_module.skill_events(**_skill_arguments())]

    texts = [part.text for event in events for part in event.content.parts if part.text]
    assert "done" in texts
    assert "hello" in texts
    assert client.closed


@pytest.mark.asyncio
async def test_skill_events_transport_error_before_task_raises(monkeypatch):
    from veadk.agents.agentkit_remote_sandbox_agent import SandboxAgentError

    class FakeClient:
        def __init__(self):
            self.closed = False

        async def send_message(self, request):
            raise httpx.ConnectError("boom")
            yield  # unreachable: keeps this an async generator

        async def close(self):
            self.closed = True

        async def cancel_task(self, request):
            return None

    client = FakeClient()
    skill_module = _patch_skill_transport(monkeypatch, client)

    with pytest.raises(SandboxAgentError):
        async for _ in skill_module.skill_events(**_skill_arguments()):
            pass

    assert client.closed


@pytest.mark.asyncio
async def test_skill_events_accepts_message_only_response(monkeypatch):
    class FakeClient:
        def __init__(self):
            self.closed = False

        async def send_message(self, request):
            yield StreamResponse(
                message=Message(
                    message_id="m-only",
                    role=Role.ROLE_AGENT,
                    parts=[Part(text="direct-answer")],
                    context_id="ctx-only",
                )
            )

        async def close(self):
            self.closed = True

        async def cancel_task(self, request):
            return None

    client = FakeClient()
    skill_module = _patch_skill_transport(monkeypatch, client)

    events = [event async for event in skill_module.skill_events(**_skill_arguments())]

    texts = [part.text for event in events for part in event.content.parts if part.text]
    assert "direct-answer" in texts
    assert client.closed
