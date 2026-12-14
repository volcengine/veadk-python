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


from google.adk.agents.run_config import StreamingMode
from google.genai import types
from veadk.tracing.telemetry.attributes.extractors.types import (
    ExtractorResponse,
    LLMAttributesParams,
)
from veadk.tracing.telemetry.message_parts import content_part, event_fields
from veadk.utils.misc import safe_json_serialize


def llm_gen_ai_request_model(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the requested language model name.

    Provides the model identifier that was specified in the LLM request
    for tracking model usage patterns and performance analysis.

    Args:
        params: LLM execution parameters containing request details

    Returns:
        ExtractorResponse: Response containing the model name or placeholder
    """
    return ExtractorResponse(content=params.llm_request.model or "<unknown_model_name>")


def llm_gen_ai_request_type(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the LLM request type.

    Provides the type of LLM operation being performed, typically "chat"
    for conversational interactions with language models.

    Args:
        params: LLM execution parameters (unused in this extractor)

    Returns:
        ExtractorResponse: Response containing "chat" as the request type
    """
    return ExtractorResponse(content="chat" or "<unknown_type>")


def llm_gen_ai_response_model(params: LLMAttributesParams) -> ExtractorResponse:
    """Prefer the model that served the request over the requested alias."""
    model = getattr(params.llm_response, "model_version", None)
    return ExtractorResponse(content=model or params.llm_request.model or None)


def llm_gen_ai_request_max_tokens(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the maximum output tokens configuration.

    Provides the maximum number of tokens the model is allowed to generate
    in its response, used for cost prediction and output length control.

    Args:
        params: LLM execution parameters containing request configuration

    Returns:
        ExtractorResponse: Response containing max output tokens value
    """
    return ExtractorResponse(
        content=getattr(params.llm_request.config, "max_output_tokens", None)
    )


def llm_gen_ai_request_temperature(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the temperature parameter for response randomness.

    Provides the temperature setting that controls randomness in model
    responses, affecting creativity and consistency of outputs.

    Args:
        params: LLM execution parameters containing request configuration

    Returns:
        ExtractorResponse: Response containing temperature value
    """
    return ExtractorResponse(
        content=getattr(params.llm_request.config, "temperature", None)
    )


def llm_gen_ai_request_top_p(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the top-p parameter for nucleus sampling.

    Provides the top-p (nucleus sampling) setting that controls the
    diversity of token sampling in model responses.

    Args:
        params: LLM execution parameters containing request configuration

    Returns:
        ExtractorResponse: Response containing top-p value
    """
    return ExtractorResponse(content=getattr(params.llm_request.config, "top_p", None))


def _response_finish_reason(params: LLMAttributesParams) -> str | None:
    """Normalize ADK's string enum and ignore its unspecified default."""
    reason = getattr(params.llm_response, "finish_reason", None)
    if not isinstance(reason, str):
        return None
    reason = reason.strip().lower()
    return reason if reason and reason != "finish_reason_unspecified" else None


def llm_gen_ai_response_stop_reason(params: LLMAttributesParams) -> ExtractorResponse:
    """Keep the legacy stop reason in sync with ADK's finish reason."""
    return ExtractorResponse(content=_response_finish_reason(params))


def llm_gen_ai_response_finish_reason(params: LLMAttributesParams) -> ExtractorResponse:
    """Return the scalar finish reason for existing trace consumers."""
    return ExtractorResponse(content=_response_finish_reason(params))


def llm_gen_ai_response_finish_reasons(
    params: LLMAttributesParams,
) -> ExtractorResponse:
    """Report the single candidate exposed by ADK as an OTel string array."""
    reason = _response_finish_reason(params)
    return ExtractorResponse(content=(reason,) if reason else None)


def llm_gen_ai_usage_input_tokens(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the number of input tokens consumed.

    Provides the count of tokens in the prompt and context that were
    processed by the model, essential for cost tracking and analysis.

    Args:
        params: LLM execution parameters containing response metadata

    Returns:
        ExtractorResponse: Response containing input token count or None
    """
    if params.llm_response.usage_metadata:
        return ExtractorResponse(
            content=params.llm_response.usage_metadata.prompt_token_count
        )
    return ExtractorResponse(content=None)


def llm_gen_ai_usage_output_tokens(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the number of output tokens generated.

    Provides the count of tokens generated by the model in its response,
    essential for cost tracking and response length analysis.

    Args:
        params: LLM execution parameters containing response metadata

    Returns:
        ExtractorResponse: Response containing output token count or None
    """
    if params.llm_response.usage_metadata:
        return ExtractorResponse(
            content=params.llm_response.usage_metadata.candidates_token_count,
        )
    return ExtractorResponse(content=None)


def llm_gen_ai_usage_total_tokens(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the total number of tokens consumed.

    Provides the total count of tokens (input + output) consumed by
    the model interaction, used for overall cost tracking.

    Args:
        params: LLM execution parameters containing response metadata

    Returns:
        ExtractorResponse: Response containing total token count or None
    """
    if params.llm_response.usage_metadata:
        return ExtractorResponse(
            content=params.llm_response.usage_metadata.total_token_count,
        )
    return ExtractorResponse(content=None)


def llm_gen_ai_usage_cache_creation_input_tokens(
    params: LLMAttributesParams,
) -> ExtractorResponse:
    """Omit cache creation usage until response metadata provides it

    cached_content_token_count measures cache reads, not cache creation
    """
    return ExtractorResponse(content=None)


def llm_gen_ai_usage_cache_read_input_tokens(
    params: LLMAttributesParams,
) -> ExtractorResponse:
    """Extract the number of tokens used for cache reading.

    Provides the count of tokens read from cached content,
    which affects cost calculation in caching-enabled models.

    Args:
        params: LLM execution parameters containing response metadata

    Returns:
        ExtractorResponse: Response containing cache read token count or None
    """
    if params.llm_response.usage_metadata:
        return ExtractorResponse(
            content=params.llm_response.usage_metadata.cached_content_token_count,
        )
    return ExtractorResponse(content=None)


def _system_parts(params: LLMAttributesParams) -> list[dict]:
    instruction = getattr(params.llm_request.config, "system_instruction", None)
    parts = getattr(instruction, "parts", instruction)
    if not isinstance(parts, (tuple, list)):
        parts = [parts]
    return [value for part in parts if (value := content_part(part))]


def llm_gen_ai_system_instructions(params: LLMAttributesParams) -> ExtractorResponse:
    """Keep system instructions separate from indexed user prompts."""
    parts = _system_parts(params)
    return ExtractorResponse(content=safe_json_serialize(parts) if parts else None)


def _tool_call_fields(prefix: str, call: types.FunctionCall) -> dict:
    return {
        f"{prefix}.id": call.id or "<unknown_function_call_id>",
        f"{prefix}.type": "function",
        f"{prefix}.function.name": call.name or "<unknown_function_name>",
        f"{prefix}.function.arguments": safe_json_serialize(call.args or {}),
    }


def _indexed_message(content: types.Content, prefix: str, start: int = 0) -> list[dict]:
    """Keep the indexed prompt and completion fields used by existing evaluators."""
    messages = []
    for part in content.parts or []:
        key = f"{prefix}.{start + len(messages)}"
        message = {f"{key}.role": content.role}
        if value := content_part(part):
            if value["type"] == "text":
                message[f"{key}.content"] = value["content"]
            else:
                message.update({f"{key}.{name}": item for name, item in value.items()})
        elif part.function_call:
            message.update(_tool_call_fields(f"{key}.tool_calls.0", part.function_call))
        elif part.function_response:
            message[f"{key}.content"] = str(part.function_response.response)
        else:
            continue
        messages.append(message)
    return messages


def llm_gen_ai_prompt(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract prompt attributes without shifting the first user message."""
    messages: list[dict] = []
    for content in params.llm_request.contents or []:
        messages.extend(_indexed_message(content, "gen_ai.prompt", len(messages)))
    return ExtractorResponse(content=messages)


def llm_gen_ai_completion(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract text, reasoning, media and tool calls from the model response."""
    content = params.llm_response.content
    messages = _indexed_message(content, "gen_ai.completion") if content else []
    return ExtractorResponse(content=messages)


def _message_fields(content: types.Content, prefix: str = "") -> dict:
    """Represent a single message in a request or choice event."""
    fields = {f"{prefix}role": content.role}
    part_index = tool_index = 0
    for part in content.parts or []:
        if value := content_part(part):
            if len(content.parts) == 1 and value["type"] == "text":
                fields[f"{prefix}content"] = value["content"]
            else:
                fields.update(event_fields(f"{prefix}parts.{part_index}", value))
                part_index += 1
        elif part.function_call:
            fields.update(
                _tool_call_fields(
                    f"{prefix}tool_calls.{tool_index}", part.function_call
                )
            )
            tool_index += 1
    return fields


def llm_gen_ai_messages(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract nonempty system, user, tool and assistant events."""
    events = []
    system_parts = _system_parts(params)
    if system_parts:
        system = {"role": "system"}
        if all(part["type"] == "text" for part in system_parts):
            system["content"] = "\n".join(part["content"] for part in system_parts)
        else:
            for index, value in enumerate(system_parts):
                system.update(event_fields(f"parts.{index}", value))
        events.append({"gen_ai.system.message": system})

    for content in params.llm_request.contents or []:
        if not content or not content.parts:
            continue
        if content.role == "user":
            for part in content.parts:
                if response := part.function_response:
                    events.append(
                        {
                            "gen_ai.tool.message": {
                                "role": "tool",
                                "id": response.id,
                                "content": safe_json_serialize(response.response),
                            }
                        }
                    )
            user = _message_fields(content)
            if len(user) > 1:
                events.append({"gen_ai.user.message": user})
        elif content.role == "model":
            events.append({"gen_ai.assistant.message": _message_fields(content)})
    return ExtractorResponse(type="event_list", content=events)


def llm_gen_ai_is_streaming(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract streaming mode indicator.

    Indicates whether the LLM request was processed in streaming mode
    for performance analysis and debugging purposes.

    Args:
        params: LLM execution parameters

    Returns:
        ExtractorResponse: Response containing None
    """
    is_streaming = bool(
        params.invocation_context.run_config
        and params.invocation_context.run_config.streaming_mode != StreamingMode.NONE
    )

    return ExtractorResponse(content=is_streaming)


def llm_gen_ai_operation_name(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the operation name for LLM spans.

    Provides a standardized operation name for LLM interactions,
    enabling consistent categorization across all model calls.

    Args:
        params: LLM execution parameters (unused in this extractor)

    Returns:
        ExtractorResponse: Response containing "chat" as the operation name
    """
    return ExtractorResponse(content="chat")


def llm_gen_ai_span_kind(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the span kind for LLM spans.

    Provides span kind classification following OpenTelemetry semantic
    conventions for generative AI LLM operations.

    Returns:
        ExtractorResponse: Response containing "llm" as the span kind
    """
    return ExtractorResponse(content="llm")


# def llm_gen_ai_system_message(params: LLMAttributesParams) -> ExtractorResponse:
#     event_attributes = {
#         "content": str(params.llm_request.config.system_instruction),
#         "role": "system",
#     }
#     return ExtractorResponse(type="event", content=event_attributes)


# def llm_gen_ai_user_message(params: LLMAttributesParams) -> ExtractorResponse:
#     # a content is a message
#     messages = []

#     for content in params.llm_request.contents:
#         if content.role == "user":
#             message_parts = []

#             if content.parts:
#                 if len(content.parts) == 1:
#                     if content.parts[0].text:
#                         message_parts.append(
#                             {
#                                 "role": content.role,
#                                 "content": content.parts[0].text,
#                             }
#                         )
#                     elif content.parts[0].function_response:
#                         message_parts.append(
#                             {
#                                 "role": content.role,
#                                 "content": str(
#                                     content.parts[0].function_response.response
#                                 ),
#                             }
#                         )
#                 else:
#                     message_part = {"role": content.role}
#                     for idx, part in enumerate(content.parts):
#                         # text part
#                         if part.text:
#                             message_part[f"parts.{idx}.type"] = "text"
#                             message_part[f"parts.{idx}.content"] = part.text
#                         # function response
#                         if part.function_response:
#                             message_part[f"parts.{idx}.type"] = "function"
#                             message_part[f"parts.{idx}.content"] = str(
#                                 part.function_response
#                             )
#                         if part.inline_data:
#                             message_part[f"parts.{idx}.type"] = "image_url"
#                             message_part[f"parts.{idx}.image_url.name"] = (
#                                 part.inline_data.display_name.split("/")[-1]
#                             )
#                             message_part[f"parts.{idx}.image_url.url"] = (
#                                 part.inline_data.display_name
#                             )

#                     message_parts.append(message_part)

#             if message_parts:
#                 messages.extend(message_parts)

#     return ExtractorResponse(type="event", content=messages)


# def llm_gen_ai_assistant_message(params: LLMAttributesParams) -> ExtractorResponse:
#     # a content is a message
#     messages = []

#     # each part in each content we make it a message
#     # e.g. 2 contents and 3 parts each means 6 messages
#     for content in params.llm_request.contents:
#         if content.role == "model":
#             message_parts = []

#             # each part we make it a message
#             if content.parts:
#                 # only one part
#                 if len(content.parts) == 1:
#                     if content.parts[0].text:
#                         message_parts.append(
#                             {
#                                 "role": content.role,
#                                 "content": content.parts[0].text,
#                             }
#                         )
#                     elif content.parts[0].function_call:
#                         pass
#                 # multiple parts
#                 else:
#                     message_part = {"role": content.role}

#                     for idx, part in enumerate(content.parts):
#                         # parse content
#                         if part.text:
#                             message_part[f"parts.{idx}.type"] = "text"
#                             message_part[f"parts.{idx}.content"] = part.text
#                         # parse tool_calls
#                         if part.function_call:
#                             message_part["tool_calls.0.id"] = (
#                                 part.function_call.id
#                                 if part.function_call.id
#                                 else "<unkown_function_call_id>"
#                             )
#                             message_part["tool_calls.0.type"] = "function"
#                             message_part["tool_calls.0.function.name"] = (
#                                 part.function_call.name
#                                 if part.function_call.name
#                                 else "<unknown_function_name>"
#                             )
#                             message_part["tool_calls.0.function.arguments"] = (
#                                 safe_json_serialize(part.function_call.args)
#                                 if part.function_call.args
#                                 else json.dumps({})
#                             )
#                     message_parts.append(message_part)

#             if message_parts:
#                 messages.extend(message_parts)

#     return ExtractorResponse(type="event", content=messages)


def llm_gen_ai_choice(params: LLMAttributesParams) -> ExtractorResponse:
    """Use the same part representation for assistant history and model output."""
    content = params.llm_response.content
    message = _message_fields(content, "message.") if content and content.parts else {}
    return ExtractorResponse(type="event", content=message)


def llm_input_value(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract complete LLM request data for debugging.

    Provides the complete LLM request object in string format
    for detailed debugging and analysis purposes.

    Args:
        params: LLM execution parameters containing request details

    Returns:
        ExtractorResponse: Response containing serialized request data
    """
    return ExtractorResponse(
        content=str(params.llm_request.model_dump(exclude_none=True))
    )


def llm_output_value(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract complete LLM response data for debugging.

    Provides the complete LLM response object in string format
    for detailed debugging and analysis purposes.

    Args:
        params: LLM execution parameters containing response details

    Returns:
        ExtractorResponse: Response containing serialized response data
    """
    return ExtractorResponse(
        content=str(params.llm_response.model_dump(exclude_none=True))
    )


def _request_function_declarations(llm_request) -> dict[str, object]:
    """Return function declarations already built for the outgoing request."""
    declarations = {}
    config = getattr(llm_request, "config", None)

    for tool_group in getattr(config, "tools", None) or []:
        for declaration in getattr(tool_group, "function_declarations", None) or []:
            name = getattr(declaration, "name", None)
            if name:
                declarations[name] = declaration

    return declarations


def _function_parameters_json(declaration) -> str:
    """Serialize function parameters across supported google-adk versions."""
    if declaration is None:
        return "{}"

    parameters = getattr(declaration, "parameters", None)
    if parameters is not None:
        model_dump_json = getattr(parameters, "model_dump_json", None)
        if callable(model_dump_json):
            return model_dump_json(exclude_none=True)
        return safe_json_serialize(parameters)

    parameters_json_schema = getattr(declaration, "parameters_json_schema", None)
    return safe_json_serialize(parameters_json_schema or {})


def llm_gen_ai_request_functions(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract available functions/tools from the LLM request.

    Processes the tools dictionary from the LLM request and extracts
    function metadata including names, descriptions, and parameters
    for tool usage analysis and debugging.

    Args:
        params: LLM execution parameters containing request tools

    Returns:
        ExtractorResponse: Response containing list of function metadata
    """
    functions = []
    declarations = _request_function_declarations(params.llm_request)

    for idx, tool_instance in enumerate(params.llm_request.tools_dict.values()):
        declaration = declarations.get(tool_instance.name)
        if declaration is None:
            declaration = tool_instance._get_declaration()  # type: ignore

        functions.append(
            {
                f"gen_ai.request.functions.{idx}.name": tool_instance.name,
                f"gen_ai.request.functions.{idx}.description": tool_instance.description,
                f"gen_ai.request.functions.{idx}.parameters": (
                    _function_parameters_json(declaration)
                ),
            }
        )

    return ExtractorResponse(content=functions)


def llm_server_address(params: LLMAttributesParams) -> ExtractorResponse:
    """Extract the LLM server address (model API base URL).

    Returns the model API base URL configured on the current Agent.
    If the Agent or base URL is unavailable, returns 'unknown' to
    keep the span attribute consistent.

    Args:
        params: LLM execution parameters containing invocation context

    Returns:
        ExtractorResponse: Response containing the server address or 'unknown'
    """
    return ExtractorResponse(
        content=getattr(params.invocation_context.agent, "model_api_base", "unknown")
    )


LLM_ATTRIBUTES = {
    # -> 1. attributes
    # -> 1.1. request
    "gen_ai.request.model": llm_gen_ai_request_model,
    "gen_ai.request.type": llm_gen_ai_request_type,
    "gen_ai.request.max_tokens": llm_gen_ai_request_max_tokens,
    "gen_ai.request.temperature": llm_gen_ai_request_temperature,
    "gen_ai.request.top_p": llm_gen_ai_request_top_p,
    "server.address": llm_server_address,
    # CozeLoop required
    "gen_ai.request.functions": llm_gen_ai_request_functions,
    # -> 1.2. response
    "gen_ai.response.model": llm_gen_ai_response_model,
    "gen_ai.response.stop_reason": llm_gen_ai_response_stop_reason,
    "gen_ai.response.finish_reason": llm_gen_ai_response_finish_reason,
    "gen_ai.response.finish_reasons": llm_gen_ai_response_finish_reasons,
    # -> 1.3. streaming
    "gen_ai.is_streaming": llm_gen_ai_is_streaming,
    # -> 1.4. span kind
    "gen_ai.operation.name": llm_gen_ai_operation_name,
    "gen_ai.span.kind": llm_gen_ai_span_kind,  # apmplus required
    # -> 1.5. inputs
    "gen_ai.system_instructions": llm_gen_ai_system_instructions,
    "gen_ai.prompt": llm_gen_ai_prompt,
    # -> 1.6. outputs
    "gen_ai.completion": llm_gen_ai_completion,
    # -> 1.7. usage
    "gen_ai.usage.input_tokens": llm_gen_ai_usage_input_tokens,
    "gen_ai.usage.output_tokens": llm_gen_ai_usage_output_tokens,
    "gen_ai.usage.total_tokens": llm_gen_ai_usage_total_tokens,
    "gen_ai.usage.cache_creation_input_tokens": llm_gen_ai_usage_cache_creation_input_tokens,
    "gen_ai.usage.cache_read_input_tokens": llm_gen_ai_usage_cache_read_input_tokens,
    # -> 2. events
    # -> 2.1. inputs
    # In order to adapt OpenTelemetry and CozeLoop rendering,
    # and avoid error sequence of tool-call and too-response,
    # we use `llm_gen_ai_messages` to upload system message, user message,
    # and assistant message together.
    # Correct sequence: system message, user message, tool message,
    # and assistant message.
    "gen_ai.messages": llm_gen_ai_messages,
    # [depracated]
    # "gen_ai.system.message": llm_gen_ai_system_message,
    # [depracated]
    # "gen_ai.user.message": llm_gen_ai_user_message,
    # [depracated]
    # "gen_ai.assistant.message": llm_gen_ai_assistant_message,
    # -> 2.2. outputs
    "gen_ai.choice": llm_gen_ai_choice,
    # [debugging]
    # "input.value": llm_input_value,
    # [debugging]
    # "output.value": llm_output_value,
}
