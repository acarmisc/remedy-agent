# remedy-agent on Amazon Bedrock AgentCore

`template.yaml` deploys one `AWS::BedrockAgentCore::Runtime` in VPC mode, a least-privilege
execution role, an EventBridge Scheduler schedule per mission, and a dead-letter queue.

Confirmed against the AWS CloudFormation reference: `AgentRuntimeName` (pattern
`[a-zA-Z][a-zA-Z0-9_]{0,47}`), `AgentRuntimeArtifact.ContainerConfiguration.ContainerUri`,
`NetworkConfiguration` with `NetworkMode: VPC` and `NetworkModeConfig.{SecurityGroups,Subnets}`,
`ProtocolConfiguration` (`HTTP | MCP | A2A | AGUI`), `EnvironmentVariables` and `RoleArn`.

## Deploy

```sh
aws cloudformation deploy \
  --stack-name remedy-agent \
  --template-file deploy/agentcore/template.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
    ImageUri=123456789012.dkr.ecr.eu-west-1.amazonaws.com/remedy-agent@sha256:<digest> \
    EcrRepositoryName=remedy-agent \
    SubnetIds=subnet-aaa,subnet-bbb \
    SecurityGroupIds=sg-ccc \
    SonarReadTokenSecretArn=arn:... SonarScanTokenSecretArn=arn:... \
    GithubTokenSecretArn=arn:... LlmApiKeySecretArn=arn:...
```

Use the digest that `mirror-ecr.yml` copied. Tags are rejected by the template.

## Limits and decisions

- **Secrets.** The CLI reads `SONAR_TOKEN`, `SONAR_SCAN_TOKEN`, `GITHUB_TOKEN` and `LLM_API_KEY` from AWS
  Secrets Manager through boto3, using the `REMEDY_<NAME>_SECRET_ID` variables that the template sets
  from the ARN parameters. The execution role may call `secretsmanager:GetSecretValue` on those
  ARNs only. A customer KMS key needs its own `kms:Decrypt` grant.
- **Health.** `/ping` must answer `HealthyBusy` while a run is active, and `/invocations` must answer
  at once. Both are CLI behaviour: the template cannot enforce them.
- **Isolation.** The sidecar pattern cannot run here. Missions must use `verify.isolation: process`
  or `uid`. Use `uid` with the `agentcore` image: it starts as root and drops to an
  unprivileged uid for every build and test command. With `process`, repository code runs as the
  agent and can read its credentials: use it only for repositories you fully trust. Sandboxed
  code also shares the network and, whatever the uid, can reach the runtime's metadata endpoint
  and so the execution role. Keep that role minimal. Kubernetes with the sidecar is stronger.
- **Missions.** The image holds none. Build a small derived image that copies them:
  `FROM <agentcore image>` and `COPY missions/ /etc/remedy/missions/`.
- **Scheduler timeout.** EventBridge Scheduler's universal targets wait for the response. A
  report on dev.to (<https://dev.to/aws-heroes/eventbridge-scheduler-dlqd-my-successful-invokes-4fhh>)
  describes Scheduler giving up after about 30 seconds and sending the invocation to the DLQ, even
  though the agent went on to finish. The runtime must return `accepted` at once and run the mission
  in the background. `retryAttempts` stays 0 so that a timed-out run is never started twice. Verify
  the timeout behaviour in your account.
- **Scheduler target.** `arn:aws:scheduler:::aws-sdk:bedrockagentcore:invokeAgentRuntime` and the
  input field names (`AgentRuntimeArn`, `RuntimeSessionId`, `Payload`) are written from the
  AWS SDK naming convention. They are **not verified** against the current Scheduler docs. The fixed
  `RuntimeSessionId` means every scheduled run shares one session; change that if the runtime pins
  state to a session.
- **Observability.** `DISABLE_ADOT_OBSERVABILITY=true` is set by default, so the runtime's own ADOT
  auto-instrumentation does not duplicate remedy's OTLP spans. Confirm the flag's effect in your region.
- **Paths.** `/tmp/remedy/work` and `/tmp/remedy/private-state` assume a writable `/tmp` in the runtime.
  AgentCore runs one container, so checkouts and private state share a container but not a process
  boundary: use `verify.isolation: process` or `uid`, as above.
- **Execution role.** The network-interface actions use `Resource: "*"`. The ENI ARNs were not
  confirmed, so that statement is broader than it should be.

## Not done

Nothing has been deployed. `cfn-lint` was not available in the authoring environment. The template was
checked only by parsing it with an intrinsic-tag-aware loader (`tests/deploy`).
