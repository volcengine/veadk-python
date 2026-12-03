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

"""Push-notification tests for the A2A server."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from tests.a2a.conftest import V1, send_message_body
from veadk.a2a.config import A2AServerConfig
from veadk.a2a.push import DefaultingPushNotificationConfigStore


class _Receiver:
    def __init__(self):
        self.records = []
        self.lock = threading.Lock()

    def handler(self):
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", "0"))
                body = self.rfile.read(length)
                with receiver.lock:
                    receiver.records.append(
                        {
                            "path": self.path,
                            "body": json.loads(body or b"{}"),
                            "headers": dict(self.headers),
                        }
                    )
                self.send_response(200)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                return

        return Handler


def _start_receiver(path):
    receiver = _Receiver()
    server = ThreadingHTTPServer(("127.0.0.1", 0), receiver.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, receiver, f"http://127.0.0.1:{server.server_port}{path}"


@pytest.fixture
def webhook():
    server, receiver, url = _start_receiver("/webhook")
    try:
        yield url, receiver
    finally:
        server.shutdown()
        server.server_close()


def _wait_for(records, count, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(records) >= count:
            return records
        time.sleep(0.05)
    return records


def test_default_webhook_receives_task_and_status(make_server, webhook):
    url, receiver = webhook
    client = TestClient(
        make_server(
            A2AServerConfig(
                push_webhook_url=url,
                push_allow_private_url=True,
            )
        ).build()
    )
    card = client.get("/.well-known/agent-card.json").json()
    assert card["capabilities"]["pushNotifications"] is True

    response = client.post("/", headers=V1, json=send_message_body())
    assert response.status_code == 200

    records = _wait_for(receiver.records, 2)
    assert len(records) == 2
    assert records[0]["body"]["task"]["status"]["state"] == "TASK_STATE_WORKING"
    assert (
        records[1]["body"]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"
    )


def test_private_webhook_is_rejected_by_default(make_server, webhook):
    url, receiver = webhook
    client = TestClient(make_server(A2AServerConfig(push_webhook_url=url)).build())
    response = client.post("/", headers=V1, json=send_message_body())
    assert response.status_code == 200
    time.sleep(0.5)
    assert receiver.records == []


def test_explicit_config_overrides_default_webhook(make_server, webhook, stub_executor):
    default_url, default_receiver = webhook
    override_server, override_receiver, override_url = _start_receiver("/override")
    try:
        client = TestClient(
            make_server(
                A2AServerConfig(
                    push_webhook_url=default_url,
                    push_allow_private_url=True,
                )
            ).build()
        )
        stub_executor.delay = 3.0
        result = {}

        def send():
            result["response"] = client.post(
                "/", headers=V1, json=send_message_body("slow")
            )

        thread = threading.Thread(target=send)
        thread.start()
        task_id = None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and task_id is None:
            tasks = client.post(
                "/",
                headers=V1,
                json={
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "ListTasks",
                    "params": {},
                },
            ).json()["result"]["tasks"]
            if tasks:
                task_id = tasks[-1]["id"]
            else:
                time.sleep(0.05)
        assert task_id is not None
        registered = client.post(
            "/",
            headers=V1,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "CreateTaskPushNotificationConfig",
                "params": {"taskId": task_id, "url": override_url},
            },
        )
        assert registered.status_code == 200, registered.text
        assert "result" in registered.json(), registered.text
        thread.join()
        stub_executor.delay = 0
        assert result["response"].status_code == 200, result["response"].text
        _wait_for(override_receiver.records, 2)
        # The initial "working" event fired before the override was registered
        # and therefore went to the default webhook; the terminal event must
        # use the per-task override.
        assert len(default_receiver.records) == 1
        assert (
            default_receiver.records[0]["body"]["task"]["status"]["state"]
            == "TASK_STATE_WORKING"
        )
        assert len(override_receiver.records) == 1
        assert (
            override_receiver.records[0]["body"]["statusUpdate"]["status"]["state"]
            == "TASK_STATE_COMPLETED"
        )
    finally:
        stub_executor.delay = 0
        override_server.shutdown()
        override_server.server_close()


def test_defaulting_store_prefers_explicit_config():
    import asyncio

    from a2a.server.context import ServerCallContext
    from a2a.server.tasks import InMemoryPushNotificationConfigStore
    from a2a.types import TaskPushNotificationConfig

    async def run():
        inner = InMemoryPushNotificationConfigStore()
        store = DefaultingPushNotificationConfigStore(inner, "https://default")
        context = ServerCallContext()
        explicit = TaskPushNotificationConfig(
            id="cfg-1", task_id="t-1", url="https://explicit"
        )
        await store.set_info("t-1", explicit, context)
        infos = await store.get_info_for_dispatch("t-1")
        assert [info.url for info in infos] == ["https://explicit"]

        defaults = await store.get_info_for_dispatch("t-2")
        assert [info.url for info in defaults] == ["https://default"]

    asyncio.run(run())
