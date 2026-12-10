"""Talks to the driver on the browser host, over SSH or as a local subprocess."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from importlib import resources
from pathlib import Path

from hbrowser.config import Config

REMOTE_DIR = "~/.local/share/hbrowser"
REMOTE_DRIVER = f"{REMOTE_DIR}/driver.py"


class ClientError(Exception):
    pass


class DriverFailed(ClientError):
    """The driver already printed why; the client only passes its exit code on."""

    def __init__(self, returncode: int):
        super().__init__(f"the driver exited with {returncode}")
        self.returncode = returncode


def driver_source() -> Path:
    return Path(str(resources.files("hbrowser") / "driver" / "hbrowser_driver.py"))


def packaged_protocol() -> str:
    match = re.search(r"^PROTOCOL_VERSION = (\d+)$", driver_source().read_text(encoding="utf-8"), re.MULTILINE)
    return match.group(1)


def remote_path(path: str) -> str:
    """Quote a path for the remote shell, keeping a leading ~/ relative to the remote home."""
    if path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    return shlex.quote(path)


def ssh_argv(config: Config, command: str, tty: bool = False) -> list[str]:
    host = config.host
    return [
        "ssh",
        *(["-t"] if tty else []),
        "-i", str(Path(host.identity_file).expanduser()),
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", f"StrictHostKeyChecking={host.host_key_policy}",
        "-o", f"ConnectTimeout={host.connect_timeout}",
        "-p", str(host.port),
        f"{host.user}@{host.address}",
        *([command] if command else []),
    ]  # fmt: skip


class Client:
    def __init__(self, config: Config, context: str, selector_supplied: bool, environ: dict[str, str] | None = None):
        self.config = config
        self.context = context
        self.selector_supplied = selector_supplied
        self.environ = dict(os.environ if environ is None else environ)
        self.local = config.host.transport == "local"

    def shell(self, command: str, stdin: bytes | None = None, capture: bool = False) -> subprocess.CompletedProcess:
        """Run a shell command on the browser host."""
        argv = ["sh", "-c", command] if self.local else ssh_argv(self.config, command)
        return subprocess.run(
            argv,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            stdout=subprocess.PIPE if capture else None,
        )

    def python(self) -> str:
        configured = self.config.browser_host.python
        if self.local and configured == "python3":
            return shlex.quote(sys.executable)
        return remote_path(configured)

    def driver_path(self) -> str:
        return shlex.quote(str(driver_source())) if self.local else remote_path(REMOTE_DRIVER)

    def driver_env(self) -> dict[str, str]:
        """Settings the driver takes as HBROWSER_* variables; it reads no config file."""
        host, client = self.config.browser_host, self.config.client
        env = {
            "HBROWSER_CDP_TIMEOUT": str(client.cdp_timeout),
            "HBROWSER_MAX_CHROME": str(host.max_chrome),
            "HBROWSER_KEYMAP": host.keymap,
            "HBROWSER_GEOMETRY": host.geometry,
            "HBROWSER_INPUT_PAUSE_MS": str(host.input_pause_ms),
            "HBROWSER_CHROME_BIN": host.chrome_bin,
            "HBROWSER_CHROME_FLAGS": json.dumps(list(host.chrome_flags)),
        }
        if "HBROWSER_PORT" in self.environ:
            env["HBROWSER_PORT"] = self.environ["HBROWSER_PORT"]
        return env

    def driver_command(self, args: list[str]) -> str:
        assignments = " ".join(f"{name}={shlex.quote(value)}" for name, value in self.driver_env().items())
        selector = ["--context", self.context] if self.selector_supplied or self.context.lower() != "default" else []
        arguments = " ".join(shlex.quote(arg) for arg in [*selector, *args])
        return (
            f"env -u HBROWSER_CONTEXT -u HBROWSER_PORT {assignments} {self.python()} {self.driver_path()} {arguments}"
        )

    def driver(self, *args: str, stdin: str | None = None, capture: bool = False) -> subprocess.CompletedProcess:
        data = None if stdin is None else stdin.encode()
        return self.shell(self.driver_command(list(args)), stdin=data, capture=capture)

    def driver_output(self, *args: str, stdin: str | None = None) -> str:
        result = self.driver(*args, stdin=stdin, capture=True)
        if result.returncode != 0:
            raise DriverFailed(result.returncode)
        return result.stdout.decode()

    def remote_protocol(self) -> str:
        result = self.shell(f"{self.python()} {self.driver_path()} protocol-version 2>/dev/null", capture=True)
        if not self.local and result.returncode == 255:
            # 255 is ssh's own failure, not the driver's: provisioning would fail the same way.
            host = self.config.host
            raise ClientError(f"could not reach {host.user}@{host.address} over SSH; run `hbrowser doctor`")
        return result.stdout.decode().strip()

    def provision(self) -> None:
        """Copy the driver to the browser host over stdin and swap it in once it runs."""
        if self.local:
            return
        final, temporary = remote_path(REMOTE_DRIVER), remote_path(f"{REMOTE_DRIVER}.{os.getpid()}.tmp")
        command = (
            f"install -d -m 700 {remote_path(REMOTE_DIR)} && cat > {temporary} && "
            f"{self.python()} {temporary} protocol-version >/dev/null && mv {temporary} {final} || "
            f"{{ rm -f {temporary}; exit 1; }}"
        )
        if self.shell(command, stdin=driver_source().read_bytes()).returncode != 0:
            raise ClientError(
                "could not provision the driver; run `hbrowser doctor` to see what the browser host is missing"
            )

    def ensure_driver(self) -> None:
        if not self.local and self.remote_protocol() != packaged_protocol():
            self.provision()

    def screenshot(self, target: str, output: Path) -> None:
        remote = self.driver_output("shot-auto", target).strip()
        quoted = shlex.quote(remote)
        try:
            image = self.shell(f"cat {quoted}", capture=True)
            if image.returncode != 0:
                raise ClientError(f"could not read the screenshot {remote} from the browser host")
            try:
                output.write_bytes(image.stdout)
            except OSError as exc:
                raise ClientError(f"could not write {output}: {exc.strerror}") from None
        finally:
            self.shell(f"rm -f {quoted}")

    def manifest(self) -> dict:
        return json.loads(self.driver_output("context", "show", self.context))

    def view_command(self) -> str:
        """How a person can watch this context's screen."""
        vnc = self.manifest().get("vnc")
        if not vnc:
            return "this context is on the physical screen of the browser host"
        if self.local:
            return f"connect a VNC client to {vnc}"
        port = vnc.rsplit(":", 1)[1]
        host = self.config.host
        tunnel = shlex.join(
            ["ssh", "-N", "-L", f"{port}:{vnc}", "-i", host.identity_file, "-p", str(host.port), f"{host.user}@{host.address}"]
        )  # fmt: skip
        return f"{tunnel}  # then connect a VNC client to localhost:{port}"
