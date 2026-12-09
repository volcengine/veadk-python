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

from google.adk.tools import ToolContext

from veadk.tools.builtin_tools._agentkit import resolve_agentkit_tool_id
from veadk.tools.builtin_tools.run_sandbox_agent import run_sandbox_agent


def coding(
    workflow_prompt: str,
    tool_context: ToolContext = None,
    timeout: int = 900,
) -> str:
    """Create code with the pre-configured OpenCode AgentKit sandbox."""
    tool_state = tool_context.state if tool_context else None
    tool_id = (
        resolve_agentkit_tool_id("AGENTKIT_TOOL_ID_OPENCODE", tool_state=tool_state)
        if tool_state
        and tool_state.get("VOLCENGINE_ACCESS_KEY")
        and tool_state.get("VOLCENGINE_SECRET_KEY")
        else resolve_agentkit_tool_id("AGENTKIT_TOOL_ID_OPENCODE")
    )
    return run_sandbox_agent(
        workflow_prompt=workflow_prompt,
        tool_id=tool_id,
        tool_context=tool_context,
        timeout=timeout,
    )
