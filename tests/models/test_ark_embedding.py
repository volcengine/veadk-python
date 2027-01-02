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

import httpx
import pytest


@pytest.mark.asyncio
async def test_embedding_requests_merge_default_headers_without_mutating_options():
    pytest.importorskip("llama_index.embeddings.openai_like")
    from veadk.models.ark_embedding import ArkEmbedding

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "test",
                "created": 1,
                "model": "test",
                "object": "list",
                "data": {"embedding": [0.5], "object": "embedding"},
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    defaults = {"X-Route": "knowledge", "X-Trace": "default"}
    options = {"extra_headers": {"x-trace": "request"}}
    transport = httpx.MockTransport(respond)
    with httpx.Client(transport=transport) as client:
        async with httpx.AsyncClient(transport=transport) as async_client:
            model = ArkEmbedding(
                api_key="placeholder",
                api_base="https://embedding.invalid",
                http_client=client,
                async_http_client=async_client,
                default_headers=defaults,
                additional_kwargs=options,
                dimensions=1,
            )
            assert model.get_query_embedding("q") == [0.5]
            assert model.get_text_embedding("a") == [0.5]
            assert model.get_text_embeddings(["a", "b"]) == [[0.5], [0.5]]
            assert await model.aget_query_embedding("q") == [0.5]
            assert await model.aget_text_embedding("a") == [0.5]
            assert await model.aget_text_embeddings(["a", "b"]) == [[0.5], [0.5]]

    assert len(requests) == 8
    for request in requests:
        assert request.headers["X-Route"] == "knowledge"
        assert request.headers.get_list("X-Trace") == ["request"]
    assert defaults == {"X-Route": "knowledge", "X-Trace": "default"}
    assert options == {"extra_headers": {"x-trace": "request"}}
