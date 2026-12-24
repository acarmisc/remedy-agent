# What is verified, and what is not

As of 0.0.2.

**Verified by tests that run here.** The real command line against a simulated Sonar API, a simulated
GitHub and a simulated GitLab API that write real commits, git over HTTPS and a scripted model. A linter stands in for the
Sonar scanner. Covered: a fix reaches a pull request; a fix that Sonar rejects, breaks tests or
suppresses the rule does not; a second run opens no duplicate; termination cleans up; secrets reach
neither output, prompts nor pull requests; isolation by sidecar, and by the two users of
the AgentCore entry script.

**Verified by CI on GitHub, on every push.** Both images build on amd64 and on arm64 without emulation.
Each is started there, its tools run, and it is scanned for known vulnerabilities. The Helm chart passes
`helm lint`, and every example renders to valid Kubernetes objects. So do the plain manifests.

**Not verified.** Nothing below has run once:

| What | How to check it |
|---|---|
| A real SonarQube, above all matching issues between two scans on Community Build | One mission in `report`, then `propose` with `max_issues_per_run: 1` |
| A real GitHub repository and GitHub App | Same run, on a sandbox repository |
| A real GitLab server: the errors it returns and the headers with which each commit is checked | `propose-gitlab`, on a sandbox project |
| Fix quality with a real model | `just evals`, then review the first 20 pull requests |
| A GKE cluster, with the plain manifests | Follow `docs/deploy.md` |
| AKS with Workload Identity and Key Vault | Install with `values-examples/aks.yaml` |
| AgentCore, its Scheduler target and the two-user entry script there | Deploy the template in a test account |
| The Collector configuration and the metric names in the dashboard | Start the Collector and compare |

Go to `propose` on a real repository only after the row on Sonar and the row on your code host.
