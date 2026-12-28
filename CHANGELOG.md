# Changelog

## Unreleased

- A run warns when `sonar.branch` is not set and Sonar has `repo.base` as a branch that is not its main one.
  The issues then came from another branch, and could be fixed already.

## 0.2.0 - 2026-12-28

- GitLab: `delivery.reviewers` sets reviewers on each new merge request, so that a review bot starts on it. Needs `repo.host: gitlab`, and an unknown username stops the run before any commit.

## 0.1.0 - 2026-12-26

- Initial deterministic language packs for Java, Go and Rust: rule-scoped playbooks, narrow example
  missions, project-version facts and behavioural eval cases alongside the existing Python and JS/TS packs.
- The combined runtime and AgentCore images now include a JDK, Go and Rust with Clippy. Rust Clippy runs only
  in the credential-free report stage; the credentialed scanner cannot reach Cargo through `PATH`.
- The diff policy protects the new languages' build and toolchain settings and refuses their suppression and
  test-skip mechanisms.
- Evals run real Java, Go and Rust compile/behaviour checks, with tool-specific skips for local development.
- Language selection remains deterministic: no model-activated skills, remote instructions or sub-agents.
- Java, Go and Rust still need verification against a real SonarQube and repository before nightly use.

## 0.0.3 - 2026-12-25

- A model gateway that stops answering, or only keeps the connection alive, no longer holds a run past its
  deadline or a pod past its stop. One that reports no token usage ends the run: no budget could.
- **Changed exit code:** a run that uses up a budget without a pull request now fails.
- **Changed limit:** `group.max_issues_per_pr` is at most 25, the number of issues that the model sees.
- A change that makes a file impossible to parse is refused. Its issues disappeared, and looked fixed.
- The diff policy sees more suppressions, `any` types and skipped tests, and protects git hooks, compose
  files, and editor and agent settings.
- Temporary Sonar projects and branches of killed runs are now found and deleted.
- A lost answer from GitHub or GitLab no longer closes our own pull request or leaves a branch behind.
- `sonar.log.level` is no longer allowed in `scanner_properties`. A token of an administrator logs a warning.
- A suppression may only stay on its own line, and no code may come under one.
- Scan settings of the repository are read once, from the base branch. New links out of the workspace are removed
  before a scan, and a link to a folder outside stops the run: the scanner would follow it.
- A stalled client no longer ends the sandbox server, and a redirect from GitHub or GitLab is an error.
- More kinds of tokens are redacted in logs and refused in a diff.
- A sandbox that stops answering ends the run. It no longer looks like a failed build.
- One failed scan no longer ends the run; two in a row do.
- An issue that cannot be fixed now does not take the place of the next ones every night: one that the scan of
  the base does not find, one whose branch was left behind, one whose change the host refuses, and one whose
  change breaks the scan or the sandbox. Only the issues that stay open count as failed.
- Code moved into a file that the scan leaves out is refused.
- Two missions on one repository no longer erase each other's failed attempts.
- A large repository no longer has to fit in the memory of the agent.
- The end of the log has the reason of a failed run and of each group that was not fixed.
- Groups that use up their tokens wait before a retry, instead of taking the same place every night.
- `usd_per_run`: cached tokens cost the input price unless you set `cache_read` and `cache_write`.
- HTTP: `report_only` is accepted, and a value of `mode` or `post` that is not understood is refused.
- When a mission has a `build`, the model runs only that. The verifier still runs every check.
- Costs are shown as unknown, not as $0.00, when no price is configured.
- Notes for seven more JavaScript and TypeScript rules; three existing notes corrected.
- Metrics of a mission stay one series across runs. Two alerts fit a nightly schedule.
- Kubernetes: a stop has 300 seconds to clean up, and Jobs stay for a week. The chart refuses
  `jobs.activeDeadlineSeconds` below the longest `budget.minutes_per_run` plus 10 minutes.
- Yarn 2 and later through Corepack, and a way to install [private packages](docs/deploy.md#node-packages)
  without a token in the sandbox.
- Fixed: every command failed on macOS with Python 3.12.
- New [go-live guide](docs/go-live.md).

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
