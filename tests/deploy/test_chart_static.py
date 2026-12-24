"""Chart checks that need no helm binary: they read the template text itself."""

from __future__ import annotations

import re

from tests.deploy._files import CHART, read_text

HELPERS = CHART / "templates" / "_helpers.tpl"
MOUNT = re.compile(r"- name: ([a-z-]+)\s*\n\s*mountPath:")


def _container_mounts() -> tuple[set[str], set[str]]:
    """Mount names of the sidecar and the agent, read from the shared pod template."""
    text = read_text(HELPERS)
    sidecar_part, _, rest = text.partition("\ncontainers:\n")
    agent_part, _, _ = rest.partition("\nvolumes:\n")
    sidecar = set(MOUNT.findall(sidecar_part.partition("initContainers:")[2]))
    agent = set(MOUNT.findall(agent_part))
    return sidecar, agent


def test_the_only_volumes_shared_by_both_containers_are_work_and_socket() -> None:
    sidecar, agent = _container_mounts()
    assert sidecar == {"work", "socket", "sandbox-home", "sandbox-tmp"}
    assert sidecar & agent == {"work", "socket"}


def test_the_sidecar_never_mounts_agent_state_secrets_or_missions() -> None:
    sidecar, _ = _container_mounts()
    assert not sidecar & {"secrets", "state", "missions", "defaults", "agent-tmp"}


def test_agent_and_sidecar_do_not_share_a_tmp_volume() -> None:
    sidecar, agent = _container_mounts()
    assert {"agent-tmp", "sandbox-tmp"} <= sidecar | agent
    assert "agent-tmp" not in sidecar
    assert "sandbox-tmp" not in agent


def test_helpers_define_the_sidecar_and_the_non_root_uids() -> None:
    text = read_text(HELPERS)
    assert "name: workspace" in text
    assert "restartPolicy: Always" in text
    assert "automountServiceAccountToken: false" in text
    assert "shareProcessNamespace: false" in text
    assert "readOnlyRootFilesystem: true" in text


def test_secret_files_are_never_world_readable() -> None:
    text = read_text(HELPERS)
    # 288 is 0440 in decimal. 0644 (420) would expose the secret to every uid.
    assert "defaultMode: 288" in text
    assert "defaultMode: 420" not in text


def test_sidecar_home_is_separate_and_the_agent_state_is_private() -> None:
    text = read_text(HELPERS)
    assert "value: /home/sandbox" in text
    assert "REMEDY_STATE_DIR" in text and "/var/lib/remedy" in text


def test_every_command_gets_the_missions_directory() -> None:
    cronjobs = read_text(CHART / "templates" / "cronjob-mission.yaml")
    janitor = read_text(CHART / "templates" / "cronjob-janitor.yaml")
    deployment = read_text(CHART / "templates" / "deployment.yaml")
    assert '"--missions-dir" "/etc/remedy/missions"' in cronjobs
    assert '"--missions-dir" "/etc/remedy/missions"' in janitor
    assert '"--missions-dir" "/etc/remedy/missions"' in deployment


def test_defaults_are_a_separate_configmap_not_inside_the_missions_directory() -> None:
    defaults = read_text(CHART / "templates" / "configmap-defaults.yaml")
    assert "defaults.yaml" in defaults
    assert "configmap-missions" not in defaults
    assert "/etc/remedy/defaults/defaults.yaml" in read_text(
        CHART / "templates" / "cronjob-mission.yaml"
    )


def test_mission_isolation_is_enforced_by_the_chart() -> None:
    assert '"sidecar"' in read_text(CHART / "templates" / "configmap-missions.yaml")


def test_chart_has_no_latest_image_and_no_plain_secret_env() -> None:
    assert "latest" not in read_text(CHART / "values.yaml")
    for template in (CHART / "templates").glob("*.yaml"):
        assert "value: {{ .Values.secrets" not in read_text(template)
