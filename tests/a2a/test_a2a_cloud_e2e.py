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

"""Real-cloud end-to-end tests for the A2A 1.x capabilities.

These tests create no resources themselves; they consume resources the
operator provisioned for the run and are skipped when the corresponding
environment variables are absent.

* ``VEADK_TEST_AIDAP_URL``: AIDAP Serverless PostgreSQL connection string.
* ``VEADK_TEST_TOS_BUCKET`` / ``VEADK_TEST_TOS_REGION``: JWKS hosting bucket.
* ``VEADK_TEST_OIDC_ISSUER`` / ``VEADK_TEST_OIDC_JWKS_URI`` /
  ``VEADK_TEST_OIDC_AUDIENCE``: Identity Service OIDC metadata.
* ``VEADK_TEST_OIDC_TOKEN_ENDPOINT`` / ``VEADK_TEST_OIDC_CLIENT_ID`` /
  ``VEADK_TEST_OIDC_CLIENT_SECRET``: client-credentials token source.
* ``VEADK_TEST_KMS_KEY_ID``: optional KMS asymmetric signing key.
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from a2a.utils.signing import (
    InvalidSignaturesError,
    create_signature_verifier,
)
from fastapi.testclient import TestClient
from jwt import PyJWK

from tests.a2a.conftest import V1, send_message_body
from veadk.a2a.agent_card import get_agent_card
from veadk.a2a.config import (
    A2ASecurityScheme,
    A2AServerConfig,
    A2ASigningConfig,
)
from veadk.a2a.signing import (
    LocalAgentCardSigner,
    generate_es256_jwk,
    jwks_document,
    publish_jwks_to_tos,
)
from veadk.a2a.stores import normalize_database_url

AIDAP_URL = os.getenv("VEADK_TEST_AIDAP_URL", "")
TOS_BUCKET = os.getenv("VEADK_TEST_TOS_BUCKET", "")
TOS_REGION = os.getenv("VEADK_TEST_TOS_REGION", "cn-beijing")
OIDC_ISSUER = os.getenv("VEADK_TEST_OIDC_ISSUER", "")
OIDC_JWKS = os.getenv("VEADK_TEST_OIDC_JWKS_URI", "")
OIDC_AUDIENCE = os.getenv("VEADK_TEST_OIDC_AUDIENCE", "")
OIDC_TOKEN_URL = os.getenv("VEADK_TEST_OIDC_TOKEN_ENDPOINT", "")
OIDC_CLIENT_ID = os.getenv("VEADK_TEST_OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.getenv("VEADK_TEST_OIDC_CLIENT_SECRET", "")
KMS_KEY_ID = os.getenv("VEADK_TEST_KMS_KEY_ID", "")

requires_aidap = pytest.mark.skipif(
    not AIDAP_URL, reason="VEADK_TEST_AIDAP_URL is not set"
)
requires_tos = pytest.mark.skipif(
    not TOS_BUCKET, reason="VEADK_TEST_TOS_BUCKET is not set"
)
requires_oidc = pytest.mark.skipif(
    not all(
        [
            OIDC_ISSUER,
            OIDC_JWKS,
            OIDC_AUDIENCE,
            OIDC_TOKEN_URL,
            OIDC_CLIENT_ID,
            OIDC_CLIENT_SECRET,
        ]
    ),
    reason="Identity Service OIDC environment is not set",
)
requires_kms = pytest.mark.skipif(
    not KMS_KEY_ID, reason="VEADK_TEST_KMS_KEY_ID is not set"
)


def _bearer_token() -> str:
    response = requests.post(
        OIDC_TOKEN_URL,
        data={"grant_type": "client_credentials"},
        auth=(OIDC_CLIENT_ID, OIDC_CLIENT_SECRET),
        timeout=20,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def _security_scheme() -> A2ASecurityScheme:
    return A2ASecurityScheme(
        scheme_id="oauth2",
        type="oauth2",
        description="Volcano Engine Identity Service",
        authorization_url=f"{OIDC_ISSUER}/authorize",
        token_url=OIDC_TOKEN_URL,
        scopes={"openid": "openid"},
        pkce_required=True,
        oauth2_metadata_url=f"{OIDC_ISSUER}/.well-known/openid-configuration",
    )


def _auth_config(**kwargs) -> A2AServerConfig:
    return A2AServerConfig(
        require_auth=True,
        oidc_issuer=OIDC_ISSUER,
        oidc_jwks_uri=OIDC_JWKS,
        oidc_audience=OIDC_AUDIENCE,
        security_schemes=(_security_scheme(),),
        security_requirements=({"oauth2": ("openid",)},),
        **kwargs,
    )


class _Webhook:
    def __init__(self):
        self.records = []
        self.lock = threading.Lock()

    def handler(self):
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", "0"))
                with receiver.lock:
                    receiver.records.append(
                        json.loads(self.rfile.read(length) or b"{}")
                    )
                self.send_response(200)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                return

        return Handler


def _start_webhook():
    receiver = _Webhook()
    server = ThreadingHTTPServer(("127.0.0.1", 0), receiver.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, receiver, f"http://127.0.0.1:{server.server_port}/hook"


def _wait_for_records(records, count, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(records) >= count:
            return records
        time.sleep(0.05)
    return records


# ---------------------------------------------------------------------------
# Cluster mode on AIDAP
# ---------------------------------------------------------------------------


@requires_aidap
def test_cluster_task_visibility_and_cross_replica_streaming(
    make_server, stub_executor
):
    stub_executor.delay = 3.0
    config = A2AServerConfig(
        database_url=normalize_database_url(AIDAP_URL),
        rest_enabled=True,
    )
    replica_a = make_server(config)
    replica_b = make_server(config)

    with (
        TestClient(replica_a.build()) as client_a,
        TestClient(replica_b.build()) as client_b,
    ):
        existing_working = {
            task["id"]
            for task in client_b.get("/v1/tasks", headers=V1).json()["tasks"]
            if task["status"]["state"] == "TASK_STATE_WORKING"
        }
        result = {}

        def send():
            result["response"] = client_a.post(
                "/", headers=V1, json=send_message_body("cluster")
            )

        thread = threading.Thread(target=send)
        thread.start()

        task_id = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and task_id is None:
            tasks = client_b.get("/v1/tasks", headers=V1).json()["tasks"]
            working = [
                task
                for task in tasks
                if task["status"]["state"] == "TASK_STATE_WORKING"
                and task["id"] not in existing_working
            ]
            if working:
                task_id = working[-1]["id"]
            else:
                time.sleep(0.1)
        assert task_id is not None

        fetched = client_b.get(f"/v1/tasks/{task_id}", headers=V1)
        assert fetched.status_code == 200
        assert fetched.json()["status"]["state"] == "TASK_STATE_WORKING"

        events = []
        with client_b.stream(
            "GET", f"/v1/tasks/{task_id}:subscribe", headers=V1
        ) as response:
            assert response.status_code == 200
            for line in response.iter_lines():
                if line:
                    events.append(line)
                    if "TASK_STATE_COMPLETED" in line:
                        break

        thread.join()
        stub_executor.delay = 0
        assert result["response"].status_code == 200
        assert any("TASK_STATE_COMPLETED" in event for event in events)


@requires_aidap
def test_cluster_push_uses_database_config_store(make_server, stub_executor):
    stub_executor.delay = 3.0
    server, receiver, webhook_url = _start_webhook()
    try:
        config = A2AServerConfig(
            database_url=normalize_database_url(AIDAP_URL),
            push_webhook_url=webhook_url,
            push_allow_private_url=True,
        )
        client = TestClient(make_server(config).build())
        response = client.post("/", headers=V1, json=send_message_body("push"))
        assert response.status_code == 200
        records = _wait_for_records(receiver.records, 2)
        assert len(records) == 2
        assert records[0]["task"]["status"]["state"] == "TASK_STATE_WORKING"
        assert records[1]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"
    finally:
        stub_executor.delay = 0
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Identity Service auth + tenant isolation
# ---------------------------------------------------------------------------


@requires_oidc
def test_oidc_auth_and_extended_card(make_server):
    token = _bearer_token()
    config = _auth_config(
        extended_card_skills=(
            {
                "id": "secret",
                "name": "secret",
                "description": "authenticated-only skill",
                "tags": ["secret"],
            },
        )
    )
    client = TestClient(make_server(config).build())

    card = client.get("/.well-known/agent-card.json")
    assert card.status_code == 200
    assert card.json()["capabilities"]["extendedAgentCard"] is True
    assert "oauth2" in card.json()["securitySchemes"]

    missing = client.post("/", headers=V1, json=send_message_body())
    assert missing.status_code == 401
    assert missing.json()["error"] == "invalid_request"

    invalid = client.post(
        "/",
        headers={**V1, "Authorization": "Bearer not-a-jwt"},
        json=send_message_body(),
    )
    assert invalid.status_code == 401
    assert invalid.json()["error"] == "invalid_token"

    authorized = client.post(
        "/",
        headers={**V1, "Authorization": f"Bearer {token}"},
        json=send_message_body(),
    )
    assert authorized.status_code == 200
    assert (
        authorized.json()["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    )

    extended = client.post(
        "/",
        headers={**V1, "Authorization": f"Bearer {token}"},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "GetExtendedAgentCard",
            "params": {},
        },
    )
    assert extended.status_code == 200
    assert "secret" in [skill["id"] for skill in extended.json()["result"]["skills"]]

    unauthenticated = client.post(
        "/",
        headers=V1,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "GetExtendedAgentCard",
            "params": {},
        },
    )
    assert unauthenticated.status_code == 401


@requires_oidc
@requires_aidap
def test_tenant_isolation_with_real_identity(make_server):
    token = _bearer_token()
    config = _auth_config(
        database_url=normalize_database_url(AIDAP_URL),
        tenant_header="x-a2a-tenant",
    )
    with TestClient(make_server(config).build()) as client:
        headers = {**V1, "Authorization": f"Bearer {token}"}

        created = client.post(
            "/",
            headers={**headers, "x-a2a-tenant": "tenant-a"},
            json=send_message_body(),
        )
        task_id = created.json()["result"]["task"]["id"]

        other_tenant = client.post(
            "/",
            headers={**headers, "x-a2a-tenant": "tenant-b"},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "GetTask",
                "params": {"id": task_id},
            },
        )
        assert other_tenant.json()["error"]["code"] == -32001

        same_tenant = client.post(
            "/",
            headers={**headers, "x-a2a-tenant": "tenant-a"},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "GetTask",
                "params": {"id": task_id},
            },
        )
        assert same_tenant.json()["result"]["id"] == task_id

        other_list = client.post(
            "/",
            headers={**headers, "x-a2a-tenant": "tenant-b"},
            json={"jsonrpc": "2.0", "id": 4, "method": "ListTasks", "params": {}},
        )
        assert other_list.json()["result"]["tasks"] == []


# ---------------------------------------------------------------------------
# AgentCard signing with a real TOS-hosted JWKS
# ---------------------------------------------------------------------------


@requires_tos
def test_signed_card_verifies_against_tos_jwks():
    private_jwk, public_jwk = generate_es256_jwk("veadk-e2e-kid")
    jwks = jwks_document([public_jwk])
    jwks_url = publish_jwks_to_tos(
        jwks,
        bucket=TOS_BUCKET,
        object_key=".well-known/jwks.json",
        region=TOS_REGION,
    )

    fetched = requests.get(jwks_url, timeout=20)
    assert fetched.status_code == 200
    assert fetched.json()["keys"][0]["kid"] == "veadk-e2e-kid"

    signer = LocalAgentCardSigner(
        A2ASigningConfig(
            private_key=json.dumps(private_jwk),
            kid="veadk-e2e-kid",
            alg="ES256",
            jku=jwks_url,
        )
    )
    card = signer(
        get_agent_card(
            SimpleNamespace(name="a", description="d"),
            "https://example.com",
        )
    )

    verifier = create_signature_verifier(
        key_provider=lambda kid, jku: PyJWK.from_dict(public_jwk),
        algorithms=["ES256"],
    )
    verifier(card)

    card.name = "tampered"
    with pytest.raises(InvalidSignaturesError):
        verifier(card)


@requires_kms
def test_kms_signed_card_verifies():
    import base64

    import volcenginesdkcore
    import volcenginesdkkms
    from volcenginesdkkms.models.get_public_key_request import (
        GetPublicKeyRequest,
    )

    from veadk.a2a.signing import KmsAgentCardSigner, public_jwk_from_der

    signer = KmsAgentCardSigner(
        A2ASigningConfig(
            provider="kms",
            kms_key_id=KMS_KEY_ID,
            kms_algorithm="ECDSA_SHA_256",
            kid="veadk-kms-kid",
            alg="ES256",
            access_key=os.getenv("VOLCENGINE_ACCESS_KEY", ""),
            secret_key=os.getenv("VOLCENGINE_SECRET_KEY", ""),
        )
    )
    card = signer(
        get_agent_card(
            SimpleNamespace(name="a", description="d"),
            "https://example.com",
        )
    )
    assert card.signatures

    cfg = volcenginesdkcore.Configuration()
    cfg.ak = os.getenv("VOLCENGINE_ACCESS_KEY", "")
    cfg.sk = os.getenv("VOLCENGINE_SECRET_KEY", "")
    cfg.region = "cn-beijing"
    cfg.host = "open.volcengineapi.com"
    api = volcenginesdkkms.KMSApi(
        api_client=volcenginesdkcore.ApiClient(configuration=cfg)
    )
    public_key = api.get_public_key(GetPublicKeyRequest(key_id=KMS_KEY_ID))
    jwk = public_jwk_from_der(
        base64.b64decode(public_key.public_key),
        kid="veadk-kms-kid",
        alg="ES256",
    )
    verifier = create_signature_verifier(
        key_provider=lambda kid, jku: PyJWK.from_dict(jwk),
        algorithms=["ES256"],
    )
    verifier(card)

    card.name = "tampered"
    with pytest.raises(InvalidSignaturesError):
        verifier(card)
