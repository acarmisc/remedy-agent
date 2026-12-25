# remedy-agent Helm chart

One CronJob per mission. Each run has two containers in one pod:

| Container | Runs as | Secrets | Token | State | Purpose |
|---|---|---|---|---|---|
| `workspace` (native sidecar) | 10002 | no | no | no | runs mission commands (`setup`, `build`, `test`) in `/work` |
| `agent` | 10001 | yes, as files | no ServiceAccount token | private emptyDir | LLM, Sonar, GitHub, git metadata |

The two share only `/work` and a socket directory. The agent connects to the sidecar's socket.
Mission config must keep `verify.isolation: sidecar`, and the chart refuses to render otherwise.

## Quick start

```sh
helm lint deploy/helm/remedy-agent -f deploy/helm/remedy-agent/values-examples/aks.yaml
helm template remedy deploy/helm/remedy-agent -f my-values.yaml | kubeconform -strict -summary
helm upgrade --install remedy deploy/helm/remedy-agent -n remedy-agent --create-namespace -f my-values.yaml
```

Create the secret first. Keys are the environment names, and only the keys you list in
`secrets.keys` are mounted, each as a file with mode 0440 (group readable through `fsGroup`):

```sh
kubectl -n remedy-agent create secret generic remedy-agent-secrets \
  --from-file=SONAR_SCAN_TOKEN=./sonar-scan-token \
  --from-file=GITHUB_TOKEN=./github-token
```

Key Vault: set `keyVault.enabled: true` and list `objects` (`alias` = file name, `objectName` =
Key Vault secret name). The chart then renders a SecretProviderClass.

## Values

| Key | Default | Meaning |
|---|---|---|
| `image.repository`, `image.digest`, `image.tag`, `image.target` | `…/remedy-agent`, `""`, `""`, `runtime` | Tag is `<appVersion>-<target>` unless set. Digest wins. |
| `missions.<name>.schedule`, `timeZone`, `suspend`, `config` | required, `Etc/UTC`, `false` | `config` is the mission YAML; `config.mission` must equal the key. |
| `secrets.existingSecret`, `secrets.keys` | `""`, `[]` | Keys from: SONAR_TOKEN, SONAR_SCAN_TOKEN, GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID, GITHUB_APP_KEY, GITHUB_TOKEN, GITLAB_TOKEN, LLM_API_KEY, API_TOKEN |
| `serviceAccount.workloadIdentity` | disabled | Adds the client-id annotation. Enabling the pod label may mount the projected token into every container, the sidecar included. Check this on your cluster before enabling it. |
| `podSecurity.agentUid`, `sidecarUid`, `fsGroup` | 10001, 10002, 10000 | Both containers can write `/work` through the shared group. |
| `jobs.activeDeadlineSeconds` | 7200 | Hard stop for one run. The chart refuses a value under `budget.minutes_per_run` plus 10 minutes. |
| `jobs.terminationGracePeriodSeconds` | 300 | Time to delete the temporary Sonar project after a stop. Spot nodes give less. |
| `networkPolicy.egress` | `[]` (DNS only) | CIDR and port rules for GitHub, SonarQube and the LLM endpoint. |
| `cilium.enabled`, `cilium.egressFqdns` | off | FQDN egress through a CiliumNetworkPolicy (Cilium only; 443/TCP). Yarn 2 and later need `repo.yarnpkg.com`. |
| `telemetry.otlpEndpoint`, `environment` | `""` | Sets OTEL_* variables. Prompt capture stays off unless a mission sets `telemetry.capture_content`. |
| `serve.enabled` | off | One ClusterIP Deployment with the HTTP API, and MCP at `/mcp`. Needs the `API_TOKEN` secret. One replica: run state lives in the pod. |

`values.schema.json` is strict: unknown keys fail `helm lint`.

## Hardening

- Pod Security "restricted" fields on both containers: non-root uids, `readOnlyRootFilesystem`,
  `drop: [ALL]`, `RuntimeDefault` seccomp, `automountServiceAccountToken: false`,
  `shareProcessNamespace: false`.
- `backoffLimit: 0`. Exit 2 (config) and exit 1 (run failed) do not retry, and
  neither does a node drain: a new pod would start with a new budget. The next schedule tries again.
- `concurrencyPolicy: Forbid`, so two runs of one mission never overlap.
- The sidecar's socket is group-writable (0660), so the agent can connect and nothing outside the pod can.

## GKE

See `values-examples/gke.yaml`. Two things differ from other clusters:

- **DNS.** With NodeLocal DNSCache or Cloud DNS, pods ask a link-local address and not the `kube-dns`
  pods, so the network policy must allow it. Autopilot always uses NodeLocal DNSCache.
- **Disk on Autopilot.** A container that asks for nothing gets 1 GiB, and the checkout, the installed
  packages and the scanner need more. Set `ephemeral-storage` for both containers.

For sizes and time limits of a large repository see
[the deployment guide](../../../docs/deploy.md#large-repositories).

## Known limits

- The chart cannot prove that the sidecar has no secrets beyond what it renders. The tests check
  the rendered output when `helm` is available.
- `secrets.keys` files are 0440. Kubernetes applies `fsGroup` to secret volumes, so 0400 would be
  unreadable by uid 10001.
- The Key Vault CSI driver's file mode is not set by this chart (the provider default applies). The
  sidecar does not mount the volume, so only the agent can read those files.
