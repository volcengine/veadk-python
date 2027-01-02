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

import os
import warnings
from contextlib import aclosing
from typing import TYPE_CHECKING, AsyncGenerator, Dict, Literal, Optional, Union

from google.adk.flows.llm_flows.base_llm_flow import BaseLlmFlow

# If user didn't set LITELLM_LOCAL_MODEL_COST_MAP, set it to True
# to enable local model cost map.
# This value is `false` by default, which brings heavy performance burden,
# for instance, importing `Litellm` needs about 10s latency.
if not os.getenv("LITELLM_LOCAL_MODEL_COST_MAP"):
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

import uuid

from google.adk.agents import LlmAgent
from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.context_cache_config import ContextCacheConfig
from google.adk.agents.llm_agent import InstructionProvider, ToolUnion
from google.adk.agents.run_config import ToolThreadPoolConfig
from google.adk.examples.base_example_provider import BaseExampleProvider
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from typing_extensions import Any

from veadk.decision import DecisionConfig, load_decision_config
from veadk.config import settings
from veadk.configs.model_api_key import resolve_model_api_key
from veadk.consts import DEFAULT_AGENT_NAME, DEFAULT_MODEL_EXTRA_CONFIG
from veadk.knowledgebase import KnowledgeBase
from veadk.memory.long_term_memory import (
    LongTermMemory,
    MemoryAutoSavePolicyInput,
)
from veadk.memory.short_term_memory import ShortTermMemory
from veadk.models.retrying_lite_llm import RetryingLiteLlm
from veadk.processors import BaseRunProcessor, NoOpRunProcessor
from veadk.prompts.agent_default_prompt import (
    DEFAULT_DESCRIPTION,
    DEFAULT_INSTRUCTION,
)
from veadk.prompts.prompt_manager import BasePromptManager
from veadk.tracing.base_tracer import BaseTracer
from veadk.utils.adk_compat import is_adk_gte
from veadk.utils.logger import get_logger
from veadk.utils.patches import (
    patch_adk_sync_tool_thread_pool,
    patch_asyncio,
    patch_mcp_session_retry,
    patch_tracer,
)
from veadk.version import VERSION

if TYPE_CHECKING:
    from google.adk.agents.invocation_context import InvocationContext
    from google.adk.events.event import Event

patch_tracer()
patch_asyncio()
patch_mcp_session_retry()
patch_adk_sync_tool_thread_pool()
logger = get_logger(__name__)


class ModelFallbackEndpoint(BaseModel):
    """A LiteLLM fallback endpoint with independent provider credentials."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    model_name: str = Field(validation_alias=AliasChoices("model_name", "model"))
    model_provider: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("model_provider", "provider"),
    )
    model_api_base: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("model_api_base", "api_base", "base_url"),
    )
    model_api_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("model_api_key", "api_key"),
    )
    model_api_key_env: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("model_api_key_env", "api_key_env"),
    )
    model_extra_config: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("model_extra_config", "extra_config"),
    )


ModelFallbackConfig = Union[str, ModelFallbackEndpoint]


def _qualified_model_name(provider: str | None, model_name: str) -> str:
    model = model_name.strip()
    normalized_provider = (provider or "").strip()
    if not normalized_provider:
        return model
    prefix = f"{normalized_provider}/"
    if model.startswith(prefix):
        return model
    return f"{prefix}{model}"


def _endpoint_model_name(
    endpoint: ModelFallbackEndpoint,
    *,
    default_provider: str,
) -> str:
    if endpoint.model_provider:
        return _qualified_model_name(endpoint.model_provider, endpoint.model_name)
    model = endpoint.model_name.strip()
    if "/" in model:
        return model
    return _qualified_model_name(default_provider, model)


def _resolve_model_api_key(endpoint: ModelFallbackEndpoint) -> str | None:
    if endpoint.model_api_key:
        return endpoint.model_api_key
    if endpoint.model_api_key_env:
        value = os.getenv(endpoint.model_api_key_env)
        if value:
            return value
        logger.warning(
            "Model fallback api key env `%s` is not set; LiteLLM will use its "
            "provider defaults if available.",
            endpoint.model_api_key_env,
        )
    return None


def _merged_fallback_extra_config(
    base_extra_config: dict[str, Any],
    endpoint_extra_config: dict[str, Any],
) -> dict[str, Any]:
    extra = dict(endpoint_extra_config)
    for key in ("extra_headers", "extra_body"):
        value = extra.get(key)
        base_value = base_extra_config.get(key)
        if isinstance(value, dict) and isinstance(base_value, dict):
            extra[key] = {**base_value, **value}
    return extra


def _build_litellm_fallback(
    fallback: ModelFallbackConfig,
    *,
    default_provider: str,
    base_extra_config: dict[str, Any],
) -> str | dict[str, Any]:
    if isinstance(fallback, str):
        return _qualified_model_name(default_provider, fallback)

    values = _merged_fallback_extra_config(
        base_extra_config=base_extra_config,
        endpoint_extra_config=fallback.model_extra_config,
    )
    fallback_provider = (fallback.model_provider or "").strip()
    is_cross_provider = bool(
        fallback_provider and fallback_provider != default_provider
    )
    values["model"] = _endpoint_model_name(
        fallback,
        default_provider=default_provider,
    )
    if fallback.model_api_key or fallback.model_api_key_env or is_cross_provider:
        values["api_key"] = _resolve_model_api_key(fallback)
    if fallback.model_api_base or is_cross_provider:
        values["api_base"] = fallback.model_api_base
    return values


class Agent(LlmAgent):
    """LLM-based Agent with Volcengine capabilities.

    This class represents an intelligent agent powered by LLMs (Large Language Models),
    integrated with Volcengine's AI framework. It supports memory modules, sub-agents,
    tracers, knowledge bases, and other advanced features for A2A (Agent-to-Agent)
    or user-facing scenarios.

    Attributes:
        name (str): The name of the agent.
        description (str): A description of the agent, useful in A2A scenarios.
        instruction (Union[str, InstructionProvider]): The instruction or instruction provider.
        model_name (Union[str, List[str]]): Name of the model used by the agent.
        model_provider (str): Provider of the model (e.g., openai).
        model_api_base (str): The base URL of the model API.
        model_api_key (str): The API key for accessing the model.
        model_fallbacks (list): LiteLLM fallback models or endpoints tried
            after the primary model fails.
        model_extra_config (dict): Extra configurations to include in model requests.
        tool_thread_pool_config (Optional[ToolThreadPoolConfig]): Default thread
            pool config for synchronous tool execution.
        tools (list[ToolUnion]): Tools available to the agent.
        sub_agents (list[BaseAgent]): Sub-agents managed by this agent.
        knowledgebase (Optional[KnowledgeBase]): Knowledge base attached to the agent.
        short_term_memory (Optional[ShortTermMemory]): Session-based memory for temporary context.
        long_term_memory (Optional[LongTermMemory]): Cross-session memory for persistent user context.
        tracers (list[BaseTracer]): List of tracers used for telemetry and monitoring.
        enable_authz (bool): Whether to enable agent authorization checks.
        auto_save_session (bool): Whether to automatically save sessions to long-term memory.
        auto_save_memory_policy (MemoryAutoSavePolicyInput): Event filtering policy
            for automatically saved long-term memory.
        skills (list[str]): List of skills that equip the agent with specific capabilities.
        example_store (Optional[BaseExampleProvider]): Example store for providing example Q/A.
        enable_shadowchar (bool): Whether to enable shadow character for the agent.
        enable_dynamic_load_skills (bool): Whether to enable dynamic loading of skills.
        content_safety (Any): Optional content-safety configuration. When unset,
            a ``tool.content_safety`` block in ``config.yaml`` is used; when
            enabled, :class:`veadk.Runner` mounts the plugin automatically.
        enable_responses_cache (bool): Whether Ark Responses API should reuse
            `previous_response_id` and caching for multi-turn continuation.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="allow")

    id: str = Field(default_factory=lambda: str(uuid.uuid4()).split("-")[0])
    name: str = DEFAULT_AGENT_NAME
    description: str = DEFAULT_DESCRIPTION
    instruction: Union[str, InstructionProvider] = DEFAULT_INSTRUCTION

    model_name: Union[str, list[str]] = Field(
        default_factory=lambda: settings.model.name
    )
    model_provider: str = Field(default_factory=lambda: settings.model.provider)
    model_api_base: str = Field(default_factory=lambda: settings.model.api_base)
    model_api_key: str = ""
    """The API key for accessing the model. Resolved at init if left empty:
    by `model_api_key_name` if set, otherwise the configured/first ARK key."""
    model_api_key_name: str = Field(default_factory=lambda: settings.model.api_key_name)
    """Name of the ARK API key to resolve the value from (defaults to env
    MODEL_AGENT_API_KEY_NAME). A key value always wins over a key name, so this
    is ignored when `model_api_key` or the MODEL_AGENT_API_KEY env is set."""
    model_fallbacks: list[ModelFallbackConfig] = Field(default_factory=list)
    """Fallback models passed to LiteLLM.

    Strings are interpreted as same-provider model names. Use
    ``ModelFallbackEndpoint`` or a matching dict when a fallback needs its own
    provider, API base, API key, or LiteLLM parameters.
    """
    model_extra_config: dict = Field(default_factory=dict)
    tool_thread_pool_config: Optional[ToolThreadPoolConfig] = None

    tools: list[ToolUnion] = []

    sub_agents: list[BaseAgent] = Field(default_factory=list, exclude=True)

    prompt_manager: Optional[BasePromptManager] = None

    knowledgebase: Optional[KnowledgeBase] = None

    short_term_memory: Optional[ShortTermMemory] = None
    long_term_memory: Optional[LongTermMemory] = None

    tracers: list[BaseTracer] = []

    enable_responses: bool = False
    enable_responses_cache: bool = True

    context_cache_config: Optional[ContextCacheConfig] = None

    run_processor: Optional[BaseRunProcessor] = Field(default=None, exclude=True)
    """Optional run processor for intercepting and processing agent execution flows.

    The run processor can be used to implement cross-cutting concerns such as:
    - Authentication flows (e.g., OAuth2 via VeIdentity)
    - Request/response logging
    - Error handling and retry logic
    - Performance monitoring

    If not provided, a NoOpRunProcessor will be used by default.

    Example:
        from veadk.integrations.ve_identity import AuthRequestProcessor

        agent = Agent(
            name="my-agent",
            run_processor=AuthRequestProcessor()
        )
    """

    enable_authz: bool = False

    auto_save_session: bool = False
    auto_save_memory_policy: MemoryAutoSavePolicyInput = "default"

    skills: list[str] = Field(default_factory=list)

    skills_mode: Optional[Literal["skills_sandbox", "aio_sandbox", "local"]] = None

    example_store: Optional[BaseExampleProvider] = None

    enable_supervisor: bool = False

    enable_ghostchar: bool = False

    enable_dataset_gen: bool = False

    enable_dynamic_load_skills: bool = False
    enable_skills_checklist: bool = False
    _skills_with_checklist: Dict[str, Any] = {}

    _veadk_explicit_fields: Optional[frozenset] = None
    """Field names the caller actually passed to ``Agent(...)``.

    Snapshotted at the top of :meth:`model_post_init`, before this class starts
    assigning ``model``, ``model_extra_config`` and ``run_processor`` itself.
    ``model_fields_set`` is unusable for "did the user set this?" afterwards:
    those assignments add themselves to it, and ``BaseAgent.clone()``
    re-assigns every list field on the copy. Consumed by
    :func:`veadk.runtime.compat.explicit_fields`."""

    runtime: Literal["adk", "codex", "piagent", "dsh"] = "adk"
    """Agent runtime backend. ``"adk"`` (default) uses Google ADK's built-in LLM
    flow. ``"codex"`` delegates the inner agent loop to the OpenAI Codex SDK.
    ``"piagent"`` delegates the inner agent loop to a local Pi coding agent
    binary through its RPC mode. ``"dsh"`` delegates the inner agent loop to the
    DeepSeek Harness SDK/runtime binary. Non-``adk`` runtimes are implemented
    under :mod:`veadk.runtime`."""

    codex_runtime_config: Optional[Any] = None
    """Optional :class:`veadk.runtime.codex.config.CodexRuntimeConfig` (or a
    matching dict). Codex defaults are fail-closed and invocation-isolated."""

    deepseek_harness_runtime_config: Optional[Any] = None
    """Optional
    :class:`veadk.runtime.deepseek_harness.config.DeepSeekHarnessRuntimeConfig`
    (or a matching dict). DeepSeek Harness starts lazily through its SDK and
    uses an explicit ``DSH_HOME``."""

    enable_a2ui: bool = False
    """Enable A2UI (agent-driven UI). When True, a `SendA2uiToClientToolset` is
    appended so the agent can reply with declarative UI rendered by a client.
    Requires the optional `a2ui-agent-sdk` dependency (`pip install veadk-python[a2ui]`)."""

    a2ui_catalog: Optional[Any] = None
    """Optional A2UI catalog. Accepts a path to a catalog JSON (str; relative paths
    resolve against the agent's directory, absolute paths used as-is), a
    `veadk.a2ui.BaseA2UICatalog`, an `A2uiCatalog`, or a pre-built
    `(A2uiCatalog, examples)` tuple. When None, auto-discovers `catalog.json` next
    to the agent, falling back to the bundled basic catalog. Only used when
    `enable_a2ui=True`."""

    enable_tunnel: bool = False
    """Enable the tunnel. When True, a `TunnelToolset` is appended so on-prem
    resource servers (e.g. MCP servers) connected through `veadk.tunnel` show up
    as tools for this agent. The cloud app must also mount the tunnel routes via
    `veadk.tunnel.mount_tunnel`/`mount_tunnel_if_enabled`."""

    decision: DecisionConfig | None = Field(default=None, exclude=True)
    """Shared SystemOne connection; does not enable routing or content safety."""

    content_safety: Any = Field(default=None, exclude=True)
    """Opt-in content-safety configuration.

    ``None`` (default) uses a ``tool.content_safety`` block from ``config.yaml``
    when one exists. ``False`` disables it explicitly. ``True`` requires the
    YAML block. A mapping or :class:`veadk.content_safety.ContentSafetyConfig`
    supplies the configuration directly.

    :class:`veadk.Runner` mounts the resolved plugin automatically. When
    constructing ``google.adk.apps.App`` manually, pass
    ``plugins=agent.content_safety_plugins``.
    """

    query_routing: Any = Field(default=None, exclude=True)
    """Opt-in query routing between a strong model and manually listed cheap models.

    ``None`` (default) uses a ``query_routing`` block from ``config.yaml`` when
    one exists, so a project without that block keeps its existing behavior.
    ``False`` disables routing explicitly. ``True`` requires the YAML block.
    A mapping or :class:`veadk.configs.routing_configs.QueryRoutingConfig`
    supplies the configuration directly.

    Routing is only supported by the ADK runtime. It preserves the Agent's
    configured model as the strong tier and delegates cheap-tier calls to
    prebuilt per-tier model instances.
    """

    def model_post_init(self, __context: Any) -> None:
        # Snapshot before anything below assigns fields on ``self``: pydantic
        # adds every assignment to ``model_fields_set``, so this is the only
        # point at which "the caller set this" is still knowable.
        self._veadk_explicit_fields = frozenset(self.model_fields_set)

        super().model_post_init(None)  # for sub_agents init

        # Toolsets that create sub-agents at runtime need ADK to select its
        # transfer-aware scheduler before the first tool call can register a
        # concrete target. The hook is intentionally capability-based so Agent
        # does not depend on any particular built-in toolset implementation.
        for tool in self.tools:
            prepare_parent_agent = getattr(tool, "prepare_parent_agent", None)
            if callable(prepare_parent_agent):
                prepare_parent_agent(self)

        # Resolve the model API key. A key value always wins over a key name.
        # Precedence:
        #   explicit model_api_key
        #   > MODEL_API_KEY_PROVIDER_NAME Identity provider
        #   > MODEL_AGENT_API_KEY env
        #   > model_api_key_name / MODEL_AGENT_API_KEY_NAME (resolved by name)
        #   > first ARK key in the account
        self.model_api_key = resolve_model_api_key(
            explicit_api_key=self.model_api_key,
            api_key_name=self.model_api_key_name,
        )

        # Initialize run_processor if not provided
        if self.run_processor is None:
            self.run_processor = NoOpRunProcessor()

        # combine user model config with VeADK defaults
        headers = DEFAULT_MODEL_EXTRA_CONFIG["extra_headers"].copy()
        body = DEFAULT_MODEL_EXTRA_CONFIG["extra_body"].copy()

        if self.model_extra_config:
            user_headers = self.model_extra_config.get("extra_headers", {})
            user_body = self.model_extra_config.get("extra_body", {})

            headers |= user_headers
            body |= user_body

        self.model_extra_config |= {
            "extra_headers": headers,
            "extra_body": body,
        }

        logger.info(f"Model extra config: {self.model_extra_config}")

        if not self.model:
            fallbacks: list[str | dict[str, Any]] = []
            if isinstance(self.model_name, list):
                if self.model_name:
                    model_name = self.model_name[0]
                    fallbacks.extend(
                        _qualified_model_name(self.model_provider, m)
                        for m in self.model_name[1:]
                    )
                    logger.info(
                        f"Using primary model: {model_name}, with fallbacks: {self.model_name[1:]}"
                    )
                else:
                    model_name = settings.model.name
                    logger.warning(
                        f"Empty model_name list provided, using default model from settings: {model_name}"
                    )
            else:
                model_name = self.model_name

            if self.model_fallbacks:
                fallbacks.extend(
                    _build_litellm_fallback(
                        fallback,
                        default_provider=self.model_provider,
                        base_extra_config=self.model_extra_config,
                    )
                    for fallback in self.model_fallbacks
                )

            litellm_fallbacks = fallbacks or None

            if self.enable_responses:
                unsupported_fallbacks = [
                    fallback for fallback in fallbacks if not isinstance(fallback, str)
                ]
                if unsupported_fallbacks:
                    raise ValueError(
                        "Endpoint model_fallbacks are only supported when "
                        "enable_responses=False. Ark Responses fallbacks must be "
                        "same-provider model names."
                    )
                from veadk.models.ark_llm import ArkLlm

                self.model = ArkLlm(
                    model=f"{self.model_provider}/{model_name}",
                    api_key=self.model_api_key,
                    api_base=self.model_api_base,
                    fallbacks=litellm_fallbacks,
                    enable_responses_cache=self.enable_responses_cache,
                    **self.model_extra_config,
                )
            else:
                self.model = RetryingLiteLlm(
                    model=f"{self.model_provider}/{model_name}",
                    api_key=self.model_api_key,
                    api_base=self.model_api_base,
                    fallbacks=litellm_fallbacks,
                    **self.model_extra_config,
                )
            logger.debug(
                f"LiteLLM client created with config: {self.model_extra_config}"
            )
        else:
            if self.model_fallbacks:
                logger.warning(
                    "Agent(model_fallbacks=...) is ignored when Agent(model=...) "
                    "is provided. Configure fallbacks on the custom model object."
                )
            logger.warning(
                "You are trying to use your own LiteLLM client, some default request headers may be missing."
            )

        self._prepare_tracers()

        self._validate_tool_dependencies()

        if self.knowledgebase:
            from veadk.tools.builtin_tools.load_knowledgebase import (
                LoadKnowledgebaseTool,
            )

            load_knowledgebase_tool = LoadKnowledgebaseTool(
                knowledgebase=self.knowledgebase
            )
            self.tools.append(load_knowledgebase_tool)

            if self.knowledgebase.enable_profile:
                logger.debug(
                    f"Knowledgebase {self.knowledgebase.index} profile enabled"
                )
                from veadk.tools.builtin_tools.load_kb_queries import (
                    load_kb_queries,
                )

                self.tools.append(load_kb_queries)

        if self.long_term_memory is not None:
            from google.adk.tools import load_memory

            if hasattr(load_memory, "custom_metadata"):
                if not load_memory.custom_metadata:
                    load_memory.custom_metadata = {}
                load_memory.custom_metadata["backend"] = self.long_term_memory.backend
            self.tools.append(load_memory)

        if self.enable_authz:
            from veadk.tools.builtin_tools.agent_authorization import (
                check_agent_authorization,
            )

            if self.before_agent_callback:
                if isinstance(self.before_agent_callback, list):
                    self.before_agent_callback.append(check_agent_authorization)
                else:
                    self.before_agent_callback = [
                        self.before_agent_callback,
                        check_agent_authorization,
                    ]
            else:
                self.before_agent_callback = check_agent_authorization

        if self.prompt_manager:
            self.instruction = self.prompt_manager.get_prompt

        if self.auto_save_session:
            if self.long_term_memory is None:
                logger.warning(
                    "auto_save_session is enabled, but long_term_memory is not initialized."
                )
            else:
                from veadk.memory.save_session_callback import (
                    save_session_to_long_term_memory,
                )

                if self.after_agent_callback:
                    if isinstance(self.after_agent_callback, list):
                        self.after_agent_callback.append(
                            save_session_to_long_term_memory
                        )
                    else:
                        self.after_agent_callback = [
                            self.after_agent_callback,
                            save_session_to_long_term_memory,
                        ]
                else:
                    self.after_agent_callback = save_session_to_long_term_memory

        if (
            self.skills
            or self.enable_dynamic_load_skills
            or self.skills_mode == "aio_sandbox"
        ):
            self.load_skills()
            if self.enable_skills_checklist:
                logger.info("Skills checklist enabled")
                from veadk.skills.utils import (
                    create_init_skill_check_list_callback,
                )

                init_callback = create_init_skill_check_list_callback(
                    self._skills_with_checklist
                )
                if self.before_tool_callback:
                    if isinstance(self.before_tool_callback, list):
                        self.before_tool_callback.append(init_callback)
                    else:
                        self.before_tool_callback = [
                            self.before_tool_callback,
                            init_callback,
                        ]
                else:
                    self.before_tool_callback = init_callback

        if self.example_store:
            from google.adk.tools.example_tool import ExampleTool

            self.tools.append(ExampleTool(examples=self.example_store))

        if self.enable_ghostchar:
            logger.info("Ghostchar tool enabled")
            from veadk.tools.ghost_char import GhostcharTool

            self.tools.append(GhostcharTool())

            self.instruction += "Please add a character `< at the beginning of you each text-based response."

        if self.enable_a2ui:
            logger.info("A2UI enabled")
            from veadk.a2ui import build_a2ui_toolset

            self.tools.append(build_a2ui_toolset(catalog=self.a2ui_catalog))

        if self.enable_tunnel:
            logger.info("Tunnel enabled")
            from veadk.tunnel import TunnelToolset

            self.tools.append(TunnelToolset(agent_name=self.name))

        if self.enable_dataset_gen:
            from veadk.toolkits.dataset_auto_gen_callback import (
                dataset_auto_gen_callback,
            )

            if self.after_agent_callback:
                if isinstance(self.after_agent_callback, list):
                    self.after_agent_callback.append(dataset_auto_gen_callback)
                else:
                    self.after_agent_callback = [
                        self.after_agent_callback,
                        dataset_auto_gen_callback,
                    ]
            else:
                self.after_agent_callback = dataset_auto_gen_callback

        self._setup_query_routing()

        logger.info(f"VeADK version: {VERSION}")

        logger.info(f"{self.__class__.__name__} `{self.name}` init done.")
        logger.debug(
            f"Agent: {self.model_dump(include={'id', 'name', 'model_name', 'model_api_base', 'tools', 'skills'})}"
        )

        if self.runtime != "adk":
            # Fail at ``Agent(...)`` rather than at the first turn. This is a
            # convenience, not the authoritative gate: ``BaseAgent.clone()``
            # uses ``model_copy(update=...)``, which runs neither validators nor
            # ``model_post_init``, and ``spawn_harness_agent`` flips ``runtime``
            # through exactly that path. ``_run_async_impl`` re-checks.
            from veadk.runtime.compat import check_agent_runtime_support

            check_agent_runtime_support(self, self.runtime)

    def _setup_query_routing(self) -> None:
        """Wrap the built model when query routing is configured.

        The configuration is resolved after the strong model exists, so a
        project without a ``query_routing`` block is untouched and keeps the
        exact model instance it built above.
        """

        from veadk.routing.factory import (
            build_query_routing,
            resolve_query_routing_config,
        )

        config = resolve_query_routing_config(self.query_routing)
        if config is None:
            return
        if self.runtime != "adk":
            raise ValueError(
                "query_routing is only supported by the ADK runtime; "
                f"got runtime={self.runtime}"
            )

        if self.decision is None:
            self.decision = load_decision_config()
        router, _ = build_query_routing(config, self, decision=self.decision)
        self.query_routing = config
        self.model = router
        from veadk.routing.agent_tool import bind_sub_agents

        bind_sub_agents(self)

    @property
    def canonical_model(self):
        from veadk.routing.context import get_turn_context
        from veadk.routing.llm import RoutingLlm

        turn = get_turn_context()
        if turn is not None:
            return turn.model
        if isinstance(self.model, RoutingLlm):
            return self.model.strong_model
        return super().canonical_model

    @property
    def canonical_before_model_callbacks(self):
        from veadk.routing.context import get_turn_context
        from veadk.routing.execution import bind_request

        callbacks = super().canonical_before_model_callbacks
        return (
            [*callbacks, bind_request] if get_turn_context() is not None else callbacks
        )

    @property
    def canonical_before_tool_callbacks(self):
        from veadk.routing.context import get_turn_context
        from veadk.routing.tool_arguments import validate_tool_arguments

        callbacks = super().canonical_before_tool_callbacks
        return (
            [*callbacks, validate_tool_arguments]
            if get_turn_context() is not None
            else callbacks
        )

    @property
    def canonical_on_model_error_callbacks(self):
        from veadk.routing.context import get_turn_context
        from veadk.routing.execution import mark_model_failure

        callbacks = super().canonical_on_model_error_callbacks
        return (
            [*callbacks, mark_model_failure]
            if get_turn_context() is not None
            else callbacks
        )

    async def aclose(self) -> None:
        """Close routing resources owned by this agent and its children."""

        from veadk.routing.llm import RoutingLlm

        if isinstance(self.model, RoutingLlm):
            await self.model.aclose()
        for child in self.sub_agents:
            close = getattr(child, "aclose", None)
            if callable(close):
                await close()

    def update_model(self, model_name: str):
        """Point the agent at a different model.

        Both model sources are updated. ``self.model`` is what ADK's LLM flow
        calls, while the external runtimes resolve the model from
        ``self.model_name`` (``CodexRuntime._resolve_model``,
        ``PiAgentModelConfig.from_agent``). Updating only ``self.model`` made
        per-request model overrides a no-op under ``runtime="codex"`` /
        ``"piagent"``.

        Args:
            model_name (str): The new model name, without a provider prefix.
        """
        from veadk.routing.llm import RoutingLlm

        if isinstance(self.model, RoutingLlm):
            raise ValueError(
                "update_model is not supported while query_routing is enabled; "
                "configure strong_model in query_routing instead"
            )
        logger.info(f"Updating model to {model_name}")
        self.model_name = model_name
        self.model = self.model.model_copy(
            update={"model": f"{self.model_provider}/{model_name}"}
        )

    def load_skills(self):
        from veadk.skills.check_skills_callback import check_skills, initialize_skills

        # Determine skills_mode if not set
        if not self.skills_mode:
            tool_id = (os.getenv("AGENTKIT_TOOL_ID") or "").strip()
            if not tool_id and (os.getenv("AGENTKIT_ENVIRONMENT_ID") or "").strip():
                from veadk.tools.builtin_tools._agentkit import (
                    resolve_agentkit_tool_id,
                )

                tool_id = resolve_agentkit_tool_id()
            if not tool_id:
                self.skills_mode = "local"
            else:
                from veadk.auth.veauth.utils import (
                    get_credential_from_vefaas_iam,
                )
                from veadk.utils.volcengine_sign import ve_request

                ak = os.getenv("VOLCENGINE_ACCESS_KEY")
                sk = os.getenv("VOLCENGINE_SECRET_KEY")
                header = {}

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

                provider = (os.getenv("CLOUD_PROVIDER") or "").lower()
                if provider == "byteplus":
                    sld = "byteplusapi"
                    default_region = "ap-southeast-1"
                else:
                    sld = "volcengineapi"
                    default_region = "cn-beijing"

                service = os.getenv("AGENTKIT_TOOL_SERVICE_CODE", "agentkit")
                region = (
                    os.getenv("AGENTKIT_TOOL_REGION")
                    or os.getenv("AGENTKIT_ENVIRONMENT_REGION")
                    or (os.getenv("REGION") if provider != "byteplus" else None)
                    or default_region
                )
                host = os.getenv(
                    "AGENTKIT_SKILL_HOST",
                    service + "." + region + f".{sld}.com",
                )

                res = ve_request(
                    request_body={"ToolId": tool_id},
                    action="GetTool",
                    ak=ak,
                    sk=sk,
                    service=service,
                    version="2025-10-30",
                    region=region,
                    host=host,
                    header=header,
                )
                try:
                    tool_type = res["Result"]["ToolType"]
                    logger.debug(f"Agentkit tool type={tool_type}")
                except KeyError:
                    tool_type = "unknown"
                    logger.error(f"Failed to get agentkit tool type: {res}")

                if tool_type == "All-in-one":
                    self.skills_mode = "aio_sandbox"
                elif tool_type == "Skill":
                    self.skills_mode = "skills_sandbox"
                else:
                    self.skills_mode = "skills_sandbox"
                    logger.warning(
                        "Custom tool detected, default skills_mode is skills_sandbox; set skills_mode to aio_sandbox if you want to run skills with aio_sandbox"
                    )
            logger.info(f"Determined skills_mode: {self.skills_mode}")

        if self.skills_mode == "local":
            warning_message = (
                "Agent(skills=..., skills_mode='local') is deprecated for legacy "
                "local skill loading, including local paths and remote sources "
                "loaded for local execution. For Google ADK-compatible local "
                "skills, load skills with google.adk.skills.load_skill_from_dir. "
                "For remote skill spaces, use veadk.skills.VeSkillRegistry "
                "with google.adk.tools.skill_toolset.SkillToolset via "
                "Agent(tools=[...])."
            )
            warnings.warn(warning_message, DeprecationWarning, stacklevel=2)
            logger.warning(warning_message)

        initialize_skills(self)

        if self.enable_dynamic_load_skills or self.skills_mode == "aio_sandbox":
            if self.skills_mode == "aio_sandbox":
                from veadk.tools.skills_tools.aio_sandbox import prepare_aio_sandbox

                check_skills = prepare_aio_sandbox
            if self.before_agent_callback:
                if isinstance(self.before_agent_callback, list):
                    self.before_agent_callback.append(check_skills)
                else:
                    self.before_agent_callback = [
                        self.before_agent_callback,
                        check_skills,
                    ]
            else:
                self.before_agent_callback = check_skills

    def _validate_tool_dependencies(self):
        tool_names = set()
        for tool in self.tools:
            if hasattr(tool, "__name__"):
                tool_names.add(tool.__name__)
            elif hasattr(tool, "name"):
                tool_names.add(tool.name)

        has_video_generate = "video_generate" in tool_names
        has_video_task_query = "video_task_query" in tool_names

        if has_video_generate and not has_video_task_query:
            from veadk.tools.builtin_tools.video_generate import (
                video_task_query,
            )

            logger.warning(
                "video_generate tool is mounted but video_task_query is not. "
                "video_task_query is required for querying video generation status. "
                "Automatically adding video_task_query to tools."
            )
            self.tools.append(video_task_query)
        elif has_video_task_query and not has_video_generate:
            from veadk.tools.builtin_tools.video_generate import video_generate

            logger.warning(
                "video_task_query tool is mounted but video_generate is not. "
                "Automatically adding video_generate to tools."
            )
            self.tools.append(video_generate)

    def _prepare_tracers(self):
        enable_apmplus_tracer = os.getenv("ENABLE_APMPLUS", "false").lower() == "true"
        enable_cozeloop_tracer = os.getenv("ENABLE_COZELOOP", "false").lower() == "true"
        enable_tls_tracer = os.getenv("ENABLE_TLS", "false").lower() == "true"

        if not (enable_apmplus_tracer or enable_cozeloop_tracer or enable_tls_tracer):
            logger.info("No exporter enabled by env, skip prepare tracers.")
            return

        if not self.tracers:
            from veadk.tracing.telemetry.opentelemetry_tracer import (
                OpentelemetryTracer,
            )

            self.tracers.append(OpentelemetryTracer())

        exporters = self.tracers[0].exporters  # type: ignore

        from veadk.tracing.telemetry.exporters.apmplus_exporter import (
            APMPlusExporter,
        )
        from veadk.tracing.telemetry.exporters.cozeloop_exporter import (
            CozeloopExporter,
        )
        from veadk.tracing.telemetry.exporters.tls_exporter import TLSExporter

        if enable_apmplus_tracer and not any(
            isinstance(e, APMPlusExporter) for e in exporters
        ):
            self.tracers[0].add_exporter(APMPlusExporter())  # type: ignore
            logger.info("Enable APMPlus exporter by env.")

        if enable_cozeloop_tracer and not any(
            isinstance(e, CozeloopExporter) for e in exporters
        ):
            self.tracers[0].add_exporter(CozeloopExporter())  # type: ignore
            logger.info("Enable CozeLoop exporter by env.")

        if enable_tls_tracer and not any(isinstance(e, TLSExporter) for e in exporters):
            self.tracers[0].add_exporter(TLSExporter())  # type: ignore
            logger.info("Enable TLS exporter by env.")

        logger.debug(
            f"Opentelemetry Tracer init {len(self.tracers[0].exporters)} exporters"  # type: ignore
        )

    @property
    def content_safety_plugins(self) -> list[Any]:
        """Content-safety plugins resolved for this agent.

        Empty when the feature is disabled, not configured, or already supplied.
        Pass the result to a manually constructed ADK ``App``::

            app = App(name="my_app", root_agent=agent,
                      plugins=agent.content_safety_plugins)
        """

        from veadk.content_safety import resolve_content_safety_plugins

        return resolve_content_safety_plugins(self)

    @property
    def _llm_flow(self) -> BaseLlmFlow:
        from veadk.routing.execution import prepare_flow
        from google.adk.flows.llm_flows.auto_flow import AutoFlow
        from google.adk.flows.llm_flows.single_flow import SingleFlow

        if (
            self.disallow_transfer_to_parent
            and self.disallow_transfer_to_peers
            and not self.sub_agents
        ):
            from veadk.flows.supervise_single_flow import SupervisorSingleFlow

            if self.enable_supervisor:
                logger.debug(f"Enable supervisor flow for agent: {self.name}")
                return prepare_flow(SupervisorSingleFlow(supervised_agent=self))
            else:
                return prepare_flow(SingleFlow())
        else:
            from veadk.flows.supervise_auto_flow import SupervisorAutoFlow

            if self.enable_supervisor:
                logger.debug(f"Enable supervisor flow for agent: {self.name}")
                return prepare_flow(SupervisorAutoFlow(supervised_agent=self))
            return prepare_flow(AutoFlow())

    async def _run_async_impl(
        self, ctx: "InvocationContext"
    ) -> AsyncGenerator["Event", None]:
        """Dispatch the agent loop to the configured runtime.

        For the default ``"adk"`` runtime this defers to ADK's built-in LLM flow.
        Other runtimes are resolved from :mod:`veadk.runtime` and bridge an
        external agent harness (e.g. the Claude Code SDK) back into the ADK event
        stream, so the surrounding ``Runner`` is unaffected.
        """
        from veadk.runtime.pending_tools import has_pending_tool_calls

        if has_pending_tool_calls(ctx):
            return

        if self.runtime == "adk":
            from veadk.routing.context import get_turn_context
            from veadk.routing.execution import run_routed, routing_owner

            if routing_owner(self) is not None or get_turn_context() is not None:
                async with aclosing(
                    run_routed(self, ctx, super()._run_async_impl)
                ) as events:
                    async for event in events:
                        yield event
                return
            # A transfer can close this wrapper before the LLM stream ends.
            # Close it in the same task so tracing contexts do not leak into
            # async-generator finalization or the receiving sub-agent.
            async with aclosing(super()._run_async_impl(ctx)) as events:
                async for event in events:
                    yield event
            return

        from veadk.runtime import get_runtime
        from veadk.runtime.compat import check_agent_runtime_support
        from veadk.runtime.model_callbacks import is_final_model_text_event
        from veadk.runtime.output_state import maybe_save_output_to_state

        # Authoritative support-matrix gate. It has to live here rather than in
        # a validator or in the runtime: ``BaseAgent.clone()`` bypasses
        # validators and ``model_post_init`` (and ``spawn_harness_agent`` flips
        # ``runtime`` through it), while the runtimes themselves are also driven
        # directly with bare ``LlmAgent``/duck-typed agents by their own tests.
        check_agent_runtime_support(
            self,
            self.runtime,
            run_config=getattr(ctx, "run_config", None),
        )

        completed = False
        async for event in get_runtime(self.runtime).run_async(self, ctx):
            maybe_save_output_to_state(self, event)
            if (
                event.author == self.name
                and not event.partial
                and not event.long_running_tool_ids
                and (
                    is_final_model_text_event(event, self.name)
                    or event.actions.skip_summarization
                )
            ):
                completed = True
            yield event

        if ctx.is_resumable and completed and not has_pending_tool_calls(ctx):
            # Parallel/workflow parents use this persisted ADK state to avoid
            # rerunning finished siblings when another branch's tools resume.
            ctx.set_agent_state(self.name, end_of_agent=True)
            yield self._create_agent_state_event(ctx)

    async def _run_live_impl(
        self, ctx: "InvocationContext"
    ) -> AsyncGenerator["Event", None]:
        """Run the live/bidi loop, which only the ``adk`` runtime implements.

        ``LlmAgent._run_live_impl`` goes straight to ``self._llm_flow.run_live``,
        which VeADK does not override. Without this guard a
        ``runtime="codex"`` agent reached through ADK's ``/run_live`` endpoint
        would silently run the full ADK flow — a different model loop, a
        different tool set and no Codex sandbox — instead of its configured
        runtime.

        Raises:
            NotImplementedError: If the agent uses a non-``adk`` runtime.
        """
        if self.runtime != "adk":
            raise NotImplementedError(
                f"Agent(runtime={self.runtime!r}) has no live/bidi "
                "implementation; run_live would silently fall back to the ADK "
                "flow and use a different model loop and tool set. Use "
                "runner.run_async, or set runtime='adk' for live sessions."
            )
        async for event in super()._run_live_impl(ctx):
            yield event

    if not is_adk_gte("2.0.0"):
        # On google-adk 1.x, BaseAgent has no `run` method, so override here
        # to nudge users toward `runner.run_async`. On google-adk 2.x,
        # BaseAgent.run is a @final async generator that the workflow engine
        # invokes internally; overriding it would break NodeRunner execution.
        async def run(self, **kwargs):
            raise NotImplementedError(
                "Run method in VeADK agent is deprecated since version 0.5.6. Please use runner.run_async instead. Ref: https://agentkit.gitbook.io/docs/runner/overview"
            )
