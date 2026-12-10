# Status

Version 0.1.0. This page lists what has actually been run, not what should work.

## Exercised

| What | Where |
|---|---|
| The test suite, without a browser | Python 3.12 on Ubuntu 24.04; CI runs it on 3.11, 3.12 and 3.13, and the driver tests on 3.10 |
| `demo/run_demo.sh` against a real browser: a context on a virtual screen, a sandbox, `help-me`, `done`, cleanup | Chrome 149, Python 3.12, TigerVNC 1.13, an Ubuntu 24.04 based desktop, local transport |
| `click` (including an element below the fold and a hidden one), `type`, `key`, `shot`, `cookies`, `nav` (including a page that does not resolve), `close` and `status` against real pages | Same machine |
| Two waiters released by one `done`, and a second question refused | Same machine |
| Chrome accepting the driver's connection without `--remote-allow-origins` | Chrome 149 |

The driver's logic (registry, locks, identity checks, sandboxes, screens,
handoff) ran daily in the private tool this came from, between June and
December 2026, over SSH.

## Not exercised yet

- The SSH transport of this client against a real browser host. The command
  it builds is covered by tests, and the driver it runs is the same file, but
  the two have not been run together end to end.
- Chromium instead of Chrome.
- A browser host that only has Python 3.10.
- `--view-only` and `vnc-control` with a real Xvnc in this version. They are
  covered with mocks.
- The `json` notifier against a real chat service.
- A forced command in `authorized_keys`.
- macOS as the agent host.

## Known gaps

- No per-key limit on which contexts an agent may use.
- No web page for the handoff: the person answers with `hbrowser done`.
- `default`, the context on the physical screen, needs a logged-in desktop
  session on the browser host.
