# Repository code never runs next to credentials

A build runs whatever the repository says. So three modes:

| `verify.isolation` | Who runs commands | Use |
|---|---|---|
| `sidecar` | A second container with no secrets, no private state and another uid | Kubernetes. The chart accepts nothing else |
| `uid` | An unprivileged user in the same container | AgentCore, with the `agentcore` image |
| `process` | The agent's own user | Local development only. Never the default |

Related choices:

- Git metadata lives outside the checkout, so hooks and configuration in the repository are inert.
- Commits are created through the GitHub API from the diff that was verified. If the tree changed after
  verification, nothing is committed.
- The Sonar scanner holds a token, so it never compiles or runs the repository. It parses files only.
- The sidecar shares the pod's network. Limit egress with the network policy.
- Sandboxed code can still falsify its own test output. That is why pull requests are
  drafts and list the evidence.
