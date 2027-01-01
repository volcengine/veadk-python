# Multimodal Agent

This agent analyzes multimodal input and mounts image and video generation tools.

Launch the local debugger from the repository root:

```bash
cp examples/multimodal_agent/.env.example .env
uv run veadk web examples
```

Select `multimodal_agent` in the browser. Supported file inputs depend on the client and model.

Example prompts:

- Image: `Describe the scene and extract all visible text.`
- TXT/Markdown: `Summarize this document into five actionable points.`
- PDF: `Explain the main argument and list the supporting evidence.`
- Video: `Give me a timeline of the important events in this video.`
- Mixed files: `Compare these files and identify any contradictions.`
- Image generation: `Create a cinematic image of Shanghai on a rainy night.`
- Video generation: `Create a time-lapse video of sunrise over the ocean.`

The Agent explicitly uses VeADK's default 2.1 Pro model. The generation tools
fall back to `MODEL_AGENT_API_KEY`; set `MODEL_IMAGE_API_KEY` and
`MODEL_VIDEO_API_KEY` to override them independently.
