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
| `SONAR_SCAN_TOKEN` | Community Build: Create Projects, Execute Analysis, Administer Quality Profiles, and the template below. Developer Edition and higher: Execute Analysis and Administer on the project |
| `GITHUB_TOKEN` | Fine-grained, one repository: Contents, Pull requests and Issues, all read and write |
| or `GITLAB_TOKEN` | See [GitLab](#gitlab) |
| `LLM_API_KEY` | A key of your gateway, with a spending limit |

On Community Build, ask a SonarQube administrator for a permission template with the key pattern
`tmp-remedy-.*` that grants *Creators* Browse, See Source Code, Execute Analysis and Administer. Without it the
agent cannot delete its temporary projects, and each run leaves a private copy of your code in SonarQube.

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

Follow the [go-live runbook](go-live.md): it says when to set `suspend: false` in
[`cronjob.yaml`](../deploy/kubernetes/base/cronjob.yaml), when to widen the mission, and how to stop it.
Send traces and metrics to a Collector as described in [observability](observability.md#kubernetes).

## When it fails

| You see | Look at |
|---|---|
| `ImagePullBackOff` | The image is private: make the package public, or add an `imagePullSecret` |
| `stopped: time_budget`, `cost_budget` or `token_budget` and exit code 1 | No pull request came out: raise the limit under `budget`, or select smaller issues |
| Exit code 2 | The mission file. The log names the field |
| Name resolution or connection timeouts | The [network policy](../deploy/kubernetes/base/networkpolicy.yaml): DNS address, port, SonarQube inside the cluster |
| 401 or 403 from SonarQube | The token type and its permissions |
| `fails on the untouched base branch` | Your own `setup`, `build` or `test` command, or a tool the image lacks |
| Pod evicted, or a container or command killed with exit code 137 | Disk or memory: see [large repositories](#large-repositories) |
| A stage or a scan times out, or `time_budget` | The time limits: see [large repositories](#large-repositories) |
| `defines "packageManager": "yarn@…"` | Yarn 2 or later: see [Node packages](#node-packages) |
| 0 issues selected | `select.rules.allow`, then `severities` and `paths` |

The log of the `agent` container ends with the reason. More steps are in the
[triage guide](../.agents/skills/triage-failed-run/SKILL.md).

## GitLab

Use a **project access token** with role Developer and scopes `api` and `read_repository`. GitLab.com
offers it from Premium; on your own server any licence has it.

- **Rotate the token, do not create a new one.** A new token is a new user, and the agent trusts only
  what its own user wrote. It would forget closed merge requests and failed attempts.
- **Your pipeline runs code that a model wrote, before anyone reviews it.** Its jobs receive every CI/CD
  variable that is not protected, also those of the groups and of the server. The agent cannot check this:
  listing them needs Maintainer or Owner. Before the first run, have every secret variable marked
  *Protected* at each level. *Masked* only hides it in logs. No protected branch rule may match `remedy/*`.
  If a secret must stay unprotected, do not run its jobs automatically on `remedy/*` branches.
- Protect the base branch: only Maintainers may merge and nobody may push. The agent is a Developer, so it
  cannot merge its own work.
- The server needs https and a recent GitLab: the agent compares every committed file with what it
  verified, through headers that old versions do not send. If they are missing, it deletes its branch.
- Push rules on commit messages or branch names apply to the agent too. The log quotes the refusal.
- To start a review bot on each merge request, list its GitLab username in `delivery.reviewers`. The agent
  sets it in the request that opens the merge request. GitLab CE keeps only one reviewer per merge request.

## Large repositories

The defaults suit a small or medium project. For a monorepo with thousands of packages, change them in
your own `kustomization.yaml`. **The numbers below are estimates**, not measurements on a cluster. Watch
`kubectl -n remedy top pod --containers` during the first run and correct them.

As a scale: a TypeScript monorepo with 3,471 packages had a 1.5 GB yarn cache and took 2m45s to install,
33 s for `tsc`, 18 s for lint and 198 s for 69 tests, on an Apple Silicon Mac. With two shared CPUs expect
several times that. The base branch pays for all of it once, and each attempt pays again for build, tests
and scan.

**Time.** Each limit must fit in the next one:

| Limit | Default | Estimate for that monorepo |
|---|---|---|
| `verify.command_timeout_seconds`: all commands of one stage | 900 | 2700 |
| `verify.scan_timeout_seconds`: scanner and server together | 1800 | 1800 |
| `budget.minutes_per_run` | 90 | 240 |
| `activeDeadlineSeconds`: the budget plus at least 10 minutes | 7200 | 16200 |

**Memory.** Jest and Vitest may count the CPUs of the node, not of the container, and start a worker for each. Limit
them in the command, for example `corepack yarn test --maxWorkers=2 --workerIdleMemoryLimit=1GB`. The scan runs in the
`agent` container, and its JavaScript analyzer is a Node.js process beside the JVM. Give that container
4Gi and set `sonar.javascript.node.maxspace: "2048"` under `verify.scanner_properties`.

**Disk.** The volumes of both containers count together against the sum of their `ephemeral-storage`
limits, 9 GiB here. Autopilot allows 10 GiB for the whole pod. If `yarn` copies packages to
`node_modules`, end `setup` with a command that deletes its cache, such as `corepack yarn cache clean`. If that is
not enough, put the checkout on a disk of its own, which lives as long as the pod.

```yaml
patches:
  - target: {kind: CronJob, name: remedy}
    patch: |-
      - op: replace
        path: /spec/jobTemplate/spec/activeDeadlineSeconds
        value: 16200
      - op: replace   # the workspace container
        path: /spec/jobTemplate/spec/template/spec/initContainers/0/resources
        value:
          requests: {cpu: "4", memory: 8Gi, ephemeral-storage: 6Gi}
          limits: {cpu: "4", memory: 8Gi, ephemeral-storage: 6Gi}
      - op: replace   # the agent container
        path: /spec/jobTemplate/spec/template/spec/containers/0/resources
        value:
          requests: {cpu: "1", memory: 4Gi, ephemeral-storage: 3Gi}
          limits: {cpu: "2", memory: 4Gi, ephemeral-storage: 3Gi}
      - op: replace   # /work on its own disk, only if 9 GiB is not enough
        path: /spec/jobTemplate/spec/template/spec/volumes/0
        value:
          name: work
          ephemeral:
            volumeClaimTemplate:
              spec:
                accessModes: [ReadWriteOnce]
                resources: {requests: {storage: 30Gi}}
```

Add these to the `patches` that are there. With Helm, set `resources`, `sidecar.resources` and `jobs`;
the chart has no value for the separate disk.

Git metadata is not in the checkout, so commands that ask git what changed (`--since`, `--onlyChanged`) do not
work. Name the packages to build and test instead.

## Node packages

**Yarn 2 and later.** Write `corepack yarn install --immutable` and `corepack yarn <script>` in the mission.
Plain `yarn` is version 1. Corepack downloads the version in `packageManager` from `repo.yarnpkg.com`. Pin
it with its hash (`yarn@4.9.1+sha512...`), or the download is trusted on TLS alone. pnpm needs nothing.

**Private packages.** The sandbox never gets a token, so give it the packages instead:

1. In the CI of your repository, on the protected default branch only, and on the same system, CPU and libc
   as the image, with the registry token:
   `YARN_CACHE_FOLDER=$PWD/yarn-cache YARN_ENABLE_GLOBAL_CACHE=false corepack yarn install --immutable --mode=skip-build`
2. Build an image from ours, and push it to a **private** registry:

   ```dockerfile
   FROM ghcr.io/acarmisc/remedy-agent:VERSION-runtime
   COPY --chmod=0755 yarn-cache /opt/yarn-cache
   ```

3. In the mission:
   `YARN_CACHE_FOLDER=/opt/yarn-cache YARN_ENABLE_GLOBAL_CACHE=false corepack yarn install --immutable`

Rebuild it when `yarn.lock` changes: a missing package fails `setup`. If `.yarnrc.yml` reads the token from a
variable without a default, set it empty before each command (`NPM_TOKEN= corepack yarn ...`).

Know what this does not protect. Install scripts run in the sandbox, and can read the private packages and
send them out on port 443. Yarn has no checksum for some platform packages, so whoever fills the cache is
trusted. Step 1 runs the repository's configuration with the token: never run it on an unreviewed branch.

## GKE

- DNS goes to a link-local address with NodeLocal DNSCache, which Autopilot always uses, or with Cloud DNS.
  The policy allows both, on port 53 only.
- Autopilot gives 1 GiB of disk to a container that asks for nothing. The manifests ask for more, within
  the 10 GiB that a pod may have.
- Without [bursting](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/pod-bursting-gke),
  Autopilot lowers each limit to the request: the workspace then has 1 CPU, not 2.
- Do not use Spot: it stops a pod sooner than the cleanup needs.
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

Then revoke the tokens and [clean up what is left](go-live.md#clean-up).
