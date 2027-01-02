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

from contextvars import ContextVar, Token
import functools
import os
import time
from types import MethodType
from typing import Union

from google import genai
from google.adk.agents import RunConfig
from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.runners import Runner as ADKRunner
from google.genai import types
from google.genai.types import Blob

from veadk.agent import Agent
from veadk.agents.loop_agent import LoopAgent
from veadk.agents.parallel_agent import ParallelAgent
from veadk.agents.sequential_agent import SequentialAgent
from veadk.config import getenv
from veadk.evaluation import EvalSetRecorder
from veadk.memory.short_term_memory import ShortTermMemory
from veadk.processors.base_run_processor import BaseRunProcessor
from veadk.types import MediaMessage
from veadk.tracing.telemetry.timing import timed_runner
from veadk.utils.adk_compat import (
    get_event_function_calls,
    get_event_function_responses,
)
from veadk.utils.logger import (
    get_logger,
    safe_info,
)
from veadk.utils.misc import formatted_timestamp, read_file_to_bytes

logger = get_logger(__name__)


_upload_inline_data_to_tos_overrides: ContextVar[frozenset[int]] = ContextVar(
    "veadk_upload_inline_data_to_tos_overrides",
    default=frozenset(),
)


def _should_upload_inline_data_to_tos(runner: object) -> bool:
    return bool(
        getattr(runner, "upload_inline_data_to_tos", False)
        or id(runner) in _upload_inline_data_to_tos_overrides.get()
    )


def _elapsed_ms(start: float) -> float:
    return round((time.monotonic() - start) * 1000.0, 3)


RunnerMessage = Union[
    str,  # single turn text-based prompt
    list[str],  # multiple turn text-based prompt
    MediaMessage,  # single turn prompt with media
    list[MediaMessage],  # multiple turn prompt with media
    list[MediaMessage | str],  # multiple turn prompt with media and text-based prompt
]


async def pre_run_process(self, process_func, new_message, user_id, session_id):
    """Pre-run hook invoked before agent execution.

    Iterates over all ``parts`` of ``new_message`` and, when a ``part`` contains
    ``inline_data`` and uploading is enabled, calls ``process_func`` to process
    the data (for example, upload to TOS and rewrite with an accessible URL).
    Typically used together with the ``intercept_new_message`` decorator.

    Args:
        self: Runner instance.
        process_func: An async processing function with a signature like
            ``(part, app_name, user_id, session_id)`` used to handle
            ``inline_data`` in the message (e.g., upload to TOS).
        new_message (google.genai.types.Content): Incoming user message.
        user_id (str): User identifier.
        session_id (str): Session identifier.

    Returns:
        None

    Raises:
        Exception: Propagated if ``process_func`` raises and does not handle it.
    """
    if new_message.parts:
        should_upload = _should_upload_inline_data_to_tos(self)
        for part in new_message.parts:
            if part.inline_data and should_upload:
                await process_func(
                    part,
                    self.app_name,
                    user_id,
                    session_id,
                )


def post_run_process(self):
    """Post-run hook executed after agent run.

    This is currently a no-op placeholder and can be extended to perform
    cleanup or finalize logic after a run.

    Args:
        self: Runner instance.

    Returns:
        None

    Raises:
        None
    """
    return


def intercept_new_message(process_func):
    """Create a decorator to insert pre/post hooks around ``run_async`` calls.

    Internally it invokes :func:`pre_run_process` to preprocess the incoming
    message (e.g., upload image/video inline data to TOS), then iterates the
    underlying event stream and finally calls :func:`post_run_process`.

    Args:
        process_func: Async function used to process ``inline_data`` (typically
            ``_upload_image_to_tos``).

    Returns:
        Callable: A decorator that can wrap ``run_async``.

    Raises:
        Exception: May propagate exceptions raised by the wrapped function or
            the pre-processing step.
    """

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(
            self,
            *,
            user_id: str,
            session_id: str,
            new_message: types.Content,
            **kwargs,
        ):
            await pre_run_process(self, process_func, new_message, user_id, session_id)

            # ADK only aggregates the answer into one event, while thinking is
            # emitted as many small non-partial parts; accumulate them and log
            # the complete thinking once, instead of token by token.
            thinking_parts: list[str] = []

            def flush_thinking(metadata: str) -> None:
                if thinking_parts:
                    logger.debug(
                        f"Thinking output: {''.join(thinking_parts)} {metadata}"
                    )
                    thinking_parts.clear()

            event_metadata = ""
            async for event in func(
                user_id=user_id,
                session_id=session_id,
                new_message=new_message,
                **kwargs,
            ):
                if event is None:
                    logger.error(f"Event is None with new_message: {new_message}")
                    continue

                yield event

                # skip streaming partial chunks; they are logged once aggregated
                if event.partial:
                    continue

                event_metadata = f"| agent_name: {event.author} , user_id: {user_id} , session_id: {session_id} , invocation_id: {event.invocation_id}"
                function_calls = get_event_function_calls(event)
                function_responses = get_event_function_responses(event)
                if function_calls:
                    flush_thinking(event_metadata)
                    for function_call in function_calls:
                        logger.debug(f"Function call: {function_call} {event_metadata}")
                elif function_responses:
                    flush_thinking(event_metadata)
                    for function_response in function_responses:
                        logger.debug(
                            f"Function response: {function_response} {event_metadata}",
                        )
                elif event.content is not None and event.content.parts:
                    for part in event.content.parts:
                        if part.text and len(part.text.strip()) > 0:
                            if part.thought:
                                thinking_parts.append(part.text)
                            else:
                                flush_thinking(event_metadata)
                                logger.debug(
                                    f"Event output: {part.text} {event_metadata}",
                                )

            # flush trailing thinking for a pure-reasoning turn with no answer
            flush_thinking(event_metadata)

            post_run_process(self)

        return timed_runner(wrapper)

    return decorator


def _convert_messages(
    messages: RunnerMessage,
    app_name: str,
    user_id: str,
    session_id: str,
) -> list:
    """Convert a VeADK ``RunnerMessage`` into a list of Google ADK messages.

    Supported inputs:
    - ``str``: Single-turn text prompt.
    - :class:`veadk.types.MediaMessage`: Single-turn multimodal prompt (text + image/video).
    - ``list``: A list of the above types (multi-turn with mixed text and multimodal).

    For multimodal inputs, this reads the local media file bytes and detects
    the MIME type via ``filetype``; only ``image/*`` and ``video/*`` are supported.

    Args:
        messages (RunnerMessage): Input message or list of messages to convert.
        app_name (str): App name (not directly used; kept for consistency with upload path).
        user_id (str): User ID (not directly used; kept for consistency with upload path).
        session_id (str): Session ID (not directly used; kept for consistency with upload path).

    Returns:
        list[google.genai.types.Content]: Converted ADK messages.

    Raises:
        ValueError: If the message type is unknown or media type is unrecognized.
        AssertionError: If the media MIME type is not supported (only image/* and video/*).

    Note:
        This function only performs structural conversion. To upload inline media
        to an object store and rewrite URLs, use it together with
        ``intercept_new_message`` and ``_upload_image_to_tos``.
    """
    if isinstance(messages, str):
        _messages = [types.Content(role="user", parts=[types.Part(text=messages)])]
    elif isinstance(messages, MediaMessage):
        import filetype

        file_data = read_file_to_bytes(messages.media)

        kind = filetype.guess(file_data)
        if kind is None:
            raise ValueError("Unsupported or unknown file type.")

        mime_type = kind.mime

        assert mime_type.startswith(("image/", "video/")), (
            f"Unsupported media type: {mime_type}"
        )

        _messages = [
            types.Content(
                role="user",
                parts=[
                    types.Part(text=messages.text),
                    types.Part(
                        inline_data=Blob(
                            display_name=messages.media,
                            data=file_data,
                            mime_type=mime_type,
                        )
                    ),
                ],
            )
        ]
    elif isinstance(messages, list):
        converted_messages = []
        for message in messages:
            converted_messages.extend(
                _convert_messages(message, app_name, user_id, session_id)
            )
        _messages = converted_messages
    else:
        raise ValueError(f"Unknown message type: {type(messages)}")

    return _messages


async def _upload_image_to_tos(
    part: genai.types.Part, app_name: str, user_id: str, session_id: str
) -> None:
    """Upload inline media data in a message part to TOS and rewrite its URL.

    When ``part.inline_data`` has both ``display_name`` (original filename) and
    ``data`` (bytes), it generates an object storage path based on
    ``app_name``, ``user_id`` and ``session_id``. After upload, it replaces
    ``display_name`` with a signed URL.

    Args:
        part (google.genai.types.Part): Message part containing ``inline_data``.
        app_name (str): App name.
        user_id (str): User ID.
        session_id (str): Session ID.

    Returns:
        None

    Raises:
        None: All exceptions are caught and logged; nothing is propagated.
    """
    try:
        if part.inline_data and part.inline_data.display_name and part.inline_data.data:
            from veadk.integrations.ve_tos.ve_tos import VeTOS

            filename = os.path.basename(part.inline_data.display_name)
            object_key = f"{app_name}/{user_id}-{session_id}-{filename}"
            ve_tos = VeTOS()
            uploaded = await ve_tos.async_upload_bytes(
                object_key=object_key,
                data=part.inline_data.data,
            )
            if not uploaded:
                logger.error(
                    "TOS upload did not succeed; continuing without a traced "
                    f"attachment URL | bucket={ve_tos.bucket_name}, "
                    f"object_key={object_key}",
                )
                return
            tos_url = ve_tos.build_tos_signed_url(object_key=object_key)
            part.inline_data.display_name = tos_url
    except Exception as e:
        logger.exception(
            "Upload inline data to TOS failed"
            f" | app_name={app_name}, user_id={user_id}, session_id={session_id}, error={e}",
        )


def _descendants(agent: object) -> list[object]:
    """All sub-agents below ``agent``, depth first."""
    found: list[object] = []
    for child in getattr(agent, "sub_agents", None) or []:
        found.append(child)
        found.extend(_descendants(child))
    return found


class Runner(ADKRunner):
    """VeADK Runner that augments ADK with session, memory, tracing, and media upload.

    This class builds on Google ADK's ``Runner`` and adds:
    - Integration with short-term memory (ShortTermMemory) for auto session management.
    - Optional long-term memory integration and session persistence.
    - New message interception and media upload to TOS.
    - Tracing dump and Trace ID logging.
    - A simplified ``run`` entry that supports multi-turn text/multimodal inputs.

    Attributes:
        user_id (str): Default user ID.
        long_term_memory: Long-term memory service instance, or ``None`` if not set.
        short_term_memory (veadk.memory.short_term_memory.ShortTermMemory | None):
            Short-term memory instance used to auto-create/manage sessions.
        upload_inline_data_to_tos (bool): Whether to upload inline media to TOS while running.
        session_service: Session service instance (may come from short-term memory).
        memory_service: Memory service instance (may come from agent's long-term memory).
        app_name (str): Application name used in session management and object pathing.

    Note:
        This class wraps the parent ``run_async`` at initialization to insert media
        upload and post-run handling. If you override the underlying ``run_async``,
        ensure it remains compatible with this interception logic.
    """

    def __init__(
        self,
        agent: BaseAgent | Agent | None = None,
        short_term_memory: ShortTermMemory | None = None,
        app_name: str | None = None,
        user_id: str = "veadk_default_user",
        upload_inline_data_to_tos: bool = False,
        run_processor: "BaseRunProcessor | None" = None,
        *args,
        **kwargs,
    ) -> None:
        """Initialize a Runner instance.

        Selects the session service based on provided short-term memory or an
        external ``session_service``. If long-term memory or an external
        ``memory_service`` is provided, the passed service is preferred. After
        construction, it injects a message interception layer into the parent's
        ``run_async`` to support inline media upload and post-run handling.

        Args:
            agent (google.adk.agents.base_agent.BaseAgent | veadk.agent.Agent):
                The agent instance used to run interactions.
            short_term_memory (ShortTermMemory | None): Optional short-term memory; if
                not provided and no external `session_service` is supplied, an in-memory
                session service will be created.
            app_name (str): Application name. Defaults to `veadk_default_app`.
            user_id (str): Default user ID. Defaults to `veadk_default_user`.
            upload_inline_data_to_tos (bool): Whether to enable inline media upload. Defaults to `False`.
            run_processor (BaseRunProcessor | None): Optional run processor for intercepting agent execution.
                If not provided, will try to get from agent. If agent doesn't have one, uses NoOpRunProcessor.
            *args: Positional args passed through to `ADKRunner`.
            **kwargs: Keyword args passed through to `ADKRunner`; may include
                ``session_service`` and ``memory_service`` to override defaults.

        Returns:
            None

        Raises:
            None
        """

        self.user_id = user_id
        self.long_term_memory = None
        self.upload_inline_data_to_tos = upload_inline_data_to_tos
        credential_service = kwargs.pop("credential_service", None)
        session_service = kwargs.pop("session_service", None)
        memory_service = kwargs.pop("memory_service", None)
        if not short_term_memory:
            memory_agent = (
                agent
                if agent is not None
                else getattr(kwargs.get("app"), "root_agent", None)
            )
            short_term_memory = getattr(memory_agent, "short_term_memory", None)
        self.short_term_memory = short_term_memory

        # Handle run_processor: priority is runner arg > agent.run_processor > NoOpRunProcessor
        if run_processor is not None:
            self.run_processor = run_processor
        elif hasattr(agent, "run_processor") and agent.run_processor is not None:  # type: ignore
            self.run_processor = agent.run_processor  # type: ignore
        else:
            from veadk.processors import NoOpRunProcessor

            self.run_processor = NoOpRunProcessor()

        if session_service:
            if short_term_memory:
                logger.warning(
                    "Short term memory is enabled, but session service is also provided. We will use session service from runner argument.",
                )

        if not session_service:
            if short_term_memory:
                session_service = short_term_memory.session_service
                logger.debug(
                    f"Use session service {session_service} from short term memory.",
                )
            else:
                logger.warning(
                    "No short term memory or session service provided, use an in-memory one instead.",
                )
                short_term_memory = ShortTermMemory()
                self.short_term_memory = short_term_memory
                session_service = short_term_memory.session_service

        if memory_service:
            if hasattr(agent, "long_term_memory") and agent.long_term_memory:  # type: ignore
                self.long_term_memory = agent.long_term_memory  # type: ignore
                logger.warning(
                    "Long term memory in agent is enabled, but memory service is also provided. We will use memory service from runner argument.",
                )

        if not memory_service:
            if hasattr(agent, "long_term_memory") and agent.long_term_memory:  # type: ignore
                self.long_term_memory = agent.long_term_memory  # type: ignore
                memory_service = agent.long_term_memory  # type: ignore
            else:
                logger.info("No long term memory provided.")

        # Content safety stays opt-in: it is mounted only when the agent or
        # config.yaml configures it. ADK rejects `plugins` together with `app`,
        # so an existing App is extended in place instead.
        from veadk.content_safety import resolve_content_safety_plugins

        app_arg = kwargs.get("app")
        if app_arg is not None:
            existing_plugins = list(getattr(app_arg, "plugins", None) or [])
            resolved_plugins = resolve_content_safety_plugins(
                agent if agent is not None else getattr(app_arg, "root_agent", None),
                existing_plugins,
            )
            if len(resolved_plugins) != len(existing_plugins):
                app_arg.plugins = resolved_plugins
        else:
            existing_plugins = list(kwargs.pop("plugins", None) or [])
            resolved_plugins = resolve_content_safety_plugins(agent, existing_plugins)
            if resolved_plugins and agent is not None:
                from google.adk.apps import App

                # ADK deprecates the `plugins` argument. Build the same App ADK
                # would build internally, with model_construct preserving the
                # legacy path's validation behavior.
                kwargs["app"] = App.model_construct(
                    name=app_name or "veadk_default_app",
                    root_agent=agent,
                    plugins=resolved_plugins,
                )
                agent = None
            elif resolved_plugins:
                kwargs["plugins"] = resolved_plugins

        # For forward compatibility, we pass app_name to ADKRunner.
        if not kwargs.get("app") and not app_name:
            app_name = "veadk_default_app"

        super().__init__(
            agent=agent,
            session_service=session_service,
            memory_service=memory_service,
            credential_service=credential_service,
            app_name=app_name,
            *args,
            **kwargs,
        )

        intercepted_run_async = intercept_new_message(_upload_image_to_tos)(
            super().run_async
        )

        def _run_async_with_interceptor(self, *args, **kwargs):
            # ADK 2.14.x's A2A executor calls inspect.signature() on the bound
            # ``runner.run_async``.  The interceptor wrapper has keyword-only
            # parameters, which Python's inspect rejects for a bound method
            # ("invalid method signature").  Expose a positional ``*args``
            # wrapper so the signature is introspectable while preserving the
            # interceptor and the underlying keyword-only contract.
            return intercepted_run_async(self, *args, **kwargs)

        self.run_async = MethodType(_run_async_with_interceptor, self)

    async def run(
        self,
        messages: RunnerMessage,
        user_id: str = "",
        session_id: str = f"tmp-session-{formatted_timestamp()}",
        run_config: RunConfig | None = None,
        save_tracing_data: bool = False,
        upload_inline_data_to_tos: bool = False,
        run_processor: "BaseRunProcessor | None" = None,
    ):
        """Run a conversation with multi-turn text and multimodal inputs.

        When short-term memory is configured, a session is auto-created as needed.
        Inputs are converted into ADK message format. If ``upload_inline_data_to_tos``
        is ``True``, media upload is enabled temporarily for this run (does not change
        the Runner's global setting).

        Args:
            messages (RunnerMessage): Input messages (``str``, ``MediaMessage`` or a list of them).
            user_id (str): Override default user ID; if empty, uses the constructed ``user_id``.
            session_id (str): Session ID. Defaults to a timestamp-based temporary ID.
            run_config (google.adk.agents.RunConfig | None): Run config; if ``None``, a default
                config is created using the environment var ``MODEL_AGENT_MAX_LLM_CALLS``.
            save_tracing_data (bool): Whether to dump tracing data to disk after the run. Defaults to ``False``.
            upload_inline_data_to_tos (bool): Whether to enable media upload only for this run. Defaults to ``False``.
            run_processor (BaseRunProcessor | None): Optional run processor to use for this run.
                If not provided, uses the runner's default run_processor. Defaults to None.

        Returns:
            str: The textual output from the last event, if present; otherwise an empty string.

        Raises:
            ValueError: If an input contains an unsupported or unrecognized media type.
            AssertionError: If a media MIME type is not among ``image/*`` or ``video/*``.
            Exception: Exceptions from the underlying ADK/Agent execution may propagate.
        """
        start = time.monotonic()
        message_count = len(messages) if isinstance(messages, list) else 1
        safe_info(
            logger,
            f"[turn-dispatch] run begin session_id={session_id} "
            f"messages={message_count}",
        )
        upload_token: Token[frozenset[int]] | None = None
        if upload_inline_data_to_tos:
            upload_token = _upload_inline_data_to_tos_overrides.set(
                _upload_inline_data_to_tos_overrides.get() | {id(self)}
            )

        try:
            if not run_config:
                run_config = RunConfig(
                    # streaming_mode=stream_mode,
                    max_llm_calls=int(getenv("MODEL_AGENT_MAX_LLM_CALLS", 100)),
                )
            logger.info(f"Run config: {run_config}")

            if hasattr(self.agent, "skills") and self.agent.skills:
                from veadk.tools.skills_tools.session_path import (
                    initialize_session_path,
                )

                initialize_session_path(session_id)

            user_id = user_id or self.user_id

            converted_messages: list = _convert_messages(
                messages, self.app_name, user_id, session_id
            )

            if self.short_term_memory:
                session = await self.short_term_memory.create_session(
                    app_name=self.app_name, user_id=user_id, session_id=session_id
                )
                assert session, (
                    f"Failed to create session with app_name={self.app_name}, user_id={user_id}, session_id={session_id}, "
                )
                logger.debug(
                    f"Auto create session: {session.id}, user_id: {session.user_id}, app_name: {self.app_name}",
                )

            final_output = ""
            for converted_message in converted_messages:
                try:

                    @(run_processor or self.run_processor).process_run(
                        runner=self, message=converted_message
                    )
                    async def event_generator():
                        async for event in self.run_async(
                            user_id=user_id,
                            session_id=session_id,
                            new_message=converted_message,
                            run_config=run_config,
                        ):
                            yield event

                    async for event in event_generator():
                        if event.content is not None and event.content.parts:
                            for part in event.content.parts:
                                if (
                                    not part.thought
                                    and part.text
                                    and len(part.text.strip()) > 0
                                ):
                                    final_output = part.text
                                    break
                except LlmCallsLimitExceededError as e:
                    logger.warning(f"Max number of llm calls limit exceeded: {e}")
                    final_output = ""

            # try to save tracing file
            if save_tracing_data:
                trace_start = time.monotonic()
                safe_info(
                    logger, f"[turn-dispatch] trace save begin session_id={session_id}"
                )
                self.save_tracing_file(session_id)
                safe_info(
                    logger,
                    f"[turn-dispatch] trace save end session_id={session_id} "
                    f"elapsed_ms={_elapsed_ms(trace_start)}",
                )

            self._print_trace_id()
        finally:
            if upload_token is not None:
                _upload_inline_data_to_tos_overrides.reset(upload_token)

        safe_info(
            logger,
            f"[turn-dispatch] run end session_id={session_id} "
            f"output_chars={len(final_output)} elapsed_ms={_elapsed_ms(start)}",
        )
        return final_output

    def get_trace_id(self) -> str:
        """Get the Trace ID from the current agent's tracer.

        If the agent is not a :class:`veadk.agent.Agent` or no tracer is configured,
        returns ``"<unknown_trace_id>"``.

        Returns:
            str: The Trace ID or ``"<unknown_trace_id>"``.

        Raises:
            None
        """
        if not isinstance(self.agent, Agent):
            logger.warning(
                ("The agent is not an instance of VeADK Agent, no trace id provided.")
            )
            return "<unknown_trace_id>"

        if not self.agent.tracers:
            logger.warning(
                "No tracer is configured in the agent, no trace id provided."
            )
            return "<unknown_trace_id>"

        try:
            trace_id = self.agent.tracers[0].trace_id  # type: ignore
            return trace_id
        except Exception as e:
            logger.warning(f"Get tracer id failed as {e}")
            return "<unknown_trace_id>"

    def _print_trace_id(self) -> None:
        """Log the current tracer's Trace ID.

        If the agent is not a :class:`veadk.agent.Agent` or no tracer is configured,
        nothing is printed.

        Returns:
            None

        Raises:
            None
        """
        if not isinstance(self.agent, Agent):
            logger.warning(
                ("The agent is not an instance of VeADK Agent, no trace id provided.")
            )
            return

        if not self.agent.tracers:
            logger.warning(
                "No tracer is configured in the agent, no trace id provided."
            )
            return

        try:
            trace_id = self.agent.tracers[0].trace_id  # type: ignore
            logger.info(f"Trace id: {trace_id}")
        except Exception as e:
            logger.warning(f"Get tracer id failed as {e}")
            return

    def save_tracing_file(self, session_id: str) -> str:
        """Dump tracing data to disk and return the last written path.

        Only effective when the agent is one of
        Agent/SequentialAgent/ParallelAgent/LoopAgent and a tracer is configured;
        otherwise returns an empty string.

        Args:
            session_id (str): Session ID used to associate the tracing with a session.

        Returns:
            str: The tracing file path; returns an empty string on failure or when no tracer.

        Examples:
            You can save the tracing data to a local file.

            ```python
            import asyncio

            from veadk import Agent, Runner

            agent = Agent()

            runner = Runner(agent=agent)

            session_id = "session"
            asyncio.run(runner.run(messages="Hi!", session_id=session_id))

            path = runner.save_tracing_file(session_id=session_id)
            print(path)
            ```
        """
        if not isinstance(
            self.agent, (Agent, SequentialAgent, ParallelAgent, LoopAgent)
        ):
            logger.warning(
                "The agent is not an instance of Agent, SequentialAgent, ParallelAgent or LoopAgent, cannot save tracing file."
            )
            return ""

        if not self.agent.tracers:
            logger.warning("No tracer is configured in the agent.")
            return ""

        try:
            dump_path = ""
            for tracer in self.agent.tracers:
                dump_path = tracer.dump(user_id=self.user_id, session_id=session_id)

            return dump_path
        except Exception as e:
            logger.error(f"Failed to save tracing file: {e}")
            return ""

    async def save_eval_set(self, session_id: str, eval_set_id: str = "default") -> str:
        """Save the current session as part of an evaluation set and return its path.

        Args:
            session_id (str): Session ID.
            eval_set_id (str): Evaluation set identifier. Defaults to ``"default"``.

        Returns:
            str: The exported evaluation set file path.

        Examples:
            You can save the specific session as a evaluation set in Google ADK format.

            ```python
            import asyncio

            from veadk import Agent, Runner

            agent = Agent()

            runner = Runner(agent=agent)

            session_id = "session"
            asyncio.run(runner.run(messages="Hi!", session_id=session_id))

            path = runner.save_eval_set(session_id=session_id)
            print(path)
            ```
        """
        eval_set_recorder = EvalSetRecorder(self.session_service, eval_set_id)
        eval_set_path = await eval_set_recorder.dump(
            self.app_name, self.user_id, session_id
        )
        return eval_set_path

    async def steer(self, session_id: str, text: str, user_id: str = "") -> bool:
        """Add an instruction to the turn currently running for a session.

        The text joins the in-flight turn instead of starting a new one, so
        the agent adjusts course without losing its progress. Supported by
        runtimes that expose it (``runtime="codex"`` on the direct transport);
        the turn must be running in this process.

        Args:
            session_id (str): The session whose running turn to steer.
            text (str): The additional instruction.
            user_id (str): The session's user; defaults to the runner's user.

        Returns:
            bool: Whether a running turn received the text.
        """
        from veadk.runtime import get_runtime

        agents = [self.agent, *_descendants(self.agent)]
        for agent in agents:
            runtime_name = getattr(agent, "runtime", "adk")
            if runtime_name == "adk":
                continue
            delivered = await get_runtime(runtime_name).steer(
                agent,
                app_name=self.app_name,
                user_id=user_id or self.user_id,
                session_id=session_id,
                text=text,
            )
            if delivered:
                return True
        return False

    async def close(self) -> None:
        """Close the runner, its tools/plugins, and routing clients."""
        try:
            await super().close()
        finally:
            agent = getattr(self, "agent", None)
            close = getattr(agent, "aclose", None)
            if callable(close):
                await close()

    async def save_session_to_long_term_memory(
        self, session_id: str, user_id: str = "", app_name: str = "", **kwargs
    ) -> None:
        """Save the specified session to long-term memory.

        If ``long_term_memory`` is not configured, the function logs a warning and returns.
        It fetches the session from the session service and then calls the long-term memory's
        ``add_session_to_memory`` for persistence.

        Args:
            session_id (str): Session ID.
            user_id (str): Optional; override default user ID. If empty, uses ``self.user_id``.
            app_name (str): Optional; override default app name. If empty, uses ``self.app_name``.

        Examples:
            You can save a specific session to long-term memory.

            ```python
            import asyncio

            from veadk import Agent, Runner
            from veadk.memory import LongTermMemory

            APP_NAME = "app"

            agent = Agent(long_term_memory=LongTermMemory(backend="local", app_name=APP_NAME))

            session_id = "session"
            runner = Runner(agent=agent, app_name=APP_NAME)

            asyncio.run(runner.run(messages="Hi!", session_id=session_id))

            asyncio.run(runner.save_session_to_long_term_memory(session_id=session_id))
            ```
        """
        if not self.long_term_memory:
            logger.warning("Long-term memory is not enabled. Failed to save session.")
            return

        if not user_id:
            user_id = self.user_id

        if not app_name:
            app_name = self.app_name

        session = await self.session_service.get_session(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
        )

        if not session:
            logger.error(
                f"Session {session_id} (app_name={app_name}, user_id={user_id}) not found in session service, cannot save to long-term memory.",
            )
            return

        await self.long_term_memory.add_session_to_memory(session, **kwargs)
        logger.info(f"Add session `{session.id}` to long term memory.")
