"""hbrowser: persistent, human-assistable Chrome for AI agents, over SSH and CDP.

Usage:
  hbrowser context list [--all]              list contexts and their descriptions
  hbrowser context show <name>               print one context as JSON
  hbrowser context create <name> [--virtual-screen]
                                             create or reactivate a context and start it
  hbrowser context describe <name> --description <text>
  hbrowser context remove <name>             stop it and keep the profile
  hbrowser context set-display <name> [--view-only | --full | --off]
                                             give a stopped context its own virtual screen
  hbrowser [-c name] status | up [--force] | stop
  hbrowser [-c name] open <url>              new tab; prints "<target-id> <url>"
  hbrowser [-c name] targets                 one tab per line: "<target-id>  <title>  <url>"
  hbrowser [-c name] nav <url> <target>
  hbrowser [-c name] js '<expression>' <target>
  hbrowser [-c name] click '<selector>' <target>
  hbrowser [-c name] type '<text>' <target>  real key presses into the focused field
  hbrowser [-c name] key <key> <target>
  hbrowser [-c name] title | close | maximize | focus <target>
  hbrowser [-c name] cookies <url> [target]
  hbrowser [-c name] shot [file] <target>    save a PNG locally
  hbrowser sandbox start --owner <who> --purpose <what>
                                             throwaway Chrome on its own screen; prints its id
  hbrowser sandbox list | stop <sandbox-id>  stop deletes the profile
  hbrowser -c name help-me '<reason>' [--timeout 15m]
                                             notify a person and wait; exit 0 done, 3 timeout
  hbrowser -c name wait-human [--timeout 15m]  keep waiting on an existing request
  hbrowser done <name>                       the person's answer to help-me
  hbrowser vnc-info <name>                   how to watch that context's screen
  hbrowser -c name vnc-control on [minutes] | off | status
  hbrowser -c name xrun '<command>'          run a command on the context's own screen
  hbrowser run '<command>' | shell           on the browser host; both need allow_shell
  hbrowser provision | doctor | --version

The context comes from -c/--context, then HBROWSER_CONTEXT, then the config file.
Tab commands need a target id: take it from `open` or `targets`.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from hbrowser import __version__, doctor, notify
from hbrowser.client import Client, ClientError, DriverFailed, ssh_argv
from hbrowser.config import Config, ConfigError, load, parse_duration

HOST_WIDE = ("run", "shell", "provision", "doctor", "done", "vnc-info")
NEEDS_SHELL = ("run", "shell", "xrun")
TEXT_OVER_STDIN = {"nav": "nav", "js": "eval", "click": "click", "type": "type"}
ENSURE_DRIVER = ("context", "sandbox", "status", "stop", "up", "click", "type", "key", "maximize", "focus", "shot",
                 "vnc-control", "xrun", "help-me", "wait-human", "done", "vnc-info")  # fmt: skip


class UsageError(Exception):
    pass


def select_context(argv: list[str], environ: dict[str, str], config: Config) -> tuple[str, bool, bool, list[str]]:
    """Return (context, selector_supplied, from_cli, remaining argv)."""
    if argv and argv[0] in ("-c", "--context"):
        if len(argv) < 2:
            raise UsageError("hbrowser -c <context> <command>")
        return argv[1], True, True, argv[2:]
    if "HBROWSER_CONTEXT" in environ:
        return environ["HBROWSER_CONTEXT"], True, False, argv
    return config.client.default_context, False, False, argv


def help_timeout(args: list[str], config: Config, usage: str) -> int:
    if args and (len(args) != 2 or args[0] != "--timeout"):
        raise UsageError(usage)
    seconds = parse_duration(args[1] if args else "15m")
    cap = parse_duration(config.client.help_max_unattended)
    if not sys.stdin.isatty() and seconds > cap:
        # Nobody is at the terminal to interrupt a wait that will never be answered.
        print(f"hbrowser: no TTY, capping --timeout to {cap}s", file=sys.stderr)
        return cap
    return seconds


def help_me(client: Client, args: list[str]) -> int:
    usage = "hbrowser -c <name> help-me '<reason>' [--timeout 15m]"
    if not args:
        raise UsageError(usage)
    reason = args[0]
    seconds = help_timeout(args[1:], client.config, usage)
    client.driver_output("help-request", "-", str(seconds), stdin=reason)
    deadline = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(time.time() + seconds))
    try:
        # The message names a command, not the tunnel itself: the host, user and key
        # path of the browser host have no business in a third party's chat log.
        view_command = f"hbrowser vnc-info {client.context}"
        notify.send(client.config.notifier, notify.help_message(client.context, reason, deadline, view_command))
    except notify.NotifyError as exc:
        client.driver("help-cancel", capture=True)
        raise ClientError(f"could not notify anyone ({exc}); nothing is waiting") from exc
    return client.driver("help-wait", str(seconds)).returncode


def host_shell(client: Client, command: str | None) -> int:
    """`run` and `shell`: the caller's terminal stays attached."""
    if client.local:
        return subprocess.run(["sh", "-c", command] if command else [os.environ.get("SHELL", "sh")]).returncode
    return subprocess.run(ssh_argv(client.config, command or "", tty=command is None)).returncode


def dispatch(client: Client, command: str, args: list[str]) -> int:
    if command in ENSURE_DRIVER:
        client.ensure_driver()
    if command in ("context", "sandbox", "status", "stop", "up", "vnc-control", "targets"):
        return client.driver(command, *args).returncode
    if command in TEXT_OVER_STDIN:
        if not args:
            raise UsageError(f"hbrowser [-c name] {command} '<text>' <target>")
        return client.driver(TEXT_OVER_STDIN[command], "-", *args[1:2], stdin=args[0]).returncode
    if command == "open":
        if not args:
            raise UsageError("hbrowser [-c name] open <url>")
        return client.driver("new", args[0]).returncode
    if command in ("key", "close"):
        if not args:
            raise UsageError(f"hbrowser [-c name] {command} <{'key' if command == 'key' else 'target'}> ...")
        return client.driver(command, *args[:2]).returncode
    if command in ("title", "maximize", "focus"):
        return client.driver(command, *args[:1]).returncode
    if command == "cookies":
        return client.driver("cookies", *args[:2]).returncode
    if command == "shot":
        output, target = (args[0], args[1]) if len(args) > 1 else ("hbrowser-shot.png", args[0] if args else "")
        client.screenshot(target, Path(output))
        print(output)
        return 0
    if command == "xrun":
        if not args:
            raise UsageError("hbrowser -c <name> xrun '<command>'")
        return client.driver("xrun", "-", stdin=args[0]).returncode
    if command == "help-me":
        return help_me(client, args)
    if command == "wait-human":
        seconds = help_timeout(args, client.config, "hbrowser -c <name> wait-human [--timeout 15m]")
        return client.driver("help-wait", str(seconds)).returncode
    if command == "done":
        return client.driver("help-done").returncode
    if command == "vnc-info":
        manifest = client.manifest()
        print(
            f"display {manifest['display']}"
            + (f", VNC {manifest['vnc']} on the browser host" if "vnc" in manifest else "")
        )
        print(client.view_command())
        return 0
    if command == "run":
        if not args:
            raise UsageError("hbrowser run '<command>'")
        return host_shell(client, args[0])
    if command == "shell":
        return host_shell(client, None)
    if command == "provision":
        client.provision()
        print("local transport: the packaged driver is used as is" if client.local else "driver provisioned")
        return 0
    if command == "doctor":
        return doctor.report(doctor.run(client))
    raise ClientError(f"unknown command: {command} (see hbrowser --help)")


def run(argv: list[str], environ: dict[str, str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    if argv[0] == "--version":
        print(__version__)
        return 0
    config = load()
    context, selector_supplied, from_cli, rest = select_context(argv, environ, config)
    if not rest:
        raise UsageError("hbrowser -c <context> <command>")
    command, args = rest[0], rest[1:]
    if command in ("done", "vnc-info"):
        if from_cli or len(args) != 1:
            raise UsageError(f"hbrowser {command} <name>")
        context, selector_supplied, args = args[0], True, []
    elif command in HOST_WIDE and from_cli:
        raise UsageError(f"{command} applies to the whole browser host and takes no -c")
    elif command == "sandbox":
        if from_cli:
            raise UsageError("sandbox applies to the whole browser host and takes no -c")
        # An exported HBROWSER_CONTEXT=sbx-... must not get in the way of stopping it.
        context, selector_supplied = "default", False
    if command in NEEDS_SHELL and not config.client.allow_shell:
        raise ClientError(
            f"{command} runs arbitrary commands on the browser host and is off; "
            "set allow_shell = true under [client] to enable it"
        )
    if context.lower() != "default" and "HBROWSER_PORT" in environ:
        raise UsageError(
            "HBROWSER_PORT is valid only for context 'default'; named contexts get their port from the registry"
        )
    return dispatch(Client(config, context, selector_supplied, environ), command, args)


def main(argv: list[str] | None = None) -> int:
    try:
        return run(sys.argv[1:] if argv is None else argv, dict(os.environ))
    except UsageError as exc:
        print(f"hbrowser: usage: {exc}", file=sys.stderr)
        return 2
    except DriverFailed as exc:
        return exc.returncode
    except (ConfigError, ClientError) as exc:
        print(f"hbrowser: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
