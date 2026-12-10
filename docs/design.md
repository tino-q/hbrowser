# Design

## Two programs

`hbrowser` (the client) runs where the agents run. It reads the config, builds
one shell command and runs it on the browser host over SSH. `driver.py` runs on
the browser host for the length of one command: it reads and writes the
registry, starts or stops Chrome and Xvnc, and speaks CDP to Chrome over
loopback. Between commands nothing of hbrowser stays running: only the
browsers, their virtual screens and, while `vnc-control` is on, the timer that
turns it off.

The driver is a single file on purpose. The client copies it to a machine
where the package is not installed and which may only have Python 3.10. So it
imports the standard library and `websocket-client`, reads no config file, and
gets every setting as an environment variable in front of the command.
Provisioning sends the file over stdin, runs `protocol-version` on the copy,
and only then moves it into place. Before lifecycle, input and handoff
commands the client asks the browser host for its protocol number and
provisions again when it differs from its own. The most frequent tab commands (`open`,
`targets`, `nav`, `js`, `cookies`, `title`, `close`) skip that round trip, so a new browser host
needs one `hbrowser provision`.

## The registry

`~/.local/state/hbrowser/contexts.json` holds one record per context: port,
profile directory, screen, and for sandboxes the owner, purpose and times. It
is replaced atomically (temporary file, `fsync`, `rename`) and is `0600`.

Two kinds of lock, both `flock` on files:

- The registry lock: shared to read, exclusive to change the set of contexts.
- One lock per context: shared for tab commands, exclusive for start and stop.

A tab command holds the registry lock shared and its context lock shared, so
many agents can work in one context at once, and a `stop` waits for them.

## Identity before action

A record says "port 9224, profile `.../profiles/work`". Before the driver
trusts that, it finds the process listening on the port through `/proc`, and
checks that it is Chrome and that its command line has exactly that port and
that profile directory. If something else holds the port, the state is
`conflict` and the driver refuses to connect, signal or start.

`stop` asks Chrome to close over CDP and waits until the process is gone, the
port is free and the profile lock is released. Only `up --force` and sandbox
stops escalate to SIGTERM and SIGKILL, and each signal re-checks identity
first, so a reused PID is never signaled.

## Ports and screens

A named context gets the next free port from 9223 up, and keeps it for life,
including after `context remove`. Sandboxes also keep their port forever as a
tombstone. A command that was queued for a stopped sandbox therefore finds
nothing, instead of a different browser that inherited the port.

Screens are different: a sandbox's display number returns to the pool when it
stops, because nothing addresses a context by display.

## Sandboxes

`sandbox start` counts running contexts first, without the exclusive lock, so
a hung Chrome cannot block everyone. It then takes the exclusive lock, counts
active sandboxes (including ones still starting), and refuses at the cap. The
record is written before Chrome starts; if the start fails, or a `stop` slips
in between, the sandbox is rolled back. `sandbox stop` always escalates and
then deletes the profile, after checking that the path is inside the sandbox
root and no longer locked.

## Handoff

`help-request` writes `help/<context>.json` with an id, the reason and a
deadline, and refuses if a question is already pending there. `help-wait`
polls that file until `done` is set, the file disappears, or the time is up.
`help-done` sets the flag. Writes are atomic, and an expired file is deleted
by whoever reads it next, so a `done` from yesterday cannot release a wait
from today.

Several processes can wait on one request, for example a `wait-human` that
joined a `help-me`. So an answered request stays readable for a minute
instead of being deleted by the first reader, and a waiter that times out
withdraws only the request whose id it was waiting on.

The client sits between request and wait: it sends the notification, and
withdraws the request if sending fails. The request allows two minutes for
that before its waiter has to arrive.

## Tabs

`open` returns a target id, and every tab command takes one. With no target
the driver lists the open tabs and fails. The one exception is a context whose
only tab is `about:blank`.

## Input

`click` scrolls the element into view, resolves its center with JavaScript and
sends pointer events through `Input.dispatchMouseEvent`: move, press, release.
An element with an empty box is refused. `type` checks
that an editable element has focus, following shadow roots and same-origin
frames, and sends each character as a key press. A fixed pause separates
events so pages observe them as distinct.
