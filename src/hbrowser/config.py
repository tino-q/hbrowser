"""Client configuration: one TOML file on the agent host, no secrets inside."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import tomllib

DEFAULT_PATH = "~/.config/hbrowser/client.toml"
DURATION_RE = re.compile(r"^([0-9]+)([smh])$")
GEOMETRY_RE = re.compile(r"^[1-9][0-9]*x[1-9][0-9]*$")
SECONDS_PER_UNIT = {"s": 1, "m": 60, "h": 3600}


class ConfigError(Exception):
    pass


def parse_duration(value: str) -> int:
    """Turn 90s, 15m or 1h into seconds."""
    match = DURATION_RE.fullmatch(value)
    if not match or int(match.group(1)) == 0:
        raise ConfigError(f"bad duration '{value}' (use 90s, 15m or 1h)")
    return int(match.group(1)) * SECONDS_PER_UNIT[match.group(2)]


@dataclass(frozen=True)
class Host:
    address: str = ""
    user: str = "hbrowser"
    port: int = 22
    identity_file: str = "~/.ssh/hbrowser_ed25519"
    host_key_policy: str = "yes"
    connect_timeout: int = 12
    transport: str = "ssh"


@dataclass(frozen=True)
class Client:
    default_context: str = "default"
    cdp_timeout: int = 180
    allow_shell: bool = False
    help_max_unattended: str = "15m"


@dataclass(frozen=True)
class BrowserHost:
    python: str = "python3"
    chrome_bin: str = "google-chrome-stable"
    max_chrome: int = 10
    keymap: str = "us"
    geometry: str = "1920x1200"
    input_pause_ms: int = 50
    chrome_flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class Notifier:
    kind: str = "none"
    url_file: str = ""
    url_env: str = ""
    argv: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    host: Host = field(default_factory=Host)
    client: Client = field(default_factory=Client)
    browser_host: BrowserHost = field(default_factory=BrowserHost)
    notifier: Notifier = field(default_factory=Notifier)


def config_path(environ: dict[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    return Path(environ.get("HBROWSER_CONFIG", DEFAULT_PATH)).expanduser()


def build(section_type, values: dict, section: str):
    known = section_type.__dataclass_fields__
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise ConfigError(f"unknown key(s) in [{section}]: {', '.join(unknown)}")
    for key, value in values.items():
        expected = type(getattr(section_type(), key))
        if expected is tuple:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ConfigError(f"[{section}] {key} must be a list of strings")
        elif type(value) is not expected:
            raise ConfigError(f"[{section}] {key} must be {expected.__name__}, got {type(value).__name__}")
    return section_type(**{key: tuple(value) if isinstance(value, list) else value for key, value in values.items()})


def validate(config: Config) -> None:
    host, notifier = config.host, config.notifier
    if host.transport not in ("ssh", "local"):
        raise ConfigError(f'[host] transport must be "ssh" or "local", got "{host.transport}"')
    if host.transport == "ssh" and not host.address:
        raise ConfigError('[host] address is required when transport = "ssh"')
    if host.host_key_policy not in ("yes", "accept-new"):
        raise ConfigError(f'[host] host_key_policy must be "yes" or "accept-new", got "{host.host_key_policy}"')
    parse_duration(config.client.help_max_unattended)
    # The driver parses these on every call, so a bad value would break every command.
    browser_host = config.browser_host
    if not GEOMETRY_RE.fullmatch(browser_host.geometry):
        raise ConfigError(f'[browser_host] geometry must look like "1920x1200", got "{browser_host.geometry}"')
    if browser_host.max_chrome < 1:
        raise ConfigError("[browser_host] max_chrome must be at least 1")
    if browser_host.input_pause_ms < 0:
        raise ConfigError("[browser_host] input_pause_ms cannot be negative")
    if config.client.cdp_timeout < 1:
        raise ConfigError("[client] cdp_timeout must be at least 1")
    if notifier.kind not in ("json", "command", "none"):
        raise ConfigError(f'[notifier] kind must be "json", "command" or "none", got "{notifier.kind}"')
    if notifier.kind == "json" and bool(notifier.url_file) == bool(notifier.url_env):
        raise ConfigError("[notifier.json] needs exactly one of url_file or url_env")
    if notifier.kind == "command" and not notifier.argv:
        raise ConfigError("[notifier.command] argv cannot be empty")


def load(path: Path | None = None) -> Config:
    path = config_path() if path is None else path
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        raise ConfigError(f"no config file at {path}; the README quick start shows a minimal one") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from exc
    unknown = sorted(set(data) - {"host", "client", "browser_host", "notifier"})
    if unknown:
        raise ConfigError(f"unknown section(s) in {path}: {', '.join(unknown)}")
    notifier = dict(data.get("notifier", {}))
    notifier_values = {"kind": notifier.pop("kind", "none"), **notifier.pop("json", {}), **notifier.pop("command", {})}
    if notifier:
        raise ConfigError(f"unknown key(s) in [notifier]: {', '.join(sorted(notifier))}")
    config = Config(
        host=build(Host, data.get("host", {}), "host"),
        client=build(Client, data.get("client", {}), "client"),
        browser_host=build(BrowserHost, data.get("browser_host", {}), "browser_host"),
        notifier=build(Notifier, notifier_values, "notifier"),
    )
    validate(config)
    return config
