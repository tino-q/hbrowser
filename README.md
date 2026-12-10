# hbrowser

Persistent, human-assistable Chrome for AI agents, over SSH and CDP.

[![ci](https://github.com/tino-q/hbrowser/actions/workflows/ci.yml/badge.svg)](https://github.com/tino-q/hbrowser/actions/workflows/ci.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

hbrowser gives agents a real, visible Chrome on a machine you control: a spare
machine, a home server, a VM with a virtual screen. Agents drive it with a CLI
over plain SSH and the Chrome DevTools Protocol.

- A **context** is its own persistent Chrome: own profile, own port, optionally
  its own virtual screen. Agents never share cookies by accident.
- A **sandbox** is a throwaway Chrome with an owner and a purpose. New sandboxes
  are refused once a configurable number of Chromes is running.
- When an agent reaches a step only a person can do (logging in, a 2FA code,
  approving an action), `help-me` notifies you and blocks until you run
  `hbrowser done`.

```console
$ SBX=$(hbrowser sandbox start --owner billing-agent --purpose 'download the March invoice')
$ TAB=$(hbrowser -c "$SBX" open https://portal.example.com/invoices | cut -d' ' -f1)
$ hbrowser -c "$SBX" js 'document.title' "$TAB"
"Sign in"
$ hbrowser -c "$SBX" help-me 'sign in to the portal, then leave the invoice list open'
a human marked it as done
$ hbrowser -c "$SBX" js 'document.querySelectorAll("tr.invoice").length' "$TAB"
12
$ hbrowser sandbox stop "$SBX"
```

## Why

I run agents that operate real accounts: utilities, booking systems, supplier
portals. Those sites need a session that stays logged in, and every so often
they need me. The tools I found each solve a different problem:

| Tool | What it is good at | Why it did not fit |
|---|---|---|
| Playwright, Puppeteer | Launching and owning a browser for tests | Not built around long-lived sessions that several agents share |
| Hosted browsers | Managed, scalable fleets | The sessions live on someone else's machine |
| Agent frameworks | Planning on top of a browser | I only wanted the browser layer |

hbrowser is the small layer for "my own machine, my own logged-in sessions,
one person in the loop". It is not a test runner, not a scraping framework and
not multi-tenant.

## Design notes

- **One Chrome process per context.** A context is not a CDP BrowserContext. A
  crash, a profile lock or a stuck page stays inside one context.
- **CDP ports are never recycled.** A stopped sandbox keeps its port forever, so
  a command that arrives late cannot land on a different identity.
- **The driver proves identity before acting.** Before it sends a CDP command or
  a signal it checks that the process behind the port is Chrome, on that port,
  with that profile directory.
- **No tab is ever guessed.** Tab commands need a target id. Another job may own
  the tab that happens to be in front.
- **The driver is one file.** It runs on the browser host with the standard
  library plus `websocket-client`, and takes its settings as environment
  variables. The client copies it over and swaps it in only if it runs.
- **CDP stays on loopback and refuses web origins.** Chrome is started without
  `--remote-allow-origins`, so a page open in that Chrome cannot attach to it.
- **`allow_shell` is a guardrail, not a boundary.** See the security section.

More in [docs/design.md](docs/design.md).

## How it works

```
agent host                                  browser host (Linux, with a screen or Xvnc)
-----------                                 -----------------------------------------------
agents -> hbrowser CLI --ssh (key)--> driver.py --CDP ws 127.0.0.1:92xx--> Chrome (ctx A)
              |                           |                             \-> Chrome (ctx B, Xvnc :11)
              |                           \- registry ~/.local/state/hbrowser/contexts.json
              \- notifier (json webhook | command) -> person -> `hbrowser done <ctx>`
                                                         \-> ssh -L tunnel + any VNC client to watch
```

Everything goes over SSH. There is no HTTP service and no daemon: a command is
one SSH call, or a few, and each runs the driver and exits.

## Quick start

On the **browser host** (Linux):

```console
$ # Install Chrome from Google's package, or Chromium (then set chrome_bin, see docs/config.md)
$ sudo apt install python3-websocket openssh-server
$ sudo apt install tigervnc-standalone-server tigervnc-common x11-xkb-utils xdotool   # for virtual screens
$ sudo adduser --disabled-password hbrowser    # a dedicated user without sudo
```

On the **agent host**:

```console
$ pipx install git+https://github.com/tino-q/hbrowser
$ ssh-keygen -t ed25519 -f ~/.ssh/hbrowser_ed25519 -N ''
$ cat ~/.ssh/hbrowser_ed25519.pub   # add this line to /home/hbrowser/.ssh/authorized_keys on the browser host
$ mkdir -p ~/.config/hbrowser && cat > ~/.config/hbrowser/client.toml <<'EOF'
[host]
address = "browser-host.example"
EOF
$ hbrowser provision   # copies the driver
$ hbrowser doctor      # checks both machines and names the command for whatever is missing
$ hbrowser context create demo --virtual-screen
$ TAB=$(hbrowser -c demo open https://example.com | cut -d' ' -f1)
$ hbrowser -c demo js 'document.title' "$TAB"
"Example Domain"
```

`doctor` warns until a notifier is configured: with the default,
`kind = "none"`, `help-me` waits without telling anyone.

To try it on a single machine, set `transport = "local"` under `[host]`: the
driver then runs as a local subprocess and no SSH is involved.

## Concepts

| Concept | What it is |
|---|---|
| Context | A named, persistent Chrome: profile directory, CDP port, optional virtual screen. `default` is the one on the physical screen |
| Sandbox | A context with an id like `sbx-k3v9x2ab`, created with an owner and a purpose, always on its own virtual screen. Stopping it deletes its profile |
| Handoff | An agent's request for a person, and the person's `done` |
| Registry | One JSON file on the browser host that records every context, port and screen. Written atomically, guarded by file locks |

## CLI

| Command | What it does |
|---|---|
| `context create\|list\|show\|describe\|remove\|set-display` | Manage contexts |
| `sandbox start --owner <who> --purpose <what>` | Start a sandbox; prints its id |
| `sandbox list`, `sandbox stop <id>` | Who is using what; stop and delete |
| `[-c ctx] up [--force]`, `stop`, `status` | Lifecycle of one context |
| `[-c ctx] open <url>` | New tab; prints `<target-id> <url>` |
| `[-c ctx] targets` | One tab per line: `<target-id>  <title>  <url>` |
| `[-c ctx] nav\|js\|click\|type\|key ... <target>` | Act on one tab. `key` takes a letter, a digit or a name such as `Enter`, `Tab`, `Escape`, `ArrowDown`, `PageDown` |
| `[-c ctx] cookies <url> [target]`, `shot [file] <target>` | Read cookies; save a PNG locally |
| `-c ctx help-me '<reason>' [--timeout 15m]` | Ask for a person and wait |
| `done <ctx>`, `vnc-info <ctx>` | The person's side of a handoff |
| `-c ctx vnc-control on [minutes]\|off\|status` | Let VNC viewers type on a view-only screen, for a while |
| `run '<cmd>'`, `shell`, `-c ctx xrun '<cmd>'` | Shell access to the browser host; off by default |
| `provision`, `doctor` | Install the driver; check the installation |

The output of `open` and `targets` is a stable contract: scripts can parse it.

## Reading and input

Read the DOM first (`js`), and take a screenshot only when the DOM is not
enough. `click` and `type` send real browser input events through CDP. `click`
scrolls the element into view, moves the pointer to it and then presses; it
fails if the element has no visible box. Text arrives as key presses, and
`type` fails if no editable element has focus, instead of typing into nothing.
`nav` fails if the page cannot be loaded.

## Human handoff

```console
$ hbrowser -c "$SBX" help-me 'enter the 2FA code' --timeout 10m
```

`help-me` records the request on the browser host, calls the notifier and
blocks. It exits `0` when someone runs `hbrowser done <ctx>` and `3` when the
time is up. If the notifier fails, the request is withdrawn and the command
fails right away: nothing waits for a message nobody received. A context holds
one question at a time: a second `help-me` is refused while the first waits.

The notification carries the reason, the deadline, the command that ends the
wait and the command that prints how to watch the screen. It does not carry
the address of the browser host. Two notifiers are built in:

```toml
[notifier]
kind = "json"            # POSTs {"title","body","context","deadline_utc","done_command","view_command"}

[notifier.json]
url_file = "~/.config/hbrowser/webhook-url"   # must be chmod 600

# or

[notifier]
kind = "command"         # runs without a shell; the text arrives in HBROWSER_TITLE, HBROWSER_BODY, ...

[notifier.command]
argv = ["notify-send", "hbrowser"]
```

The `json` body is hbrowser's own shape. Chat services expect theirs, so point
it at a small relay, or use the `command` notifier with the service's CLI.

To watch the screen, run `hbrowser vnc-info <ctx>`: it prints an `ssh -L`
tunnel command, and any VNC client connected to that local port shows the
context. Without a TTY (cron, an agent), `--timeout` is capped by
`help_max_unattended`, so an unattended job cannot block for hours.

## Virtual screens

`context set-display <name>` gives a stopped context its own Xvnc, and
sandboxes always get one. `--view-only` makes the screen read-only for VNC
viewers; `vnc-control on 15` opens keyboard and pointer for 15 minutes and
closes them again by itself.

## Configuration

One file on the agent host, `~/.config/hbrowser/client.toml` (or
`$HBROWSER_CONFIG`), with no credentials in it. The `[browser_host]` section is
forwarded to the driver as `HBROWSER_*` variables on every call. Every key is
listed in [docs/config.md](docs/config.md).

## Security and limitations

Read [docs/security.md](docs/security.md) before pointing agents at accounts
that matter. The short version:

- **One browser host is one trust domain.** Whoever holds the SSH key can use
  every session in every context. Contexts isolate profiles from each other,
  not agents from each other.
- **Profiles hold live credentials.** A stolen disk is a stolen session. Use
  disk encryption on the browser host.
- **`run`, `shell` and `xrun` execute arbitrary commands** as the browser-host
  user. They are off unless `allow_shell = true`, and that switch only guards
  the CLI: the real boundary is the SSH key and a user without sudo.
- **Virtual screens listen on loopback without authentication.** Any local user
  of the browser host can watch and control them. Keep one trusted user there;
  `hbrowser doctor` warns otherwise.
- **Notifications leave your machine.** The reason an agent writes, and the
  name of the context, travel through the notifier's service. The reason is cut
  to 300 characters and sent as data, never through a shell.
- **The cap is soft.** `max_chrome` stops new sandboxes; it does not limit
  `context create`, and it is the caller's config that sets it.
- A browser can reach whatever its host can reach, including `file://` URLs and
  the local network.
- The browser host must be Linux.

## Responsible use

hbrowser is for automating accounts and services that are yours, or that you
are authorized to operate, within their terms. For logins, second factors and
approvals, hand off to a person.

## Testing

```console
$ pip install -e '.[dev]'
$ python -m pytest -q
```

The suite needs no browser. `tests/fake_cdp.py` is a small stand-in for
Chrome's debugging endpoint (HTTP plus WebSocket), started through
`tests/fake-chrome` so the driver finds the process it expects. The CLI tests
run the tab commands, the lifecycle and the handoff against it with
`transport = "local"`. `demo/run_demo.sh` runs the same flow against a real
Chrome.

## Status

Version 0.1. What has actually been exercised is listed in
[docs/status.md](docs/status.md), along with the known gaps.

## History

I built this as a private tool, starting in June 2026, and used it daily
before publishing it. The original lived inside a private repository, with
comments in Spanish and with machine names and accounts all through it. The commits
dated before December 2026 are that history rebuilt: the driver as it stood on
each of those days, translated to English and with private names replaced. The
client was a shell script tied to my setup; the Python client, the notifier,
`doctor` and the browserless tests were written for this release.

## License

MIT
