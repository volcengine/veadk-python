# 多模态智能体

本示例演示智能体分析多模态输入并调用图片和视频生成工具。

在仓库根目录启动本地调试界面：

```bash
cp examples/multimodal_agent/.env.example .env
uv run veadk web examples
```

在浏览器中选择 `multimodal_agent`。文件支持取决于客户端和模型。

示例问题：

- 图片：`描述画面，并提取所有可见文字。`
- TXT/Markdown：`把这份文档总结成五条可执行建议。`
- PDF：`解释核心观点，并列出支撑证据。`
- 视频：`按时间线总结视频中的重要事件。`
- 混合文件：`比较这些文件，并找出相互矛盾的地方。`
- 图片生成：`生成一张雨夜上海街头的电影感图片。`
- 视频生成：`生成一段海边日出的延时摄影视频。`

Agent 明确使用 VeADK 默认的 2.1 Pro 模型。图片与视频生成工具默认复用
`MODEL_AGENT_API_KEY`；也可以分别设置 `MODEL_IMAGE_API_KEY` 和
`MODEL_VIDEO_API_KEY`。
