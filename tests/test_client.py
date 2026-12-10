"""How the client reaches the browser host: the exact SSH command and what it sends."""

import shlex
import subprocess
from pathlib import Path

import pytest

from hbrowser import cli
from hbrowser.client import Client, ClientError, packaged_protocol, ssh_argv
from hbrowser.config import BrowserHost, Config, Host
from hbrowser.config import Client as ClientSettings

SSH_HOST = Host(address="192.0.2.10", identity_file="/keys/agent_ed25519")
SSH_PREFIX = [
    "ssh", "-i", "/keys/agent_ed25519", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=12", "-p", "22", "hbrowser@192.0.2.10",
]  # fmt: skip


class Recorder:
    """Stands in for subprocess.run and answers like the browser host would."""

    def __init__(self, stdout: bytes = b"", returncode: int = 0):
        self.calls = []
        self.stdout = stdout
        self.returncode = returncode

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, self.returncode, stdout=self.stdout)


@pytest.fixture
def recorder(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(subprocess, "run", recorder)
    return recorder


def test_ssh_uses_the_dedicated_key_and_verifies_the_host_and_nothing_else():
    assert ssh_argv(Config(host=SSH_HOST), "true") == [*SSH_PREFIX, "true"]


def test_accept_new_is_the_only_other_host_key_policy():
    argv = ssh_argv(Config(host=Host(address="192.0.2.10", host_key_policy="accept-new")), "true")
    assert "StrictHostKeyChecking=accept-new" in argv


def test_the_driver_gets_its_settings_as_environment_and_every_argument_quoted(recorder):
    config = Config(host=SSH_HOST, browser_host=BrowserHost(keymap="de", max_chrome=4, chrome_flags=("--lang=de",)))
    Client(config, "Work", True, environ={}).driver("eval", "-", "it's a target", stdin="1+1")
    argv, kwargs = recorder.calls[0]
    assert argv[:-1] == SSH_PREFIX
    assert kwargs["input"] == b"1+1"
    words = shlex.split(argv[-1].replace('"$HOME"/', "HOME/"))
    assert words[:5] == ["env", "-u", "HBROWSER_CONTEXT", "-u", "HBROWSER_PORT"]
    assert {"HBROWSER_KEYMAP=de", "HBROWSER_MAX_CHROME=4", 'HBROWSER_CHROME_FLAGS=["--lang=de"]'} <= set(words)
    assert words[-7:] == [
        "python3",
        "HOME/.local/share/hbrowser/driver.py",
        "--context",
        "Work",
        "eval",
        "-",
        "it's a target",
    ]


def test_the_default_context_is_not_named_unless_the_caller_selected_it(recorder):
    Client(Config(host=SSH_HOST), "default", False, environ={}).driver("targets")
    Client(Config(host=SSH_HOST), "default", True, environ={}).driver("targets")
    assert "--context" not in recorder.calls[0][0][-1]
    assert "--context default targets" in recorder.calls[1][0][-1]


def test_provision_sends_the_driver_over_stdin_and_swaps_it_in_only_if_it_runs(recorder):
    Client(Config(host=SSH_HOST), "default", False, environ={}).provision()
    argv, kwargs = recorder.calls[0]
    command = argv[-1]
    assert argv[0] == "ssh" and len(recorder.calls) == 1
    assert "PROTOCOL_VERSION = " in kwargs["input"].decode()
    assert 'cat > "$HOME"/.local/share/hbrowser/driver.py.' in command
    assert "protocol-version >/dev/null && mv " in command
    assert command.endswith("|| { rm -f " + command.split("cat > ")[1].split(" ")[0] + "; exit 1; }")


def test_the_driver_is_provisioned_only_when_the_protocol_differs(monkeypatch):
    for answer, expected_calls in ((packaged_protocol().encode() + b"\n", 1), (b"1\n", 2), (b"", 2)):
        recorder = Recorder(stdout=answer)
        monkeypatch.setattr(subprocess, "run", recorder)
        Client(Config(host=SSH_HOST), "default", False, environ={}).ensure_driver()
        assert len(recorder.calls) == expected_calls


def test_an_ssh_failure_is_reported_as_such_instead_of_provisioning(monkeypatch):
    recorder = Recorder(returncode=255)
    monkeypatch.setattr(subprocess, "run", recorder)
    with pytest.raises(ClientError, match="could not reach hbrowser@192.0.2.10 over SSH"):
        Client(Config(host=SSH_HOST), "default", False, environ={}).ensure_driver()
    assert len(recorder.calls) == 1


def test_the_local_transport_runs_the_packaged_driver_without_ssh(recorder):
    Client(Config(host=Host(transport="local")), "default", False, environ={}).driver("targets")
    argv, _ = recorder.calls[0]
    assert argv[:2] == ["sh", "-c"]
    assert str(Path("hbrowser") / "driver" / "hbrowser_driver.py") in argv[2]


def test_the_view_command_is_an_ssh_tunnel_to_the_loopback_vnc_port(monkeypatch):
    monkeypatch.setattr(subprocess, "run", Recorder(stdout=b'{"display": ":50", "vnc": "127.0.0.1:5950"}'))
    command = Client(Config(host=SSH_HOST), "sbx-abcd1234", True, environ={}).view_command()
    assert command.startswith("ssh -N -L 5950:127.0.0.1:5950 -i /keys/agent_ed25519 -p 22 hbrowser@192.0.2.10")
    monkeypatch.setattr(subprocess, "run", Recorder(stdout=b'{"display": ":0"}'))
    assert "physical screen" in Client(Config(host=SSH_HOST), "default", False, environ={}).view_command()


class TestSelection:
    config = Config(host=Host(transport="local"), client=ClientSettings(default_context="team"))

    def test_the_flag_wins_over_the_environment_and_the_config(self):
        assert cli.select_context(["-c", "A", "targets"], {"HBROWSER_CONTEXT": "B"}, self.config) == (
            "A",
            True,
            True,
            ["targets"],
        )
        assert cli.select_context(["targets"], {"HBROWSER_CONTEXT": "B"}, self.config) == (
            "B",
            True,
            False,
            ["targets"],
        )
        assert cli.select_context(["targets"], {}, self.config) == ("team", False, False, ["targets"])


def test_host_commands_and_sandbox_reject_a_context_flag(installation):
    for command in (["provision"], ["doctor"], ["sandbox", "list"], ["done", "work"]):
        result = installation.run("-c", "work", *command)
        assert result.returncode == 2, command
        assert "-c" in result.stderr or "usage" in result.stderr


def test_an_exported_sandbox_context_does_not_get_in_the_way_of_sandbox_commands(installation):
    installation.env["HBROWSER_CONTEXT"] = "sbx-abcd1234"
    assert installation.ok("sandbox", "list") == ""


def test_shell_commands_are_refused_unless_enabled(installation):
    for command in (["run", "echo reached"], ["shell"], ["-c", "work", "xrun", "echo reached"]):
        result = installation.run(*command)
        assert result.returncode == 1, command
        assert "allow_shell" in result.stderr and "reached" not in result.stdout
    installation.write_config(allow_shell=True)
    assert installation.ok("run", "echo reached") == "reached\n"
