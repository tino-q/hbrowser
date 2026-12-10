"""Checks an installation and names the exact thing that is missing."""

from __future__ import annotations

import json
import os
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path

from hbrowser.client import REMOTE_DRIVER, Client, packaged_protocol
from hbrowser.config import Config

# Runs on the browser host with only the standard library, before the driver is there.
PROBE = r"""
import importlib.util, json, os, pwd, shutil, subprocess, sys
chrome, driver = sys.argv[1], os.path.expanduser(sys.argv[2])
protocol = ""
if os.path.exists(driver):
    protocol = subprocess.run([sys.executable, driver, "protocol-version"], capture_output=True, text=True).stdout.strip()
sockets = "/tmp/.X11-unix"
print(json.dumps({
    "python": list(sys.version_info[:2]),
    "websocket": importlib.util.find_spec("websocket") is not None,
    "chrome": shutil.which(chrome),
    "tools": {name: shutil.which(name) is not None for name in ("Xvnc", "setxkbmap", "vncconfig", "xdotool")},
    "protocol": protocol,
    "login_users": sorted(u.pw_name for u in pwd.getpwall()
                          if 1000 <= u.pw_uid < 65000 and not u.pw_shell.endswith(("nologin", "false"))),
    "foreign_displays": sorted(name for name in (os.listdir(sockets) if os.path.isdir(sockets) else [])
                               if os.stat(os.path.join(sockets, name)).st_uid not in (0, os.getuid())),
}))
"""


@dataclass(frozen=True)
class Check:
    status: str  # ok | warn | fail
    name: str
    detail: str


def agent_checks(config: Config) -> list[Check]:
    checks = []
    if config.host.transport == "ssh":
        key = Path(config.host.identity_file).expanduser()
        if not key.exists():
            checks.append(
                Check("fail", "ssh key", f"{key} does not exist; create it: ssh-keygen -t ed25519 -f {key} -N ''")
            )
        elif stat.S_IMODE(key.stat().st_mode) & 0o077:
            checks.append(Check("fail", "ssh key", f"{key} is readable by others; fix it: chmod 600 {key}"))
        else:
            checks.append(Check("ok", "ssh key", str(key)))
    notifier = config.notifier
    if notifier.kind == "none":
        checks.append(Check("warn", "notifier", 'kind is "none": help-me will wait without telling anyone'))
    elif notifier.kind == "json" and notifier.url_file:
        path = Path(notifier.url_file).expanduser()
        if not path.exists():
            checks.append(Check("fail", "notifier", f"{path} does not exist"))
        elif stat.S_IMODE(path.stat().st_mode) & 0o077:
            checks.append(Check("fail", "notifier", f"{path} is readable by others; fix it: chmod 600 {path}"))
        else:
            checks.append(Check("ok", "notifier", f"json webhook from {path}"))
    elif notifier.kind == "json":
        status = "ok" if os.environ.get(notifier.url_env) else "fail"
        checks.append(Check(status, "notifier", f"json webhook from ${notifier.url_env}"))
    else:
        checks.append(Check("ok", "notifier", f"command {notifier.argv[0]}"))
    return checks


def host_checks(config: Config, facts: dict) -> list[Check]:
    host = config.browser_host
    version = ".".join(map(str, facts["python"]))
    checks = [
        Check("ok" if facts["python"] >= [3, 10] else "fail", "python", f"{version} on the browser host (3.10 or newer is required)"),
        Check("ok", "websocket-client", "importable")
        if facts["websocket"]
        else Check("fail", "websocket-client", "missing on the browser host; install it: sudo apt install python3-websocket"),
        Check("ok", "chrome", facts["chrome"])
        if facts["chrome"]
        else Check("fail", "chrome", f"{host.chrome_bin} is not on the PATH of the browser host; install Chrome or set [browser_host] chrome_bin"),
    ]  # fmt: skip
    missing = sorted(name for name, present in facts["tools"].items() if not present)
    if missing:
        checks.append(
            Check(
                "warn",
                "virtual screens",
                f"missing {', '.join(missing)}: sandboxes and set-display will not work; "
                "install: sudo apt install tigervnc-standalone-server tigervnc-common x11-xkb-utils xdotool",
            )
        )
    else:
        checks.append(Check("ok", "virtual screens", "Xvnc, setxkbmap, vncconfig and xdotool found"))
    if config.host.transport == "ssh":
        expected = packaged_protocol()
        if facts["protocol"] == expected:
            checks.append(Check("ok", "driver", f"protocol {expected}"))
        else:
            found = facts["protocol"] or "none"
            checks.append(
                Check(
                    "fail", "driver", f"protocol {found} on the browser host, {expected} here; run: hbrowser provision"
                )
            )
    # Xvnc listens on loopback without authentication: any local user can watch and control the screens.
    if len(facts["login_users"]) > 1:
        checks.append(Check("warn", "single user", f"several login users on the browser host ({', '.join(facts['login_users'])}); any of them can see the virtual screens"))  # fmt: skip
    elif facts["foreign_displays"]:
        checks.append(Check("warn", "single user", f"X displays owned by another user: {', '.join(facts['foreign_displays'])}"))  # fmt: skip
    else:
        checks.append(Check("ok", "single user", "one login user on the browser host"))
    return checks


def run(client: Client) -> list[Check]:
    config = client.config
    checks = agent_checks(config)
    command = f"{client.python()} - {shlex.quote(config.browser_host.chrome_bin)} {shlex.quote(REMOTE_DRIVER)}"
    probe = client.shell(command, stdin=PROBE.encode(), capture=True)
    if probe.returncode != 0:
        where = "the local machine" if client.local else f"{config.host.user}@{config.host.address}"
        checks.append(Check("fail", "browser host", f"could not run {config.browser_host.python} on {where} (exit {probe.returncode}); check the address, the key in authorized_keys and that Python 3 is installed"))  # fmt: skip
        return checks
    checks.append(Check("ok", "browser host", "reachable"))
    return checks + host_checks(config, json.loads(probe.stdout))


def report(checks: list[Check]) -> int:
    for check in checks:
        print(f"{check.status.upper():4}  {check.name}: {check.detail}")
    return 1 if any(check.status == "fail" for check in checks) else 0
