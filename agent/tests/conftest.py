"""Shared test setup: keep the suite hermetic from a developer's local agent/.env."""

from __future__ import annotations

from pathlib import Path

import pytest

from ijoms_agent import config


@pytest.fixture(autouse=True)
def no_local_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """load_settings() reads agent/.env when present; tests must never pick up local values."""
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "no-such.env")
