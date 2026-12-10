"""Tells a person that an agent is waiting for them.

Everything sent here leaves the machine and passes through a third party, so
the message carries commands to run, never links with credentials in them.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

from hbrowser.config import Notifier

REASON_LIMIT = 300


class NotifyError(Exception):
    pass


@dataclass(frozen=True)
class HelpMessage:
    title: str
    body: str
    context: str
    deadline_utc: str
    done_command: str
    view_command: str


def help_message(context: str, reason: str, deadline_utc: str, view_command: str) -> HelpMessage:
    reason = reason.strip()[:REASON_LIMIT]
    done_command = f"hbrowser done {context}"
    body = "\n".join(
        [
            f"Reason: {reason}",
            f"Waiting until: {deadline_utc}",
            f"To watch the screen: {view_command}",
            f"When you are finished: {done_command}",
        ]
    )
    return HelpMessage(
        title=f"hbrowser: {context} needs a hand",
        body=body,
        context=context,
        deadline_utc=deadline_utc,
        done_command=done_command,
        view_command=view_command,
    )


def webhook_url(notifier: Notifier, environ: dict[str, str]) -> str:
    if notifier.url_env:
        url = environ.get(notifier.url_env, "")
        if not url:
            raise NotifyError(f"environment variable {notifier.url_env} is not set")
        return url.strip()
    path = Path(notifier.url_file).expanduser()
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        raise NotifyError(f"webhook file {path} does not exist") from None
    if mode & 0o077:
        raise NotifyError(f"webhook file {path} must be readable only by you (chmod 600), it is {mode:o}")
    return path.read_text(encoding="utf-8").strip()


def send_json(url: str, message: HelpMessage) -> None:
    # The URL is a credential: errors name only its host, and never echo it.
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise NotifyError("the webhook URL is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise NotifyError("the webhook URL must be an http(s) URL")
    host = parts.hostname
    request = urllib.request.Request(
        url, data=json.dumps(asdict(message)).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        urllib.request.urlopen(request, timeout=15).close()
    except urllib.error.HTTPError as exc:
        raise NotifyError(f"{host} answered HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise NotifyError(f"could not reach {host}: {type(reason).__name__}") from None


def send_command(argv: tuple[str, ...], message: HelpMessage, environ: dict[str, str]) -> None:
    variables = {f"HBROWSER_{name.upper()}": value for name, value in asdict(message).items()}
    try:
        result = subprocess.run(list(argv), env={**environ, **variables}, stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise NotifyError(f"could not run {argv[0]}: {exc.strerror}") from None
    if result.returncode != 0:
        raise NotifyError(f"{argv[0]} exited with {result.returncode}")


def send(notifier: Notifier, message: HelpMessage, environ: dict[str, str] | None = None) -> None:
    environ = dict(os.environ if environ is None else environ)
    if notifier.kind == "json":
        send_json(webhook_url(notifier, environ), message)
    elif notifier.kind == "command":
        send_command(notifier.argv, message, environ)
