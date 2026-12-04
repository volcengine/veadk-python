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
import re
import shutil
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, cast

import requests
import volcenginesdkcore
import volcenginesdkvefaas
from cookiecutter.main import cookiecutter
from volcenginesdkvefaas.models.env_for_create_function_input import (
    EnvForCreateFunctionInput,
)
from volcenginesdkvefaas.models.tag_for_create_function_input import (
    TagForCreateFunctionInput,
)

import veadk.config
import veadk.integrations.ve_faas as vefaas
from veadk.integrations.ve_apig.ve_apig import APIGateway
from veadk.integrations.ve_faas.release_progress import (
    ReleaseProgress,
    extract_release_log_urls as _extract_release_log_urls,
    redact_release_log as _redact_release_log,
)
from veadk.integrations.ve_faas.upload_progress import CodeUploadProgress
from veadk.integrations.ve_faas.ve_faas_utils import (
    signed_request,
    zip_and_encode_folder,
)
from veadk.utils.cloud_provider import (
    DEFAULT_CLOUD_PROVIDER,
    CloudProvider,
    default_vefaas_application_template_id,
    vefaas_openapi_host,
    configure_openapi_tls,
)
from veadk.utils.logger import get_logger
from veadk.utils.misc import formatted_timestamp, getenv
from veadk.utils.volcengine_sign import ve_request
from veadk.version import VERSION

logger = get_logger(__name__)

# The FaaS template validates ``VEADK_A2A_PUBLIC_URL`` at import time, but the
# real public URL is only known after a release.  Update paths seed this
# placeholder so a pre-existing app without the env can boot the new bundle.
PENDING_PUBLIC_URL = "http://veadk-a2a-public-url-pending.invalid"

_LARGE_CODE_BUNDLE_BYTES = 64 * 1024 * 1024
_STANDARD_CODE_UPLOAD_TIMEOUT_SECONDS = 300
_LARGE_CODE_UPLOAD_TIMEOUT_SECONDS = 1800
_LARGE_CODE_UPLOAD_ATTEMPTS = 2


def _code_upload_timeout_seconds(code_zip_size: int) -> int:
    """Keep ordinary uploads unchanged while allowing bounded large bundles."""

    if code_zip_size > _LARGE_CODE_BUNDLE_BYTES:
        return _LARGE_CODE_UPLOAD_TIMEOUT_SECONDS
    return _STANDARD_CODE_UPLOAD_TIMEOUT_SECONDS


_APPLICATION_REVISION_LOG_MAX_BYTES = 50_000
_TRANSIENT_VEFAAS_ERROR_MARKERS = (
    "connection aborted",
    "connection error",
    "connection reset",
    "connection timed out",
    "gateway timeout",
    "read timed out",
    "request timeout",
    "service unavailable",
    "temporarily unavailable",
    "the handshake operation timed out",
    "too many requests",
)


def _is_transient_vefaas_error(error: BaseException) -> bool:
    """Return whether a VeFaaS request can safely be retried."""
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(
            current,
            (TimeoutError, ConnectionError, requests.Timeout, requests.ConnectionError),
        ):
            return True
        message = str(current).lower()
        if any(marker in message for marker in _TRANSIENT_VEFAAS_ERROR_MARKERS):
            return True
        current = current.__cause__ or current.__context__
    return False


def _redact_release_text(text: str) -> str:
    text = _redact_release_log(text, ())
    return re.sub(
        r'([{"\']?(key|secret|token|pass|auth|credential|access|api|ak|sk|doubao|volces|coze)[^"\'\s]*["\']?\s*[:=]\s*)(["\']?)([^"\'\s]+)(["\']?)|([A-Za-z0-9+/=]{20,})',
        lambda match: (
            f"{match.group(1)}{match.group(3)}******{match.group(5)}"
            if match.group(1)
            else "******"
        ),
        text,
        flags=re.IGNORECASE,
    )


def _download_release_log_url(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as log_stream:
        return log_stream.read().decode("utf-8", "replace")


def _release_failure_labels(provider: CloudProvider) -> dict[str, str]:
    if provider == "byteplus":
        return {
            "console_logs": "Control Plane Logs",
            "tos_logs": "FaaS Data Plane Logs",
            "final_status": "Final VeFaaS Status",
            "empty_console_logs": "No control plane logs were returned.",
            "empty_tos_logs": "No linked FaaS data plane logs were found.",
            "tos_log": "FaaS data plane log",
            "source": "Source",
            "content": "Content",
            "download_failed": "download failed",
        }
    return {
        "console_logs": "控制面日志",
        "tos_logs": "FaaS 数据面日志",
        "final_status": "最终 VeFaaS 状态",
        "empty_console_logs": "未返回控制面日志。",
        "empty_tos_logs": "未发现可下载的 FaaS 数据面日志链接。",
        "tos_log": "FaaS 数据面日志",
        "source": "来源",
        "content": "内容",
        "download_failed": "下载失败",
    }


def _format_release_failure_text(
    *,
    raw_logs: str,
    full_response: dict[str, Any],
    provider: CloudProvider = DEFAULT_CLOUD_PROVIDER,
) -> str:
    labels = _release_failure_labels(provider)
    linked_log_sections: list[str] = []
    for index, url in enumerate(_extract_release_log_urls(raw_logs), start=1):
        try:
            linked_log = _download_release_log_url(url)
        except Exception as error:  # noqa: BLE001 - diagnostics must not mask failure
            linked_log_sections.append(
                f"[{index}] {labels['tos_log']} {labels['download_failed']}: "
                f"{_redact_release_text(str(error))}"
            )
        else:
            linked_log_sections.append(
                "\n".join(
                    (
                        f"[{index}] {labels['tos_log']}",
                        f"{labels['source']}: {_redact_release_text(url)}",
                        f"{labels['content']}:",
                        _redact_release_text(linked_log),
                    )
                )
            )

    console_text = (
        _redact_release_text(raw_logs).strip() or labels["empty_console_logs"]
    )
    tos_text = "\n\n".join(linked_log_sections) or labels["empty_tos_logs"]

    status_text = _redact_release_text(
        json.dumps(
            full_response.get("Result", full_response),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
    )
    sections = [
        f"{labels['console_logs']}\n{'-' * 40}\n{console_text}",
        f"{labels['tos_logs']}\n{'-' * 40}\n{tos_text}",
        f"{labels['final_status']}\n{'-' * 40}\n{status_text}",
    ]
    return "\n\n".join(sections)


def _release_revision_number(response: dict[str, Any]) -> int | None:
    """Best-effort extraction across slightly different VeFaaS response shapes."""
    stack: list[Any] = [response]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            for key, nested in value.items():
                if key in {"RevisionNumber", "NewRevisionNumber"}:
                    try:
                        return int(cast(Any, nested))
                    except (TypeError, ValueError):
                        pass
                stack.append(nested)
        elif isinstance(value, list):
            stack.extend(value)
    return None


class VeFaaS:
    def __init__(
        self,
        access_key: str,
        secret_key: str,
        session_token: str = "",
        region: str = "",
        project_name: str = "default",
        provider: CloudProvider = DEFAULT_CLOUD_PROVIDER,
        application_template_id: str | None = None,
    ):
        self.ak = access_key
        self.sk = secret_key
        self.session_token = session_token
        self.project_name = project_name
        self.provider = provider
        if not region and provider != "byteplus":
            region = os.getenv("REGION") or "cn-beijing"
        elif not region:
            region = "cn-beijing"
        self.region = region
        self.openapi_host = vefaas_openapi_host(region, provider)

        configuration = volcenginesdkcore.Configuration()
        configuration.ak = self.ak
        configuration.sk = self.sk
        configuration.session_token = self.session_token
        configuration.region = region
        scheme = os.getenv("VEFAAS_OPENAPI_SCHEME", "https").strip() or "https"
        configuration.host = f"{scheme}://{self.openapi_host}"
        configure_openapi_tls(configuration)

        configuration.client_side_validation = True
        volcenginesdkcore.Configuration.set_default(configuration)

        self.client = volcenginesdkvefaas.VEFAASApi(
            volcenginesdkcore.ApiClient(configuration)
        )

        self.apig_client = APIGateway(
            self.ak,
            self.sk,
            self.region,
            session_token=self.session_token,
            provider=self.provider,
        )

        configured_template_id = (
            application_template_id
            or getenv(
                "VEFAAS_APPLICATION_TEMPLATE_ID",
                "",
                allow_false_values=True,
            )
            or ""
        ).strip()
        if configured_template_id:
            self.template_id = configured_template_id
        else:
            self.template_id = default_vefaas_application_template_id(
                provider,
                region,
            )

    def _openapi_host(self) -> str:
        return getattr(
            self,
            "openapi_host",
            vefaas_openapi_host(
                getattr(self, "region", "cn-beijing"),
                getattr(self, "provider", DEFAULT_CLOUD_PROVIDER),
            ),
        )

    def _upload_and_mount_code(self, function_id: str, path: str):
        """Upload code to VeFaaS temp bucket and mount to function instance.

        Args:
            function_id (str): Target function ID.
            path (str): Local project path.
        """
        # Get zipped code data
        logger.info("Packaging project for upload")
        code_zip_data, code_zip_size, error = zip_and_encode_folder(path)
        logger.info(
            f"Zipped project size: {code_zip_size / 1024 / 1024:.2f} MB",
        )

        # Upload code to VeFaaS temp bucket
        logger.info("Preparing code upload address for function %s", function_id)
        req = volcenginesdkvefaas.GetCodeUploadAddressRequest(
            function_id=function_id, content_length=code_zip_size
        )
        response = self.client.get_code_upload_address(req)
        upload_url = response.upload_address

        headers = {
            "Content-Type": "application/zip",
        }
        attempts = (
            _LARGE_CODE_UPLOAD_ATTEMPTS
            if code_zip_size > _LARGE_CODE_BUNDLE_BYTES
            else 1
        )
        response = None
        for attempt in range(1, attempts + 1):
            try:
                with CodeUploadProgress(code_zip_data, attempt, attempts) as body:
                    response = requests.put(
                        url=upload_url,
                        data=body,
                        headers=headers,
                        timeout=(
                            _STANDARD_CODE_UPLOAD_TIMEOUT_SECONDS,
                            _code_upload_timeout_seconds(code_zip_size),
                        ),
                    )
                    if not (200 <= response.status_code < 300):
                        raise ValueError(
                            "Function code upload failed with status code "
                            f"{response.status_code}."
                        )
                break
            except (requests.ConnectionError, requests.Timeout) as upload_error:
                if attempt == attempts:
                    raise ValueError("Function code upload request failed.") from None
                logger.warning(
                    "Large function code upload connection was interrupted; "
                    "retrying the same immutable payload once (%s).",
                    type(upload_error).__name__,
                )
                time.sleep(1)
            except requests.RequestException:
                raise ValueError("Function code upload request failed.") from None
        if response is None:
            raise ValueError("Function code upload request failed.")
        # Mount the TOS bucket to function instance
        logger.info("Code uploaded; attaching the bundle to function %s", function_id)
        res = signed_request(
            ak=self.ak,
            sk=self.sk,
            target="CodeUploadCallback",
            body={"FunctionId": function_id},
            region=self.region,
            session_token=self.session_token,
            host=self._openapi_host(),
        )

        logger.info("Code bundle attached; ready for cloud build and deployment")
        return res

    def _create_function(
        self,
        function_name: str,
        path: str,
        *,
        cpu_milli: int | None = None,
        memory_mb: int | None = None,
        extra_envs: dict[str, str] | None = None,
    ):
        # Read envs
        envs = []
        merged_envs = {
            key: value
            for key, value in veadk.config.veadk_environments.items()
            if value is not None
        }
        merged_envs.update(extra_envs or {})
        for key, value in merged_envs.items():
            envs.append(EnvForCreateFunctionInput(key=key, value=value))
        logger.info(
            f"Fetch {len(envs)} environment variables.",
        )

        # Create function
        res = self.client.create_function(
            volcenginesdkvefaas.CreateFunctionRequest(
                command="bash ./run.sh",
                name=function_name,
                description="Created by VeADK (Volcengine Agent Development Kit)",
                tags=[TagForCreateFunctionInput(key="provider", value="veadk")],
                runtime="native-python3.12/v1",
                request_timeout=1800,
                envs=envs,
                cpu_milli=cpu_milli,
                memory_mb=memory_mb if memory_mb is not None else 2048,
                role=getenv("IAM_ROLE", None, allow_false_values=True),
                project_name=self.project_name,
            )
        )

        # avoid print secrets
        logger.debug(
            f"Function creation in {res.project_name} project with ID {res.id}"
        )

        function_id = res.id

        # Upload and mount code using extracted method
        self._upload_and_mount_code(function_id, path)

        return function_name, function_id

    def _create_application(
        self,
        application_name: str,
        function_name: str,
        gateway_name: str,
        upstream_name: str,
        service_name: str,
        enable_key_auth: bool = False,
        enable_mcp_session: bool = True,
    ):
        request_body = {
            "Name": application_name,
            "Services": [],
            "IAM": [],
            "Config": {
                "Region": self.region,
                "FunctionName": function_name,
                "GatewayName": gateway_name,
                "ServiceName": service_name,
                "UpstreamName": upstream_name,
                "EnableKeyAuth": enable_key_auth,
                "EnableMcpSession": enable_mcp_session,
            },
        }
        template_id = getattr(self, "template_id", "")
        if (
            not template_id
            and getattr(self, "provider", DEFAULT_CLOUD_PROVIDER) == "byteplus"
        ):
            raise ValueError(
                "BytePlus VeFaaS Application creation requires "
                "VEFAAS_APPLICATION_TEMPLATE_ID or --vefaas-application-template-id. "
                f"No built-in TemplateId is known for region {self.region}."
            )
        request_body["TemplateId"] = template_id
        response = ve_request(
            request_body=request_body,
            action="CreateApplication",
            ak=self.ak,
            sk=self.sk,
            service="vefaas",
            version="2021-03-03",
            region=self.region,
            host=self._openapi_host(),
            session_token=self.session_token,
        )

        try:
            if response["Result"]["Status"] == "create_success":
                return response["Result"]["Id"]
            else:
                raise ValueError(f"Create application failed: {response}")
        except Exception as _:
            raise ValueError(f"Create application failed: {response}")

    def _start_application_release(self, app_id: str) -> dict[str, Any]:
        """Submit an Application release without waiting for completion."""
        return ve_request(
            request_body={"Id": app_id},
            action="ReleaseApplication",
            ak=self.ak,
            sk=self.sk,
            service="vefaas",
            version="2021-03-03",
            region=self.region,
            host=self._openapi_host(),
            session_token=self.session_token,
        )

    def _release_application(self, app_id: str):
        progress = ReleaseProgress(
            provider=getattr(self, "provider", DEFAULT_CLOUD_PROVIDER),
            region=getattr(self, "region", ""),
            app_id=app_id,
            secrets=tuple(
                getattr(self, key, "") for key in ("ak", "sk", "session_token")
            ),
            emit=logger.info,
        )
        release_response = self._start_application_release(app_id)
        release_revision_number = _release_revision_number(release_response)

        while True:
            status, full_response = self._get_application_status(app_id)
            if release_revision_number is None:
                # Do not attach an older stable revision's logs to this release.
                revision = full_response.get("Result", {}).get("NewRevisionNumber")
                if revision:
                    release_revision_number = _release_revision_number(
                        {"NewRevisionNumber": revision}
                    )
            progress.status(status, release_revision_number)
            if status == "deploy_fail":
                break
            if release_revision_number is not None:
                try:
                    lines = self._get_application_logs(
                        app_id=app_id,
                        revision_number=release_revision_number,
                        timeout=5,
                    )
                except Exception:
                    # Optional diagnostics must not abort a running deployment.
                    progress.log_error()
                else:
                    progress.logs(lines, final=status == "deploy_success")
            if status == "deploy_success":
                break
            progress.waiting()
            time.sleep(3)

        if status == "deploy_success":
            cloud_resource = full_response["Result"]["CloudResource"]
            cloud_resource = json.loads(cloud_resource)
            url = cloud_resource["framework"]["url"]["system_url"]
            progress.complete(url)
            return url
        else:
            logger.error(
                f"Release application failed. Application ID: {app_id}, Status: {status}"
            )
            try:
                failure_logs = self._get_application_logs(
                    app_id=app_id,
                    revision_number=release_revision_number,
                )
            except Exception:
                failure_logs = progress.snapshots.get("control", []) + [
                    progress.text(
                        "未能读取最终发布日志，请检查日志权限或网络；下方保留云端失败状态",
                        "Final release logs could not be read; check log permissions or connectivity. Cloud failure status follows",
                    )
                ]
            raw_logs = "\n".join(failure_logs)
            provider = getattr(self, "provider", DEFAULT_CLOUD_PROVIDER)
            log_text = _format_release_failure_text(
                raw_logs=raw_logs,
                full_response=full_response,
                provider=provider,
            )
            failure_prefix = (
                "Release application failed. Details:"
                if provider == "byteplus"
                else "发布 VeFaaS 应用失败，详情："
            )
            raise Exception(f"{failure_prefix}\n{log_text}")

    def _get_application_status(
        self,
        app_id: str,
        *,
        attempts: int = 3,
        retry_delay_seconds: float = 1.0,
        sleep=time.sleep,
    ):
        """Read Application status with bounded transient-network retries."""
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        if retry_delay_seconds < 0:
            raise ValueError("retry_delay_seconds must not be negative")
        for attempt in range(1, attempts + 1):
            try:
                response = ve_request(
                    request_body={"Id": app_id},
                    action="GetApplication",
                    ak=self.ak,
                    sk=self.sk,
                    service="vefaas",
                    version="2021-03-03",
                    region=self.region,
                    host=self._openapi_host(),
                    session_token=self.session_token,
                )
            except Exception as error:
                if attempt >= attempts or not _is_transient_vefaas_error(error):
                    raise
                sleep(retry_delay_seconds * attempt)
                continue
            return response["Result"]["Status"], response
        raise AssertionError("unreachable")

    def _list_application(self, app_id: str = None, app_name: str = None):
        # firt match app_id. if app_id is None,then match app_name and remove app_id
        request_body = {
            "OrderBy": {"Key": "CreateTime", "Ascend": False},
            "FunctionId": app_id if app_id else None,
            "Filters": (
                [{"Item": {"Key": "Name", "Value": [app_name]}}]
                if app_name and not app_id
                else None
            ),
        }
        # remove None
        request_body = {k: v for k, v in request_body.items() if v is not None}

        page_size = 50
        page_number = 1
        all_items = []
        total_page = None
        response: dict[str, Any] | None = None
        while True:
            try:
                request_body.update({"PageNumber": page_number, "PageSize": page_size})
                response = ve_request(
                    request_body=request_body,
                    action="ListApplications",
                    ak=self.ak,
                    sk=self.sk,
                    service="vefaas",
                    version="2021-03-03",
                    region=self.region,
                    host=self._openapi_host(),
                    session_token=self.session_token,
                )
                result = response.get("Result", {})
                items = result.get("Items", [])
                all_items.extend(items)

                if total_page is None:
                    total = result.get("Total", 0)
                    total_page = (total + page_size - 1) // page_size

                if page_number >= total_page or not items:
                    break
                page_number += 1
            except Exception as e:
                raise ValueError(
                    f"List application failed. Error: {str(e)}. Response: {response}."
                )
        return all_items

    def _ensure_public_url_env(self, function_id: str) -> None:
        """Seed ``VEADK_A2A_PUBLIC_URL`` before releasing a new code bundle.

        ``merge_function_envs_and_release`` is idempotent: when the env is
        already present it skips the update and the release.  For an app
        created before this env existed, it sets a syntactically valid
        placeholder and releases once so the new code can boot.
        """
        self.merge_function_envs_and_release(
            function_id=function_id,
            extra_envs={"VEADK_A2A_PUBLIC_URL": PENDING_PUBLIC_URL},
        )

    def update_application_code_bundle(
        self,
        *,
        application_id: str,
        function_id: str,
        path: str,
        environment_overrides: dict[str, str] | None = None,
        disable_gateway_cors: bool = False,
        normalize_studio_entrypoint: bool = False,
        cpu_milli: int | None = None,
        memory_mb: int | None = None,
        max_instance: int | None = None,
    ) -> str:
        """Replace an application's function bundle and release it.

        Existing resource settings are preserved unless explicitly overridden;
        the minimum instance count is set to one. Environment overrides are merged
        with the complete current environment before updating the function.

        Args:
            application_id: Existing VeFaaS Application ID.
            function_id: Function ID referenced by the Application.
            path: Prepared function bundle directory.
            environment_overrides: Environment values to explicitly replace.
            disable_gateway_cors: Disable route-wide APIG CORS after release.
            normalize_studio_entrypoint: Replace only the legacy ``./run.sh``
                command with ``bash ./run.sh`` so platform archive mode
                normalization cannot prevent Studio from starting. Custom
                commands are preserved.
            cpu_milli: Explicit function CPU override in millicores.
            memory_mb: Explicit function memory override in MB.
            max_instance: Explicit maximum instance count override.

        Returns:
            The existing Application URL after the new revision is released.
        """
        self._replace_application_code_bundle(
            function_id=function_id,
            path=path,
            environment_overrides=environment_overrides,
            normalize_studio_entrypoint=normalize_studio_entrypoint,
            cpu_milli=cpu_milli,
            memory_mb=memory_mb,
        )
        # The template validates VEADK_A2A_PUBLIC_URL at import time.  An app
        # created before this env existed has no value, so the first release
        # of the new code would crash before the real URL can be merged.
        self._ensure_public_url_env(function_id)
        url = self._release_application(application_id)
        self._set_function_min_instance(function_id, max_instance=max_instance)
        if disable_gateway_cors:
            self.ensure_application_route_methods(
                application_id,
                disable_cors=True,
            )
        return url

    def submit_application_code_bundle_update(
        self,
        *,
        application_id: str,
        function_id: str,
        path: str,
        environment_overrides: dict[str, str] | None = None,
        normalize_studio_entrypoint: bool = False,
    ) -> None:
        """Replace a function bundle and submit its Application release.

        Unlike :meth:`update_application_code_bundle`, this method does not wait for
        the new revision. It is intended for a function updating itself, because
        the current process may stop as soon as the control plane activates the
        replacement revision. The minimum instance count must be updated before
        the release starts so a successful update always leaves one warm instance.
        """
        self._replace_application_code_bundle(
            function_id=function_id,
            path=path,
            environment_overrides=environment_overrides,
            normalize_studio_entrypoint=normalize_studio_entrypoint,
        )
        self._set_function_min_instance(function_id)
        self._start_application_release(application_id)

    def _replace_application_code_bundle(
        self,
        *,
        function_id: str,
        path: str,
        environment_overrides: dict[str, str] | None,
        request_timeout: int | None = None,
        normalize_studio_entrypoint: bool = False,
        cpu_milli: int | None = None,
        memory_mb: int | None = None,
    ) -> None:
        """Upload a bundle and update the Function without releasing it."""
        request_options: dict[str, Any] = {"id": function_id}
        if cpu_milli is not None:
            request_options["cpu_milli"] = cpu_milli
        if memory_mb is not None:
            request_options["memory_mb"] = memory_mb
        if request_timeout is not None:
            request_options["request_timeout"] = request_timeout
        function: Any | None = None
        if environment_overrides or normalize_studio_entrypoint:
            function = cast(
                Any,
                self.client.get_function(
                    volcenginesdkvefaas.GetFunctionRequest(id=function_id)
                ),
            )
        if environment_overrides:
            assert function is not None
            environment = {
                item.key: item.value for item in (getattr(function, "envs", None) or [])
            }
            environment.update(environment_overrides)
            request_options["envs"] = [
                volcenginesdkvefaas.EnvForUpdateFunctionInput(key=key, value=value)
                for key, value in environment.items()
            ]
        if normalize_studio_entrypoint:
            assert function is not None
            if str(getattr(function, "command", "") or "").strip() == "./run.sh":
                request_options["command"] = "bash ./run.sh"

        self._upload_and_mount_code(function_id, path)
        self.client.update_function(
            volcenginesdkvefaas.UpdateFunctionRequest(**request_options)
        )

    def _set_function_min_instance(
        self, function_id: str, *, max_instance: int | None = None
    ) -> None:
        """Keep one warm instance and optionally set the maximum instance count"""
        self.client.update_function_resource(
            volcenginesdkvefaas.UpdateFunctionResourceRequest(
                function_id=function_id,
                min_instance=1,
                max_instance=max_instance,
            )
        )

    def _update_function_code(
        self,
        application_name: str,  # application name
        path: str,
    ) -> tuple[str, str, str]:
        """Update existing application function code while preserving URL.

        Args:
            application_name (str): Application name to update.
            path (str): Local project path.

        Returns:
            tuple[str, str, str]: URL, app_id, function_id
        """
        # Naming check
        if "_" in application_name:
            raise ValueError("Function or Application name cannot contain '_'.")

        # Find existing application
        app_id = self.find_app_id_by_name(application_name)
        if not app_id:
            raise ValueError(
                f"Application '{application_name}' not found. Use deploy() for new applications."
            )

        # Get application status and extract function info
        status, full_response = self._get_application_status(app_id)
        # Extract function name from application config
        cloud_resource = full_response["Result"]["CloudResource"]
        cloud_resource = json.loads(cloud_resource)
        function_name = cloud_resource["framework"]["function"]["Name"]
        function_id = cloud_resource["framework"]["function"]["Id"]
        if not function_id:
            raise ValueError(f"Function '{function_name}' not found for update")

        logger.info(
            f"Start to update VeFaaS function {function_name} with path {path}."
        )

        user_proj_path = Path(path).resolve()
        template_dir = Path(vefaas.__file__).parent / "template"
        tmp_dir_name = f"{user_proj_path.name}_update_{formatted_timestamp()}"

        settings = {
            "local_dir_name": tmp_dir_name.replace("-", "_"),
            "app_name": user_proj_path.name.replace("-", "_"),
            "veadk_version": VERSION,
        }

        temp_base = Path(tempfile.gettempdir())

        cookiecutter(
            template=str(template_dir),
            output_dir=str(temp_base),
            no_input=True,
            extra_context=settings,
        )

        tmp_path = temp_base / tmp_dir_name

        try:
            if (user_proj_path / "app.py").exists():
                # `veadk init` projects pass the rendered `src` directory to
                # deploy().  Update that directory in place instead of nesting
                # it under `src/<project-name>`, which would break relative
                # requirements paths such as local wheels.
                logger.debug("Updating an already-rendered src directory in place")
                shutil.copytree(user_proj_path, tmp_path / "src", dirs_exist_ok=True)
            else:
                agent_dir = tmp_path / "src" / user_proj_path.name.replace("-", "_")
                if agent_dir.exists():
                    shutil.rmtree(agent_dir)
                agent_dir.mkdir(parents=True, exist_ok=True)
                shutil.copytree(user_proj_path, agent_dir, dirs_exist_ok=True)
                user_requirements = user_proj_path / "requirements.txt"

                if user_requirements.exists():
                    logger.debug("Using user-provided requirements.txt")
                    shutil.copy(
                        user_requirements, tmp_path / "src" / "requirements.txt"
                    )
                else:
                    logger.warning("No requirements.txt found, using template default")

            self._replace_application_code_bundle(
                function_id=function_id,
                path=str(tmp_path / "src"),
                environment_overrides=None,
                request_timeout=1800,  # Keep same timeout as deploy
            )
            logger.info(
                f"VeFaaS function {function_name} with ID {function_id} updated."
            )
            self._ensure_public_url_env(function_id)
            url = self._release_application(app_id)
            self._set_function_min_instance(function_id)
            self.ensure_application_route_methods(app_id)
            logger.info(
                f"VeFaaS application {application_name} with ID {app_id} released."
            )
            logger.info(f"VeFaaS application {application_name} updated on {url}.")
            self.merge_function_envs_and_release(
                function_id=function_id,
                extra_envs={"VEADK_A2A_PUBLIC_URL": url},
            )
            return url, app_id, function_id

        finally:
            if tmp_path.exists():
                shutil.rmtree(tmp_path)
                logger.debug(f"Cleaned up temporary directory: {tmp_path}")

    def get_application_details(self, app_id: str = None, app_name: str = None):
        if not app_id and not app_name:
            raise ValueError("app_id and app_name cannot be both empty.")
        apps = self._list_application(app_id=app_id, app_name=app_name)
        if app_id:
            for app in apps:
                if app["Id"] == app_id:
                    return app
            return None
        else:
            for app in apps:
                if app["Name"] == app_name:
                    return app

    def get_application_route(
        self, app_id: str = None, app_name: str = None
    ) -> tuple[str, str, str] | None:
        app = self.get_application_details(
            app_id=app_id,
            app_name=app_name,
        )
        if not app:
            return None

        cloud_resource = json.loads(app["CloudResource"])
        gateway_id = cloud_resource["framework"]["triggers"][0]["DetailedConfig"][
            "GatewayId"
        ]
        service_id = cloud_resource["framework"]["triggers"][0]["Routes"][0][
            "ServiceId"
        ]
        route_id = cloud_resource["framework"]["triggers"][0]["Routes"][0]["Id"]
        return gateway_id, service_id, route_id

    def ensure_application_route_methods(
        self,
        app_id: str,
        required_methods: tuple[str, ...] = ("PATCH",),
        *,
        disable_cors: bool = False,
    ) -> bool:
        """Reconcile required HTTP methods and optional APIG CORS hardening."""
        from volcenginesdkapig20221112 import (
            AdvancedSettingForUpdateRouteInput,
            AllowOriginForUpdateRouteInput,
            CorsPolicySettingForUpdateRouteInput,
            GetRouteRequest,
            MatchRuleForUpdateRouteInput,
            PathForUpdateRouteInput,
            TimeoutSettingForUpdateRouteInput,
            UpdateRouteRequest,
            UpstreamListForUpdateRouteInput,
        )

        route_ids = self.get_application_route(app_id=app_id)
        if route_ids is None:
            raise ValueError(f"Application route not found for {app_id}")
        _, _, route_id = route_ids
        response = self.apig_client.apig_20221112_client.get_route(
            GetRouteRequest(id=route_id),
            async_req=True,
        ).get()
        route = response.route
        methods = list(route.match_rule.method or [])
        missing = [method for method in required_methods if method not in methods]
        advanced_setting = getattr(route, "advanced_setting", None)
        cors = getattr(advanced_setting, "cors_policy_setting", None)
        cors_enabled = bool(getattr(cors, "enable", False))
        if not missing and not (disable_cors and cors_enabled):
            return False
        methods.extend(missing)

        path = route.match_rule.path
        cors_methods = list(getattr(cors, "allow_methods", None) or [])
        cors_methods.extend(method for method in missing if method not in cors_methods)
        cors_update = None
        if disable_cors:
            cors_update = CorsPolicySettingForUpdateRouteInput(enable=False)
        elif cors is not None:
            cors_update = CorsPolicySettingForUpdateRouteInput(
                allow_credentials=cors.allow_credentials,
                allow_headers=cors.allow_headers,
                allow_methods=cors_methods,
                allow_origins=[
                    AllowOriginForUpdateRouteInput(
                        match_type=origin.match_type,
                        value=origin.value,
                    )
                    for origin in (cors.allow_origins or [])
                ],
                enable=cors.enable,
                expose_headers=cors.expose_headers,
                max_age=cors.max_age,
            )
        timeout = getattr(advanced_setting, "timeout_setting", None)
        timeout_update = (
            TimeoutSettingForUpdateRouteInput(
                enable=timeout.enable,
                timeout=timeout.timeout,
            )
            if timeout is not None
            else None
        )

        self.apig_client.apig_20221112_client.update_route(
            UpdateRouteRequest(
                id=route.id,
                name=route.name,
                enable=route.enable,
                priority=route.priority,
                match_rule=MatchRuleForUpdateRouteInput(
                    method=methods,
                    path=PathForUpdateRouteInput(
                        match_content=path.match_content,
                        match_type=path.match_type,
                    ),
                ),
                upstream_list=[
                    UpstreamListForUpdateRouteInput(
                        ai_provider_settings=upstream.ai_provider_settings,
                        upstream_id=upstream.upstream_id,
                        version=upstream.version,
                        weight=upstream.weight,
                    )
                    for upstream in route.upstream_list
                ],
                advanced_setting=AdvancedSettingForUpdateRouteInput(
                    cors_policy_setting=cors_update,
                    timeout_setting=timeout_update,
                ),
            ),
            async_req=True,
        ).get()
        return True

    def find_app_id_by_name(self, name: str):
        apps = self._list_application(app_name=name)
        for app in apps:
            if app["Name"] == name:
                return app["Id"]
        logger.warning(f"Application with name {name} not found.")
        return None

    def delete(self, app_id: str):
        try:
            ve_request(
                request_body={"Id": app_id},
                action="DeleteApplication",
                ak=self.ak,
                sk=self.sk,
                service="vefaas",
                version="2021-03-03",
                region=self.region,
                host=self._openapi_host(),
                session_token=self.session_token,
            )
        except Exception as e:
            logger.error(f"Delete application failed. Response: {e}")

    def delete_function(self, function_id: str):
        try:
            self.client.delete_function(
                volcenginesdkvefaas.DeleteFunctionRequest(id=function_id)
            )
        except Exception as e:
            logger.error(f"Delete function failed. Function ID: {function_id}. {e}")

    def update_function_envs_and_release(
        self, function_id: str, extra_envs: dict
    ) -> None:
        """Merge ``extra_envs`` into the function's env vars and re-release it.

        Used for the frontend's two-phase deploy: after the public URL is known,
        inject ``OAUTH2_REDIRECT_URI`` and re-release so the SSO callback matches
        the real endpoint. Waits (bounded) for the release to settle.
        """
        import time

        from volcenginesdkvefaas import (
            EnvForUpdateFunctionInput,
            GetReleaseStatusRequest,
            ReleaseRequest,
            UpdateFunctionRequest,
        )

        import veadk.config

        merged = {**veadk.config.veadk_environments, **extra_envs}
        envs = [EnvForUpdateFunctionInput(key=k, value=v) for k, v in merged.items()]
        self.client.update_function(UpdateFunctionRequest(id=function_id, envs=envs))
        # revision_number=0 releases the latest revision.
        self.client.release(ReleaseRequest(function_id=function_id, revision_number=0))

        for _ in range(60):
            status = self.client.get_release_status(
                GetReleaseStatusRequest(function_id=function_id)
            )
            state = str(getattr(status, "status", "") or "").lower()
            if "succ" in state or state == "done":
                return
            if "fail" in state or "error" in state:
                raise RuntimeError(f"Function re-release failed: {state}")
            time.sleep(5)
        logger.warning("Function re-release did not settle within timeout.")

    def merge_function_envs_and_release(
        self, function_id: str, extra_envs: dict
    ) -> None:
        """Merge ``extra_envs`` into the function's current env vars and release.

        Unlike :meth:`update_function_envs_and_release`, this preserves the
        env vars already configured on the function (including
        platform-provided values such as ``_FAAS_FUNC_ID`` and ``APP_REGION``)
        instead of replacing the whole list with local ``veadk_environments``.
        It is idempotent: when the values are already present no update or
        release is issued.

        Used by :class:`veadk.cloud.cloud_agent_engine.CloudAgentEngine` to
        inject ``VEADK_A2A_PUBLIC_URL`` after the public endpoint is known.
        """
        import time

        from volcenginesdkvefaas import (
            EnvForUpdateFunctionInput,
            GetFunctionRequest,
            GetReleaseStatusRequest,
            ReleaseRequest,
            UpdateFunctionRequest,
        )

        function = self.client.get_function(GetFunctionRequest(id=function_id))
        environment = {
            item.key: item.value for item in (getattr(function, "envs", None) or [])
        }
        if all(environment.get(key) == value for key, value in extra_envs.items()):
            logger.debug(
                "Function %s already has envs %s; skipping release.",
                function_id,
                sorted(extra_envs),
            )
            return

        environment.update(extra_envs)
        self.client.update_function(
            UpdateFunctionRequest(
                id=function_id,
                envs=[
                    EnvForUpdateFunctionInput(key=key, value=value)
                    for key, value in environment.items()
                ],
            )
        )
        # revision_number=0 releases the latest revision.
        self.client.release(ReleaseRequest(function_id=function_id, revision_number=0))

        for _ in range(60):
            status = self.client.get_release_status(
                GetReleaseStatusRequest(function_id=function_id)
            )
            state = str(getattr(status, "status", "") or "").lower()
            if "succ" in state or state == "done":
                return
            if "fail" in state or "error" in state:
                raise RuntimeError(f"Function re-release failed: {state}")
            time.sleep(5)
        logger.warning("Function re-release did not settle within timeout.")

    def deploy(
        self,
        name: str,
        path: str,
        gateway_name: str = "",
        gateway_service_name: str = "",
        gateway_upstream_name: str = "",
        enable_key_auth: bool = False,
        enable_mcp_session: bool = True,
        keep_failed_deploy: bool = False,
        disable_gateway_cors: bool = False,
        cpu_milli: int | None = None,
        memory_mb: int | None = None,
        max_instance: int | None = None,
    ) -> tuple[str, str, str]:
        """Deploy an agent project to VeFaaS service.

        Args:
            name (str): Application name (warning: not function name).
            path (str): Project path.
            gateway_name (str, optional): Gateway name. Defaults to "".
            gateway_service_name (str, optional): Gateway service name. Defaults to "".
            gateway_upstream_name (str, optional): Gateway upstream name. Defaults to "".
            enable_key_auth (bool, optional): Enable key auth. Defaults to False.
            disable_gateway_cors (bool, optional): Disable route-wide APIG CORS.
            cpu_milli: Function CPU override in millicores.
            memory_mb: Function memory override in MB; new functions default to 2048.
            max_instance: Maximum instance override; omitted to preserve cloud settings.

        Returns:
            tuple[str, str, str]: (url, app_id, function_id)
        """
        # Naming check
        if "_" in name:
            raise ValueError("Function or Application name cannot contain '_'.")

        # Treat deployments as idempotent by application name.  Studio uses a
        # stable application name so subsequent `studio deploy` runs should
        # replace the existing function bundle instead of attempting to create
        # another function with the same deterministic `<name>-fn` name.
        existing_app_id = self.find_app_id_by_name(name)
        if existing_app_id:
            _, application_response = self._get_application_status(existing_app_id)
            cloud_resource = json.loads(application_response["Result"]["CloudResource"])
            function = cloud_resource.get("framework", {}).get("function", {})
            function_id = str(function.get("Id") or "")
            function_name = str(function.get("Name") or f"{name}-fn")
            if not function_id:
                raise ValueError(
                    f"Function '{function_name}' not found for existing "
                    f"application '{name}'."
                )

            logger.info(
                f"VeFaaS application {name} already exists with ID "
                f"{existing_app_id}; updating function {function_name} "
                f"with ID {function_id}."
            )
            url = self.update_application_code_bundle(
                application_id=existing_app_id,
                function_id=function_id,
                path=path,
                environment_overrides={
                    key: value
                    for key, value in veadk.config.veadk_environments.items()
                    if value is not None
                },
                disable_gateway_cors=disable_gateway_cors,
                normalize_studio_entrypoint=True,
                cpu_milli=cpu_milli,
                memory_mb=memory_mb,
                max_instance=max_instance,
            )
            logger.info(
                f"VeFaaS application {name} with ID {existing_app_id} updated on {url}."
            )
            self.merge_function_envs_and_release(
                function_id=function_id,
                extra_envs={"VEADK_A2A_PUBLIC_URL": url},
            )
            return url, existing_app_id, function_id

        # Give default names
        if not gateway_name:
            gateway_name = f"{name}-gw-{formatted_timestamp()}"

            existing_gateways = self.apig_client.list_gateways()
            for gateway_instance in existing_gateways.items:
                if (
                    gateway_instance.type == "serverless"
                    and gateway_instance.name != gateway_name
                ):
                    logger.warning(
                        f"You have at least one serverless gateway {gateway_instance.name}, but not {gateway_name}. Using {gateway_instance.name} instead."
                    )
                    gateway_name = gateway_instance.name
                    break

        if not gateway_service_name:
            gateway_service_name = f"{name}-gw-svr-{formatted_timestamp()}"
        if not gateway_upstream_name:
            gateway_upstream_name = f"{name}-gw-us-{formatted_timestamp()}"

        function_name = f"{name}-fn"
        function_id = ""
        app_id = ""

        logger.info(
            f"Start to create VeFaaS function {function_name} with path {path}. Gateway: {gateway_name}, Gateway Service: {gateway_service_name}, Gateway Upstream: {gateway_upstream_name}."
        )
        try:
            # The template validates VEADK_A2A_PUBLIC_URL at import time, but
            # the real public URL is only known after the first release.  Seed
            # a syntactically valid placeholder so the first release can boot,
            # then replace it with the real URL and release again below.
            pending_public_url = PENDING_PUBLIC_URL
            function_name, function_id = self._create_function(
                function_name,
                path,
                cpu_milli=cpu_milli,
                memory_mb=memory_mb,
                extra_envs={"VEADK_A2A_PUBLIC_URL": pending_public_url},
            )
            logger.info(
                f"VeFaaS function {function_name} with ID {function_id} created."
            )

            logger.info(f"Start to create VeFaaS application {name}.")
            app_id = self._create_application(
                name,
                function_name,
                gateway_name,
                gateway_upstream_name,
                gateway_service_name,
                enable_key_auth,
                enable_mcp_session,
            )

            logger.info(f"VeFaaS application {name} with ID {app_id} created.")
            logger.info(f"Start to release VeFaaS application {app_id}.")
            url = self._release_application(app_id)
            self.merge_function_envs_and_release(
                function_id=function_id,
                extra_envs={"VEADK_A2A_PUBLIC_URL": url},
            )
            self._set_function_min_instance(function_id, max_instance=max_instance)
            self.ensure_application_route_methods(
                app_id,
                disable_cors=disable_gateway_cors,
            )
            logger.info(f"VeFaaS application {name} with ID {app_id} released.")
        except Exception:
            if keep_failed_deploy:
                logger.warning(
                    "Keeping failed VeFaaS deployment resources for inspection. "
                    f"Application ID: {app_id or 'not created'}, "
                    f"Function ID: {function_id or 'not created'}."
                )
                raise
            if app_id:
                logger.info(
                    f"Cleaning up VeFaaS application {app_id} after failed deploy."
                )
                self.delete(app_id)
            if function_id:
                logger.info(
                    f"Cleaning up VeFaaS function {function_id} after failed deploy."
                )
                self.delete_function(function_id)
            raise

        logger.info(f"VeFaaS application {name} with ID {app_id} deployed on {url}.")

        return url, app_id, function_id

    def _create_image_function(self, function_name: str, image: str):
        """Create function using container image instead of code upload."""
        # Read environment variables from veadk configuration
        envs = []
        for key, value in veadk.config.veadk_environments.items():
            envs.append(EnvForCreateFunctionInput(key=key, value=value))
        logger.info(
            f"Fetch {len(envs)} environment variables for image function.",
        )

        # Create function with container image source configuration
        res = self.client.create_function(
            volcenginesdkvefaas.CreateFunctionRequest(
                command="bash ./run.sh",  # Custom startup command
                name=function_name,
                description="Created by VeADK (Volcengine Agent Development Kit)",
                tags=[TagForCreateFunctionInput(key="provider", value="veadk")],
                runtime="native/v1",  # Native runtime required for container images
                source_type="image",  # Set source type to container image
                source=image,  # Container image URL
                request_timeout=1800,  # Request timeout in seconds
                envs=envs,  # Environment variables from configuration
                memory_mb=4096,
                role=getenv("IAM_ROLE", None, allow_false_values=True),
                project_name=self.project_name,
            )
        )

        # Log function creation success without exposing sensitive information
        logger.debug(
            f"Function creation in {res.project_name} project with ID {res.id}"
        )

        function_id = res.id
        logger.info(
            f"Function {function_name} created with image {image} and ID {function_id}"
        )

        return function_name, function_id

    def query_user_cr_vpc_tunnel(
        self, registry_name: str, max_attempts: int = 6
    ) -> bool:
        """Query and enable CR VPC tunnel for user registry access."""
        logger.info(f"Setting up CR VPC tunnel for registry: {registry_name}")
        waiting_times = 30

        try:
            for attempt in range(max_attempts):
                # Check current status
                logger.info(
                    f"Checking tunnel status (attempt {attempt + 1}/{max_attempts})"
                )
                query_resp = ve_request(
                    request_body={"Registry": registry_name},
                    action="QueryUserCrVpcTunnel",
                    ak=self.ak,
                    sk=self.sk,
                    service="vefaas",
                    version="2021-03-03",
                    region="cn-beijing",
                    host=self._openapi_host(),
                    session_token=self.session_token,
                )

                current_status = query_resp.get("Result", {}).get("Ready", False)
                logger.info(f"Current tunnel status: {current_status}")

                # Always try to enable
                logger.info("Enable VPC tunnel")
                enable_resp = ve_request(
                    request_body={"Registry": registry_name},
                    action="EnableUserCrVpcTunnel",
                    ak=self.ak,
                    sk=self.sk,
                    service="vefaas",
                    version="2021-03-03",
                    region="cn-beijing",
                    host=self._openapi_host(),
                    session_token=self.session_token,
                )

                # Handle EnableUserCrVpcTunnel response correctly
                enable_result = enable_resp.get("Result", {})
                enable_status = enable_result.get("Status", "")
                enable_message = enable_result.get("Message", "")

                if enable_status == "success":
                    logger.info("Enable tunnel succeeded")
                elif enable_status == "failed":
                    logger.warning(f"Enable tunnel failed: {enable_message}")
                else:
                    logger.warning(f"Enable tunnel unknown status: {enable_status}")

                # Verify final status
                logger.info("Verifying tunnel status")
                verify_resp = ve_request(
                    request_body={"Registry": registry_name},
                    action="QueryUserCrVpcTunnel",
                    ak=self.ak,
                    sk=self.sk,
                    service="vefaas",
                    version="2021-03-03",
                    region="cn-beijing",
                    host=self._openapi_host(),
                    session_token=self.session_token,
                )

                final_status = verify_resp.get("Result", {}).get("Ready", False)
                logger.info(f"Final tunnel status: {final_status}")

                if final_status:
                    logger.info(
                        f"CR VPC tunnel successfully enabled for {registry_name}"
                    )
                    return True

                # If not ready and not last attempt, wait and retry
                if attempt < max_attempts - 1:
                    logger.warning(
                        f"Tunnel not ready, waiting {waiting_times}s before retry"
                    )
                    time.sleep(waiting_times)

        except Exception as e:
            raise ValueError(f"Failed to setup CR VPC tunnel: {str(e)}")

        return False

    def _create_image_function(self, function_name: str, image: str):
        """Create function using container image instead of code upload."""
        # Read environment variables from veadk configuration
        envs = []
        for key, value in veadk.config.veadk_environments.items():
            envs.append(EnvForCreateFunctionInput(key=key, value=value))
        logger.info(
            f"Fetch {len(envs)} environment variables for image function.",
        )

        # Create function with container image source configuration
        res = self.client.create_function(
            volcenginesdkvefaas.CreateFunctionRequest(
                command="bash ./run.sh",  # Custom startup command
                name=function_name,
                description="Created by VeADK (Volcengine Agent Development Kit)",
                tags=[TagForCreateFunctionInput(key="provider", value="veadk")],
                runtime="native/v1",  # Native runtime required for container images
                source_type="image",  # Set source type to container image
                source=image,  # Container image URL
                request_timeout=1800,  # Request timeout in seconds
                envs=envs,  # Environment variables from configuration
                memory_mb=4096,
                role=getenv("IAM_ROLE", None, allow_false_values=True),
                project_name=self.project_name,
            )
        )

        # Log function creation success without exposing sensitive information
        logger.debug(
            f"Function creation in {res.project_name} project with ID {res.id}"
        )

        function_id = res.id
        logger.info(
            f"Function {function_name} created with image {image} and ID {function_id}"
        )

        return function_name, function_id

    def deploy_image(
        self,
        name: str,
        image: str,
        registry_name: str,
        gateway_name: str = "",
        gateway_service_name: str = "",
        gateway_upstream_name: str = "",
        enable_key_auth: bool = False,
    ) -> tuple[str, str, str] | tuple[str, str, str, str, str]:
        """Deploy application using container image.

        Args:
            name (str): Application name.
            image (str): Container image URL.
            gateway_name (str, optional): Gateway name. Defaults to "".
            gateway_service_name (str, optional): Gateway service name. Defaults to "".
            gateway_upstream_name (str, optional): Gateway upstream name. Defaults to "".
            enable_key_auth (bool, optional): Enable APIG key auth on the created
                application and resolve the resulting gateway id and key-auth API
                key. Defaults to False to preserve the original return shape.

        Returns:
            When ``enable_key_auth`` is False (default): ``(url, app_id, function_id)``.
            When ``enable_key_auth`` is True: ``(url, app_id, function_id,
            apig_instance_id, runtime_api_key)``.
        """
        # Validate application name format
        is_ready = self.query_user_cr_vpc_tunnel(registry_name)
        if not is_ready:
            raise ValueError("CR VPC tunnel is not ready")

        if "_" in name:
            raise ValueError("Function or Application name cannot contain '_'.")

        # Generate default gateway names with timestamp if not provided
        if not gateway_name:
            gateway_name = f"{name}-gw-{formatted_timestamp()}"

            # Check for existing serverless gateways to reuse
            existing_gateways = self.apig_client.list_gateways()
            for gateway_instance in existing_gateways.items:
                if (
                    gateway_instance.type == "serverless"
                    and gateway_instance.name != gateway_name
                ):
                    logger.warning(
                        f"You have at least one serverless gateway {gateway_instance.name}, but not {gateway_name}. Using {gateway_instance.name} instead."
                    )
                    gateway_name = gateway_instance.name
                    break

        # Set default gateway service and upstream names
        if not gateway_service_name:
            gateway_service_name = f"{name}-gw-svr-{formatted_timestamp()}"
        if not gateway_upstream_name:
            gateway_upstream_name = f"{name}-gw-us-{formatted_timestamp()}"

        function_name = f"{name}-fn"

        # Log deployment start with image information
        logger.info(
            f"Start to create VeFaaS function {function_name} with image {image}. Gateway: {gateway_name}, Gateway Service: {gateway_service_name}, Gateway Upstream: {gateway_upstream_name}."
        )

        # Create function using container image method
        function_name, function_id = self._create_image_function(function_name, image)
        logger.info(f"VeFaaS function {function_name} with ID {function_id} created.")

        # Create application using existing application creation logic
        logger.info(f"Start to create VeFaaS application {name}.")
        app_id = self._create_application(
            name,
            function_name,
            gateway_name,
            gateway_upstream_name,
            gateway_service_name,
            enable_key_auth=enable_key_auth,
        )

        # Release application and get deployment URL
        logger.info(f"VeFaaS application {name} with ID {app_id} created.")
        logger.info(f"Start to release VeFaaS application {app_id}.")
        # Release application with retry
        max_attempts = 5
        attempt = 0
        while True:
            try:
                url = self._release_application(app_id)
                self.ensure_application_route_methods(app_id)
                logger.info(f"VeFaaS application {name} with ID {app_id} released.")
                break
            except Exception:
                attempt += 1
                if attempt < max_attempts:
                    wait_time = 30 * attempt
                    logger.info(
                        f"Image sync still in progress. Waiting {wait_time} seconds before retry {attempt}/{max_attempts}."
                    )
                    time.sleep(wait_time)
                else:
                    raise

        logger.info(f"VeFaaS application {name} with ID {app_id} deployed on {url}.")

        if not enable_key_auth:
            return url, app_id, function_id

        # Resolve the APIG gateway id created/reused for this application and the
        # key-auth API key so callers can wire runtime authentication.
        route = self.get_application_route(app_id=app_id)
        if not route:
            raise ValueError(
                f"Could not resolve APIG route for application {app_id}; "
                "key-auth gateway id is unavailable."
            )
        apig_instance_id = route[0]
        api_key = self._get_key_auth_api_key(apig_instance_id)
        if not api_key:
            raise ValueError(
                "Key auth was requested but no key-auth API key was found for "
                f"gateway {apig_instance_id}."
            )
        return url, app_id, function_id, apig_instance_id, api_key

    def _get_key_auth_api_key(self, gateway_id: str) -> str:
        """Return the first enabled key-auth API key for a gateway's consumers.

        Reads APIG consumers scoped to ``gateway_id`` and returns the first
        enabled ``KeyAuthCredential`` API key. Returns an empty string when no
        enabled key-auth credential exists.
        """
        from volcenginesdkapig import (
            FilterForListConsumersInput,
            ListConsumerCredentialsRequest,
            ListConsumersRequest,
        )

        apig = self.apig_client.apig_client
        consumers = apig.list_consumers(
            ListConsumersRequest(
                filter=FilterForListConsumersInput(gateway_id=gateway_id),
                page_number=1,
                page_size=100,
            )
        )
        for consumer in getattr(consumers, "items", []) or []:
            consumer_id = getattr(consumer, "id", "")
            if not consumer_id:
                continue
            creds = apig.list_consumer_credentials(
                ListConsumerCredentialsRequest(
                    consumer_id=consumer_id,
                    credential_type="key-auth",
                    page_number=1,
                    page_size=100,
                )
            )
            for item in getattr(creds, "items", []) or []:
                key_auth = getattr(item, "key_auth_credential", None)
                if key_auth is None:
                    continue
                if getattr(key_auth, "enable", True) and getattr(
                    key_auth, "api_key", ""
                ):
                    return str(key_auth.api_key)
        return ""

    def _get_application_logs(
        self,
        app_id: str,
        *,
        revision_number: int | None = None,
        limit: int = _APPLICATION_REVISION_LOG_MAX_BYTES,
        timeout: float = 5,
    ) -> list[str]:
        if revision_number is None:
            _, application = self._get_application_status(app_id)
            result = application.get("Result", {})
            revision_number = int(
                result.get("NewRevisionNumber")
                or result.get("StableRevisionNumber")
                or 1
            )
        request_limit = max(
            1,
            min(limit, _APPLICATION_REVISION_LOG_MAX_BYTES),
        )

        def request_page(offset: int | None = None) -> dict[str, Any]:
            request_body = {
                "Id": app_id,
                "Limit": request_limit,
                "RevisionNumber": revision_number,
            }
            if offset is not None:
                request_body["Offset"] = offset
            return ve_request(
                request_body=request_body,
                action="GetApplicationRevisionLog",
                ak=self.ak,
                sk=self.sk,
                service="vefaas",
                version="2021-03-03",
                region=self.region,
                host=self._openapi_host(),
                session_token=self.session_token,
                timeout=timeout,
            )

        response = request_page()

        try:
            result = response["Result"]
            logs = result["LogLines"]
            next_offset = int(result.get("NextOffset") or 0)
            if next_offset > request_limit:
                tail_response = request_page(next_offset - request_limit)
                tail_logs = tail_response["Result"]["LogLines"]
                # Offset is a byte position and can land in the middle of a line.
                return tail_logs[1:] if tail_logs else []
            return logs
        except Exception as _:
            raise ValueError(f"Get application log failed. Response: {response}")
