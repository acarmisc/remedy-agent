"""The plain manifests: missions load, and the pod is the one the Helm chart renders."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from remedy.config.loader import load_mission, load_missions
from remedy.config.models import Mode
from tests.deploy._files import CHART, DEPLOY, ROOT, load_yaml, read_text

MANIFESTS = DEPLOY / "kubernetes"
SHARED = {"work", "socket"}


def _pod() -> dict[str, Any]:
    job = load_yaml(MANIFESTS / "base/cronjob.yaml")["spec"]["jobTemplate"]["spec"]
    spec: dict[str, Any] = job["template"]["spec"]
    return spec


def _mission(folder: str, tmp_path: Path) -> Path:
    shutil.copy(MANIFESTS / folder / "main.yaml", tmp_path)
    return load_missions(tmp_path)["main"]


@pytest.mark.parametrize(
    ("folder", "mode"),
    [
        ("report", Mode.REPORT),
        ("propose", Mode.PROPOSE),
        ("propose-gitlab", Mode.PROPOSE),
    ],
)
def test_missions_load_and_use_the_sidecar(
    folder: str, mode: Mode, tmp_path: Path
) -> None:
    mission = load_mission(_mission(folder, tmp_path)).mission
    assert mission.mode is mode
    assert mission.verify.isolation == "sidecar"
    socket = _pod()["initContainers"][0]["args"][2]
    assert mission.verify.sidecar_socket == socket


def test_the_sandbox_shares_only_the_checkout_and_the_socket() -> None:
    pod = _pod()
    sandbox, agent = pod["initContainers"][0], pod["containers"][0]
    mounts = [{m["name"] for m in c["volumeMounts"]} for c in (sandbox, agent)]
    assert mounts[0] & mounts[1] == SHARED
    assert {e["name"] for e in sandbox["env"]} == {"HOME", "REMEDY_WORK_DIR"}
    assert "envFrom" not in sandbox
    users = {c["securityContext"]["runAsUser"] for c in (sandbox, agent)}
    assert len(users) == 2 and 0 not in users


def test_nothing_starts_by_itself_and_the_version_is_the_released_one() -> None:
    assert load_yaml(MANIFESTS / "base/cronjob.yaml")["spec"]["suspend"] is True
    (image,) = load_yaml(MANIFESTS / "base/kustomization.yaml")["images"]
    version = load_yaml(CHART / "Chart.yaml")["appVersion"]
    assert image["newTag"] == f"{version}-runtime"


@pytest.mark.parametrize("folder", ["report", "propose", "propose-gitlab"])
def test_the_job_outlives_the_budget(folder: str, tmp_path: Path) -> None:
    budget = load_mission(_mission(folder, tmp_path)).mission.budget
    job = load_yaml(MANIFESTS / "base/cronjob.yaml")["spec"]["jobTemplate"]["spec"]
    assert job["activeDeadlineSeconds"] >= budget.minutes_per_run * 60 + 600


def test_no_failure_starts_a_second_run() -> None:
    """A new pod has a new budget: a run that fills its node would repeat and pay."""
    plain = read_text(MANIFESTS / "base/cronjob.yaml")
    chart = read_text(CHART / "templates/cronjob-mission.yaml")
    for text in (plain, chart):
        assert "backoffLimit: 0" in text
        assert "action: Ignore" not in text


@pytest.mark.parametrize("name", ["deploy.md", "go-live.md", "observability.md"])
def test_links_in_the_guides_exist(name: str) -> None:
    guide = ROOT / "docs" / name
    for link in re.findall(r"\]\(([^)#]+)\)", read_text(guide)):
        assert "://" in link or (guide.parent / link).exists(), link


@pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="SKIPPED, not passed: helm is absent, drift from the chart is unverified",
)
def test_the_pod_is_the_one_the_chart_renders() -> None:
    values = CHART / "values-examples/gke.yaml"
    out = subprocess.run(
        ["helm", "template", "remedy", str(CHART), "-f", str(values)],
        check=True,
        capture_output=True,
        text=True,
    )
    docs = [d for d in yaml.safe_load_all(out.stdout) if d]
    (job,) = [d for d in docs if d["kind"] == "CronJob"]
    assert _comparable(_pod()) == _comparable(
        job["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    )


def _comparable(pod: dict[str, Any]) -> dict[str, Any]:
    """Leaves out what differs on purpose: image, mission name and secrets list."""
    containers = []
    for container in pod["initContainers"] + pod["containers"]:
        kept = {
            k: v for k, v in container.items() if k not in ("image", "imagePullPolicy")
        }
        kept["args"] = ["MISSION" if a == "first-fixes" else a for a in kept["args"]]
        kept["args"] = ["MISSION" if a == "main" else a for a in kept["args"]]
        kept["env"] = [e for e in kept["env"] if not e["name"].endswith("_FILE")]
        containers.append(kept)
    volumes = [v for v in pod["volumes"] if v["name"] not in ("missions", "secrets")]
    rest = {
        k: v
        for k, v in pod.items()
        if k not in ("containers", "initContainers", "volumes")
    }
    return rest | {"all": containers, "volumes": volumes}
