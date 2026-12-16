# VeADK Web 本地调试 trace 可见性

[English](2026-12-16-veadk-web-local-debug-trace-view.md)

变更 ID：`veadk-web-local-debug-trace-view`；创建/修订：2026-12-16；状态：澄清（已记录范围与关键决定；Agent 决策项待产品评审复核）。

## 背景与证据

- 某客户 POC 使用 veadk-python 与 `veadk web` 进行 agent 本地调试，期望在 Web 界面看到 session 的 trace 数据。
- `veadk web` 封装 Google ADK Web 可视化调试界面（`veadk/cli/cli_web.py` -> `google.adk.cli.cli_tools_click.cli_web`）。ADK 2.7 及以上自带 Trace 页签与会话 trace 只读接口 `/dev/apps/{app_name}/debug/trace/session/{session_id}`（已在 google-adk 2.7.0 / 2.9.0 / 2.11.0 验证）。
- VeADK 链路追踪默认不初始化：`veadk/agent.py::_prepare_tracers` 仅在 `ENABLE_APMPLUS` / `ENABLE_COZELOOP` / `ENABLE_TLS` 为 true 时准备 `OpentelemetryTracer`。链路追踪文档只覆盖云端 exporter。
- `veadk frontend`（带对话的 Studio）已有本地 TraceDrawer（`frontend/src/ui/TraceDrawer.tsx`），复用同一会话 trace 接口；`veadk studio` 会关闭对话等能力，不是本地对话调试入口。

推断：客户在 `veadk web` 中看不到期望的 trace 数据，是因为默认不产生 VeADK span，且本地调试路径没有提供零配置的 trace 查看能力。具体现象仍需复现确认。

## 目标与成功标准

- 目标 1：使用 `veadk web` 时，无需云凭证或云观测配置即可查看当前 session 的 trace（span 树、模型/工具调用、耗时、关键属性）。
- 目标 2：本地 trace 采集默认开启，且不回归既有云端 tracing（APMPlus / CozeLoop / TLS）与 Studio 行为。
- 成功标准 1：在未设置任何 `ENABLE_*` 观测环境变量的机器上，`veadk web` 完成一轮对话后，界面展示该 session 的 trace（至少包含模型与工具调用 span 及耗时）。
- 成功标准 2：设置既有云观测配置时，导出行为不变（不重复导出、配置不回归）。

## 范围

- 范围内：`veadk web` 的 session trace 采集与展示；进程内、按 session 查看；复用 `veadk/tracing/` 与 ADK trace 能力。
- 范围外：云端 tracing 配置与 exporter；`veadk frontend` / `veadk studio` 行为变更；跨重启持久化、长期存储、检索、告警、共享；trace 上传、计费或权限能力；agent 对话流程与其他 ADK Web 页签；回补旧版本 veadk-python。

## 业务规则

- R1：本地 trace 采集与展示默认开启，无需云凭证或额外环境变量。
- R2：trace 以 session 为粒度，只展示当前 session 的 span。
- R3：trace 默认包含模型/工具调用属性与 prompt/response 正文；复用 `observability.opentelemetry.trace_content` 开关，可关闭。
- R4：trace 仅保存在进程内存，重启丢失；保留上限复用 `OBSERVABILITY_OPENTELEMETRY_INMEMORY_*`（默认 1024 span / 16 MiB），由技术设计确认。
- R5：与云端 exporter 共存时不得重复导出，不改变既有 exporter 开关与内容采集配置。

## 边界与异常

- 无 trace 数据：展示空态或引导，不得阻塞对话。
- trace 读取失败：不影响对话，展示可理解的错误状态。
- 能力不可用：展示明确的不可用状态，不提供假入口。
- 保持不变：`veadk web` 启动参数、agent 发现规则、记忆/鉴权补丁；其他 ADK Web 页签；云端 tracing 文档与行为。

## 用户与场景

- 目标用户：客户 agent 开发同学（POC）与 VeADK agent 开发者。
- 场景：本地调试 agent；启动 `veadk web` 对话后打开 trace，检查模型/工具调用、耗时与失败原因。
- 关键路径：启动 `veadk web` -> 选择 agent 并完成一轮对话 -> 打开 trace -> 查看 span 树与属性 -> 继续对话。

## 决定（平台授权下由 Agent 决策，待复核）

确认卡片 24 小时未获人工回复，平台将决策权交还 Agent。完整记录见 Agent Decision Record 产物。

- Q1 交付入口：仅 `veadk web`，Studio 行为不变。原因：需求点名 `veadk web`；Studio 已有 TraceDrawer；范围最小且可逆。
- Q2 内容：默认包含 prompt/response 正文，复用 `trace_content`，可配置关闭。原因：本地调试需要内容；现有默认值为 true；数据仅本地、不上云。
- Q3 保留范围：仅进程内存。原因：与 Studio/ADK 现有本地 trace 行为一致；范围最小且可逆。
- Q4 版本范围：仅最新 1.2.x，不回补。原因：无客户版本信息；最新版本是维护基线；回补成本高且影响面大。

## 技术待设计

- TD-1：`veadk web` 中如何产生并采集 VeADK span（无条件初始化本地 tracer / 复用 Studio exporter / 依赖 ADK 原生 span）。
- TD-2：trace UI（复用 ADK Trace 页签 / 自定义前端）。
- TD-3：ADK 兼容基线（`>=2.7.0`；trace 接口与页签已在 2.7 / 2.9 / 2.11 验证）。
- TD-4：内容采集与脱敏边界（复用 `trace_content`；Q2 已决定复用）。

## 交付上下文

- 目标仓库：`volcengine/veadk-python`；基线分支 `main`；任务分支 `feat/veadk-web-local-debug-trace-view-jib0`。
- 预计影响：`veadk/cli/cli_web.py`、`veadk/agent.py`、`veadk/tracing/telemetry/*`、`frontend/`（如需 UI 对齐）与文档。
- 关联仓库（`iaasng/agentkit-cli`、`iaasng/agentkit-cli-autotest`）预计不涉及改动。
