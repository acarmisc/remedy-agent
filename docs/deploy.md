# Deploy on Kubernetes

Start read only, then let it open one pull request. Both steps use the same manifests in
[`deploy/kubernetes`](../deploy/kubernetes), which need only `kubectl`. For many missions, or Azure Key
Vault, use the [Helm chart](../deploy/helm/remedy-agent/README.md). For AWS see
[AgentCore](../deploy/agentcore/README.md).

> The manifests are validated in CI. They have not run yet on a real cluster.

## Before you start

- Kubernetes 1.29 or later, for native sidecars.
- A cluster whose network policy is enforced: GKE Autopilot, or a cluster with Dataplane V2, Calico or
  Cilium. Without one the policy is accepted and does nothing.
- The cluster reaches SonarQube. This must print its version:

  ```sh
  kubectl run check --rm -it --restart=Never --image=curlimages/curl -- \
    curl -sS https://sonarqube.example.com/api/server/version
  ```

  A certificate error means a private authority: see [below](#private-certificate-authority).
- A copy of this repository, because you edit the mission files.

## 1. Read only

Create a SonarQube **user token** for a user with Browse on the project. A project analysis token cannot
read issues.

```sh
kubectl apply -f deploy/kubernetes/base/namespace.yaml
read -rs TOKEN && printf %s "$TOKEN" | kubectl -n remedy create secret generic \
  remedy-agent-secrets --from-file=SONAR_TOKEN=/dev/stdin; unset TOKEN
```

Edit [`report/main.yaml`](../deploy/kubernetes/report/main.yaml), then:

```sh
kubectl apply -k deploy/kubernetes/report
kubectl -n remedy create job report-1 --from=cronjob/remedy
kubectl -n remedy logs -f job/report-1 -c agent --pod-running-timeout=5m
```

The log ends with the issues found, their groups, and why others were skipped. The CronJob is suspended,
so nothing starts by itself.

## 2. One pull request

Read [the note on Sonar's licence](decisions/0003-sonar-licence.md) first, and use a test repository.

| Secret | What it needs |
|---|---|
| `SONAR_TOKEN` | Browse on the project |
| `SONAR_SCAN_TOKEN` | Community Build: Create Projects, Execute Analysis, Administer Quality Profiles. Developer Edition and higher: Execute Analysis on the project |
| `GITHUB_TOKEN` | Fine-grained, one repository: Contents, Pull requests and Issues, all read and write |
| or `GITLAB_TOKEN` | See [GitLab](#gitlab) |
| `LLM_API_KEY` | A key of your gateway, with a spending limit |

Put each in a file of its own, outside the repository and without a final newline, then:

```sh
kubectl -n remedy create secret generic remedy-agent-secrets \
  --from-file=SONAR_TOKEN --from-file=SONAR_SCAN_TOKEN \
  --from-file=GITHUB_TOKEN --from-file=LLM_API_KEY \
  --dry-run=client -o yaml | kubectl apply -f -
```

Edit [`propose/main.yaml`](../deploy/kubernetes/propose/main.yaml): one rule that the first step listed,
and the commands your CI runs. Then:

```sh
kubectl apply -k deploy/kubernetes/propose
kubectl -n remedy create job propose-1 --from=cronjob/remedy
kubectl -n remedy logs -f job/propose-1 -c agent --pod-running-timeout=5m
```

For GitLab, use `propose-gitlab` in place of `propose`, and `GITLAB_TOKEN` in the secret.

It ends with a link to a draft pull request, or with the reason there is none. Both are useful answers.

## 3. Every night

When you trust the results, set `suspend: false` in
[`cronjob.yaml`](../deploy/kubernetes/base/cronjob.yaml), raise `max_issues_per_run`, and add rules a few
at a time. Send traces to a Collector as described in [observability](observability.md).

## When it fails

| You see | Look at |
|---|---|
| `ImagePullBackOff` | The image is private: make the package public, or add an `imagePullSecret` |
| Exit code 2 | The mission file. The log names the field |
| Name resolution or connection timeouts | The [network policy](../deploy/kubernetes/base/networkpolicy.yaml): DNS address, port, SonarQube inside the cluster |
| 401 or 403 from SonarQube | The token type and its permissions |
| `fails on the untouched base branch` | Your own `setup`, `build` or `test` command, or a tool the image lacks |
| Pod evicted, or killed with exit code 137 | `ephemeral-storage` or `memory` of the `workspace` container |
| 0 issues selected | `select.rules.allow`, then `severities` and `paths` |

`kubectl -n remedy logs job/NAME -c workspace` shows the sandbox. More steps are in the
[triage guide](../.agents/skills/triage-failed-run/SKILL.md).

## GitLab

Use a **project access token** with role Developer and scopes `api` and `read_repository`. GitLab.com
offers it from Premium; on your own server any licence has it.

- **Rotate the token, do not create a new one.** A new token is a new user, and the agent trusts only
  what its own user wrote. It would forget closed merge requests and failed attempts.
- **Your pipeline runs on the agent's branch**, with code that a model wrote. Mark deployment variables
  as protected, so that branches like `remedy/...` do not receive them.
- The server needs https and a recent GitLab: the agent compares every committed file with what it
  verified, through headers that old versions do not send. If they are missing, it deletes its branch.
- Push rules on commit messages or branch names apply to the agent too. The log quotes the refusal.

## GKE

- DNS goes to a link-local address with NodeLocal DNSCache, which Autopilot always uses, or with Cloud DNS.
  The policy allows both, on port 53 only.
- Autopilot gives 1 GiB of disk to a container that asks for nothing. The manifests ask for more, within
  the 10 GiB that a pod may have.
- A private cluster needs Cloud NAT to reach GitHub or GitLab, the package registry and `ghcr.io`.

## Private certificate authority

**Not tried yet.** Python and git read a PEM bundle from `SSL_CERT_FILE`. It replaces the public
authorities, so it must contain them too. The scanner is Java and needs a trust store in
`SONAR_SCANNER_JAVA_OPTS`. Mount both from a ConfigMap into the `agent` container:

```yaml
env:
  - {name: SSL_CERT_FILE, value: /etc/remedy/ca/bundle.pem}
  - {name: SONAR_SCANNER_JAVA_OPTS, value: -Djavax.net.ssl.trustStore=/etc/remedy/ca/trust.p12 -Djavax.net.ssl.trustStorePassword=changeit}
```

## Remove it

```sh
kubectl delete namespace remedy
```

Then revoke the tokens.
