"""Deployment test helpers: paths and a YAML loader that accepts CFN tags."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
CHART = DEPLOY / "helm" / "remedy-agent"
WORKFLOWS = ROOT / ".github" / "workflows"


class _CfnLoader(yaml.SafeLoader):
    """CFN intrinsics (!Ref, !Sub, !GetAtt...) become plain values for the tests."""


def _any_tag(loader: yaml.SafeLoader, tag_suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)  # type: ignore[arg-type]


_CfnLoader.add_multi_constructor("!", _any_tag)


def load_yaml(path: Path) -> Any:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_CfnLoader)


def load_all(path: Path) -> list[Any]:
    return [
        d
        for d in yaml.load_all(path.read_text(encoding="utf-8"), Loader=_CfnLoader)
        if d is not None
    ]


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")
