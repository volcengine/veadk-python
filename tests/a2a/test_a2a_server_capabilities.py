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

"""Unit and HTTP contract tests for the A2A 1.x capabilities."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from a2a.types import (
    ListTasksRequest,
    Task,
    TaskState,
    TaskStatus,
)
from a2a.utils.signing import create_signature_verifier
from fastapi.testclient import TestClient
from jwt import PyJWK

from tests.a2a.conftest import V1, send_message_body
from veadk.a2a.agent_card import get_agent_card
from veadk.a2a.config import (
    A2ASecurityScheme,
    A2AServerConfig,
    A2ASigningConfig,
    security_requirements_to_proto,
)
from veadk.a2a.security import A2AAuthMiddleware, A2AUser, BearerJWTVerifier
from veadk.a2a.signing import (
    LocalAgentCardSigner,
    KmsAgentCardSigner,
    build_agent_card_signer,
    generate_es256_jwk,
    jwks_document,
    public_jwk_from_der,
)
from veadk.a2a.stores import (
    OwnerScopedInMemoryTaskStore,
    make_owner_resolver,
    normalize_database_url,
)
from veadk.a2a.tenant import apply_tenant

EXTENSION_URI = "https://veadk.volcengine.com/a2a/extensions/veadk-agent/v1"


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def test_server_config_defaults_are_backward_compatible():
    config = A2AServerConfig()
    assert config.compat_v0_3 is True
    assert config.docs_enabled is False
    assert config.rest_enabled is False
    assert config.otel_enabled is False
    assert config.validate_input_modes is False
    assert config.validate_required_extensions is False
    assert config.signing is None
    assert config.security_schemes == ()
    assert config.database_url is None
    assert config.push_enabled is False


@pytest.mark.parametrize(
    ("scheme", "expected_field"),
    [
        (
            A2ASecurityScheme(
                scheme_id="key",
                type="apiKey",
                name="X-Api-Key",
                location="header",
            ),
            "api_key_security_scheme",
        ),
        (
            A2ASecurityScheme(
                scheme_id="bearer",
                type="http",
                scheme="bearer",
                bearer_format="JWT",
            ),
            "http_auth_security_scheme",
        ),
        (
            A2ASecurityScheme(
                scheme_id="oauth",
                type="oauth2",
                authorization_url="https://idp/authorize",
                token_url="https://idp/token",
                scopes={"openid": "openid"},
            ),
            "oauth2_security_scheme",
        ),
        (
            A2ASecurityScheme(
                scheme_id="oidc",
                type="openIdConnect",
                open_id_connect_url="https://idp/.well-known/openid-configuration",
            ),
            "open_id_connect_security_scheme",
        ),
        (
            A2ASecurityScheme(scheme_id="mtls", type="mutualTLS"),
            "mtls_security_scheme",
        ),
    ],
)
def test_security_scheme_to_proto(scheme, expected_field):
    proto = scheme.to_proto()
    assert proto.HasField(expected_field)


def test_security_scheme_rejects_unknown_type():
    with pytest.raises(ValueError):
        A2ASecurityScheme(scheme_id="x", type="unknown")


def test_security_requirements_to_proto():
    reqs = security_requirements_to_proto(({"oauth2": ("openid",)},))
    assert reqs[0].schemes["oauth2"].list == ["openid"]


def test_signing_config_rejects_unknown_provider():
    with pytest.raises(ValueError):
        A2ASigningConfig(provider="hsm")


# ---------------------------------------------------------------------------
# REST transport
# ---------------------------------------------------------------------------


def test_rest_disabled_by_default(make_server):
    client = TestClient(make_server().build())
    response = client.post("/v1/message:send", headers=V1, json={"message": {}})
    assert response.status_code == 404


def test_rest_send_get_and_list(make_server):
    client = TestClient(make_server(A2AServerConfig(rest_enabled=True)).build())
    sent = client.post(
        "/v1/message:send",
        headers=V1,
        json={
            "message": {
                "messageId": "m-1",
                "role": "ROLE_USER",
                "parts": [{"text": "hi"}],
            }
        },
    )
    assert sent.status_code == 200
    task_id = sent.json()["task"]["id"]

    fetched = client.get(f"/v1/tasks/{task_id}", headers=V1)
    assert fetched.status_code == 200
    assert fetched.json()["status"]["state"] == "TASK_STATE_COMPLETED"

    listed = client.get("/v1/tasks", headers=V1)
    assert listed.status_code == 200
    assert listed.json()["tasks"][0]["id"] == task_id


def test_rest_requires_version_header(make_server):
    client = TestClient(make_server(A2AServerConfig(rest_enabled=True)).build())
    response = client.post("/v1/message:send", json={"message": {}})
    assert response.status_code == 400
    assert response.json()["error"]["message"].startswith("A2A version '0.3'")


def test_rest_stream(make_server):
    client = TestClient(make_server(A2AServerConfig(rest_enabled=True)).build())
    with client.stream(
        "POST",
        "/v1/message:stream",
        headers={**V1, "Accept": "text/event-stream"},
        json={
            "message": {
                "messageId": "m-1",
                "role": "ROLE_USER",
                "parts": [{"text": "hi"}],
            }
        },
    ) as response:
        assert response.status_code == 200
        body = "".join(response.iter_text())
    assert "TASK_STATE_COMPLETED" in body


# ---------------------------------------------------------------------------
# observability
# ---------------------------------------------------------------------------


def test_otel_plugin_exports_spans(make_server):
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)

    client = TestClient(make_server(A2AServerConfig(otel_enabled=True)).build())
    response = client.post("/", headers=V1, json=send_message_body())
    assert response.status_code == 200

    spans = exporter.get_finished_spans()
    assert spans
    assert spans[0].attributes["a2a.protocol.version"] == "1.0"
    assert spans[0].attributes["a2a.task.state"] == "TASK_STATE_COMPLETED"


def test_otel_plugin_can_be_disabled(make_server):
    client = TestClient(make_server().build())
    assert client.post("/", headers=V1, json=send_message_body()).status_code == 200


# ---------------------------------------------------------------------------
# request validation
# ---------------------------------------------------------------------------


def test_input_mode_validation_rejects_undeclared_media_type(make_server):
    client = TestClient(make_server(A2AServerConfig(validate_input_modes=True)).build())
    body = send_message_body()
    body["params"]["message"]["parts"] = [{"text": "hi", "mediaType": "image/png"}]
    response = client.post("/", headers=V1, json=body)
    assert response.json()["error"]["code"] == -32005
    assert "image/png" in response.json()["error"]["message"]


def test_input_mode_validation_accepts_declared_text(make_server):
    client = TestClient(make_server(A2AServerConfig(validate_input_modes=True)).build())
    response = client.post("/", headers=V1, json=send_message_body())
    assert response.json()["result"]["task"]["status"]["state"] == (
        "TASK_STATE_COMPLETED"
    )


def test_required_extension_is_declared_and_enforced(make_server):
    config = A2AServerConfig(
        extensions=(EXTENSION_URI,),
        validate_required_extensions=True,
    )
    client = TestClient(make_server(config).build())

    card = client.get("/.well-known/agent-card.json").json()
    assert card["capabilities"]["extensions"][0]["uri"] == EXTENSION_URI
    assert card["capabilities"]["extensions"][0]["required"] is True

    rejected = client.post("/", headers=V1, json=send_message_body())
    assert rejected.json()["error"]["code"] == -32008

    accepted = client.post(
        "/",
        headers={**V1, "A2A-Extensions": EXTENSION_URI},
        json=send_message_body(),
    )
    assert accepted.json()["result"]["task"]["status"]["state"] == (
        "TASK_STATE_COMPLETED"
    )


def test_extension_declaration_without_validation_does_not_block(make_server):
    config = A2AServerConfig(extensions=(EXTENSION_URI,))
    client = TestClient(make_server(config).build())
    response = client.post("/", headers=V1, json=send_message_body())
    assert response.json()["result"]["task"]["status"]["state"] == (
        "TASK_STATE_COMPLETED"
    )


# ---------------------------------------------------------------------------
# extended card
# ---------------------------------------------------------------------------


def test_extended_card_is_advertised_and_gated(make_server):
    config = A2AServerConfig(
        extended_card_skills=(
            {
                "id": "secret",
                "name": "secret",
                "description": "only for authenticated callers",
                "tags": ["secret"],
            },
        )
    )
    client = TestClient(make_server(config).build())
    card = client.get("/.well-known/agent-card.json").json()
    assert card["capabilities"]["extendedAgentCard"] is True
    assert [skill["id"] for skill in card["skills"]] == ["0"]

    response = client.post(
        "/",
        headers=V1,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "GetExtendedAgentCard",
            "params": {},
        },
    )
    assert "error" in response.json()


def test_extended_card_modifier_returns_extra_skills_for_authenticated_user(
    make_server,
):
    config = A2AServerConfig(
        extended_card_skills=(
            {
                "id": "secret",
                "name": "secret",
                "description": "only for authenticated callers",
                "tags": ["secret"],
            },
        )
    )
    server = make_server(config)
    extended = server.extended_agent_card
    assert [skill.id for skill in extended.skills] == ["0", "secret"]
    assert extended.capabilities.extended_agent_card is True


def test_extended_card_is_resigned(make_server):
    private_jwk, public_jwk = generate_es256_jwk("kid-1")
    server = make_server(
        A2AServerConfig(
            signing=A2ASigningConfig(
                private_key=json.dumps(private_jwk),
                kid="kid-1",
                alg="ES256",
            ),
            extended_card_skills=(
                {
                    "id": "secret",
                    "name": "secret",
                    "description": "d",
                    "tags": ["t"],
                },
            ),
        )
    )
    assert len(server.agent_card.signatures) == 1
    assert len(server.extended_agent_card.signatures) == 1
    assert (
        server.agent_card.signatures[0].signature
        != server.extended_agent_card.signatures[0].signature
    )
    verifier = create_signature_verifier(
        key_provider=lambda kid, jku: PyJWK.from_dict(public_jwk),
        algorithms=["ES256"],
    )
    verifier(server.extended_agent_card)


# ---------------------------------------------------------------------------
# signing
# ---------------------------------------------------------------------------


def test_local_signer_produces_verifiable_signature():
    private_jwk, public_jwk = generate_es256_jwk("kid-1")
    signer = LocalAgentCardSigner(
        A2ASigningConfig(
            private_key=json.dumps(private_jwk),
            kid="kid-1",
            alg="ES256",
            jku="https://example.com/.well-known/jwks.json",
        )
    )
    card = signer(
        get_agent_card(
            SimpleNamespace(name="a", description="d"),
            "https://example.com",
        )
    )
    assert len(card.signatures) == 1
    protected = json.loads(
        __import__("base64").urlsafe_b64decode(card.signatures[0].protected + "==")
    )
    assert protected["kid"] == "kid-1"
    assert protected["jku"].endswith("jwks.json")

    verifier = create_signature_verifier(
        key_provider=lambda kid, jku: PyJWK.from_dict(public_jwk),
        algorithms=["ES256"],
    )
    verifier(card)


def test_local_signer_accepts_pem_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    signer = LocalAgentCardSigner(
        A2ASigningConfig(private_key=pem, kid="kid-2", alg="ES256")
    )
    card = signer(
        get_agent_card(
            SimpleNamespace(name="a", description="d"),
            "https://example.com",
        )
    )
    assert card.signatures


def test_signer_rejects_invalid_jwk():
    with pytest.raises(Exception):
        LocalAgentCardSigner(
            A2ASigningConfig(private_key="not-a-key", kid="x", alg="ES256")
        )(
            get_agent_card(
                SimpleNamespace(name="a", description="d"),
                "https://example.com",
            )
        )


def test_kms_signer_builds_protected_header_and_calls_kms(monkeypatch):
    signer = KmsAgentCardSigner(
        A2ASigningConfig(
            provider="kms",
            kms_key_id="key-1",
            kms_algorithm="ECDSA_SHA_256",
            kid="kid-1",
            jku="https://example.com/jwks.json",
            access_key="ak",
            secret_key="sk",
        )
    )
    captured = {}

    def fake_sign(signing_input: bytes) -> str:
        captured["input"] = signing_input
        return "c2ln"

    monkeypatch.setattr(signer, "_sign", fake_sign)
    card = signer(
        get_agent_card(
            SimpleNamespace(name="a", description="d"),
            "https://example.com",
        )
    )
    assert card.signatures[0].signature == "c2ln"
    protected = captured["input"].decode().split(".")[0]
    assert protected


def test_kms_signer_requires_key_id():
    with pytest.raises(ValueError):
        KmsAgentCardSigner(A2ASigningConfig(provider="kms"))


def test_build_signer_returns_none_when_disabled():
    assert build_agent_card_signer(None) is None


def test_public_jwk_from_der_converts_ec_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    jwk = public_jwk_from_der(der, "kid-1")
    assert jwk["kty"] == "EC"
    assert jwk["crv"] == "P-256"
    assert jwks_document([jwk])["keys"] == [jwk]


def test_public_jwk_from_der_rejects_unknown_curve():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256K1())
    der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    with pytest.raises(ValueError):
        public_jwk_from_der(der, "kid-1")


def test_public_jwk_from_der_converts_rsa_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    jwk = public_jwk_from_der(der, "rsa-kid", alg="RS256")
    assert jwk["kty"] == "RSA"
    assert jwk["n"]
    assert jwk["e"] == "AQAB"


def test_local_signer_requires_private_key():
    with pytest.raises(ValueError):
        LocalAgentCardSigner(A2ASigningConfig())


def test_kms_sign_encodes_request_and_converts_der_to_jws_raw(monkeypatch):
    import base64

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import (
        encode_dss_signature,
    )

    signer = KmsAgentCardSigner(
        A2ASigningConfig(
            provider="kms",
            kms_key_id="key-1",
            kms_algorithm="ECDSA_SHA_256",
            access_key="ak",
            secret_key="sk",
        )
    )
    key = ec.generate_private_key(ec.SECP256R1())
    der = key.sign(b"signing-input", ec.ECDSA(hashes.SHA256()))
    assert der[0] == 0x30  # ASN.1 SEQUENCE

    class FakeResponse:
        signature = base64.b64encode(der).decode("ascii")

    captured = {}

    def fake_asymmetric_sign(request):
        captured["request"] = request
        return FakeResponse()

    monkeypatch.setattr(signer._api, "asymmetric_sign", fake_asymmetric_sign)
    encoded = signer._sign(b"signing-input")
    assert captured["request"].key_id == "key-1"
    assert captured["request"].algorithm == "ECDSA_SHA_256"
    assert captured["request"].message_type == "RAW"
    assert base64.b64decode(captured["request"].message) == b"signing-input"
    raw = base64.urlsafe_b64decode(encoded + "==")
    assert len(raw) == 64
    # The JWS signature must verify as a raw r||s ECDSA signature.
    key.public_key().verify(
        encode_dss_signature(
            int.from_bytes(raw[:32], "big"),
            int.from_bytes(raw[32:], "big"),
        ),
        b"signing-input",
        ec.ECDSA(hashes.SHA256()),
    )


def test_build_signer_creates_kms_signer():
    signer = build_agent_card_signer(
        A2ASigningConfig(
            provider="kms",
            kms_key_id="key-1",
            access_key="ak",
            secret_key="sk",
        )
    )
    assert isinstance(signer, KmsAgentCardSigner)


# ---------------------------------------------------------------------------
# stores / tenant / owner scoping
# ---------------------------------------------------------------------------


def test_normalize_database_url_rewrites_asyncpg_parameters():
    url = normalize_database_url(
        "mysql://db.invalid/app?sslmode=require&channel_binding=require"
    )
    assert "channel_binding" not in url
    assert "ssl=require" in url


def test_owner_resolver_combines_user_and_tenant():
    from a2a.server.context import ServerCallContext

    resolve = make_owner_resolver("x-a2a-tenant")
    context = ServerCallContext(
        user=A2AUser({"sub": "alice"}),
        tenant="tenant-a",
    )
    assert resolve(context) == "alice|tenant-a"

    header_only = ServerCallContext(
        user=A2AUser({"sub": "bob"}),
        state={"headers": {"x-a2a-tenant": "tenant-b"}},
    )
    assert resolve(header_only) == "bob|tenant-b"


def test_owner_scoped_store_handles_missing_context():
    import asyncio

    store = OwnerScopedInMemoryTaskStore(make_owner_resolver())
    assert store._owner(None) == ""
    assert asyncio.run(store.get("missing")) is None


def test_a2a_user_defaults_and_claims():
    user = A2AUser({"sub": "alice"})
    assert user.claims == {"sub": "alice"}
    assert user.display_name == "alice"
    assert A2AUser({}).user_name == "unknown"


def test_auth_middleware_passes_through_non_http_scope():
    called = []

    async def app(scope, receive, send):
        called.append(scope["type"])

    middleware = A2AAuthMiddleware(app, BearerJWTVerifier(issuer="https://idp"))
    import asyncio

    asyncio.run(middleware({"type": "lifespan"}, None, None))
    assert called == ["lifespan"]


def test_auth_middleware_treats_well_known_paths_as_public():
    middleware = A2AAuthMiddleware(None, BearerJWTVerifier(issuer="https://idp"))
    assert middleware._is_public("/.well-known/agent-card.json")
    assert middleware._is_public("/docs") is False


def test_get_agent_card_applies_signer():
    calls = []

    def signer(card):
        calls.append(card.name)
        return card

    card = get_agent_card(
        SimpleNamespace(name="a", description="d"),
        "https://example.com",
        signer=signer,
    )
    assert calls == ["a"]
    assert card.name == "a"


def test_build_stores_without_push_has_no_push_store():
    from veadk.a2a.stores import build_stores

    stores = build_stores(A2AServerConfig())
    assert stores.push_config_store is None
    assert stores.event_stream is None
    import asyncio

    asyncio.run(stores.initialize())
    asyncio.run(stores.close())


def test_build_stores_with_push_wraps_default_store():
    from veadk.a2a.push import DefaultingPushNotificationConfigStore
    from veadk.a2a.stores import build_stores

    stores = build_stores(A2AServerConfig(push_webhook_url="https://example.com/hook"))
    assert isinstance(stores.push_config_store, DefaultingPushNotificationConfigStore)


def test_a2a_stores_initialize_initializes_push_config_store():
    import asyncio

    from veadk.a2a.stores import A2AStores

    class Initializable:
        def __init__(self):
            self.initialized = False

        async def initialize(self):
            self.initialized = True

    task_store = Initializable()
    event_stream = Initializable()
    push_store = Initializable()
    stores = A2AStores(
        task_store=task_store,
        event_stream=event_stream,
        push_config_store=push_store,
        engine=object(),
    )
    asyncio.run(stores.initialize())
    assert task_store.initialized is True
    assert event_stream.initialized is True
    assert push_store.initialized is True


def test_require_auth_without_oidc_config_raises(make_server):
    with pytest.raises(ValueError):
        make_server(A2AServerConfig(require_auth=True)).build()


def test_push_sender_is_closed_on_lifespan_shutdown(make_server):
    config = A2AServerConfig(
        push_webhook_url="https://example.com/hook",
        push_allow_private_url=True,
    )
    server = make_server(config)
    with TestClient(server.build()) as client:
        assert client.get("/.well-known/agent-card.json").status_code == 200


def test_defaulting_store_delegates_reads_and_deletes():
    import asyncio

    from a2a.server.context import ServerCallContext
    from a2a.server.tasks import InMemoryPushNotificationConfigStore
    from a2a.types import TaskPushNotificationConfig
    from veadk.a2a.push import DefaultingPushNotificationConfigStore

    async def run():
        store = DefaultingPushNotificationConfigStore(
            InMemoryPushNotificationConfigStore(), ""
        )
        context = ServerCallContext()
        assert await store.get_info("t-1", context) == []
        assert await store.get_info_for_dispatch("t-1") == []
        config = TaskPushNotificationConfig(id="c-1", task_id="t-1", url="https://x")
        await store.set_info("t-1", config, context)
        assert len(await store.get_info("t-1", context)) == 1
        await store.delete_info("t-1", context)
        assert await store.get_info("t-1", context) == []

    asyncio.run(run())


def test_defaulting_store_forwards_initialize():
    import asyncio

    from veadk.a2a.push import DefaultingPushNotificationConfigStore

    class Inner:
        initialized = False

        async def initialize(self):
            self.initialized = True

    inner = Inner()
    store = DefaultingPushNotificationConfigStore(inner, "https://default")
    asyncio.run(store.initialize())
    assert inner.initialized is True


def test_owner_scoped_store_filters_tenant_before_pagination():
    import asyncio

    from a2a.server.context import ServerCallContext
    from a2a.types import ListTasksRequest, Task, TaskState, TaskStatus

    resolve = make_owner_resolver("x-a2a-tenant")
    store = OwnerScopedInMemoryTaskStore(resolve)
    tenant_a = ServerCallContext(user=A2AUser({"sub": "alice"}), tenant="a")
    tenant_b = ServerCallContext(user=A2AUser({"sub": "alice"}), tenant="b")

    async def run():
        for index in range(60):
            await store.save(
                Task(
                    id=f"b-{index}",
                    context_id="c",
                    status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                ),
                tenant_b,
            )
        await store.save(
            Task(
                id="a-1",
                context_id="c",
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            ),
            tenant_a,
        )

        page = await store.list(ListTasksRequest(page_size=10), tenant_a)
        assert [task.id for task in page.tasks] == ["a-1"]
        assert page.next_page_token == ""

    asyncio.run(run())


def test_push_validator_is_none_when_push_disabled():
    from veadk.a2a.push import build_push_url_validator

    assert build_push_url_validator(A2AServerConfig()) is None
    assert (
        build_push_url_validator(
            A2AServerConfig(
                push_webhook_url="https://x",
                push_allow_private_url=True,
            )
        )
        is None
    )


def test_owner_scoped_in_memory_store_isolates_tasks():
    from a2a.server.context import ServerCallContext

    resolve = make_owner_resolver()
    store = OwnerScopedInMemoryTaskStore(resolve)
    alice = ServerCallContext(user=A2AUser({"sub": "alice"}))
    bob = ServerCallContext(user=A2AUser({"sub": "bob"}))
    task = Task(
        id="t-1",
        context_id="c-1",
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
    )

    import asyncio

    async def run():
        await store.save(task, alice)
        assert await store.get("t-1", alice) is not None
        assert await store.get("t-1", bob) is None
        assert [t.id for t in (await store.list(ListTasksRequest(), alice)).tasks] == [
            "t-1"
        ]
        assert not (await store.list(ListTasksRequest(), bob)).tasks
        await store.delete("t-1", bob)
        assert await store.get("t-1", alice) is not None
        await store.delete("t-1", alice)
        assert await store.get("t-1", alice) is None

    asyncio.run(run())


def test_apply_tenant_wraps_transport():
    class FakeTransport:
        pass

    class FakeClient:
        _transport = FakeTransport()

    client = apply_tenant(FakeClient(), "tenant-a")
    assert client._transport._tenant == "tenant-a"
    assert apply_tenant(FakeClient(), "")._transport.__class__ is FakeTransport


def test_apply_tenant_requires_transport():
    with pytest.raises(ValueError):
        apply_tenant(object(), "tenant-a")


def _remote_card():
    return {
        "name": "remote",
        "description": "remote",
        "version": "1.0.0",
        "capabilities": {},
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "skills": [],
        "supportedInterfaces": [
            {
                "url": "https://example.com",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
    }


def test_remote_ve_agent_applies_tenant(monkeypatch):
    import asyncio

    import veadk.a2a.remote_ve_agent as module

    monkeypatch.setattr(
        module.requests,
        "get",
        lambda *args, **kwargs: SimpleNamespace(json=lambda: _remote_card()),
    )

    class FakeParent:
        def __init__(self, **kwargs):
            self._a2a_client = SimpleNamespace(_transport=object())

    monkeypatch.setattr(module.RemoteA2aAgent, "__init__", FakeParent.__init__)

    async def fake_resolved(self, ctx=None):
        return self._a2a_client

    monkeypatch.setattr(module.RemoteA2aAgent, "_ensure_resolved", fake_resolved)
    agent = module.RemoteVeAgent(
        name="remote", url="https://example.com", tenant="tenant-a"
    )
    client = asyncio.run(agent._ensure_resolved())
    assert client._transport._tenant == "tenant-a"


def test_remote_ve_agent_tenant_constructs_before_client_exists(monkeypatch):
    import veadk.a2a.remote_ve_agent as module

    monkeypatch.setattr(
        module.requests,
        "get",
        lambda *args, **kwargs: SimpleNamespace(json=lambda: _remote_card()),
    )

    class LazyParent:
        def __init__(self, **kwargs):
            # ADK leaves the client None until _ensure_resolved runs.
            self._a2a_client = None

    monkeypatch.setattr(module.RemoteA2aAgent, "__init__", LazyParent.__init__)
    agent = module.RemoteVeAgent(
        name="remote", url="https://example.com", tenant="tenant-a"
    )
    assert agent._tenant == "tenant-a"
    assert agent._a2a_client is None


def test_remote_ve_agent_httpx_client_unwraps_tenant_decorator(monkeypatch):
    import httpx
    from a2a.client.transports.tenant_decorator import TenantTransportDecorator

    import veadk.a2a.remote_ve_agent as module

    monkeypatch.setattr(
        module.requests,
        "get",
        lambda *args, **kwargs: SimpleNamespace(json=lambda: _remote_card()),
    )
    httpx_client = httpx.AsyncClient()

    class FakeParent:
        def __init__(self, **kwargs):
            self._a2a_client = SimpleNamespace(
                _transport=TenantTransportDecorator(
                    SimpleNamespace(httpx_client=httpx_client), "tenant-a"
                )
            )

    monkeypatch.setattr(module.RemoteA2aAgent, "__init__", FakeParent.__init__)
    agent = module.RemoteVeAgent(name="remote", url="https://example.com")
    assert agent._httpx_client() is httpx_client


def test_inject_auth_token_works_through_tenant_decorator(monkeypatch):
    import asyncio

    import httpx
    from a2a.client.transports.tenant_decorator import TenantTransportDecorator

    import veadk.a2a.remote_ve_agent as module

    monkeypatch.setattr(
        module.requests,
        "get",
        lambda *args, **kwargs: SimpleNamespace(json=lambda: _remote_card()),
    )

    class FakeClient:
        def __init__(self):
            self.httpx_client = httpx.AsyncClient()
            self._transport = TenantTransportDecorator(
                SimpleNamespace(httpx_client=self.httpx_client), "tenant-a"
            )

    monkeypatch.setattr(module, "BaseClient", FakeClient)
    monkeypatch.setattr(
        "google.adk.agents.callback_context.CallbackContext",
        lambda ctx: SimpleNamespace(ctx=ctx),
    )

    class LazyParent:
        def __init__(self, **kwargs):
            self._a2a_client = FakeClient()

    monkeypatch.setattr(module.RemoteA2aAgent, "__init__", LazyParent.__init__)
    agent = module.RemoteVeAgent(name="remote", url="https://example.com")

    tip = SimpleNamespace(api_key="tip-token")
    credential_service = SimpleNamespace(
        load_credential=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock(
            side_effect=[tip, None]
        )
    )
    ctx = SimpleNamespace(credential_service=credential_service)

    asyncio.run(agent._inject_auth_token(ctx))
    assert (
        agent._a2a_client.httpx_client.headers[module.VE_TIP_TOKEN_HEADER]
        == "tip-token"
    )


def test_cloud_app_applies_tenant(monkeypatch):
    import asyncio

    import veadk.cloud.cloud_app as module

    class FakeClient:
        def __init__(self):
            self._transport = object()

    class FakeFactory:
        def __init__(self, config):
            self.config = config

        def create(self, card):
            return FakeClient()

    monkeypatch.setattr(module, "ClientFactory", FakeFactory)
    app = module.CloudApp(
        vefaas_endpoint="https://example.com",
        use_agent_card=False,
        tenant="tenant-a",
    )
    client = asyncio.run(app._get_a2a_client())
    assert client._transport._tenant == "tenant-a"


def test_bearer_verifier_requires_jwks_uri():
    import asyncio

    verifier = BearerJWTVerifier(issuer="https://idp")
    with pytest.raises(ValueError):
        asyncio.run(verifier.verify("token"))
