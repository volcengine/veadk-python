# VeADK Web local debug trace visibility

[中文版](2026-12-16-veadk-web-local-debug-trace-view.zh.md)

Change ID: `veadk-web-local-debug-trace-view`; created/revised: 2026-12-16; status: clarification (scope and decisions recorded; agent-decided items pending product review).

## Background and evidence

- A customer POC uses veadk-python and `veadk web` for local agent debugging and expects to see the session's trace data in the web UI.
- `veadk web` wraps the Google ADK Web visual debugger (`veadk/cli/cli_web.py` -> `google.adk.cli.cli_tools_click.cli_web`). ADK 2.7+ ships a Trace tab and a read-only session trace endpoint `/dev/apps/{app_name}/debug/trace/session/{session_id}` (verified in google-adk 2.7.0 / 2.9.0 / 2.11.0).
- VeADK tracing is not initialized by default: `veadk/agent.py::_prepare_tracers` prepares `OpentelemetryTracer` only when `ENABLE_APMPLUS` / `ENABLE_COZELOOP` / `ENABLE_TLS` is true. The tracing documentation only covers cloud exporters.
- `veadk frontend` (Studio with chat) already has a local TraceDrawer (`frontend/src/ui/TraceDrawer.tsx`) backed by the same session trace endpoint; `veadk studio` feature-gates off chat and is not a local conversation debug entry.

Inference: the customer cannot see the expected trace data in `veadk web` because VeADK spans are not produced by default and the local debug path does not expose a zero-config trace view. The exact symptom still needs reproduction.

## Goals and success criteria

- Goal 1: with `veadk web`, view the current session trace (span tree, model/tool calls, durations, key attributes) without cloud credentials or cloud observability configuration.
- Goal 2: local trace collection is enabled by default and does not regress existing cloud tracing (APMPlus / CozeLoop / TLS) or Studio behavior.
- Success 1: on a machine with no `ENABLE_*` observability environment variables, after one conversation round in `veadk web`, the UI shows the session trace (at least model and tool call spans with durations).
- Success 2: with existing cloud observability configuration, export behavior is unchanged (no duplicate export, no configuration regression).

## Scope

- In scope: session trace collection and display in `veadk web`; in-process, per-session viewing; reuse of `veadk/tracing/` and ADK trace capabilities.
- Out of scope: cloud tracing configuration and exporters; `veadk frontend` / `veadk studio` behavior changes; persistence across restarts, long-term storage, search, alerting, sharing; trace upload, billing, or permission capabilities; the agent conversation flow and other ADK Web tabs; backporting to older veadk-python releases.

## Business rules

- R1: local trace collection and display are enabled by default; no cloud credentials or extra environment variables required.
- R2: trace is session-scoped; only the current session's spans are shown.
- R3: trace includes model/tool call attributes and prompt/response content by default; it reuses the `observability.opentelemetry.trace_content` switch and can be disabled.
- R4: traces are kept in process memory only and are lost on restart; retention bounds reuse `OBSERVABILITY_OPENTELEMETRY_INMEMORY_*` (default 1024 spans / 16 MiB), to be confirmed in technical design.
- R5: coexistence with cloud exporters must not duplicate exports or change existing exporter switches or content settings.

## Boundaries and failures

- No trace data: show an empty state or hint; never block the conversation.
- Trace read failure: do not affect the conversation; show a readable error state.
- Unavailable capability: show an explicit unavailable state; no fake entry points.
- Unchanged: `veadk web` flags, agent discovery, memory/auth patches; other ADK Web tabs; cloud tracing documentation and behavior.

## Users and scenarios

- Target users: customer agent developers (POC) and VeADK agent developers.
- Scenario: local agent debugging; start `veadk web`, chat, open trace to inspect model/tool calls, durations, and failures.
- Key path: start `veadk web` -> select an agent and complete one conversation round -> open trace -> inspect the span tree and attributes -> continue chatting.

## Decisions (agent-decided under platform delegation; pending review)

The confirmation card received no response within 24 hours, so the platform delegated the decisions to the agent. The full record is kept in the Agent Decision Record artifact.

- Q1 entry scope: `veadk web` only; Studio behavior unchanged. Reason: the requirement names `veadk web`; Studio already has a TraceDrawer; this is the smallest reversible scope.
- Q2 content: include prompt/response content by default, reuse `trace_content`, configurable off. Reason: local debugging needs content; the existing default is true; data stays local and is not uploaded.
- Q3 retention: in-process memory only. Reason: matches existing Studio/ADK local trace behavior; smallest reversible scope.
- Q4 version scope: latest 1.2.x only; no backport. Reason: no customer version is available; the latest release is the maintained baseline; backporting is costly and expands impact.

## Technical open questions

- TD-1: how to produce and collect VeADK spans in `veadk web` (initialize a local tracer unconditionally vs reuse the Studio exporter vs rely on ADK-native spans).
- TD-2: trace UI (reuse the ADK Trace tab vs a custom frontend).
- TD-3: ADK compatibility baseline (`>=2.7.0`; the trace endpoint and tab are verified in 2.7 / 2.9 / 2.11).
- TD-4: content collection and redaction boundary (reuse `trace_content`; Q2 decided to reuse it).

## Delivery context

- Target repository: `volcengine/veadk-python`; base branch `main`; work branch `feat/veadk-web-local-debug-trace-view-jib0`.
- Expected impact: `veadk/cli/cli_web.py`, `veadk/agent.py`, `veadk/tracing/telemetry/*`, `frontend/` (if UI alignment is needed), and documentation.
- Related repositories (`iaasng/agentkit-cli`, `iaasng/agentkit-cli-autotest`) are not expected to change.
