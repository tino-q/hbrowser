#!/usr/bin/env bash
# The whole flow on one machine: a context, a sandbox, and a handoff to a person.
#
# Needs Chrome and Xvnc here (see the README quick start). Uses its own config
# and state under a temporary directory and removes them at the end.
#
#   bash demo/run_demo.sh            a `done` is sent automatically after 3 seconds
#   bash demo/run_demo.sh --human    you type the code yourself over VNC and run `done`
set -euo pipefail

human=false
[[ ${1:-} == --human ]] && human=true

here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
export HBROWSER_CONFIG=$work/client.toml
export HBROWSER_STATE_DIR=$work/state
export HBROWSER_PROFILE_ROOT=$work/profiles
export HBROWSER_SANDBOX_ROOT=$work/sandboxes
export HBROWSER_DEFAULT_DATA_DIR=$work/profiles/default

cat >"$HBROWSER_CONFIG" <<TOML
[host]
transport = "local"

[notifier]
kind = "command"

[notifier.command]
argv = ["sh", "-c", 'printf "%s\n" "\$HBROWSER_TITLE" "\$HBROWSER_BODY" > "\$0"', "$work/notification.txt"]
TOML

sandbox=
server=
cleanup() {
  [[ -n $sandbox ]] && hbrowser sandbox stop "$sandbox" >/dev/null 2>&1 || true
  hbrowser -c work stop >/dev/null 2>&1 || true
  [[ -n $server ]] && kill "$server" 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*"; }

step "start the page that only a person can finish"
python3 "$here/server.py" 8099 &
server=$!
sleep 1

step "a persistent context: its own Chrome and profile"
hbrowser context create work --virtual-screen
tab=$(hbrowser -c work open https://example.com | cut -d' ' -f1)
sleep 2
hbrowser -c work js 'document.title' "$tab"

step "a sandbox: throwaway Chrome on its own screen, with an owner and a purpose"
sandbox=$(hbrowser sandbox start --owner demo-agent --purpose 'log in to the demo form')
hbrowser sandbox list
tab=$(hbrowser -c "$sandbox" open http://127.0.0.1:8099 | cut -d' ' -f1)
sleep 1

step "the agent reaches a step it cannot do and asks for a person"
hbrowser -c "$sandbox" help-me 'enter the code shown by the demo server' --timeout 2m &
waiting=$!
sleep 2
echo "-- what the notifier delivered:"
cat "$work/notification.txt"
hbrowser vnc-info "$sandbox"

if $human; then
  echo "-- over to you: type the code in the sandbox, then run: hbrowser done $sandbox"
  echo "   (in another terminal: export HBROWSER_CONFIG=$HBROWSER_CONFIG HBROWSER_STATE_DIR=$HBROWSER_STATE_DIR)"
else
  sleep 3
  hbrowser done "$sandbox"
fi

status=0
wait "$waiting" || status=$?
echo "-- help-me returned $status"

step "the agent carries on"
hbrowser -c "$sandbox" js 'document.title' "$tab"
hbrowser sandbox stop "$sandbox"
sandbox=
hbrowser sandbox list
exit "$status"
