"""AgentCore entry script: clean env still reaches the toolchains, not credentials."""

from __future__ import annotations

from tests.deploy._files import DEPLOY, read_text

ENTRY = DEPLOY / "agentcore" / "entry.sh"


def test_clean_environment_passes_toolchain_locations_and_no_cargo_home() -> None:
    text = read_text(ENTRY)
    assert "env -i" in text
    assert 'PATH="$PATH"' in text
    assert 'HOME="$sandbox_home"' in text
    assert 'JAVA_HOME="${JAVA_HOME:-}"' in text
    assert 'RUSTUP_HOME="${RUSTUP_HOME:-}"' in text
    assert 'RUSTUP_TOOLCHAIN="${RUSTUP_TOOLCHAIN:-}"' in text
    assert 'GOTOOLCHAIN="${GOTOOLCHAIN:-}"' in text
    # Cargo's cache belongs to the sandbox HOME.
    assert "CARGO_HOME" not in text
