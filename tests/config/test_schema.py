from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from remedy.config.models import Mission, RepoOverrides
from remedy.config.schema import TARGETS, main, render

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "schemas"


def test_committed_schemas_are_current() -> None:
    assert main(["--check", "--dir", str(SCHEMAS)]) == 0


def test_render_is_deterministic() -> None:
    assert render(Mission) == render(Mission)
    assert json.loads(render(RepoOverrides)) == RepoOverrides.model_json_schema()


def test_check_detects_stale_and_missing(tmp_path: Path) -> None:
    assert main(["--check", "--dir", str(tmp_path)]) == 1
    assert main(["--dir", str(tmp_path)]) == 0
    assert main(["--check", "--dir", str(tmp_path)]) == 0
    (tmp_path / "mission.schema.json").write_text("{}\n", encoding="utf-8")
    assert main(["--check", "--dir", str(tmp_path)]) == 1


def test_schema_files_are_written_for_every_target(tmp_path: Path) -> None:
    main(["--dir", str(tmp_path)])
    assert {p.name for p in tmp_path.iterdir()} == set(TARGETS)


@pytest.mark.parametrize(
    "instance",
    [
        {"enabled": True, "verify": {"test": []}},
        {"enabled": True, "allow_rules": ["python:S1"]},
    ],
)
def test_override_schema_rejects_non_narrowing_keys(
    instance: dict[str, object],
) -> None:
    schema = json.loads((SCHEMAS / "repo-overrides.schema.json").read_text("utf-8"))
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance, schema, cls=jsonschema.Draft202012Validator)


def test_mission_schema_rejects_typo_keys() -> None:
    schema = json.loads((SCHEMAS / "mission.schema.json").read_text("utf-8"))
    instance = {
        "mission": "demo",
        "sonar": {"url": "https://a.example.test", "project": "p"},
        "repo": {"slug": "acme/demo"},
        "selct": {},
    }
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance, schema, cls=jsonschema.Draft202012Validator)
