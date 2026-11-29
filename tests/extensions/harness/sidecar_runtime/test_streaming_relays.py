# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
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

"""Real HTTP regressions: the consumer must progress before upstream EOF."""

from __future__ import annotations

import http.client
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from veadk.extensions.harness.sidecar_runtime.failover_proxy import StableHttpRelay
from veadk.extensions.harness.sidecar_runtime.mcp_loopback_proxy import (
    SidecarMcpHttpRelay,
)
from veadk.extensions.harness.sidecar_runtime.mcp_upstream_proxy import (
    ManagedMcpUpstreamRelay,
)
from veadk.extensions.harness.sidecar_runtime.runtime_gateway_proxy import (
    RuntimeGatewayHttpRelay,
)


FIRST = b'data: {"delta":"first"}\n\n'
# Split a UTF-8 character across upstream writes; relays must not decode chunks.
TAIL = 'data: {"delta":"中文"}\n\ndata: [DONE]\n\n'.encode()
BODY = b'{"messages":[{"role":"user","content":"hello"}],"stream":true}'
KINDS = ("stable", "fallback", "gateway", "mcp-upstream", "mcp-loopback")


@contextmanager
def _upstream(framing: str, *, status: int = 200, truncated: bool = False):
    first_sent = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):  # noqa: N802
            requests.append(
                (self.path, self.rfile.read(int(self.headers["Content-Length"])))
            )
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("X-Harness-Session-Id", "synthetic-session")
            if framing == "chunked":
                self.send_header("Transfer-Encoding", "chunked")
            elif framing == "length":
                self.send_header("Content-Length", str(len(FIRST + TAIL)))
            self.send_header("Connection", "close")
            self.end_headers()

            def emit(data):
                if framing == "chunked":
                    self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                else:
                    self.wfile.write(data)
                self.wfile.flush()

            try:
                emit(FIRST)
                first_sent.set()
                if release.wait(5) and not truncated:
                    split = TAIL.index("中".encode()) + 1
                    emit(TAIL[:split])
                    emit(TAIL[split:])
                    if framing == "chunked":
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.close_connection = True
                finished.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield (
            f"http://127.0.0.1:{server.server_port}",
            first_sent,
            release,
            finished,
            requests,
        )
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def _relay(kind, upstream):
    headers = {}
    if kind in ("stable", "fallback"):
        relay = StableHttpRelay(upstream + "/stream", upstream + "/fallback")
        if kind == "fallback":
            relay.activate_fallback()
    elif kind == "gateway":
        relay = RuntimeGatewayHttpRelay(
            upstream,
            source_path="/stream",
            api_key="synthetic-gateway",
            target_port=8000,
            timeout_seconds=5,
        )
    elif kind == "mcp-upstream":
        relay = ManagedMcpUpstreamRelay(
            upstream + "/stream",
            route="stream",
            upstream_authorization=None,
            internal_api_key="synthetic-internal",
        )
        headers["Authorization"] = "Bearer synthetic-internal"
    else:
        relay = SidecarMcpHttpRelay(upstream + "/stream", timeout_seconds=5)
    try:
        yield relay, headers
    finally:
        relay.close()


def _connect(relay, headers):
    url = urlsplit(relay.url)
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    conn.request("POST", url.path + "?test=stream", body=BODY, headers=headers)
    return conn


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("framing", ("chunked", "length", "close"))
@pytest.mark.parametrize("status", (200, 429))
def test_first_event_arrives_before_upstream_finishes(kind, framing, status):
    with _upstream(framing, status=status) as (url, sent, release, done, requests):
        with _relay(kind, url) as (relay, headers), ThreadPoolExecutor(1) as pool:
            conn = _connect(relay, headers)

            def receive_first():
                response = conn.getresponse()
                return response, response.read(len(FIRST))

            pending = pool.submit(receive_first)
            try:
                assert sent.wait(2), "upstream did not reach the first-event barrier"
                # Upstream cannot send the tail until the consumer sees FIRST.
                response, first = pending.result(timeout=2)
                assert first == FIRST
                assert not done.is_set()
                assert response.status == status
                assert response.headers["Content-Type"].startswith("text/event-stream")
                if kind == "mcp-loopback":
                    assert response.headers["Mcp-Session-Id"] == "synthetic-session"
                    assert "X-Harness-Session-Id" not in response.headers
                release.set()
                assert first + response.read() == FIRST + TAIL
                assert done.wait(2)
                expected_path = "/fallback" if kind == "fallback" else "/stream"
                assert requests == [(expected_path + "?test=stream", BODY)]
            finally:
                release.set()
                conn.close()


@pytest.mark.parametrize("kind", KINDS)
def test_truncated_stream_does_not_invent_terminal_event_and_next_request_works(kind):
    with _upstream("length", truncated=True) as (url, sent, release, done, _):
        with _relay(kind, url) as (relay, headers):
            for _ in range(2):
                conn = _connect(relay, headers)
                try:
                    assert sent.wait(2)
                    release.set()
                    response = conn.getresponse()
                    with pytest.raises(http.client.IncompleteRead) as error:
                        response.read()
                    assert error.value.partial == FIRST
                    assert b"[DONE]" not in error.value.partial
                    assert done.wait(2)
                finally:
                    conn.close()


@pytest.mark.parametrize("kind", KINDS)
def test_consumer_disconnect_does_not_block_next_request(kind):
    with _upstream("chunked") as (url, sent, release, done, requests):
        with _relay(kind, url) as (relay, headers):
            conn = _connect(relay, headers)
            try:
                assert sent.wait(2)
                response = conn.getresponse()
                assert response.read(len(FIRST)) == FIRST
                response.close()
            finally:
                conn.close()
                release.set()
            assert done.wait(2)
            conn = _connect(relay, headers)
            try:
                assert conn.getresponse().read() == FIRST + TAIL
                assert len(requests) == 2
            finally:
                conn.close()
