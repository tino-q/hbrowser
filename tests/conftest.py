from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).parent


class Installation:
    """A config file plus isolated driver state, driven through the real CLI."""

    def __init__(self, root: Path):
        self.root = root
        self.config = root / "client.toml"
        self.env = {
            **os.environ,
            "HBROWSER_CONFIG": str(self.config),
            "HBROWSER_STATE_DIR": str(root / "state"),
            "HBROWSER_PROFILE_ROOT": str(root / "profiles"),
            "HBROWSER_SANDBOX_ROOT": str(root / "sandboxes"),
            "HBROWSER_DEFAULT_DATA_DIR": str(root / "profiles" / "default"),
            "HBROWSER_FAKE_PYTHON": sys.executable,
        }
        self.env.pop("HBROWSER_CONTEXT", None)
        self.env.pop("HBROWSER_PORT", None)
        self.write_config()

    def write_config(
        self,
        extra: str = "",
        allow_shell: bool = False,
        help_max_unattended: str = "15m",
        chrome_bin: str | None = None,
    ) -> None:
        self.config.write_text(
            f"""
[host]
transport = "local"

[client]
allow_shell = {str(allow_shell).lower()}
help_max_unattended = "{help_max_unattended}"

[browser_host]
chrome_bin = "{chrome_bin or TESTS / "fake-chrome"}"
input_pause_ms = 0
{extra}
""",
            encoding="utf-8",
        )

    def popen(self, *args: str, **kwargs) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-m", "hbrowser.cli", *args],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **kwargs,
        )

    def run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "hbrowser.cli", *args],
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def ok(self, *args: str) -> str:
        result = self.run(*args)
        assert result.returncode == 0, result.stderr
        return result.stdout


@pytest.fixture
def installation(tmp_path):
    return Installation(tmp_path)


@pytest.fixture
def browser(installation):
    """A running context named `work`, backed by the fake CDP endpoint."""
    installation.ok("context", "create", "work")
    yield installation
    installation.run("-c", "work", "stop")
