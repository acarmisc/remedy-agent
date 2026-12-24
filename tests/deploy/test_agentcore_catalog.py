"""AgentCore template and Backstage entry: rules that break silently."""

from __future__ import annotations

import re
from typing import Any

from tests.deploy._files import DEPLOY, ROOT, load_all, load_yaml

TEMPLATE = DEPLOY / "agentcore" / "template.yaml"


def _template() -> dict[str, Any]:
    loaded: dict[str, Any] = load_yaml(TEMPLATE)
    return loaded


def test_runtime_uses_vpc_mode_and_the_documented_properties() -> None:
    props = _template()["Resources"]["AgentRuntime"]["Properties"]
    assert props["NetworkConfiguration"]["NetworkMode"] == "VPC"
    assert set(props["NetworkConfiguration"]["NetworkModeConfig"]) == {
        "SecurityGroups",
        "Subnets",
    }
    assert "ContainerUri" in props["AgentRuntimeArtifact"]["ContainerConfiguration"]
    # The loader turns !Ref into the parameter name; the parameter defaults to HTTP.
    assert props["ProtocolConfiguration"] == "ProtocolVersion"
    assert _template()["Parameters"]["ProtocolVersion"]["Default"] == "HTTP"


def test_image_parameter_refuses_tags() -> None:
    pattern = _template()["Parameters"]["ImageUri"]["AllowedPattern"]
    digest = (
        "123456789012.dkr.ecr.eu-west-1.amazonaws.com/remedy-agent@sha256:" + "a" * 64
    )
    assert re.fullmatch(pattern, digest)
    assert (
        re.fullmatch(pattern, digest.replace("@sha256:" + "a" * 64, ":0.1.0")) is None
    )
    assert (
        re.fullmatch(pattern, digest.replace("@sha256:" + "a" * 64, ":latest")) is None
    )


def test_runtime_name_pattern_is_the_documented_one() -> None:
    pattern = _template()["Parameters"]["AgentRuntimeName"]["AllowedPattern"]
    assert pattern == "[a-zA-Z][a-zA-Z0-9_]{0,47}"
    assert re.fullmatch(pattern, "remedy-agent") is None  # hyphens are not allowed


def test_no_wildcard_actions_and_secrets_only_from_the_three_arns() -> None:
    text = (DEPLOY / "agentcore" / "template.yaml").read_text(encoding="utf-8")
    assert not re.search(r"Action:\s*\"?\*", text)
    statement = _template()["Resources"]["ExecutionRole"]["Properties"]["Policies"][0]
    secret_statements = [
        st
        for st in statement["PolicyDocument"]["Statement"]
        if "secretsmanager:GetSecretValue" in str(st.get("Action"))
    ]
    assert len(secret_statements) == 1
    assert secret_statements[0]["Resource"] == [
        "SonarReadTokenSecretArn",
        "SonarScanTokenSecretArn",
        "GithubTokenSecretArn",
        "LlmApiKeySecretArn",
    ]
    env = _template()["Resources"]["AgentRuntime"]["Properties"]["EnvironmentVariables"]
    for name in ("REMEDY_SONAR_SCAN_TOKEN_SECRET_ID", "REMEDY_GITHUB_TOKEN_SECRET_ID"):
        assert name in env


def test_scheduler_never_retries_a_run() -> None:
    schedules = [
        r
        for r in _template()["Resources"].values()
        if r.get("Type") == "AWS::Scheduler::Schedule"
    ]
    assert schedules
    for sched in schedules:
        assert sched["Properties"]["Target"]["RetryPolicy"]["MaximumRetryAttempts"] == 0


def test_catalog_entry_is_an_ai_agent_with_a_mission_field() -> None:
    doc = load_all(ROOT / "catalog-info.yaml")[0]
    assert doc["kind"] == "Component"
    assert doc["spec"]["type"] == "ai-agent"
    hire = doc["metadata"]["annotations"]["ai-agent.io/hire-schema"]
    assert '"name":"mission"' in hire
