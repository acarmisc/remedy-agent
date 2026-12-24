# Repository code never runs next to credentials

A build runs whatever the repository says. So commands go to a workspace server that has no
secrets, no private state and its own uid, over a Unix socket.

- On Kubernetes it is a second container. The chart accepts nothing else.
- On AgentCore, which runs one container, an entry script starts it as a second user.
- `verify.isolation: process` runs commands as the agent itself. It is for local development only and
  never the default.

Related choices:

- Git metadata lives outside the checkout, so hooks and configuration in the repository are inert.
- Commits are created through the GitHub API from the diff that was verified. If the tree changed after
  verification, nothing is committed.
- The Sonar scanner holds a token, so it never compiles or runs the repository. It parses files only.
- The sidecar shares the pod's network. Limit egress with the network policy.
- Sandboxed code can still falsify its own test output. That is why pull requests are
  drafts and list the evidence.
