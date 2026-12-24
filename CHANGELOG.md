# Changelog

## 0.0.2 - 2026-12-24

- GitLab, on gitlab.com or your own server: draft merge requests, labels and the status issue. Set `repo.host: gitlab`.
- Plain Kubernetes manifests and a step-by-step [deployment guide](docs/deploy.md).
- Helm chart: disk requests for GKE Autopilot and a GKE example. The chart is now signed.
- Images also carry the plain version as a tag.

## 0.0.1 - 2026-12-24

First release. It has not run yet against a real SonarQube, GitHub repository or model: start in `report` mode.

- Reads issues from SonarQube, Community Build or commercial, through the Web API or Sonar's MCP server.
- Fixes Python, JavaScript and TypeScript with command fixers and a model, guided by notes on each rule.
- Proves each fix with your build, your tests and a second Sonar scan, then opens a draft pull request.
- Runs on Kubernetes with the Helm chart, or on Bedrock AgentCore. HTTP and MCP servers included.
- Traces, metrics and logs through OpenTelemetry, with a Grafana dashboard and alerts.
- Signed images for amd64 and arm64: `0.0.1-runtime` and `0.0.1-agentcore`.
