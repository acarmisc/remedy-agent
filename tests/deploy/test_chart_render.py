"""Rendered chart checks: the workspace sidecar holds no secret, token or state.

These need a `helm` binary. Without one the tests are SKIPPED, not passed: the rendered
chart is unverified in that case. The static checks in test_chart_static.py always run.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.deploy._files import CHART

HELM = shutil.which("helm")
pytestmark = pytest.mark.skipif(
    HELM is None,
    reason="SKIPPED, not passed: helm is absent, the rendered chart is unverified",
)

EXAMPLES = sorted((CHART / "values-examples").glob("*.yaml"))
SIDECAR_MOUNTS = {"work", "socket", "sandbox-home", "sandbox-tmp"}


def _render(values: Path | None) -> list[dict[str, Any]]:
    assert HELM is not None
    args = [HELM, "template", "remedy", str(CHART)]
    if values is not None:
        args += ["-f", str(values)]
    out = subprocess.run(args, check=True, capture_output=True, text=True, timeout=120)
    return [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]


def _pod_specs(docs: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    specs: list[tuple[str, dict[str, Any]]] = []
    for doc in docs:
        if doc.get("kind") == "CronJob":
            tpl = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            specs.append((doc["metadata"]["name"], tpl))
        elif doc.get("kind") == "Deployment":
            specs.append((doc["metadata"]["name"], doc["spec"]["template"]["spec"]))
    return specs


@pytest.mark.parametrize(
    "example", [None, *EXAMPLES], ids=lambda p: "defaults" if p is None else p.name
)
def test_workspace_sidecar_has_no_secret_token_or_state(example: Path | None) -> None:
    for name, spec in _pod_specs(_render(example)):
        assert spec.get("automountServiceAccountToken") is False, name
        assert spec.get("shareProcessNamespace") is False, name
        sidecars = [
            c for c in spec.get("initContainers", []) if c.get("name") == "workspace"
        ]
        assert len(sidecars) == 1, f"{name}: workspace sidecar missing"
        sidecar = sidecars[0]
        assert sidecar.get("restartPolicy") == "Always", name
        assert "envFrom" not in sidecar, name
        for env in sidecar.get("env", []):
            assert not str(env.get("name", "")).endswith("_FILE"), name
        mounts = {m["name"] for m in sidecar.get("volumeMounts", [])}
        assert mounts <= SIDECAR_MOUNTS, f"{name}: sidecar mounts {mounts}"
        agent = next(c for c in spec["containers"] if c["name"] == "agent")
        assert (
            sidecar["securityContext"]["runAsUser"]
            != agent["securityContext"]["runAsUser"]
        )
        assert sidecar["securityContext"]["readOnlyRootFilesystem"] is True, name


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_only_work_and_socket_are_shared_by_both_containers(example: Path) -> None:
    for name, spec in _pod_specs(_render(example)):
        sidecar = next(c for c in spec["initContainers"] if c["name"] == "workspace")
        agent = next(c for c in spec["containers"] if c["name"] == "agent")
        side = {m["name"] for m in sidecar["volumeMounts"]}
        ag = {m["name"] for m in agent["volumeMounts"]}
        assert side & ag == {"work", "socket"}, name
        assert "agent-tmp" not in side and "sandbox-tmp" not in ag, name


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_grace_period_and_deadline_fit_the_run_budget(example: Path) -> None:
    for name, spec in _pod_specs(_render(example)):
        assert spec["terminationGracePeriodSeconds"] == 300, name
    for doc in _render(example):
        if doc.get("kind") == "CronJob":
            assert doc["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"] >= 5460


@pytest.mark.parametrize(
    ("where", "minutes", "renders"),
    [
        ("config", 110, True),
        ("config", 111, False),
        ("defaults", 111, False),
    ],
)
def test_a_deadline_shorter_than_the_budget_fails_to_render(
    tmp_path: Path, where: str, minutes: int, renders: bool
) -> None:
    budget = {"budget": {"minutes_per_run": minutes}}
    config = {"mission": "smoke", "verify": {"isolation": "sidecar"}}
    config |= {"sonar": {"url": "https://sonar.example.com", "project": "p"}}
    config |= {"repo": {"slug": "a/b"}} | (budget if where == "config" else {})
    values: dict[str, Any] = {
        "missions": {"smoke": {"schedule": "0 6 * * *", "config": config}},
        "defaults": budget if where == "defaults" else {},
    }
    file = tmp_path / "values.yaml"
    file.write_text(yaml.safe_dump(values), encoding="utf-8")
    assert HELM is not None
    result = subprocess.run(
        [HELM, "template", "remedy", str(CHART), "-f", str(file)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert (result.returncode == 0) is renders, result.stderr
    assert renders or "activeDeadlineSeconds" in result.stderr


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_secret_volume_is_mounted_only_by_the_agent(example: Path) -> None:
    for name, spec in _pod_specs(_render(example)):
        for container in [*spec.get("initContainers", []), *spec["containers"]]:
            mounts = {m["name"] for m in container.get("volumeMounts", [])}
            if container["name"] != "agent":
                assert "secrets" not in mounts, (
                    f"{name}: {container['name']} mounts secrets"
                )


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_network_policy_is_default_deny(example: Path) -> None:
    policies = [d for d in _render(example) if d.get("kind") == "NetworkPolicy"]
    assert policies, "network policy is rendered by default"
    for policy in policies:
        assert policy["spec"]["policyTypes"] == ["Ingress", "Egress"]


def test_mission_without_sidecar_isolation_fails_to_render(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "missions:\n  smoke:\n    schedule: '0 6 * * *'\n"
        "    config:\n      mission: smoke\n"
        "      sonar: {url: 'https://sonar.example.internal', project: p}\n"
        "      repo: {slug: a/b}\n      verify: {isolation: process}\n",
        encoding="utf-8",
    )
    assert HELM is not None
    result = subprocess.run(
        [HELM, "template", "remedy", str(CHART), "-f", str(bad)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode != 0
    assert "isolation" in result.stderr
