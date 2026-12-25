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
- Files that git ignores, such as `node_modules` and `dist`, stay between the groups of one run, because
  installing again for each would be too slow. Code run for one group can change what the next is tested
  with. Use a build command that cleans its output, and rely on the pipeline of the pull request.
- Sandboxed code can still falsify its own test output. That is why pull requests are
  drafts and list the evidence.
