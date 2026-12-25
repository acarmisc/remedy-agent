# Go live

How to move from a first run to every night, and how to stop. Install first with the
[deployment guide](deploy.md). Commands assume the plain manifests: namespace and CronJob `remedy`.

## Before the first pull request

- [ ] SonarSource has confirmed the use in writing. See [the licence note](decisions/0003-sonar-licence.md).
- [ ] [What is not verified yet](decisions/0001-verification-status.md) is acceptable to you.
- [ ] `setup`, `build` and `test` pass on the base branch in a clean checkout.
- [ ] CPU, memory, disk and time fit the repository. See [large repositories](deploy.md#large-repositories).
- [ ] The cluster enforces the network policy. Repository code shares the pod's network and can reach
      every address on port 443, private ones included. Narrow `0.0.0.0/0` if you can.
- [ ] The base branch is protected: no direct push, and the agent's user cannot merge.
- [ ] CI secrets are protected. Pipelines on the agent's branches run code that a model wrote. On GitLab this
      includes the variables **inherited from groups and from the server**, not only the project's own. Check
      also what `CI_JOB_TOKEN` can reach, and that these pipelines do not use runners with deployment access.
- [ ] `fix.protected_paths` lists the shared settings and scripts that the pipeline runs and that have no usual
      name, such as files behind `extends`, `include: local` or `script:`.
- [ ] One person owns the agent, and a named team reviews its pull requests.

## Tokens

One token per purpose, for a service user, with an expiry date. Permissions are in the
[deployment guide](deploy.md#2-one-pull-request).

- `SONAR_TOKEN` only reads. Do not reuse the scan token for it.
- `SONAR_SCAN_TOKEN` can create projects on Community Build. Never use an administrator's token.
- The code host token covers one repository. On GitLab: project access token, role Developer.
- `LLM_API_KEY` has a spending limit at the gateway. This is the limit that holds if all else fails.

To rotate, create the new value, write the secret again with the command of the deployment guide, start one
run, then revoke the old value. The next pod reads the new secret. On GitLab **rotate** the token: a new one
is a new user, and the agent forgets its history. Rotation ends the old token at once, so suspend first.

## Steps

Move on only when every criterion holds. The numbers are a starting point; agree on your own.

| Step | Mission | Move on when |
|---|---|---|
| 1. Report | `mode: report`, started by hand | The issues listed are the ones you expect, and a person would fix them |
| 2. One issue | `propose`, one rule, `max_issues_per_run: 1`, `max_open_prs: 1`, by hand, on a test repository and then on the real one | 5 runs in a row end with a pull request or a clear reason. Nothing is left in Sonar or in the repository |
| 3. Every night | The same, with `suspend: false` | 10 nights without a failed run that you cannot explain. At least 8 of 10 pull requests merged without a change |
| 4. Wider | One change a week: 2 or 3 rules more, or `max_issues_per_run` 3, 5, 10, or `max_open_prs` 3 | The merge rate stays above 80% and reviews take less than 2 working days |

Go back one step when a merged change causes an incident, the merge rate falls below 60%, or reviews pile
up. Never raise `max_open_prs` above what the team reviews in two days.

Missions that share a repository but not the base branch need a different `delivery.branch_prefix` each. With the
same one, a pull request that is open or was refused on one base also blocks the issue on the other.

Set `suspend` in the file and apply it, so that the next `kubectl apply -k` does not change it back.
`concurrencyPolicy` covers only scheduled runs: before you start one by hand, check that none is active with
`kubectl -n remedy get jobs`.

## Review

Pull requests stay drafts until a person who knows the code has read them. The reviewer checks:

- the diff, and not only the evidence: repository code can falsify its own test output;
- that other open pull requests of the agent do not touch the same lines: each one is verified alone;
- that behaviour is the same, and that the fix does not hide the issue;
- the pipeline of the branch, which is independent of the agent's own checks.

Do not remove the hidden comment at the end of the description: it is how the agent knows what it already
proposed. Close a wrong one with a comment that says why. The owner reads those comments every week, and removes the
rules that give bad fixes.

## What to watch

| Signal | Where | Act when |
|---|---|---|
| Failed Jobs | `kubectl -n remedy get jobs`, or your cluster's alerts | Any. Use the [triage guide](../.agents/skills/triage-failed-run/SKILL.md) |
| Open drafts | The list of pull requests | Any older than two days. At `max_open_prs` the runs do nothing, and succeed |
| Time since the last success | `RemedyNoSuccessfulRun` | It fires |
| Cost | `RemedyCostSpike` and the gateway's own report | Above what you agreed. Set `model.prices` and `budget.usd_per_run` |
| Merged and closed pull requests | Dashboard | Below the criteria above |
| Memory and disk | `kubectl -n remedy top pod --containers`, evictions | Above 80% of a limit |

Alert on failed Jobs in your cluster before the first night: without a Collector nothing else can tell you. The
other alerts need the [Collector](observability.md#kubernetes).

## Pause at once

```sh
kubectl -n remedy patch cronjob remedy -p '{"spec":{"suspend":true}}'
kubectl -n remedy delete job --all
```

The first line stops new runs. **It does not stop a run that is active**; the second does, and deletes the logs
of earlier ones. The agent then has five minutes to delete its temporary Sonar project. Set
`suspend: true` in the file too.

If you suspect a leaked token or an attack, revoke the tokens first.

The team that owns the repository can stop the agent without cluster access: a `.remedy.yaml` with
`enabled: false` on the base branch. It counts from the next run.

## Roll back

- **A bad fix that was merged:** revert it like any other change, and remove the rule from the mission.
- **A bad mission:** restore the previous `main.yaml` from git and apply it.
- **A bad version:** set the previous `newTag` in
  [`base/kustomization.yaml`](../deploy/kubernetes/base/kustomization.yaml), apply, and start one run by hand.
  The agent stores nothing in the cluster, so there is no data to migrate.

## Clean up

After a normal stop nothing is left. After a killed pod, look for:

- **Sonar projects `tmp-remedy-...`.** The next `propose` run on Community Build that reaches its scan deletes
  those older than 24 hours. If you are not going to run it again, delete them by hand.
- **Sonar branches `remedy-verify-...`**, on Developer Edition and higher. The next `propose` run deletes them
  in the same way.
- **Branches `remedy/...` without a pull request.** Delete them: until then the agent skips those issues, and the
  run fails when no other issue is left.
- **The status issue** in the repository. Keep it while you use the agent: it remembers failed attempts.
