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

import json
import os
import threading
import time
from typing import Any, Optional

from veadk.auth.veauth.utils import get_credential_from_vefaas_iam
from veadk.config import getenv
from veadk.utils.logger import get_logger
from veadk.utils.volcengine_sign import ve_request

logger = get_logger(__name__)


_SESSION_READY_TIMEOUT = 120.0
_SESSION_POLL_INTERVAL = 1.0
_SESSION_TERMINAL_STATUSES = frozenset({"failed", "terminating", "terminated"})
_AGENTKIT_REQUEST_CONNECT_TIMEOUT = 10.0
_AGENTKIT_REQUEST_MIN_READ_TIMEOUT = 60.0
_AGENTKIT_REQUEST_TIMEOUT_BUFFER = 30.0
_ENVIRONMENT_TOOL_ID_CACHE_MAX_SIZE = 256
_ENVIRONMENT_TOOL_ID_CACHE: dict[tuple[str, str, str, str, str], str] = {}
_ENVIRONMENT_TOOL_ID_CACHE_LOCK = threading.Lock()


def clear_agentkit_environment_cache() -> None:
    """Clear the in-process AgentKit EnvironmentId -> ToolId resolution cache."""
    with _ENVIRONMENT_TOOL_ID_CACHE_LOCK:
        _ENVIRONMENT_TOOL_ID_CACHE.clear()


def _agentkit_request_timeout(operation_timeout: int) -> tuple[float, float]:
    """Keep the synchronous request alive longer than the tool operation."""
    return (
        _AGENTKIT_REQUEST_CONNECT_TIMEOUT,
        max(
            _AGENTKIT_REQUEST_MIN_READ_TIMEOUT,
            float(operation_timeout) + _AGENTKIT_REQUEST_TIMEOUT_BUFFER,
        ),
    )


def get_agentkit_control_endpoint_config(
    host_env_name: str = "AGENTKIT_ENVIRONMENT_HOST",
) -> tuple[str, str, str, str]:
    """Return service, region, host and scheme for AgentKit TOP control-plane calls."""
    service = getenv("AGENTKIT_TOOL_SERVICE_CODE", "agentkit")

    cloud_provider = (os.getenv("CLOUD_PROVIDER") or "").lower()
    if cloud_provider == "byteplus":
        sld = "byteplusapi"
        default_region = "ap-southeast-1"
    else:
        sld = "volcengineapi"
        default_region = "cn-beijing"

    region = getenv(
        "AGENTKIT_ENVIRONMENT_REGION",
        os.getenv("AGENTKIT_TOOL_REGION")
        or (os.getenv("REGION") if cloud_provider != "byteplus" else None)
        or default_region,
    )
    default_host = (
        os.getenv("AGENTKIT_OPENAPI_HOST") or service + "." + region + f".{sld}.com"
    )
    host = getenv(host_env_name, default_host)
    scheme = getenv("AGENTKIT_TOOL_SCHEME", "https", allow_false_values=True).lower()
    if scheme not in {"http", "https"}:
        scheme = "https"

    return service, region, host, scheme


def resolve_tool_id_from_environment(
    environment_id: str,
    tool_state: Optional[dict[str, Any]] = None,
) -> str:
    """Resolve the underlying cloud ToolId for an AgentKit EnvironmentId."""
    normalized_env_id = (environment_id or "").strip()
    if not normalized_env_id:
        raise ValueError("environment_id must be a non-empty string")

    service, region, host, scheme = get_agentkit_control_endpoint_config()
    ak, sk, header = get_agentkit_credentials(tool_state)
    cache_key = (normalized_env_id, service, region, host, ak)

    with _ENVIRONMENT_TOOL_ID_CACHE_LOCK:
        cached = _ENVIRONMENT_TOOL_ID_CACHE.get(cache_key)
        if cached:
            return cached

    res = ve_request(
        request_body={"EnvironmentId": normalized_env_id},
        action="GetEnvironment",
        ak=ak,
        sk=sk,
        service=service,
        version="2025-10-30",
        region=region,
        host=host,
        header=header,
        scheme=scheme,
        timeout=(
            _AGENTKIT_REQUEST_CONNECT_TIMEOUT,
            _AGENTKIT_REQUEST_MIN_READ_TIMEOUT,
        ),
    )

    if not isinstance(res, dict):
        raise RuntimeError(
            f"Unexpected GetEnvironment response for environment {normalized_env_id!r}"
        )

    metadata = res.get("ResponseMetadata")
    if isinstance(metadata, dict):
        error = metadata.get("Error")
        if isinstance(error, dict) and error:
            code = error.get("Code", "UnknownError")
            message = error.get("Message", "")
            raise RuntimeError(
                f"Failed to resolve AgentKit environment {normalized_env_id!r} via "
                f"GetEnvironment: {code}: {message}"
            )

    result = res.get("Result")
    if not isinstance(result, dict):
        raise RuntimeError(
            f"Unexpected GetEnvironment response for environment {normalized_env_id!r}: "
            "missing Result"
        )

    tool_id = str(result.get("ToolId") or "").strip()
    if not tool_id:
        config = result.get("Config")
        env_type = (
            str(config.get("Type") or "").strip() if isinstance(config, dict) else ""
        )
        if env_type.lower() == "selfhosted":
            raise ValueError(
                f"AgentKit environment {normalized_env_id!r} is SelfHosted and has no "
                "cloud ToolId"
            )
        status = result.get("Status")
        raise RuntimeError(
            f"AgentKit environment {normalized_env_id!r} did not return a ToolId "
            f"(status={status!r})"
        )

    with _ENVIRONMENT_TOOL_ID_CACHE_LOCK:
        if len(_ENVIRONMENT_TOOL_ID_CACHE) >= _ENVIRONMENT_TOOL_ID_CACHE_MAX_SIZE:
            _ENVIRONMENT_TOOL_ID_CACHE.clear()
        _ENVIRONMENT_TOOL_ID_CACHE[cache_key] = tool_id

    return tool_id


def resolve_agentkit_tool_id(
    *preferred_env_names: str,
    tool_state: Optional[dict[str, Any]] = None,
) -> str:
    """Resolve an AgentKit tool id from tool env vars or AGENTKIT_ENVIRONMENT_ID."""
    for env_name in [*preferred_env_names, "AGENTKIT_TOOL_ID"]:
        tool_id = (os.getenv(env_name) or "").strip()
        if tool_id:
            return tool_id

    environment_id = (os.getenv("AGENTKIT_ENVIRONMENT_ID") or "").strip()
    if environment_id:
        return resolve_tool_id_from_environment(environment_id, tool_state=tool_state)

    raise ValueError(
        "Neither `AGENTKIT_TOOL_ID` nor `AGENTKIT_ENVIRONMENT_ID` is set. "
        "Please set one of them in your environment variables or config.yaml."
    )


def get_agentkit_endpoint_config(
    host_env_name: str = "AGENTKIT_TOOL_HOST",
) -> tuple[str, str, str, str]:
    """Return service, region, host and scheme for AgentKit tool invocation."""
    service = getenv("AGENTKIT_TOOL_SERVICE_CODE", "agentkit")

    cloud_provider = (os.getenv("CLOUD_PROVIDER") or "").lower()
    if cloud_provider == "byteplus":
        sld = "bytepluses"
        default_region = "ap-southeast-1"
    else:
        sld = "volces"
        default_region = "cn-beijing"

    region = getenv(
        "AGENTKIT_TOOL_REGION",
        os.getenv("AGENTKIT_ENVIRONMENT_REGION")
        or (os.getenv("REGION") if cloud_provider != "byteplus" else None)
        or default_region,
    )
    host = getenv(host_env_name, service + "." + region + f".{sld}.com")
    scheme = getenv("AGENTKIT_TOOL_SCHEME", "https", allow_false_values=True).lower()
    if scheme not in {"http", "https"}:
        scheme = "https"

    return service, region, host, scheme


def get_agentkit_credentials(
    tool_state: Optional[dict[str, Any]] = None,
) -> tuple[str, str, dict[str, str]]:
    """Resolve AgentKit invocation credentials from tool state, env, or IAM."""
    ak = tool_state.get("VOLCENGINE_ACCESS_KEY") if tool_state else None
    sk = tool_state.get("VOLCENGINE_SECRET_KEY") if tool_state else None
    header: dict[str, str] = {}

    if not (ak and sk):
        logger.debug("Get AK/SK from tool context failed.")
        ak = os.getenv("VOLCENGINE_ACCESS_KEY")
        sk = os.getenv("VOLCENGINE_SECRET_KEY")
        if not (ak and sk):
            logger.debug(
                "Get AK/SK from environment variables failed. Try to use credential from Iam."
            )
            credential = get_credential_from_vefaas_iam()
            ak = credential.access_key_id
            sk = credential.secret_access_key
            header = {"X-Security-Token": credential.session_token}
        else:
            logger.debug("Successfully get AK/SK from environment variables.")
            session_token = (
                os.getenv("VOLCENGINE_SESSION_TOKEN")
                or (
                    os.getenv("BYTEPLUS_SESSION_TOKEN")
                    if (os.getenv("CLOUD_PROVIDER") or "").lower() == "byteplus"
                    else None
                )
                or ""
            ).strip()
            if session_token:
                header = {"X-Security-Token": session_token}
    else:
        logger.debug("Successfully get AK/SK from tool context.")
        session_token = str(
            (tool_state.get("VOLCENGINE_SESSION_TOKEN") if tool_state else None)
            or (
                tool_state.get("BYTEPLUS_SESSION_TOKEN")
                if tool_state
                and (os.getenv("CLOUD_PROVIDER") or "").lower() == "byteplus"
                else None
            )
            or ""
        ).strip()
        if session_token:
            header = {"X-Security-Token": session_token}

    return ak, sk, header


def get_agentkit_account_id(tool_state: Optional[dict[str, Any]] = None) -> str:
    """Get the current caller account id for remote skills sandbox setup."""
    cloud_provider = (os.getenv("CLOUD_PROVIDER") or "").lower()
    if cloud_provider == "vestack":
        return ""

    _, region, _, _ = get_agentkit_endpoint_config()
    ak, sk, header = get_agentkit_credentials(tool_state)
    host = (
        "open.byteplusapi.com"
        if cloud_provider == "byteplus"
        else "sts.volcengineapi.com"
    )
    res = ve_request(
        request_body={},
        action="GetCallerIdentity",
        ak=ak,
        sk=sk,
        service="sts",
        version="2018-01-01",
        region=region,
        host=host,
        header=header,
    )
    return res["Result"]["AccountId"]


def invoke_agentkit_run_code(
    *,
    tool_id: str,
    tool_user_session_id: str,
    code: str,
    timeout: int,
    kernel_name: str,
    tool_state: Optional[dict[str, Any]] = None,
    ttl: Optional[int] = None,
) -> dict[str, Any]:
    """Invoke the AgentKit RunCode operation."""
    service, region, host, scheme = get_agentkit_endpoint_config()
    ak, sk, header = get_agentkit_credentials(tool_state)

    request_body: dict[str, Any] = {
        "ToolId": tool_id,
        "UserSessionId": tool_user_session_id,
        "OperationType": "RunCode",
        "OperationPayload": json.dumps(
            {
                "code": code,
                "timeout": timeout,
                "kernel_name": kernel_name,
            }
        ),
    }
    if ttl is not None:
        request_body["Ttl"] = ttl

    return ve_request(
        request_body=request_body,
        action="InvokeTool",
        ak=ak,
        sk=sk,
        service=service,
        version="2025-10-30",
        region=region,
        host=host,
        header=header,
        scheme=scheme,
        timeout=_agentkit_request_timeout(timeout),
    )


def invoke_agentkit_exec_bash(
    *,
    tool_id: str,
    tool_user_session_id: str,
    command: str,
    exec_dir: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    timeout: int = 30,
    hard_timeout: Optional[int] = None,
    max_output_length: Optional[int] = None,
    tool_state: Optional[dict[str, Any]] = None,
    ttl: Optional[int] = None,
) -> dict[str, Any]:
    """Invoke AgentKit's Bash execution operation through InvokeTool."""
    service, region, host, scheme = get_agentkit_endpoint_config()
    ak, sk, header = get_agentkit_credentials(tool_state)

    operation_payload: dict[str, Any] = {
        "command": command,
        "timeout": timeout,
    }
    if exec_dir is not None:
        operation_payload["exec_dir"] = exec_dir
    if env is not None:
        operation_payload["env"] = env
    if hard_timeout is not None:
        operation_payload["hard_timeout"] = hard_timeout
    if max_output_length is not None:
        operation_payload["max_output_length"] = max_output_length

    request_body: dict[str, Any] = {
        "ToolId": tool_id,
        "OperationType": "ExecBash",
        "UserSessionId": tool_user_session_id,
        "OperationPayload": json.dumps(operation_payload),
    }
    if ttl is not None:
        request_body["Ttl"] = ttl

    operation_timeout = max(timeout, hard_timeout or timeout)

    return ve_request(
        request_body=request_body,
        action="InvokeTool",
        ak=ak,
        sk=sk,
        service=service,
        version="2025-10-30",
        region=region,
        host=host,
        header=header,
        scheme=scheme,
        timeout=_agentkit_request_timeout(operation_timeout),
    )


def _get_or_create_agentkit_session(
    *,
    client,
    tool_id: str,
    tool_user_session_id: str,
    ttl: int,
):
    """Return the newest reusable session for ``tool_user_session_id`` or create one."""
    from agentkit.sdk.tools import types as tools_types

    try:
        listing = client.list_sessions(
            tools_types.ListSessionsRequest(
                ToolId=tool_id,
                Filters=[
                    tools_types.FiltersItemForListSessions(
                        Name="UserSessionId",
                        Values=[tool_user_session_id],
                    )
                ],
                PageSize=20,
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"AgentKit ListSessions failed, falling back to create: {exc}")
        listing = None

    candidates = getattr(listing, "session_infos", None) or []
    reusable = [
        info
        for info in candidates
        if getattr(info, "user_session_id", None) == tool_user_session_id
        and (getattr(info, "status", None) or "").strip().lower()
        not in _SESSION_TERMINAL_STATUSES
    ]
    if reusable:
        reusable.sort(
            key=lambda info: getattr(info, "created_at", "") or "", reverse=True
        )
        chosen = reusable[0]
        logger.debug(
            f"Reusing AgentKit session {getattr(chosen, 'session_id', None)} "
            f"for UserSessionId={tool_user_session_id}"
        )
        return chosen

    request_kwargs: dict[str, Any] = {
        "ToolId": tool_id,
        "UserSessionId": tool_user_session_id,
        "Ttl": ttl,
    }
    raw_skill_space_policy = os.getenv("SKILL_SPACE_POLICY")
    if raw_skill_space_policy is not None:
        from veadk.skills.policy import (
            SKILL_SPACE_POLICY_ENV,
            parse_skill_space_policy,
        )

        policy = parse_skill_space_policy(raw_skill_space_policy)
        request_kwargs["Envs"] = [
            tools_types.EnvsItemForCreateSession(
                Key=SKILL_SPACE_POLICY_ENV,
                Value=policy.to_json(),
            )
        ]

    return client.create_session(tools_types.CreateSessionRequest(**request_kwargs))


def ensure_agentkit_session_endpoint(
    *,
    tool_id: str,
    tool_user_session_id: str,
    tool_state: Optional[dict[str, Any]] = None,
    ttl: int = 1800,
    prefer_internal_endpoint: bool = False,
    wait_until_ready: bool = False,
    ready_timeout: float = _SESSION_READY_TIMEOUT,
    poll_interval: float = _SESSION_POLL_INTERVAL,
) -> str:
    """Create or reuse an AgentKit tool session and return its endpoint."""
    from agentkit.sdk.tools import types as tools_types
    from agentkit.sdk.tools.client import AgentkitToolsClient

    if wait_until_ready:
        if ready_timeout < 0:
            raise ValueError("ready_timeout must be greater than or equal to 0")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be greater than 0")

    _, region, _, _ = get_agentkit_endpoint_config()
    ak, sk, header = get_agentkit_credentials(tool_state)
    session_token = header.get("X-Security-Token", "")
    client = AgentkitToolsClient(
        access_key=ak,
        secret_key=sk,
        region=region,
        session_token=session_token,
    )
    session = _get_or_create_agentkit_session(
        client=client,
        tool_id=tool_id,
        tool_user_session_id=tool_user_session_id,
        ttl=ttl,
    )
    if not wait_until_ready:
        public_endpoint = getattr(session, "endpoint", None)
        internal_endpoint = getattr(session, "internal_endpoint", None)
        endpoint = (
            internal_endpoint or public_endpoint
            if prefer_internal_endpoint
            else public_endpoint or internal_endpoint
        )
        if endpoint:
            return endpoint

        session_id = session.session_id
        if not session_id:
            return ""
        current_session = client.get_session(
            tools_types.GetSessionRequest(
                ToolId=tool_id,
                SessionId=session_id,
            )
        )
        if prefer_internal_endpoint:
            return current_session.internal_endpoint or current_session.endpoint or ""
        return current_session.endpoint or current_session.internal_endpoint or ""

    session_id = session.session_id
    if not session_id:
        raise RuntimeError("AgentKit CreateSession response is missing SessionId")

    deadline = time.monotonic() + ready_timeout
    last_status = "Unknown"
    while True:
        current_session = client.get_session(
            tools_types.GetSessionRequest(
                ToolId=tool_id,
                SessionId=session_id,
            )
        )
        status = (getattr(current_session, "status", None) or "").strip()
        last_status = status or "Unknown"
        logger.debug(f"AgentKit session {session_id} status: {last_status}")
        normalized_status = status.lower()
        if normalized_status == "ready":
            public_endpoint = getattr(current_session, "endpoint", None) or getattr(
                session, "endpoint", None
            )
            internal_endpoint = getattr(
                current_session, "internal_endpoint", None
            ) or getattr(session, "internal_endpoint", None)
            endpoint = (
                internal_endpoint or public_endpoint
                if prefer_internal_endpoint
                else public_endpoint or internal_endpoint
            )
            if endpoint:
                return endpoint
            raise RuntimeError(
                f"AgentKit session {session_id} is Ready but has no endpoint"
            )
        if normalized_status in _SESSION_TERMINAL_STATUSES:
            raise RuntimeError(
                f"AgentKit session {session_id} entered terminal status {last_status}"
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out waiting for AgentKit session {session_id} to become "
                f"Ready; last status: {last_status}"
            )
        time.sleep(min(poll_interval, remaining))
