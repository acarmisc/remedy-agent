# What is verified, and what is not

As of 0.1.0.

**Verified by tests that run here.** The real command line against a simulated Sonar API, a simulated
GitHub and a simulated GitLab API that write real commits, git over HTTPS and a scripted model. A linter stands in for the
Sonar scanner. Covered: a fix reaches a pull request; a fix that Sonar rejects, breaks tests or
suppresses the rule does not; a second run opens no duplicate; termination cleans up; secrets reach
neither output, prompts nor pull requests; isolation by sidecar, and by the two users of
the AgentCore entry script.

**Verified by CI on GitHub, on every push.** Both images build on amd64 and on arm64 without emulation.
Each is started there, its tools run, and it is scanned for known vulnerabilities. The Helm chart passes
`helm lint`, and every example renders to valid Kubernetes objects. So do the plain manifests.

**Verified once by hand.** The agent's metrics went through a real Collector, 0.131.0 and 0.167.0, with the
configuration in `deploy/observability`. The names match the dashboard and the alerts, and the totals grow
from one run to the next. The alert rules pass `promtool`. The 0.1.0 combined runtime was built on arm64;
Java, Go and Rust compile/run smoke tests, Clippy and all six new behavioural eval cases passed in it.

One `propose` run went from a real SonarQube Community Build 26.5 to a draft merge request on a self-managed
GitLab CE 17.5, on a TypeScript monorepo: one issue, one file, with `process` isolation on a laptop. The
issue was matched between two scans, the committed files were checked, the temporary project was deleted and
the project's own pipeline passed.

0.0.3 ran against the same servers before its release: Python and TypeScript, groups of up to four issues,
thirteen draft merge requests. These failure paths ran too: a declined issue, a change that
introduces an issue, adds a suppression, does not parse or does not fix, a broken base branch, used up tokens and
time, SIGTERM, SIGKILL, two runs at once on one issue, wrong tokens. One run used the plain manifests, with both
containers and the network policy, on a local k3s cluster.

**Not verified.** Nothing below has run once:

| What | How to check it |
|---|---|
| A real GitHub repository and GitHub App | Same run, on a sandbox repository |
| Fix quality with a real model | `just evals`, then review the first 20 pull requests |
| Java, Go or Rust against a real SonarQube and repository | Run `report`, then one-issue `propose`; for Rust also check that the Clippy findings are imported and compared |
| A GKE cluster, with the plain manifests | Follow `docs/deploy.md` |
| AKS with Workload Identity and Key Vault | Install with `values-examples/aks.yaml` |
| AgentCore, its Scheduler target and the two-user entry script there | Deploy the template in a test account |
| Traces in Langfuse, and the dashboard in Grafana | Start the Collector with real Langfuse keys and open both |
| The sizes and time limits for large repositories in `docs/deploy.md` | One run, with `kubectl top pod --containers` |

Go to `propose` on a real repository only after one issue has worked there, with your own Sonar and code host.
