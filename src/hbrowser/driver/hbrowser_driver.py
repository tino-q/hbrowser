#!/usr/bin/env python3
"""hbrowser driver: persistent Chrome contexts and CDP actions on the browser host.

Public contexts are independent Chrome processes with persistent user-data dirs;
they are not ephemeral CDP BrowserContexts.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from websocket import create_connection

DEFAULT_PORT = 9222
FIRST_NAMED_PORT = 9223
PROTOCOL_VERSION = 3
DEFAULT_DESCRIPTION = "Default profile on the physical screen."
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
TIMEOUT = int(os.environ.get("HBROWSER_CDP_TIMEOUT", "180"))
STOP_TIMEOUT = float(os.environ.get("HBROWSER_STOP_TIMEOUT", "12"))
START_TIMEOUT = float(os.environ.get("HBROWSER_START_TIMEOUT", "15"))
# Named contexts can get their own virtual display (Xvnc); `default` stays on :0.
FIRST_DISPLAY, LAST_DISPLAY = 10, 49
SCREEN_WIDTH, SCREEN_HEIGHT = 1920, 1200
XVNC_KEYMAP = "us"
# Xvnc has no GLX; ANGLE over Vulkan gives Chrome a GPU-backed renderer so WebGL
# pages render. Xvnc runs no window manager, so the window is created at the
# size of the screen instead of being maximized later.
XVNC_CHROME_FLAGS = [
    "--use-angle=vulkan",
    "--enable-features=Vulkan,VulkanFromANGLE,DefaultANGLEVulkan",
    "--window-position=0,0",
    f"--window-size={SCREEN_WIDTH},{SCREEN_HEIGHT}",
]


class HBrowserError(RuntimeError):
    pass


def state_dir() -> Path:
    return Path(os.environ.get("HBROWSER_STATE_DIR", "~/.local/state/hbrowser")).expanduser()


def profile_root() -> Path:
    return Path(os.environ.get("HBROWSER_PROFILE_ROOT", "~/.local/share/hbrowser/profiles")).expanduser()


def default_data_dir() -> Path:
    return Path(os.environ.get("HBROWSER_DEFAULT_DATA_DIR", "~/.chrome-cdp")).expanduser()


def registry_path() -> Path:
    return state_dir() / "contexts.json"


def normalize_name(name: str) -> str:
    if not NAME_RE.fullmatch(name or ""):
        raise HBrowserError("context name must start with an ASCII letter, contain only letters, numbers, - or _, and be at most 32 characters")
    return name.lower()


def validate_text(label: str, value: str) -> str:
    value = value.strip()
    if not value:
        raise HBrowserError(f"{label} cannot be empty")
    if "\n" in value or "\r" in value or len(value) > 500:
        raise HBrowserError(f"{label} must be a single line of at most 500 characters")
    return value


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def empty_registry() -> dict:
    return {"version": 1, "contexts": {}}


def load_registry() -> dict:
    path = registry_path()
    if not path.exists():
        return empty_registry()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HBrowserError(f"cannot read context registry {path}: {exc}") from exc
    if data.get("version") != 1 or not isinstance(data.get("contexts"), dict):
        raise HBrowserError(f"unsupported or invalid context registry: {path}")
    return data


def save_registry(data: dict) -> None:
    directory = state_dir()
    ensure_private_dir(directory)
    path = registry_path()
    fd, temporary = tempfile.mkstemp(prefix=".contexts.", suffix=".json", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


@contextlib.contextmanager
def file_lock(path: Path, exclusive: bool):
    ensure_private_dir(path.parent)
    with path.open("a+") as stream:
        os.chmod(path, 0o600)
        fcntl.flock(stream, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def registry_lock(exclusive: bool):
    return file_lock(state_dir() / "registry.lock", exclusive)


def context_lock(slug: str, exclusive: bool):
    return file_lock(state_dir() / "locks" / f"{slug}.lock", exclusive)


def default_context() -> dict:
    return {
        "display_name": "default",
        "port": int(os.environ.get("HBROWSER_PORT", str(DEFAULT_PORT))),
        "data_dir": str(default_data_dir()),
        "active": True,
        "description": DEFAULT_DESCRIPTION,
    }


def initial_metadata(slug: str) -> dict:
    return {"description": ""}


def context_record(slug: str, registry: dict, require_active: bool = True) -> dict:
    if slug == "default":
        record = default_context()
        metadata = registry["contexts"].get("default", {})
        if "description" in metadata:
            record["description"] = metadata["description"]
        return record
    record = registry["contexts"].get(slug)
    if record is None:
        raise HBrowserError(f"context '{slug}' does not exist; create it with: hbrowser context create {slug}")
    if require_active and not record.get("active", False):
        raise HBrowserError(f"context '{slug}' is inactive; reactivate it with: hbrowser context create {slug}")
    return dict(record)


def select_context(cli_context: str | None, environ: dict | None = None) -> tuple[str, bool]:
    environ = os.environ if environ is None else environ
    selected = cli_context if cli_context is not None else environ.get("HBROWSER_CONTEXT", "default")
    return normalize_name(selected), cli_context is not None or "HBROWSER_CONTEXT" in environ


def reject_named_port_override(slug: str, environ: dict | None = None) -> None:
    environ = os.environ if environ is None else environ
    if slug != "default" and "HBROWSER_PORT" in environ:
        raise HBrowserError("HBROWSER_PORT is valid only for context 'default'; named contexts get their port from the remote registry")


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def allocate_port(registry: dict) -> int:
    reserved = {int(item["port"]) for item in registry["contexts"].values() if "port" in item}
    port = FIRST_NAMED_PORT
    while port in reserved or not port_is_free(port):
        port += 1
        if port > 65535:
            raise HBrowserError("no free CDP ports remain")
    return port


def x_tmp() -> Path:
    return Path(os.environ.get("HBROWSER_X_TMP", "/tmp"))


def display_number(record: dict) -> int | None:
    display = record.get("display")
    return int(display.lstrip(":")) if display else None


def display_in_use(number: int) -> bool:
    return (x_tmp() / f".X{number}-lock").exists() or (x_tmp() / ".X11-unix" / f"X{number}").exists()


def allocate_display(registry: dict) -> int:
    reserved = {display_number(item) for item in registry["contexts"].values()}
    for number in range(FIRST_DISPLAY, LAST_DISPLAY + 1):
        if number not in reserved and not display_in_use(number) and port_is_free(5900 + number):
            return number
    raise HBrowserError(f"no free X displays remain (:{FIRST_DISPLAY}-:{LAST_DISPLAY})")


def proc_root() -> Path:
    return Path(os.environ.get("HBROWSER_PROC_ROOT", "/proc"))


def listener_inodes(port: int) -> set[str]:
    result: set[str] = set()
    for filename in ("net/tcp", "net/tcp6"):
        path = proc_root() / filename
        try:
            lines = path.read_text(encoding="ascii").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) > 9 and fields[1].endswith(f":{port:04X}") and fields[3] == "0A":
                result.add(fields[9])
    return result


def listener_pids(port: int) -> list[int]:
    inodes = listener_inodes(port)
    if not inodes:
        return []
    sockets = {f"socket:[{inode}]" for inode in inodes}
    pids: list[int] = []
    for entry in proc_root().iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if any(os.readlink(link) in sockets for link in (entry / "fd").iterdir()):
                pids.append(int(entry.name))
        except (FileNotFoundError, PermissionError, OSError):
            continue
    return sorted(pids)


def process_cmdline(pid: int) -> list[str]:
    try:
        raw = (proc_root() / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode(errors="replace") for part in raw.split(b"\0") if part]


def process_arguments(pid: int) -> list[str]:
    arguments = process_cmdline(pid)
    if len(arguments) == 1:
        try:
            arguments = shlex.split(arguments[0])
        except ValueError:
            return []
    return arguments


def process_matches(pid: int, port: int, data_dir: str) -> bool:
    arguments = process_arguments(pid)
    executable = Path(arguments[0]).name.lower() if arguments else ""
    is_chrome = "chrome" in executable or "chromium" in executable
    return is_chrome and f"--remote-debugging-port={port}" in arguments and f"--user-data-dir={data_dir}" in arguments


def inspect_process(port: int, data_dir: str) -> tuple[str, int | None, list[int]]:
    inodes = listener_inodes(port)
    if not inodes:
        return "down", None, []
    pids = listener_pids(port)
    if not pids:
        return "conflict", None, []
    matches = [pid for pid in pids if process_matches(pid, port, data_dir)]
    if len(matches) == 1 and len(pids) == 1:
        return "owned", matches[0], pids
    return "conflict", None, pids


def pids_text(pids: list[int]) -> str:
    return ",".join(map(str, pids)) or "unknown"


def http(port: int, path: str, method: str = "GET"):
    request = urllib.request.Request(f"http://127.0.0.1:{port}" + path, method=method)
    raw = urllib.request.urlopen(request, timeout=10).read().decode()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def browser_version(port: int) -> dict | None:
    try:
        return http(port, "/json/version")
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None


def verified_instance(record: dict, require_cdp: bool = True) -> tuple[int, dict | None]:
    port = int(record["port"])
    state, pid, pids = inspect_process(port, record["data_dir"])
    if state == "conflict":
        raise HBrowserError(f"conflict: port {port} is owned by unexpected PID(s) {pids_text(pids)}; refusing to connect")
    if state == "down":
        raise HBrowserError(f"context is down on port {port}; run: hbrowser -c <name> up")
    version = browser_version(port)
    if require_cdp and version is None:
        raise HBrowserError(f"Chrome PID {pid} owns the expected profile but CDP on port {port} is not responding")
    return int(pid), version


def pages(port: int):
    return [target for target in http(port, "/json/list") if target.get("type") == "page"]


def pick(port: int, target_id: str | None = None):
    targets = pages(port)
    if not targets:
        raise HBrowserError("no page targets (is Chrome up? `hbrowser up`)")
    if target_id:
        for target in targets:
            if target["id"] == target_id:
                return target
        raise HBrowserError(f"target {target_id} not found in the selected context")
    if len(targets) == 1 and targets[0].get("url") == "about:blank":
        return targets[0]
    listing = "\n".join(f'  {t["id"]}  {t.get("title", "")[:40]:40}  {t["url"]}' for t in targets)
    raise HBrowserError(
        "no target given: pass a target id (never guessed, another job may own the tab).\n"
        f"Open pages:\n{listing}\n"
        "Use `hbrowser open <url>` to get your own tab id.")


def cookie_matches(cookie: dict, url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if cookie.get("partitionKey"):
        return False
    domain = cookie.get("domain", "").lower()
    if domain.startswith("."):
        bare = domain[1:]
        if host != bare and not host.endswith("." + bare):
            return False
    elif host != domain:
        return False
    path = parts.path or "/"
    cookie_path = cookie.get("path") or "/"
    if path != cookie_path and not path.startswith(cookie_path.rstrip("/") + "/"):
        return False
    return not cookie.get("secure") or parts.scheme == "https"


def browser_cookies(port: int, url: str) -> list[dict]:
    connection = browser_connection(port)
    try:
        cookies = connection.cmd("Storage.getCookies").get("cookies", [])
    finally:
        connection.close()
    return [cookie for cookie in cookies if cookie_matches(cookie, url)]


def arg_or_stdin(value: str) -> str:
    return sys.stdin.read() if value == "-" else value


class CDP:
    def __init__(self, ws_url: str):
        self.ws = create_connection(ws_url, timeout=TIMEOUT, max_size=None)
        self.i = 0

    def cmd(self, method: str, **params):
        self.i += 1
        self.ws.send(json.dumps({"id": self.i, "method": method, "params": params}))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == self.i:
                if "error" in message:
                    raise HBrowserError("CDP error: " + json.dumps(message["error"]))
                return message.get("result", {})

    def wait_event(self, name: str, limit: int = 400, settle: int = 10):
        self.ws.settimeout(settle)
        try:
            for _ in range(limit):
                message = json.loads(self.ws.recv())
                if message.get("method") == name:
                    return message.get("params", {})
        finally:
            self.ws.settimeout(TIMEOUT)
        return None

    def close(self):
        self.ws.close()


def browser_connection(port: int) -> CDP:
    version = browser_version(port)
    if not version or not version.get("webSocketDebuggerUrl"):
        raise HBrowserError(f"CDP browser websocket unavailable on port {port}")
    return CDP(version["webSocketDebuggerUrl"])


SINGLETON_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")


def profile_lock_state(data_dir: str) -> str:
    directory = Path(data_dir)
    existing = [directory / name for name in SINGLETON_FILES if os.path.lexists(directory / name)]
    if not existing:
        return "free"
    lock = directory / "SingletonLock"
    if not lock.is_symlink():
        return "unknown" if os.path.lexists(lock) else "stale"
    try:
        target = os.readlink(lock)
    except OSError:
        return "unknown"
    match = re.search(r"-(\d+)$", target)
    if not match:
        return "unknown"
    pid = int(match.group(1))
    if not pid_alive(pid):
        return "stale"
    arguments = process_arguments(pid)
    executable = Path(arguments[0]).name.lower() if arguments else ""
    if ("chrome" in executable or "chromium" in executable) and f"--user-data-dir={data_dir}" in arguments:
        return "live"
    return "stale"


def profile_locked(data_dir: str) -> bool:
    return profile_lock_state(data_dir) in ("live", "unknown")


def clear_stale_profile_locks(data_dir: str) -> None:
    if profile_lock_state(data_dir) != "stale":
        return
    directory = Path(data_dir)
    for name in SINGLETON_FILES:
        path = directory / name
        if os.path.lexists(path) and not path.is_dir():
            path.unlink()


def pid_alive(pid: int) -> bool:
    return (proc_root() / str(pid)).exists()


def wait_for(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


def fully_stopped(pid: int, record: dict) -> bool:
    return not pid_alive(pid) and port_is_free(int(record["port"])) and not profile_locked(record["data_dir"])


def signal_validated(pid: int, record: dict, sig: signal.Signals) -> None:
    if not process_matches(pid, int(record["port"]), record["data_dir"]):
        raise HBrowserError(f"PID {pid} changed identity; refusing to signal it")
    os.kill(pid, sig)


def xvnc_state(number: int) -> tuple[str, int | None]:
    lock = x_tmp() / f".X{number}-lock"
    try:
        pid = int(lock.read_text().strip())
    except FileNotFoundError:
        socket_path = x_tmp() / ".X11-unix" / f"X{number}"
        if not socket_path.exists():
            return "down", None
        # A socket without a lock is only our leftover if we own the socket.
        return ("stale" if socket_path.stat().st_uid == os.getuid() else "conflict"), None
    except ValueError:
        return "stale", None
    if not pid_alive(pid):
        return "stale", pid
    arguments = process_arguments(pid)
    ours = (proc_root() / str(pid)).stat().st_uid == os.getuid()
    if ours and arguments and Path(arguments[0]).name in ("Xvnc", "Xtigervnc") and f":{number}" in arguments:
        return "owned", pid
    return "conflict", pid


def clear_stale_display(number: int) -> None:
    for path in (x_tmp() / f".X{number}-lock", x_tmp() / ".X11-unix" / f"X{number}"):
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def ensure_xvnc(number: int) -> None:
    state, pid = xvnc_state(number)
    if state == "owned":
        set_keymap(number)
        return
    if state == "conflict":
        raise HBrowserError(f"display :{number} is held by PID {pid}, which is not its Xvnc; refusing to start")
    if state == "stale":
        clear_stale_display(number)
    log_dir = state_dir() / "logs"
    ensure_private_dir(log_dir)
    log_path = log_dir / f"xvnc-{number}.log"
    with log_path.open("ab") as log:
        subprocess.Popen(
            ["Xvnc", f":{number}", "-geometry", f"{SCREEN_WIDTH}x{SCREEN_HEIGHT}", "-depth", "24",
             "-rfbport", str(5900 + number), "-localhost", "-nolisten", "tcp", "-SecurityTypes", "None"],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    socket_path = x_tmp() / ".X11-unix" / f"X{number}"
    if not wait_for(lambda: xvnc_state(number)[0] == "owned" and socket_path.exists(), START_TIMEOUT):
        raise HBrowserError(f"Xvnc did not start on display :{number}; see {log_path}")
    set_keymap(number)


def set_keymap(number: int) -> None:
    # With the wrong layout `xdotool type` silently sends different characters.
    result = subprocess.run(["setxkbmap", "-display", f":{number}", XVNC_KEYMAP], capture_output=True, text=True)
    if result.returncode != 0:
        raise HBrowserError(f"setxkbmap {XVNC_KEYMAP} failed on display :{number}: {result.stderr.strip()}")


def stop_xvnc(number: int) -> None:
    state, pid = xvnc_state(number)
    if state == "conflict":
        raise HBrowserError(f"display :{number} is held by PID {pid}, which is not its Xvnc; refusing to stop it")
    if state == "owned":
        os.kill(pid, signal.SIGTERM)
        if not wait_for(lambda: not pid_alive(pid), STOP_TIMEOUT):
            raise HBrowserError(f"Xvnc PID {pid} on display :{number} did not stop")
    clear_stale_display(number)


def stop_context(record: dict) -> None:
    stop_instance(record)
    number = display_number(record)
    if number is not None:
        stop_xvnc(number)


def stop_instance(record: dict, force: bool = False) -> None:
    state, pid, pids = inspect_process(int(record["port"]), record["data_dir"])
    if state == "down":
        if profile_locked(record["data_dir"]):
            raise HBrowserError(f"context is down but profile remains locked: {record['data_dir']}")
        return
    if state == "conflict":
        raise HBrowserError(f"conflict: port {record['port']} is owned by unexpected PID(s) {pids_text(pids)}; refusing to stop it")
    version = browser_version(int(record["port"]))
    if version is not None:
        connection = None
        try:
            connection = browser_connection(int(record["port"]))
            connection.cmd("Browser.close")
        except Exception as exc:
            if not force:
                raise HBrowserError(f"could not close Chrome PID {pid} through CDP: {exc}") from exc
        finally:
            if connection is not None:
                with contextlib.suppress(Exception):
                    connection.close()
    elif not force:
        raise HBrowserError(f"Chrome PID {pid} owns the expected profile but CDP is unavailable; only up --force may terminate it")
    if wait_for(lambda: fully_stopped(int(pid), record), STOP_TIMEOUT):
        return
    if not force:
        raise HBrowserError(f"Chrome PID {pid} did not stop cleanly; registry was not changed")
    signal_validated(int(pid), record, signal.SIGTERM)
    if wait_for(lambda: fully_stopped(int(pid), record), STOP_TIMEOUT):
        return
    signal_validated(int(pid), record, signal.SIGKILL)
    if not wait_for(lambda: fully_stopped(int(pid), record), STOP_TIMEOUT):
        raise HBrowserError(f"Chrome PID {pid} did not release its process, port and profile lock")


def start_instance(record: dict) -> None:
    port = int(record["port"])
    state, pid, pids = inspect_process(port, record["data_dir"])
    if state == "owned":
        if browser_version(port) is not None:
            return
        raise HBrowserError(f"Chrome PID {pid} owns the expected profile but CDP is not responding; use up --force")
    if state == "conflict":
        raise HBrowserError(f"conflict: port {port} is owned by unexpected PID(s) {pids_text(pids)}; refusing to start")
    lock_state = profile_lock_state(record["data_dir"])
    if lock_state in ("live", "unknown"):
        raise HBrowserError(f"profile is locked without a verified listener: {record['data_dir']}")
    if lock_state == "stale":
        clear_stale_profile_locks(record["data_dir"])
    directory = Path(record["data_dir"])
    ensure_private_dir(directory)
    log_dir = state_dir() / "logs"
    ensure_private_dir(log_dir)
    log_path = log_dir / f"chrome-{port}.log"
    number = display_number(record)
    env = dict(os.environ)
    if number is None:
        env.update({"DISPLAY": ":0", "XAUTHORITY": str(Path.home() / ".Xauthority")})
    else:
        ensure_xvnc(number)
        env["DISPLAY"] = f":{number}"
        env.pop("XAUTHORITY", None)
    log = log_path.open("ab")
    command = [
        os.environ.get("HBROWSER_CHROME_BIN", "google-chrome-stable"),
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={record['data_dir']}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-features=IntensiveWakeUpThrottling",
        *(XVNC_CHROME_FLAGS if number is not None else []),
        "about:blank",
    ]
    try:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
    finally:
        log.close()
    healthy = lambda: inspect_process(port, record["data_dir"])[0] == "owned" and browser_version(port) is not None
    if not wait_for(healthy, START_TIMEOUT):
        state, _, pids = inspect_process(port, record["data_dir"])
        raise HBrowserError(f"Chrome did not become healthy on port {port} (state {state}, PIDs {pids}); see {log_path}")


@contextlib.contextmanager
def resolved_context(slug: str, exclusive: bool = False):
    reject_named_port_override(slug)
    with registry_lock(False):
        registry = load_registry()
        record = context_record(slug, registry)
        with context_lock(slug, exclusive):
            yield record


def create_context(name: str) -> dict:
    slug = normalize_name(name)
    if slug == "default":
        raise HBrowserError("context 'default' is reserved and cannot be created")
    with registry_lock(True):
        registry = load_registry()
        with context_lock(slug, True):
            existing = registry["contexts"].get(slug)
            if existing:
                record = dict(existing)
                record["active"] = True
            else:
                record = {
                    "display_name": name,
                    "port": allocate_port(registry),
                    "data_dir": str(profile_root() / slug),
                    "active": True,
                    **initial_metadata(slug),
                }
            ensure_private_dir(Path(record["data_dir"]))
            registry["contexts"][slug] = record
            save_registry(registry)
            start_instance(record)
            return record


def assign_display(name: str) -> dict:
    slug = normalize_name(name)
    if slug == "default":
        raise HBrowserError("context 'default' always uses the physical screen :0")
    with registry_lock(True):
        registry = load_registry()
        with context_lock(slug, True):
            record = context_record(slug, registry)
            if record.get("display"):
                return record
            state = context_state(record)
            if state == "conflict":
                raise HBrowserError(f"context '{slug}' has a port conflict on {record['port']}; resolve it before assigning a display")
            if state != "down":
                raise HBrowserError(f"context '{slug}' is running on :0; stop it first: hbrowser -c {slug} stop")
            number = allocate_display(registry)
            record.update({"display": f":{number}", "vnc_port": 5900 + number})
            registry["contexts"][slug] = record
            save_registry(registry)
            return record


def context_state(record: dict) -> str:
    state, _, _ = inspect_process(int(record["port"]), record["data_dir"])
    if state == "conflict":
        return "conflict"
    if state == "down":
        return "down"
    return "up" if browser_version(int(record["port"])) is not None else "down"


def list_contexts(include_all: bool = False) -> None:
    with registry_lock(False):
        registry = load_registry()
        records = {"default": context_record("default", registry)}
        records.update({slug: dict(record) for slug, record in registry["contexts"].items() if slug != "default" and (include_all or record.get("active"))})
        up_count = 0
        for slug, record in sorted(records.items(), key=lambda pair: (pair[0] != "default", pair[0])):
            with context_lock(slug, False):
                state = context_state(record) if record.get("active", True) else "inactive"
            up_count += state == "up"
            print(f"{slug}\t{record['port']}\t{state}\t{record['data_dir']}\tdescription={record.get('description') or '-'}")
        if up_count > 4:
            print(f"warning: {up_count} Chrome instances are running; each one holds memory on the browser host", file=sys.stderr)


def public_manifest(slug: str, record: dict) -> dict:
    return {
        "name": slug,
        "display_name": record["display_name"],
        "port": record["port"],
        "data_dir": record["data_dir"],
        "active": record.get("active", True),
        "description": record.get("description", ""),
        "display": record.get("display", ":0"),
        **({"vnc": f"127.0.0.1:{record['vnc_port']}"} if record.get("vnc_port") else {}),
    }


def show_context(name: str) -> None:
    slug = normalize_name(name)
    with registry_lock(False):
        record = context_record(slug, load_registry(), require_active=False)
    print(json.dumps(public_manifest(slug, record), ensure_ascii=False, indent=2))


def update_description(name: str, description: str) -> None:
    slug = normalize_name(name)
    description = validate_text("description", description)
    with registry_lock(True):
        registry = load_registry()
        with context_lock(slug, True):
            if slug == "default" and slug not in registry["contexts"]:
                registry["contexts"][slug] = default_context()
            record = context_record(slug, registry, require_active=False)
            record["description"] = description
            registry["contexts"][slug] = record
            save_registry(registry)


def remove_context(name: str) -> None:
    slug = normalize_name(name)
    if slug == "default":
        raise HBrowserError("context 'default' cannot be removed")
    with registry_lock(True):
        registry = load_registry()
        with context_lock(slug, True):
            record = context_record(slug, registry)
            stop_context(record)
            record["active"] = False
            registry["contexts"][slug] = record
            save_registry(registry)


def lifecycle(slug: str, action: str, force: bool = False) -> None:
    with resolved_context(slug, exclusive=True) as record:
        if action == "up":
            if force:
                stop_instance(record, force=True)
            start_instance(record)
            print(f"Chrome up on :{record['port']} ({slug})")
        elif action == "stop":
            stop_context(record)
            print(f"Chrome stopped on :{record['port']} ({slug})")
        else:
            state, pid, pids = inspect_process(int(record["port"]), record["data_dir"])
            if state == "conflict":
                raise HBrowserError(f"conflict: port {record['port']} is owned by unexpected PID(s) {pids_text(pids)}")
            if state == "down":
                print(f"CDP down (context {slug}, port {record['port']}) — run: hbrowser -c {slug} up")
                return
            version = browser_version(int(record["port"]))
            if version is None:
                raise HBrowserError(f"Chrome PID {pid} owns context '{slug}' but CDP on port {record['port']} is not responding")
            print("CDP OK —", version.get("Browser", "Chrome"), f"(context {slug}, port {record['port']}, display {record.get('display', ':0')})")

def new_screenshot_path() -> str:
    directory = state_dir() / "shots"
    ensure_private_dir(directory)
    fd, path = tempfile.mkstemp(prefix="hbrowser-shot-", suffix=".png", dir=directory)
    os.close(fd)
    return path


def perform_action(record: dict, action: str, args: list[str]) -> None:
    verified_instance(record)
    port = int(record["port"])
    if action == "targets":
        for target in pages(port):
            print(f'{target["id"]}  {target.get("title", "")[:40]:40}  {target["url"]}')
        return
    if action == "new":
        result = http(port, "/json/new?" + urllib.parse.quote(args[0], safe=":/?#[]@!$&'()*+,;=%"), method="PUT")
        print(result.get("id"), result.get("url"))
        return
    if action == "close":
        http(port, f"/json/close/{args[0]}")
        print("closed", args[0])
        return
    if action == "title":
        print(pick(port, args[0] if args and args[0] else None).get("title"))
        return
    if action in ("focus", "maximize"):
        target = pick(port, args[0] if args and args[0] else None)
        connection = browser_connection(port)
        try:
            connection.cmd("Target.activateTarget", targetId=target["id"])
            if action == "maximize":
                window = connection.cmd("Browser.getWindowForTarget", targetId=target["id"])
                # Without a window manager (Xvnc) the "maximized" state does nothing.
                bounds = ({"windowState": "maximized"} if display_number(record) is None
                          else {"left": 0, "top": 0, "width": SCREEN_WIDTH, "height": SCREEN_HEIGHT})
                connection.cmd("Browser.setWindowBounds", windowId=window["windowId"], bounds=bounds)
        finally:
            connection.close()
        print("maximized" if action == "maximize" else "focused")
        return

    if action == "cookies" and not (len(args) > 1 and args[1]):
        url = args[0] if args else ""
        if not url or url == "-":
            raise HBrowserError("usage: hbrowser cookies <url> [target] (a URL is required without a target)")
        if not urllib.parse.urlsplit(url).hostname:
            raise HBrowserError(f"cookies: URL needs a scheme (https://...): {url}")
        print(json.dumps(browser_cookies(port, url), ensure_ascii=False))
        return

    target_offset = {"nav": 1, "eval": 1, "click": 1, "key": 1, "cookies": 1, "shot": 1, "shot-auto": 0}[action]
    target_id = args[target_offset] if len(args) > target_offset and args[target_offset] else None
    target = pick(port, target_id)
    connection = CDP(target["webSocketDebuggerUrl"])
    try:
        if action == "nav":
            url = arg_or_stdin(args[0]).strip()
            connection.cmd("Page.enable")
            connection.cmd("Page.navigate", url=url)
            try:
                connection.wait_event("Page.loadEventFired")
            except Exception:
                pass
            title = connection.cmd("Runtime.evaluate", expression="document.title", returnByValue=True)
            print("loaded:", title["result"].get("value"))
        elif action == "eval":
            result = connection.cmd("Runtime.evaluate", expression=arg_or_stdin(args[0]), returnByValue=True, awaitPromise=True)
            if "exceptionDetails" in result:
                raise HBrowserError("JS error: " + result["exceptionDetails"].get("text", "?"))
            print(json.dumps(result["result"].get("value"), ensure_ascii=False))
        elif action == "click":
            selector = arg_or_stdin(args[0])
            expression = "(()=>{const e=document.querySelector(" + json.dumps(selector) + ");if(!e)return null;const r=e.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()"
            rect = connection.cmd("Runtime.evaluate", returnByValue=True, expression=expression)["result"].get("value")
            if not rect:
                raise HBrowserError("selector not found: " + selector)
            for event in ("mousePressed", "mouseReleased"):
                connection.cmd("Input.dispatchMouseEvent", type=event, x=rect["x"], y=rect["y"], button="left", clickCount=1)
            print(f'clicked {selector} @ {round(rect["x"])},{round(rect["y"])}')
        elif action == "key":
            spec = {"f": ("f", "KeyF", 70), "k": ("k", "KeyK", 75), "j": ("j", "KeyJ", 74), "l": ("l", "KeyL", 76), "m": ("m", "KeyM", 77), "space": (" ", "Space", 32), "Escape": ("Escape", "Escape", 27), "ArrowRight": ("ArrowRight", "ArrowRight", 39), "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37)}
            name = args[0]
            key, code, vk = spec.get(name, (name, name, 0))
            connection.cmd("Input.dispatchKeyEvent", type="keyDown", key=key, code=code, windowsVirtualKeyCode=vk, text=key if len(key) == 1 else "")
            connection.cmd("Input.dispatchKeyEvent", type="keyUp", key=key, code=code, windowsVirtualKeyCode=vk)
            print("key:", name)
        elif action == "cookies":
            url = args[0] if args else ""
            params = {"urls": [url]} if url and url != "-" else {}
            result = connection.cmd("Network.getCookies", **params)
            print(json.dumps(result.get("cookies", []), ensure_ascii=False))
        elif action in ("shot", "shot-auto"):
            output = args[0] if action == "shot" else new_screenshot_path()
            result = connection.cmd("Page.captureScreenshot", format="png")
            Path(output).write_bytes(base64.b64decode(result["data"]))
            print(output)
    finally:
        connection.close()


def parse_args(argv: list[str]):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("-c", "--context", dest="context_name")
    known, remaining = parser.parse_known_args(argv)
    if not remaining:
        raise HBrowserError("missing command")
    return known.context_name, remaining[0], remaining[1:]


def require_args(args: list[str], minimum: int, usage: str) -> None:
    if len(args) < minimum:
        raise HBrowserError(f"usage: {usage}")


def context_command(args: list[str]) -> None:
    require_args(args, 1, "hbrowser context <create|list|show|describe|set-display|remove> ...")
    action, rest = args[0], args[1:]
    if action == "create":
        require_args(rest, 1, "hbrowser context create <name>")
        record = create_context(rest[0])
        print(f"context {normalize_name(rest[0])} ready on :{record['port']} at {record['data_dir']}")
    elif action == "list":
        if rest not in ([], ["--all"]):
            raise HBrowserError("usage: hbrowser context list [--all]")
        list_contexts(rest == ["--all"])
    elif action == "show":
        require_args(rest, 1, "hbrowser context show <name>")
        show_context(rest[0])
    elif action == "describe":
        sub = argparse.ArgumentParser(prog="hbrowser context describe")
        sub.add_argument("name")
        sub.add_argument("--description", required=True)
        values = sub.parse_args(rest)
        update_description(values.name, values.description)
        show_context(values.name)
    elif action == "set-display":
        require_args(rest, 1, "hbrowser context set-display <name>")
        record = assign_display(rest[0])
        slug = normalize_name(rest[0])
        print(f"context {slug} on display {record['display']} (VNC 127.0.0.1:{record['vnc_port']}); start it with: hbrowser -c {slug} up")
    elif action == "remove":
        require_args(rest, 1, "hbrowser context remove <name>")
        remove_context(rest[0])
        print(f"context {normalize_name(rest[0])} inactive; profile and port retained")
    else:
        raise HBrowserError(f"unknown context command: {action}")


def xrun(record: dict, slug: str, command: str) -> int:
    number = display_number(record)
    if number is None:
        hint = "" if slug == "default" else f", or give it one: hbrowser context set-display {slug}"
        raise HBrowserError(f"context '{slug}' has no display of its own (it uses :0); use hbrowser run{hint}")
    if xvnc_state(number)[0] != "owned":
        raise HBrowserError(f"display :{number} is not running; start it with: hbrowser -c {slug} up")
    env = dict(os.environ, DISPLAY=f":{number}")
    env.pop("XAUTHORITY", None)
    return subprocess.run(command, shell=True, env=env).returncode


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        cli_context, action, args = parse_args(argv)
        if action == "protocol-version":
            print(PROTOCOL_VERSION)
            return 0
        if action == "context":
            context_command(args)
            return 0
        slug, _ = select_context(cli_context)
        reject_named_port_override(slug)
        if action in ("status", "up", "stop"):
            if action == "up" and args not in ([], ["--force"]):
                raise HBrowserError("usage: hbrowser [-c name] up [--force]")
            if action != "up" and args:
                raise HBrowserError(f"usage: hbrowser [-c name] {action}")
            lifecycle(slug, action, force=args == ["--force"])
            return 0
        if action == "xrun":
            require_args(args, 1, "hbrowser [-c name] xrun '<cmd>'")
            with resolved_context(slug, exclusive=False) as record:
                pass
            return xrun(record, slug, arg_or_stdin(args[0]))
        minimum = {"nav": 1, "new": 1, "eval": 1, "click": 1, "key": 1, "targets": 0, "cookies": 0, "title": 0, "close": 1, "shot": 1, "shot-auto": 0, "maximize": 0, "focus": 0}
        if action not in minimum:
            raise HBrowserError(f"unknown action: {action}")
        require_args(args, minimum[action], f"hbrowser [-c name] {action}")
        with resolved_context(slug, exclusive=False) as record:
            perform_action(record, action, args)
        return 0
    except HBrowserError as exc:
        print(f"hbrowser: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
