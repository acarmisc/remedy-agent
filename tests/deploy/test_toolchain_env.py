"""The runner passes the runtime toolchain pins through to repository commands."""

from __future__ import annotations

from remedy.entrypoints.wiring import TOOLCHAIN_ENV


def test_toolchain_env_passes_rust_and_go_pins() -> None:
    assert {
        "JAVA_HOME",
        "RUSTUP_HOME",
        "RUSTUP_TOOLCHAIN",
        "GOTOOLCHAIN",
    } <= set(TOOLCHAIN_ENV)
