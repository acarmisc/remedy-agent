from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from remedy.entrypoints.wiring import _model_checks, _warn_other_branch
from remedy.sources.client import SonarError
from tests.core import fakes


def test_the_model_does_not_repeat_the_test_suite() -> None:
    both = fakes.mission(verify={"build": ["tsc"], "test": ["jest"]})
    assert set(_model_checks(both)) == {"build"}
    only_tests = fakes.mission(verify={"build": [], "test": ["jest"]})
    assert set(_model_checks(only_tests)) == {"test"}


class BranchApi:
    def __init__(self, *branches: tuple[str, bool]) -> None:
        self.branches = [{"name": n, "isMain": main} for n, main in branches]

    def get(self, endpoint: str, params: Mapping[str, str | int] | None = None) -> Any:
        assert endpoint == "/api/project_branches/list"
        if not self.branches:
            raise SonarError("no permission", status=403)
        return {"branches": self.branches}

    def post(self, endpoint: str, data: Mapping[str, str]) -> Any:
        raise AssertionError("read only")


@pytest.mark.parametrize(
    ("branches", "configured", "warning"),
    [
        ([("main", True), ("develop", False)], None, "set sonar.branch to develop"),
        ([("main", True), ("develop", False)], "develop", ""),
        ([("main", False), ("develop", True)], None, ""),
        # Without branch analysis Sonar has one branch, whatever its name.
        ([("main", True)], None, ""),
        ([], None, "could not list the Sonar branches"),
    ],
)
def test_issues_of_another_branch_are_reported(
    caplog: pytest.LogCaptureFixture,
    branches: list[tuple[str, bool]],
    configured: str | None,
    warning: str,
) -> None:
    mission = fakes.mission(repo={"base": "develop"}, sonar={"branch": configured})
    _warn_other_branch(BranchApi(*branches), mission)
    assert warning in caplog.text
    assert bool(caplog.records) is bool(warning)
