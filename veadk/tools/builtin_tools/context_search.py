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

"""Optional Context.dev web search."""

import asyncio
import json
import os
from urllib.parse import urlsplit

import httpx

_SEARCH_URL = "https://api.context.dev/v1/search"
_TIMEOUT_SECONDS = 30
_MAX_RESPONSE_BYTES = 2_000_000


def _result(row: object) -> dict | None:
    if not isinstance(row, dict):
        return None
    url = row.get("url")
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        return None
    url = url.strip()
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return None
    except ValueError:
        return None
    highlights = row.get("highlights")
    passages = (
        [part for part in highlights if isinstance(part, str) and part.strip()]
        if isinstance(highlights, list)
        else []
    )
    description = row.get("description")
    content = (
        "\n\n".join(passages)
        if passages
        else description
        if isinstance(description, str)
        else ""
    )
    title = row.get("title")
    return {
        "title": title[:512] if isinstance(title, str) else "",
        "url": url,
        "content": content[:4000],
        "content_source": "highlights" if passages else "description",
    }


async def _search(query: str, key: str) -> dict:
    async with httpx.AsyncClient(
        timeout=_TIMEOUT_SECONDS, follow_redirects=False
    ) as client:
        async with client.stream(
            "POST",
            _SEARCH_URL,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "query": query,
                "index": {"id": "web", "highlights": {"maxCharacters": 4000}},
                "limit": 5,
            },
        ) as response:
            if response.status_code != 200:
                messages = {
                    401: "Context authentication failed. Check CONTEXT_DEV_API_KEY.",
                    402: "Context credits are required. Check your Context account.",
                    403: "Context denied access. Check your API key permissions.",
                    429: "Context rate limit reached. Try again later.",
                }
                return {
                    "error": messages.get(
                        response.status_code,
                        f"Context search failed (HTTP {response.status_code}).",
                    )
                }
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_RESPONSE_BYTES:
                    return {"error": "Context returned an oversized response."}
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        return {"error": "Context returned an invalid search response."}
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return {"error": "Context returned an invalid search response."}
    results = []
    for row in payload["results"]:
        result = _result(row)
        if result is not None:
            results.append(result)
            if len(results) == 5:
                break
    if payload["results"] and not results:
        return {"error": "Context returned an invalid search response."}
    return {"results": results}


async def context_search(query: str) -> dict:
    """Search the public web with Context.dev and return query-relevant highlights.

    Args:
        query: A web search query of 1 to 500 characters.

    Returns:
        Results with titles, URLs, content and content sources, or a safe error.
    """
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        return {"error": "Provide a search query of 1 to 500 characters."}
    try:
        query.encode("utf-8")
    except UnicodeError:
        return {"error": "Provide a valid UTF-8 search query."}
    key = os.environ.get("CONTEXT_DEV_API_KEY", "").strip()
    if not key:
        return {"error": "Set CONTEXT_DEV_API_KEY to use Context search."}
    try:
        return await asyncio.wait_for(_search(query, key), timeout=_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return {"error": "Context search timed out. Try again later."}
    except (httpx.HTTPError, ValueError, UnicodeError):
        return {
            "error": "Context search could not complete. Check connectivity and try again."
        }
