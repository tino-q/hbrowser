# Configuration

The client reads one TOML file on the agent host: `~/.config/hbrowser/client.toml`,
or the path in `HBROWSER_CONFIG`. It holds no credentials. Unknown sections and
keys are rejected, so a typo fails loudly instead of being ignored.

```toml
[host]
address         = "browser-host.example"   # required unless transport = "local"
user            = "hbrowser"
port            = 22
identity_file   = "~/.ssh/hbrowser_ed25519"
host_key_policy = "yes"            # "yes" | "accept-new"
connect_timeout = 12
transport       = "ssh"            # "ssh" | "local" (the driver as a local subprocess)

[client]
default_context     = "default"
cdp_timeout         = 180          # seconds a CDP call may take
allow_shell         = false        # gates run, shell and xrun
help_max_unattended = "15m"        # cap for help-me when stdin is not a TTY

[browser_host]                     # forwarded to the driver as HBROWSER_* variables
python         = "python3"
chrome_bin     = "google-chrome-stable"
max_chrome     = 10                # soft cap on running Chromes; sandboxes stop at it
keymap         = "us"              # keyboard layout of the virtual screens
geometry       = "1920x1200"       # size of the virtual screens
input_pause_ms = 50                # fixed pause between input events; 0 disables it
chrome_flags   = []                # extra flags for every Chrome

[notifier]
kind = "none"                      # "json" | "command" | "none"

[notifier.json]
url_file = "~/.config/hbrowser/webhook-url"   # must be chmod 600
# url_env = "HBROWSER_WEBHOOK_URL"            # alternative; exactly one of the two

[notifier.command]
argv = ["notify-send", "hbrowser"] # run without a shell
```

## Selecting a context

`-c <name>` wins, then `HBROWSER_CONTEXT`, then `default_context`. Commands
that apply to the whole browser host (`sandbox`, `run`, `shell`, `provision`,
`doctor`, `done`, `vnc-info`) refuse `-c`.

## The driver's variables

The driver reads no file. The client puts these in front of every remote
command, so the limits that apply are those of the caller's `client.toml`.

| Variable | From | Meaning |
|---|---|---|
| `HBROWSER_CDP_TIMEOUT` | `[client] cdp_timeout` | Seconds for a CDP call |
| `HBROWSER_MAX_CHROME` | `[browser_host] max_chrome` | Soft cap on running Chromes |
| `HBROWSER_KEYMAP` | `keymap` | Layout set on each virtual screen |
| `HBROWSER_GEOMETRY` | `geometry` | Virtual screen size |
| `HBROWSER_INPUT_PAUSE_MS` | `input_pause_ms` | Pause between input events |
| `HBROWSER_CHROME_BIN` | `chrome_bin` | Chrome executable |
| `HBROWSER_CHROME_FLAGS` | `chrome_flags` | JSON list of extra flags |

Set on the browser host itself, or in the caller's environment with the local
transport, these change where the driver keeps things: `HBROWSER_STATE_DIR`
(`~/.local/state/hbrowser`), `HBROWSER_PROFILE_ROOT`, `HBROWSER_SANDBOX_ROOT`,
`HBROWSER_DEFAULT_DATA_DIR`, `HBROWSER_DISPLAY_RANGE` (`10-49`),
`HBROWSER_SANDBOX_DISPLAY_RANGE` (`50-89`), `HBROWSER_START_TIMEOUT`,
`HBROWSER_STOP_TIMEOUT`.

## The notifier's variables

With `kind = "command"`, the program receives `HBROWSER_TITLE`,
`HBROWSER_BODY`, `HBROWSER_CONTEXT`, `HBROWSER_DEADLINE_UTC`,
`HBROWSER_DONE_COMMAND` and `HBROWSER_VIEW_COMMAND`. With `kind = "json"`, the
same six values are the keys of the POST body.
