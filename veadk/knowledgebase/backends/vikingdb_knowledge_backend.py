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

import asyncio
import json
import os
import re
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

import requests
from pydantic import Field
from typing_extensions import override
from volcengine.auth.SignerV4 import SignerV4
from volcengine.base.Request import Request
from volcengine.Credentials import Credentials
from volcengine.viking_knowledgebase import VikingKnowledgeBaseService as _VikingSDK

import veadk.config  # noqa E401
from veadk.auth.veauth.utils import (
    VeIAMCredential,
    get_credential_from_vefaas_iam,
)
from veadk.configs.database_configs import NormalTOSConfig, TOSConfig
from veadk.integrations.ve_tos.ve_tos import VeTOS
from veadk.knowledgebase.backends.base_backend import BaseKnowledgebaseBackend
from veadk.knowledgebase.entry import KnowledgebaseEntry, _is_score
from veadk.knowledgebase.telemetry import record_retrieval_error, viking_search
from veadk.utils.logger import get_logger
from veadk.utils.misc import formatted_timestamp, getenv

logger = get_logger(__name__)

_SEARCH_PATH = "/api/knowledge/collection/search_knowledge"


def _close_search_session(client: _VikingSDK) -> None:
    # A failed SDK constructor may have only partially initialized the client.
    # Cleanup must never mask a search or initialization exception.
    with suppress(Exception):
        client.session.close()


class VikingKnowledgeBaseService(_VikingSDK):
    """Use the SDK's initialization and instrumented methods on a fresh client."""

    def __new__(cls, *args, **kwargs):
        # SDK 1.0.228 reconfigures a process singleton on every construction.
        # A nested or concurrent search could change the host and credentials
        # before this request is signed. Keep the SDK singleton untouched.
        return object.__new__(cls)

    def __init__(self, *args, **kwargs):
        try:
            super().__init__(*args, **kwargs)
        except BaseException:
            # The SDK opens a session before its initialization ping.
            _close_search_session(self)
            raise


def _viking_cloud_provider() -> str:
    return (
        os.getenv("AGENTKIT_CLOUD_PROVIDER")
        or os.getenv("CLOUD_PROVIDER")
        or "volcengine"
    ).lower()


def _viking_access_key_from_env() -> str | None:
    if _viking_cloud_provider() == "byteplus":
        return os.getenv("BYTEPLUS_ACCESS_KEY")
    return os.getenv("VOLCENGINE_ACCESS_KEY")


def _viking_secret_key_from_env() -> str | None:
    if _viking_cloud_provider() == "byteplus":
        return os.getenv("BYTEPLUS_SECRET_KEY")
    return os.getenv("VOLCENGINE_SECRET_KEY")


def _viking_session_token_from_env() -> str:
    if _viking_cloud_provider() == "byteplus":
        return os.getenv("BYTEPLUS_SESSION_TOKEN", "")
    return os.getenv("VOLCENGINE_SESSION_TOKEN", "")


def _clean_api_key(value: str | None) -> str | None:
    value = (value or "").strip()
    if not value or value.lower() in {"none", "null"}:
        return None
    return value


def _viking_api_key_from_env() -> str | None:
    return _clean_api_key(os.getenv("DATABASE_VIKING_API_KEY"))


def _byteplus_viking_region(region: str | None) -> str:
    """Return the supported BytePlus VikingDB Knowledge Base region."""
    region = (region or "").strip()
    if not region or region in {"cn-beijing", "cn-shanghai", "cn-guangzhou"}:
        return "cn-hongkong"
    return region


def build_vikingdb_knowledgebase_request(
    path: str,
    volcengine_access_key: str,
    volcengine_secret_key: str,
    session_token: str = "",
    method: Literal["GET", "POST", "PUT", "DELETE"] = "POST",
    region: str = "",
    params=None,
    data=None,
    doseq=0,
) -> Request:
    region = region or os.getenv("REGION") or "cn-beijing"
    if params:
        for key in params:
            if (
                type(params[key]) is int
                or type(params[key]) is float
                or type(params[key]) is bool
            ):
                params[key] = str(params[key])
            elif type(params[key]) is list:
                if not doseq:
                    params[key] = ",".join(params[key])

    r = Request()
    r.set_shema("https")
    r.set_method(method)
    r.set_connection_timeout(10)
    r.set_socket_timeout(10)

    mheaders = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    r.set_headers(mheaders)

    if params:
        r.set_query(params)

    r.set_path(path)

    if data is not None:
        r.set_body(json.dumps(data))

    credentials = Credentials(
        volcengine_access_key, volcengine_secret_key, "air", region, session_token
    )
    SignerV4.sign(r, credentials)
    return r


def _read_file_to_bytes(file_path: str) -> tuple[bytes, str]:
    """Read file content to bytes, and file name"""
    with open(file_path, "rb") as f:
        file_content = f.read()
    file_name = file_path.split("/")[-1]
    return file_content, file_name


def get_files_in_directory(directory: str):
    dir_path = Path(directory)
    if not dir_path.is_dir():
        raise ValueError(f"The directory does not exist: {directory}")
    file_paths = [str(file) for file in dir_path.iterdir() if file.is_file()]
    return file_paths


class VikingDBKnowledgeBackend(BaseKnowledgebaseBackend):
    """Volcengine Viking DB knowledgebase backend.

    Volcegnine Viking DB knowledgebase provides powerful knowledgebase storage and search.

    Attributes:
        volcengine_access_key (str | None):
            Access key for Volcengine. Loaded automatically from the
            `VOLCENGINE_ACCESS_KEY` environment variable if not provided.

        volcengine_secret_key (str | None):
            Secret key for Volcengine. Loaded automatically from the
            `VOLCENGINE_SECRET_KEY` environment variable if not provided.

        session_token (str):
            Optional session token for temporary credentials. Defaults to an empty string.

        volcengine_project (str):
            VikingDB knowledgebase project name in the Volcengine console platform.
            Defaults to `"default"`.

        region (str): Region of the VikingDB knowledgebase. Defaults to `"cn-beijing"`.

        tos_config (TOSConfig | NormalTOSConfig):
            TOS configuration used for uploading files to TOS (Volcengine’s Object Storage).
            Defaults to a new instance of `TOSConfig`.

    Notes:
        Please make sure that you have created a bucket in your TOS.

    Examples:
        Init a knowledgebase based on VikingDB knowledgebase backend.

        ```python
        knowledgebase = Knowledgebase(backend="redis")
        ```

        With more configurations:

        ```python
        ...
        ```
    """

    volcengine_access_key: str | None = Field(
        default_factory=_viking_access_key_from_env
    )
    volcengine_secret_key: str | None = Field(
        default_factory=_viking_secret_key_from_env
    )
    session_token: str = Field(default_factory=_viking_session_token_from_env)
    api_key: str | None = Field(default_factory=_viking_api_key_from_env)

    volcengine_project: str = Field(
        default_factory=lambda: os.getenv("DATABASE_VIKING_PROJECT", "default")
    )
    resource_id: str = Field(
        default_factory=lambda: os.getenv("DATABASE_VIKING_RESOURCE_ID", "")
    )

    version: str = Field(
        default_factory=lambda: os.getenv("DATABASE_VIKING_VERSION", "2")
    )

    cloud_provider: str = Field(default_factory=_viking_cloud_provider)

    region: str = Field(default="")
    base_url: str = Field(default="")
    host: str = Field(default="")
    schema: str = "https"

    tos_config: TOSConfig | NormalTOSConfig = Field(default_factory=TOSConfig)

    def model_post_init(self, __context: Any) -> None:
        self.api_key = _clean_api_key(self.api_key) or _viking_api_key_from_env()
        if self.cloud_provider.lower() == "byteplus":
            self.region = _byteplus_viking_region(
                self.region or os.getenv("DATABASE_VIKING_REGION")
            )
            self.base_url = (
                self.base_url
                or f"https://api-knowledgebase.mlp.{self.region}.bytepluses.com"
            )
            self.host = (
                self.host or f"api-knowledgebase.mlp.{self.region}.bytepluses.com"
            )
            if (
                "tos_config" not in self.model_fields_set
                and not os.getenv("DATABASE_TOS_REGION")
                and not os.getenv("DATABASE_TOS_ENDPOINT")
            ):
                self.tos_config.region = self.region
                self.tos_config.endpoint = f"tos-{self.region}.bytepluses.com"
        else:
            self.region = (
                self.region
                or os.getenv("DATABASE_VIKING_REGION")
                or os.getenv("REGION")
                or "cn-beijing"
            )
            self.base_url = (
                self.base_url
                or f"https://api-knowledgebase.mlp.{self.region}.volces.com"
            )
            self.host = self.host or f"api-knowledgebase.mlp.{self.region}.volces.com"

        logger.info(f"Cloud provider: {self.cloud_provider.lower()}")
        logger.info(f"VikingDBKnowledgeBackend: region={self.region}, host={self.host}")
        logger.info(
            "VikingDBKnowledgeBackend auth: "
            + (
                "API key for knowledge search; AK/SK or IAM for management"
                if self.api_key
                else "AK/SK or IAM"
            )
        )

        self.precheck_index_naming()

        # check whether collection exist, if not, create it
        if self.api_key and not self._has_explicit_management_credentials():
            logger.info(
                "Skip VikingDB knowledgebase collection management precheck: "
                "API key is configured, but AK/SK credentials are not configured."
            )
            return
        if not self.collection_status()["existed"]:
            logger.warning(
                f"VikingDB knowledgebase collection {self.index} does not exist, please create it first..."
            )
            self.create_collection()

    def precheck_index_naming(self):
        if not (
            isinstance(self.index, str)
            and 0 < len(self.index) <= 128
            and re.fullmatch(r"^[a-zA-Z][a-zA-Z0-9_]*$", self.index)
        ):
            raise ValueError(
                "The index name does not conform to the rules: "
                "it must start with an English letter, contain only letters, numbers, and underscores, and have a length of 1-128."
            )

    def _has_explicit_management_credentials(self) -> bool:
        return bool(self.volcengine_access_key and self.volcengine_secret_key)

    def _get_tos_client(self, tos_bucket_name: str) -> VeTOS:
        ak = None
        sk = None
        sts_token = None
        if not (self.volcengine_access_key and self.volcengine_secret_key):
            ak, sk, sts_token = self._get_ak_sk_sts()

        return VeTOS(
            ak=ak or self.volcengine_access_key,
            sk=sk or self.volcengine_secret_key,
            session_token=sts_token or self.session_token,
            region=self.tos_config.region,
            bucket_name=tos_bucket_name or self.tos_config.bucket,
        )

    @override
    def add_from_directory(
        self,
        directory: str,
        tos_bucket_name: str | None = None,
        tos_bucket_path: str = "knowledgebase",
        metadata: dict | None = None,
        **kwargs,
    ) -> bool:
        """Add knowledge from a directory to the knowledgebase.

        Args:
            directory (str): The directory to add to knowledgebase.
            tos_bucket_name (str | None, optional): The bucket name of TOS. Defaults to None.
            tos_bucket_path (str, optional): The path of TOS bucket. Defaults to "knowledgebase".
            metadata (dict | None, optional): The metadata of the files. Defaults to None.
            **kwargs: Additional keyword arguments.

        Returns:
            bool: True if successful, False otherwise.
        """
        tos_bucket_name = tos_bucket_name or self.tos_config.bucket
        files = get_files_in_directory(directory=directory)
        for _file in files:
            content, file_name = _read_file_to_bytes(_file)
            tos_url = self._upload_bytes_to_tos(
                content,
                tos_bucket_name=tos_bucket_name,
                object_key=f"{tos_bucket_path}/{file_name}",
                metadata=metadata,
            )
            self._add_doc(tos_url=tos_url)
        return True

    @override
    def add_from_files(
        self,
        files: list[str],
        tos_bucket_name: str | None = None,
        tos_bucket_path: str = "knowledgebase",
        metadata: dict | None = None,
        **kwargs,
    ) -> bool:
        """Add knowledge from a directory to the knowledgebase.

        Args:
            files (list[str]): The files to add to knowledgebase.
            tos_bucket_name (str | None, optional): The bucket name of TOS. Defaults to None.
            tos_bucket_path (str, optional): The path of TOS bucket. Defaults to "knowledgebase".
            metadata (dict | None, optional): The metadata of the files. Defaults to None.
            **kwargs: Additional keyword arguments.

        Returns:
            bool: True if successful, False otherwise.
        """
        tos_bucket_name = tos_bucket_name or self.tos_config.bucket
        for _file in files:
            content, file_name = _read_file_to_bytes(_file)
            tos_url = self._upload_bytes_to_tos(
                content,
                tos_bucket_name=tos_bucket_name,
                object_key=f"{tos_bucket_path}/{file_name}",
                metadata=metadata,
            )
            self._add_doc(tos_url=tos_url)
        return True

    @override
    def add_from_text(
        self,
        text: str | list[str],
        tos_bucket_name: str | None = None,
        tos_bucket_path: str = "knowledgebase",
        metadata: dict | None = None,
        **kwargs,
    ) -> bool:
        """Add knowledge from text to the knowledgebase.

        Args:
            text (str | list[str]): The text to add to knowledgebase.
            tos_bucket_name (str | None, optional): The bucket name of TOS. Defaults to None.
            tos_bucket_path (str, optional): The path of TOS bucket. Defaults to "knowledgebase".

        Returns:
            bool: True if successful, False otherwise.
        """
        tos_bucket_name = tos_bucket_name or self.tos_config.bucket
        if isinstance(text, list):
            object_keys = kwargs.get(
                "tos_object_keys",
                [
                    f"{tos_bucket_path}/{formatted_timestamp()}-{i}.txt"
                    for i, _ in enumerate(text)
                ],
            )
            for _text, _object_key in zip(text, object_keys):
                _content = _text.encode("utf-8")
                tos_url = self._upload_bytes_to_tos(
                    _content, tos_bucket_name, _object_key, metadata=metadata
                )
                self._add_doc(tos_url=tos_url)
            return True
        elif isinstance(text, str):
            content = text.encode("utf-8")
            object_key = kwargs.get(
                "object_key", f"veadk/knowledgebase/{formatted_timestamp()}.txt"
            )
            tos_url = self._upload_bytes_to_tos(
                content, tos_bucket_name, object_key, metadata=metadata
            )
            self._add_doc(tos_url=tos_url)
        else:
            raise ValueError("text must be str or list[str]")
        return True

    def add_from_bytes(
        self,
        content: bytes,
        file_name: str,
        tos_bucket_name: str | None = None,
        tos_bucket_path: str = "knowledgebase",
        metadata: dict | None = None,
        **kwargs,
    ) -> bool:
        """Add knowledge from bytes to the knowledgebase.

        Args:
            content (bytes): The content to add to knowledgebase.
            file_name (str): The file name of the content.
            tos_bucket_name (str | None, optional): The bucket name of TOS. Defaults to None.
            tos_bucket_path (str, optional): The path of TOS bucket. Defaults to "knowledgebase".
            metadata (dict | None, optional): The metadata of the files. Defaults to None.
            **kwargs: Additional keyword arguments.

        Returns:
            bool: True if successful, False otherwise.
        """
        tos_bucket_name = tos_bucket_name or self.tos_config.bucket
        tos_url = self._upload_bytes_to_tos(
            content,
            tos_bucket_name=tos_bucket_name,
            object_key=f"{tos_bucket_path}/{file_name}",
            metadata=metadata,
        )
        response = self._add_doc(tos_url=tos_url)
        if response["code"] == 0:
            return True
        return False

    @override
    def search(
        self,
        query: str,
        top_k: int = 5,
        metadata: dict | None = None,
        rerank: bool = True,
    ) -> list:
        return self._search_knowledge(
            query=query, top_k=top_k, metadata=metadata, rerank=rerank
        )

    def delete_collection(self) -> bool:
        DELETE_COLLECTION_PATH = "/api/knowledge/collection/delete"

        response = self._do_request(
            body=self._with_resource_id(
                {
                    "name": self.index,
                    "project": self.volcengine_project,
                }
            ),
            path=DELETE_COLLECTION_PATH,
            method="POST",
        )

        if response.get("code") != 0:
            logger.error(f"Error during collection deletion: {response}")
            return False
        return True

    def delete_doc_by_id(self, id: str) -> bool:
        DELETE_DOC_PATH = "/api/knowledge/doc/delete"
        response = self._do_request(
            body=self._with_resource_id(
                {
                    "collection_name": self.index,
                    "project": self.volcengine_project,
                    "doc_id": id,
                }
            ),
            path=DELETE_DOC_PATH,
            method="POST",
        )

        if response.get("code") != 0:
            return False
        return True

    def list_docs(self, offset: int = 0, limit: int = -1):
        """List documents in collection.

        Args:
            offset (int): The offset of the first document to return.
            limit (int): The maximum number of documents to return. -1 means return all documents but max is 100.
        """
        LIST_DOCS_PATH = "/api/knowledge/doc/list"
        response = self._do_request(
            body=self._with_resource_id(
                {
                    "collection_name": self.index,
                    "project": self.volcengine_project,
                    "offset": offset,
                    "limit": limit,
                }
            ),
            path=LIST_DOCS_PATH,
            method="POST",
        )
        if response.get("code") != 0:
            raise ValueError(f"Error during list documents: {response.get('code')}")
        if not response["data"].get("doc_list", []):
            return []
        return response["data"]["doc_list"]

    def list_chunks(self, offset: int = 0, limit: int = -1):
        """List chunks in collection.

        Args:
            offset (int): The offset of the first chunk to return.
            limit (int): The maximum number of chunks to return. -1 means return all chunks but max is 100.
        """
        LIST_CHUNKS_PATH = "/api/knowledge/point/list"
        response = self._do_request(
            body=self._with_resource_id(
                {
                    "collection_name": self.index,
                    "project": self.volcengine_project,
                    "offset": offset,
                    "limit": limit,
                }
            ),
            path=LIST_CHUNKS_PATH,
            method="POST",
        )

        if response.get("code") != 0:
            raise ValueError(f"Error during list chunks: {response}")

        if not response["data"].get("point_list", []):
            return []
        data = [
            {
                "id": res["point_id"],
                "content": res["content"],
                "metadata": res["doc_info"],
            }
            for res in response["data"]["point_list"]
        ]
        return data

    def collection_status(self):
        COLLECTION_INFO_PATH = "/api/knowledge/collection/info"
        response = self._do_request(
            body=self._with_resource_id(
                {
                    "name": self.index,
                    "project": self.volcengine_project,
                }
            ),
            path=COLLECTION_INFO_PATH,
            method="POST",
        )
        if response["code"] == 0:
            status = response["data"]["pipeline_list"][0]["index_list"][0]["status"]
            return {
                "existed": True,
                "status": status,
            }
        elif response["code"] == 1000005:
            return {
                "existed": False,
                "status": None,
            }
        else:
            raise ValueError(f"Error during collection status: {response}")

    def create_collection(self) -> None:
        CREATE_COLLECTION_PATH = "/api/knowledge/collection/create"
        if self.version not in ["2", "4"]:
            raise ValueError(
                f"The version number must be 2 or 4. The current value: {self.version}. For details, please refer to: `https://www.volcengine.com/docs/84313/1254593?lang=zh`"
            )
        response = self._do_request(
            body={
                "name": self.index,
                "project": self.volcengine_project,
                "description": "Created by Volcengine Agent Development Kit (VeADK).",
                "version": int(self.version),
            },
            path=CREATE_COLLECTION_PATH,
            method="POST",
        )
        logger.debug(
            f"Create collection {self.index} using project {self.volcengine_project} response: {response}"
        )

        if response.get("code") != 0:
            raise ValueError(
                f"Error during collection creation: {response.get('code')}"
            )

    def _upload_bytes_to_tos(
        self,
        content: bytes,
        tos_bucket_name: str,
        object_key: str,
        metadata: dict | None = None,
    ) -> str:
        # Here, we set the metadata via the TOS object, ref: https://www.volcengine.com/docs/84313/1254624
        self._tos_client = self._get_tos_client(tos_bucket_name)

        self._tos_client.bucket_name = tos_bucket_name
        coro = self._tos_client.upload(
            object_key=object_key,
            bucket_name=tos_bucket_name,
            data=content,
            metadata=metadata,
        )
        try:
            loop = asyncio.get_running_loop()
            loop.run_until_complete(
                coro
            ) if not loop.is_running() else asyncio.ensure_future(coro)
        except RuntimeError:
            asyncio.run(coro)
        return f"{self._tos_client.bucket_name}/{object_key}"

    def _add_doc(self, tos_url: str) -> Any:
        ADD_DOC_PATH = "/api/knowledge/doc/add"

        response = self._do_request(
            body=self._with_resource_id(
                {
                    "collection_name": self.index,
                    "project": self.volcengine_project,
                    "add_type": "tos",
                    "tos_path": tos_url,
                }
            ),
            path=ADD_DOC_PATH,
            method="POST",
        )
        return response

    def _search_knowledge(
        self,
        query: str,
        top_k: int = 5,
        metadata: dict | None = None,
        rerank: bool = True,
        chunk_diffusion_count: int | None = 0,
    ) -> list[KnowledgebaseEntry]:
        query_param = (
            {
                "doc_filter": {
                    "op": "and",
                    "conds": [
                        {"op": "must", "field": str(k), "conds": [str(v)]}
                        for k, v in metadata.items()
                    ],
                }
            }
            if metadata
            else None
        )

        post_precessing = {
            "rerank_swich": rerank,
            "chunk_diffusion_count": chunk_diffusion_count,
        }

        if self.api_key:
            logger.info(
                "Search VikingDB knowledgebase using API key auth: "
                f"collection={self.index}, project={self.volcengine_project}"
            )
            body = {
                "name": self.index,
                "project": self.volcengine_project,
                "query": query,
                "limit": top_k,
                "dense_weight": 0.5,
                "post_processing": post_precessing,
            }
            if query_param is not None:
                body["query_param"] = query_param
            body = self._with_resource_id(body)
            with viking_search(self.index, query, top_k, sdk=False) as observation:
                response = self._do_request(
                    body=body,
                    path=_SEARCH_PATH,
                    method="POST",
                    auth_mode="api_key",
                )
                observation.match_outcome(response)
                if response.get("code") not in (0, None):
                    observation.error_type = (
                        observation.error_type or "VikingBusinessError"
                    )
                    raise ValueError(f"Error during knowledge search: {response}")
                response = response.get("data", response)
                observation.response = response
        else:
            ak, sk, sts_token = self._get_ak_sk_sts()
            logger.info(
                "Search VikingDB knowledgebase using AK/SK or IAM auth: "
                f"collection={self.index}, project={self.volcengine_project}"
            )

            client = VikingKnowledgeBaseService(
                host=self.host,
                ak=ak,
                sk=sk,
                sts_token=sts_token,
                scheme=self.schema,
            )

            try:
                with viking_search(self.index, query, top_k, sdk=True) as observation:
                    # On HTTP 200, volcengine 1.0.228 reads data without checking
                    # or returning the top-level code. A nonzero code with data={}
                    # would look like zero matches. Rely on SDK exceptions here
                    # because an empty result_list alone cannot establish failure.
                    response = client.search_knowledge(
                        collection_name=self.index,
                        project=self.volcengine_project,
                        query=query,
                        limit=top_k,
                        query_param=query_param,
                        post_processing=post_precessing,
                        resource_id=self.resource_id or None,
                    )
                    observation.response = response
            finally:
                _close_search_session(client)

        logger.debug(
            f"Search knowledge {self.index} using project {self.volcengine_project} original response: {response}"
        )

        try:
            entries = self._parse_search_entries(response)
        except Exception as exc:
            if observation.error_type:
                record_retrieval_error(exc, observation.error_type)
            raise
        if observation.error_type:
            record_retrieval_error(entries, observation.error_type)
        return entries

    def _parse_search_entries(self, response: dict) -> list[KnowledgebaseEntry]:
        entries = []
        if not response.get("result_list", []):
            logger.warning(
                f"Search knowledge {self.index} using project {self.volcengine_project} got empty response."
            )
        else:
            logger.debug(
                f"Search knowledge {self.index} using project {self.volcengine_project} got {len(response.get('result_list', []))} results."
            )
            for result in response.get("result_list", []):
                doc_meta_raw_str = result.get("doc_info", {}).get("doc_meta")
                doc_meta_list = json.loads(doc_meta_raw_str) if doc_meta_raw_str else []
                metadata = {}
                for meta in doc_meta_list:
                    metadata[meta["field_name"]] = meta["field_value"]

                point_id = result.get("point_id")
                if isinstance(point_id, str) and point_id.strip():
                    # An invalid supplemental ID must not break model_dump_json().
                    try:
                        point_id.encode("utf-8")
                    except UnicodeEncodeError:
                        pass
                    else:
                        metadata.setdefault("id", point_id)
                score = result.get("score")
                if _is_score(score):
                    metadata.setdefault("score", score)

                entries.append(
                    KnowledgebaseEntry(
                        content=result.get("content", ""), metadata=metadata
                    )
                )

        return entries

    def _set_service_info(self) -> VeIAMCredential:
        env_host = getenv(
            "DATABASE_VIKING_BASE_URL",
            default_value=None,
            allow_false_values=True,
        )
        if env_host:
            if env_host.startswith("http://") or env_host.startswith("https://"):
                self.base_url = env_host
                split_url = env_host.split("://")
                self.host = split_url[-1]
                self.schema = split_url[0]
            else:
                raise ValueError(
                    "DATABASE_VIKING_BASE_URL must start with http:// or https://"
                )

        cred = get_credential_from_vefaas_iam()
        return cred

    def _get_ak_sk_sts(self) -> tuple[str, str, str]:
        if self.volcengine_access_key and self.volcengine_secret_key:
            return (
                self.volcengine_access_key,
                self.volcengine_secret_key,
                self.session_token,
            )
        cred = self._set_service_info()
        return cred.access_key_id, cred.secret_access_key, cred.session_token

    def _do_request(
        self,
        body: dict,
        path: str,
        method: Literal["GET", "POST", "PUT", "DELETE"] = "POST",
        auth_mode: Literal["ak_sk", "api_key"] = "ak_sk",
    ) -> dict:
        full_path = f"{self.base_url}{path}"

        if auth_mode == "api_key":
            if not self.api_key:
                raise ValueError("VikingDB API key is required for API key auth mode.")
            logger.debug(
                "VikingDB knowledgebase request uses API key auth: path=%s", path
            )
            response = requests.request(
                method=method,
                url=full_path,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                data=json.dumps(body),
            )
        else:
            ak, sk, sts_token = self._get_ak_sk_sts()
            logger.debug(
                "VikingDB knowledgebase request uses AK/SK or IAM auth: path=%s",
                path,
            )
            request = build_vikingdb_knowledgebase_request(
                path=path,
                volcengine_access_key=ak,
                volcengine_secret_key=sk,
                session_token=sts_token,
                method=method,
                data=body,
                region=self.region,
            )
            response = requests.request(
                method=method,
                url=full_path,
                headers=request.headers,
                data=request.body,
            )
        if response.ok:
            return response.json()

        # An override can retry or return cached data. Only propagate this
        # status if it hands back the failed response or its parsing exception.
        try:
            payload = response.json()
        except Exception as exc:
            if path == _SEARCH_PATH:
                record_retrieval_error(exc, str(response.status_code))
            raise
        if path == _SEARCH_PATH:
            record_retrieval_error(payload, str(response.status_code))
        logger.error(f"VikingDBKnowledgeBackend error during request: {payload}")
        return payload

    def _with_resource_id(self, body: dict) -> dict:
        if self.resource_id:
            return {**body, "resource_id": self.resource_id}
        return body
