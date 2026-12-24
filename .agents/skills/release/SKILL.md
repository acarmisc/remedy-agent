---
name: release
description: Release remedy-agent images and chart. Use when asked to cut a version.
---
1. Set the same version in `pyproject.toml`, `src/remedy/__init__.py`, and `version` and `appVersion` of the chart. Run `uv lock`. Move the changelog entries under it.
2. `just check` and a green `ci` on `main`.
3. Ask the owner before tagging. Then push `vX.Y.Z`, or create it on the releases page with `main` as target: `release.yml` publishes and signs the images and the chart.
4. For AgentCore run `mirror-ecr` with the version and target `agentcore`.
