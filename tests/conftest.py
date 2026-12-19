"""Shared fixtures: isolated config dir (ambient env purged), no network."""

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Every test gets its own config dir; ambient env must not leak in."""
    monkeypatch.setenv("GITSMITH_CONFIG_DIR", str(tmp_path / "cfg"))
    for var in (
        "GITSMITH_URL",
        "GITSMITH_TOKEN",
        "GITSMITH_PROFILE",
        "GITSMITH_OUTPUT",
        "GITSMITH_LIMIT",
        "GITSMITH_VERBOSE",
        "GITSMITH_QUIET",
        "GITSMITH_NO_INPUT",
        "NO_COLOR",
        "CI",
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "cfg").mkdir(parents=True, exist_ok=True)
    return tmp_path / "cfg"
