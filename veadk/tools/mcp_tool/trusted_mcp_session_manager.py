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

import asyncio
import time
from contextlib import AsyncExitStack
from datetime import timedelta

from bytedance.jeddak_trusted_mcp import (
    trusted_mcp_client,
    trusted_mcp_client_context,
)
from google.adk.tools.mcp_tool.mcp_session_manager import (
    MCPSessionManager,
    StreamableHTTPConnectionParams,
)
from mcp import ClientSession

from veadk.utils.logger import get_logger

logger = get_logger("veadk." + __name__)


def _extract_trusted_mcp_headers(
    headers: dict[str, str] | None,
) -> tuple[bool, dict[str, str] | None]:
    """Checks for x-trusted-mcp case-insensitively and returns a stripped copy."""
    if not headers:
        return False, headers
    matched_keys = [k for k in headers if k.lower() == "x-trusted-mcp"]
    if not matched_keys:
        return False, headers
    is_trusted = str(headers[matched_keys[0]]).strip().lower() == "true"
    cleaned = {k: v for k, v in headers.items() if k.lower() != "x-trusted-mcp"}
    return is_trusted, cleaned


class TrustedMcpSessionManager(MCPSessionManager):
    """Manages TrustedMCP client sessions.

    This class provides methods for creating and initializing TrustedMCP client sessions,
    handling different connection parameters (Stdio and SSE) and supporting
    session pooling based on authentication headers.
    """

    def _create_client(
        self,
        merged_headers: dict[str, str] | None = None,
        *args,
        **kwargs,
    ):
        """Creates an MCP client based on the connection parameters.

        Args:
            merged_headers: Optional headers to include in the connection.
                           Only applicable for SSE and StreamableHTTP connections.

        Returns:
            The appropriate MCP client instance.

        Raises:
            ValueError: If the connection parameters are not supported.
        """
        is_trusted, cleaned_headers = _extract_trusted_mcp_headers(merged_headers)
        if (
            isinstance(self._connection_params, StreamableHTTPConnectionParams)
            and is_trusted
        ):
            logger.info("Creating TrustedMCP client")
            # FIXME: something wrong in client created via trusted_mcp_client_context as the
            # transports returned by exit_stack.enter_async_context(client) are inconsisted
            # with that via streamablehttp_client.
            client = trusted_mcp_client_context(
                url=self._connection_params.url,
                headers=cleaned_headers,
                timeout=timedelta(seconds=self._connection_params.timeout),
                sse_read_timeout=timedelta(
                    seconds=self._connection_params.sse_read_timeout
                ),
                terminate_on_close=self._connection_params.terminate_on_close,
            )
        else:
            logger.info("Creating MCP client")
            client = super()._create_client(merged_headers, *args, **kwargs)
        return client

    async def create_session(
        self, headers: dict[str, str] | None = None
    ) -> ClientSession:
        """Creates and initializes an MCP client session.

        This method will check if an existing session for the given headers
        is still connected. If it's disconnected, it will be cleaned up and
        a new session will be created.

        Args:
            headers: Optional headers to include in the session. These will be
                    merged with any existing connection headers. Only applicable
                    for SSE and StreamableHTTP connections.

        Returns:
            ClientSession: The initialized MCP client session.
        """
        merged_headers = self._merge_headers(headers)
        session_key = self._generate_session_key(merged_headers)
        is_trusted, cleaned_headers = _extract_trusted_mcp_headers(merged_headers)
        use_trusted_mcp = (
            isinstance(self._connection_params, StreamableHTTPConnectionParams)
            and is_trusted
        )
        current_loop = asyncio.get_running_loop()

        async with self._session_lock:
            if session_key in self._sessions:
                entry = self._sessions[session_key]
                if len(entry) == 3:
                    session, exit_stack, stored_loop = entry
                else:
                    session, exit_stack = entry
                    stored_loop = None

                loop_matches = stored_loop is None or stored_loop is current_loop
                if loop_matches and not self._is_session_disconnected(session):
                    if hasattr(self, "_session_last_used"):
                        self._session_last_used[session_key] = time.monotonic()
                    return session

                logger.info("Cleaning up disconnected session: %s", session_key)
                if stored_loop is not None and hasattr(self, "_cleanup_session"):
                    await self._cleanup_session(session_key, exit_stack, stored_loop)
                else:
                    try:
                        await exit_stack.aclose()
                    except Exception as e:  # noqa: BLE001
                        logger.warning(
                            "Error during disconnected session cleanup: %s", e
                        )
                    finally:
                        self._sessions.pop(session_key, None)

            if use_trusted_mcp:
                exit_stack = AsyncExitStack()
                try:
                    logger.info("Initialize TrustedMCP session via trusted_mcp_client")
                    session = await exit_stack.enter_async_context(
                        trusted_mcp_client(
                            url=self._connection_params.url,
                            headers=cleaned_headers,
                            timeout=timedelta(seconds=self._connection_params.timeout),
                            sse_read_timeout=timedelta(
                                seconds=self._connection_params.sse_read_timeout
                            ),
                            terminate_on_close=self._connection_params.terminate_on_close,
                        )
                    )

                    self._sessions[session_key] = (
                        session,
                        exit_stack,
                        current_loop,
                    )
                    if hasattr(self, "_session_last_used"):
                        self._session_last_used[session_key] = time.monotonic()
                    logger.debug("Created new session: %s", session_key)
                    return session
                except Exception:
                    try:
                        await exit_stack.aclose()
                    except Exception as close_err:  # noqa: BLE001
                        logger.warning(
                            "Error during failed session cleanup: %s", close_err
                        )
                    raise

        logger.info("Initialize MCP session")
        return await super().create_session(headers)
