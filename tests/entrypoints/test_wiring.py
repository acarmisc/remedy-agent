from __future__ import annotations

from remedy.entrypoints.wiring import _model_checks
from tests.core import fakes


def test_the_model_does_not_repeat_the_test_suite() -> None:
    both = fakes.mission(verify={"build": ["tsc"], "test": ["jest"]})
    assert set(_model_checks(both)) == {"build"}
    only_tests = fakes.mission(verify={"build": [], "test": ["jest"]})
    assert set(_model_checks(only_tests)) == {"test"}
