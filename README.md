# remedy-agent

Reads issues from your SonarQube, fixes them, proves each fix with your build, your tests and a
second Sonar analysis, and opens a draft pull request on GitHub or a draft merge request on GitLab. It runs as a Kubernetes CronJob or on
Amazon Bedrock AgentCore, with any OpenAI-compatible model endpoint or Bedrock.

> **Status: 0.1.0, early.** It has opened draft merge requests on one real project, with SonarQube Community
> Build and GitLab. It has not run yet against a real GitHub repository. See
> [what is verified](docs/decisions/0001-verification-status.md) before you rely on it.

## How it works

1. Selects issues by severity, rule and path, and groups the ones that belong together.
2. Checks that setup, build and tests pass on the untouched base, then scans it. No token is spent
   before this works.
3. Runs your mechanical fixers (for example `ruff --fix`). If they are not enough, the model edits
   files with a small set of tools.
4. Checks the diff against a policy, then builds, tests and scans again. The issue must be gone and
   no new one may appear. On failure the model gets the reason, for up to three attempts.
5. Opens a draft pull request through the API of GitHub or GitLab with evidence and the run id. Issues that already
   have a pull request are skipped, and failed ones wait before a retry.

The model only edits files. Selection, verification, git and GitHub are ordinary code. Repository
code runs as another user that holds no credentials.

## Try it

```sh
uv sync
export REMEDY_SONAR_TOKEN=...        # Browse on the project
export REMEDY_GITHUB_TOKEN=...       # Contents and Pull requests: write
uv run remedy run --mission python-service --missions-dir examples/missions \
  --defaults examples/defaults.yaml --report-only
```

Report mode lists what would be done and changes nothing. For `mode: propose` also set
`REMEDY_SONAR_SCAN_TOKEN` and `REMEDY_LLM_API_KEY`, and add a `model` section to the mission.

| Secret | Needs |
|---|---|
| `SONAR_TOKEN` | Browse and See Source Code on the project |
| `SONAR_SCAN_TOKEN` | Community Build: Create Projects, Execute Analysis and Administer Quality Profiles, to scan in a temporary private project, and the [permission template](docs/deploy.md#2-one-pull-request) to delete it. Developer Edition and higher: Execute Analysis and Administer on the project |
| `GITHUB_TOKEN`, or `GITHUB_APP_ID`, `GITHUB_APP_INSTALLATION_ID`, `GITHUB_APP_KEY` | Contents and Pull requests: write. Issues: write, for labels and for the one issue that remembers failed attempts (`delivery.status_issue`) |
| `GITLAB_TOKEN`, with `repo.host: gitlab` | A project access token: role Developer, scopes `api` and `read_repository` |
| `LLM_API_KEY` | Your gateway |
| `API_TOKEN` | Protects `serve` and `mcp` |

Each is read from `REMEDY_<NAME>_FILE`, `REMEDY_<NAME>_SECRET_ID` (AWS Secrets Manager) or
`REMEDY_<NAME>`.

## Configure

One YAML file per mission, over shared defaults. A repository can narrow its missions, or opt out,
with a `.remedy.yaml`; it can never widen them. See [examples](examples/) and the
[JSON schema](schemas/mission.schema.json).

```sh
remedy config validate --missions-dir DIR
remedy config explain --mission NAME --missions-dir DIR   # each value and where it comes from
```

## Run it

- **Going live:** [checklist and rollout](docs/go-live.md)
- **Kubernetes, step by step:** [guide](docs/deploy.md) with plain [manifests](deploy/kubernetes)
- **Helm:** [chart](deploy/helm/remedy-agent/README.md), with examples for AKS and GKE
- **Bedrock AgentCore:** [CloudFormation template](deploy/agentcore/README.md)
- **HTTP and MCP:** `remedy serve`. `POST /invocations` with `{"mission": "NAME"}`, then
  `GET /runs/{id}`. MCP clients connect to `/mcp` to list missions, start runs and read results
- **MCP on your machine:** `remedy mcp`, over stdio

The agent can also read issues through Sonar's own MCP server with `sonar.source: mcp`. Verification
uses the Web API in both cases.

Images: `ghcr.io/acarmisc/remedy-agent:<version>-runtime` holds the Python, Node.js, Java, Go and Rust
toolchains, for repositories in one language or mixed. `<version>-agentcore` is the same for AgentCore.
Both are built and tried on amd64 and on arm64, and signed. AgentCore uses arm64 by default.

## What it knows about a rule

For each issue group the model gets notes on exactly those rules: the correct fix, the obvious fix that
breaks something, and when to decline. They cover over 200 Python rules and over 200 JavaScript and
TypeScript rules, plus an initial set of Java, Go and Rust rules, in
[playbook](src/remedy/fixers/playbook/). It also gets the versions your project declares, so it does not
write syntax that your toolchain lacks. Add your own notes with `fix.playbooks`.

The policy refuses fixes that only silence the rule: suppression comments, `as any`, double casts,
skipped tests, and changes to linter, compiler or test settings. Git hooks, compose files, and editor and
agent settings are protected too.

## Observe

One trace per issue group, with the model's calls, tools, tokens and cost inside it. Metrics and JSON
logs share its ids, and so does the pull request. A Grafana dashboard, alerts and a Collector
configuration are included. See [observability](docs/observability.md).

## Limits

- Python, JavaScript and TypeScript (with React, Vue and Angular) are established; the Java, Go and Rust
  packs are initial. Their playbooks, seeded evals and verification status show their narrower coverage.
- No Docker inside build or test commands.
- Hostile code in the repository can falsify the output of its own tests. Review the pull requests.
- **Licence:** SonarSource restricts the use of some analyzer output with AI tools. Read
  [this note](docs/decisions/0003-sonar-licence.md) before regular use.

## Develop

`just check` runs the gate. Read [AGENTS.md](AGENTS.md) first. Licence: [Apache-2.0](LICENSE).
