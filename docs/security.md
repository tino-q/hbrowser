# Security

## What is at stake

| Asset | Where it lives |
|---|---|
| Browser profiles, with live sessions | Browser host, under `~/.local/share/hbrowser` |
| The SSH key that reaches the browser host | Agent host |
| The webhook URL of the notifier | Agent host, in a `0600` file or an environment variable |
| The browser host itself | |

## Who might misuse it

1. An agent steered by the content of a page it reads (prompt injection).
2. Another process or user that can read the SSH key.
3. Another local process or user on the browser host.
4. The third-party service that receives notifications.

## What an agent can do with the CLI

| Capability | Consequence | What v0.1 does about it |
|---|---|---|
| Act in any context it can name (`js`, `cookies`, `shot`) | It can use the sessions of every context | Nothing: isolation is between profiles, not between agents. One browser host is one trust domain |
| `run`, `shell`, `xrun` | Arbitrary commands as the browser-host user | Off unless `allow_shell = true`. This is a guardrail in the client, not a boundary: whoever holds the key can run `ssh` directly. The boundary is the key, a user without sudo and, if you want one, a forced command in `authorized_keys` (not tested with this tool) |
| `sandbox start` in a loop | Memory exhaustion | `max_chrome`: at the cap, `sandbox start` is refused and nothing is closed. The cap is soft: it comes from the caller's config, and `context create` is not limited by it |
| `help-me` in a loop, with free text | Noise for a person, and text sent to a third party | One pending question per context: a second one is refused. The wait is capped without a TTY. The reason is cut to 300 characters and travels as JSON data or an environment variable, never through a shell |
| Navigate to `file://` or local-network URLs | The browser reads what its host can read | Nothing: run the browser host where that is acceptable |

## SSH

Key authentication only; the code has no other mode. The options are fixed:
`IdentitiesOnly=yes`, `BatchMode=yes`, and `StrictHostKeyChecking=yes` (or
`accept-new` if the config says so). Use a dedicated ed25519 key with mode
`0600`; `hbrowser doctor` checks it.

## The CDP socket

Chrome's debugging port gives full control of the browser. Two things keep it
closed:

- It listens on loopback only, and the client never forwards it. All traffic
  to the browser host is SSH.
- Chrome is started without `--remote-allow-origins`, and the driver connects
  without an `Origin` header. A web page open in that same Chrome therefore
  cannot open a WebSocket to the debugging port, because browsers always send
  `Origin`. Earlier versions passed `--remote-allow-origins=*`, which removed
  that protection.

Any local process of the same machine can still connect to the port. That is
attacker 3, and the answer is a single trusted user on the browser host.

## Virtual screens

Each Xvnc listens on loopback with no authentication, so any local user of the
browser host can watch and control the screens. `hbrowser doctor` warns when
the host has more than one login user or an X display owned by someone else.
`--view-only` and `vnc-control` protect against mistakes by whoever is
watching, not against someone with a local shell.

## Notifications

Whatever goes to the notifier passes through that service: the reason the
agent wrote, the name of the context and the deadline. The message carries
two commands to run, `hbrowser done <ctx>` and `hbrowser vnc-info <ctx>`,
never a link that grants access and never the address, user or key of the
browser host. `vnc-info` prints the tunnel on the person's own machine. The webhook file must be `0600` or the client
refuses to read it, and errors name only the host of the URL.

## The driver's checks

Before sending a CDP command or a signal, the driver verifies that the process
listening on the context's port is Chrome, with that port and that profile
directory on its command line. This catches mistakes: a reused PID, a port
taken by something else, a stale registry. It is not a sandbox.

## Not in v0.1

- Per-key limits on which contexts an agent may use.
- Any HTTP service. A web page for the handoff would need a loopback bind, a
  generated token compared in constant time, `Host` and `Origin` checks and
  single-use links; none of that exists yet, so there is no such page.
