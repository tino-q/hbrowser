#!/usr/bin/env python3
"""Minimal CDP driver for the Chrome on the browser host (--remote-debugging-port=9222).

Runs on the browser host, invoked over ssh by the client. Talks to Chrome over the
DevTools WebSocket. For `eval`/`nav`, pass `-` as the argument to read the
expression/url from stdin — that avoids quote-escaping hell through ssh.

Usage:
  driver.py targets
  driver.py cookies [url] [target_id]  # dump cookies (incl HttpOnly) as JSON; url filters by domain
  driver.py nav  <url|->  [target_id]   # navigate (newest page if no id), waits for load
  driver.py eval <js|->   [target_id]   # eval JS in page, prints JSON result
  driver.py shot <outfile> [target_id]
  driver.py title         [target_id]
  driver.py new  <url>                  # open a fresh tab
  driver.py close <target_id>
"""
import json, os, sys, urllib.request
from websocket import create_connection

PORT = 9222
BASE = f"http://localhost:{PORT}"
# ws recv/connect timeout; long `eval` loops (bulk fetch) need more than the
# old hardcoded 30s — override per-call with HBROWSER_CDP_TIMEOUT
TIMEOUT = int(os.environ.get("HBROWSER_CDP_TIMEOUT", "180"))


def http(path, method="GET"):
    req = urllib.request.Request(BASE + path, method=method)
    raw = urllib.request.urlopen(req, timeout=10).read().decode()
    # /json/close/<id> answers plain text ("Target is closing"), not JSON: without
    # this, `close` closes the tab and still dies with a JSONDecodeError.
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def pages():
    return [t for t in http("/json/list") if t.get("type") == "page"]


def pick(target_id=None):
    ps = pages()
    if not ps:
        sys.exit("no page targets (is Chrome up? `hbrowser up`)")
    if target_id:
        for t in ps:
            if t["id"] == target_id:
                return t
        sys.exit(f"target {target_id} not found")
    return ps[0]  # newest first


def arg_or_stdin(val):
    return sys.stdin.read() if val == "-" else val


class CDP:
    def __init__(self, ws_url):
        self.ws = create_connection(ws_url, timeout=TIMEOUT, max_size=None)
        self.i = 0

    def cmd(self, method, **params):
        self.i += 1
        self.ws.send(json.dumps({"id": self.i, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.i:
                if "error" in msg:
                    sys.exit("CDP error: " + json.dumps(msg["error"]))
                return msg.get("result", {})

    def wait_event(self, name, limit=400, settle=10):
        self.ws.settimeout(settle)  # don't block forever if the event never comes
        try:
            for _ in range(limit):
                msg = json.loads(self.ws.recv())
                if msg.get("method") == name:
                    return msg.get("params", {})
        finally:
            self.ws.settimeout(TIMEOUT)

    def close(self):
        self.ws.close()


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    action = sys.argv[1]

    if action == "targets":
        for t in pages():
            print(f'{t["id"]}  {t.get("title","")[:40]:40}  {t["url"]}')
        return

    if action == "new":
        d = http(f"/json/new?{sys.argv[2]}", method="PUT")
        print(d.get("id"), d.get("url"))
        return

    if action == "close":
        http(f"/json/close/{sys.argv[2]}")
        print("closed", sys.argv[2])
        return

    if action == "title":
        print(pick(sys.argv[2] if len(sys.argv) > 2 else None).get("title"))
        return

    if action == "nav":
        url = arg_or_stdin(sys.argv[2]).strip()
        t = pick(sys.argv[3] if len(sys.argv) > 3 else None)
        c = CDP(t["webSocketDebuggerUrl"])
        c.cmd("Page.enable")
        c.cmd("Page.navigate", url=url)
        try:
            c.wait_event("Page.loadEventFired")
        except Exception:
            pass  # SPAs (x.com, etc.) may never fire a clean load event; the page still renders
        title = c.cmd("Runtime.evaluate", expression="document.title", returnByValue=True)
        print("loaded:", title["result"].get("value"))
        c.close()
        return

    if action == "eval":
        expr = arg_or_stdin(sys.argv[2])
        t = pick(sys.argv[3] if len(sys.argv) > 3 else None)
        c = CDP(t["webSocketDebuggerUrl"])
        r = c.cmd("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            sys.exit("JS error: " + r["exceptionDetails"].get("text", "?"))
        print(json.dumps(r["result"].get("value"), ensure_ascii=False))
        c.close()
        return

    if action == "click":
        # real mouse click at the center of <selector> — carries a user gesture
        # (unlike a JS .click()), so fullscreen/autoplay/etc. work.
        sel = arg_or_stdin(sys.argv[2])
        t = pick(sys.argv[3] if len(sys.argv) > 3 else None)
        c = CDP(t["webSocketDebuggerUrl"])
        rect = c.cmd("Runtime.evaluate", returnByValue=True, expression=(
            "(()=>{const e=document.querySelector(" + json.dumps(sel) + ");"
            "if(!e)return null;const r=e.getBoundingClientRect();"
            "return {x:r.left+r.width/2,y:r.top+r.height/2}})()"))["result"].get("value")
        if not rect:
            sys.exit("selector not found: " + sel)
        for ev in ("mousePressed", "mouseReleased"):
            c.cmd("Input.dispatchMouseEvent", type=ev, x=rect["x"], y=rect["y"],
                  button="left", clickCount=1)
        print(f'clicked {sel} @ {round(rect["x"])},{round(rect["y"])}')
        c.close()
        return

    if action == "key":
        # send a real key press (carries a user gesture). e.g. `key f` for YT fullscreen.
        spec = {
            "f": ("f", "KeyF", 70), "k": ("k", "KeyK", 75), "j": ("j", "KeyJ", 74),
            "l": ("l", "KeyL", 76), "m": ("m", "KeyM", 77), "space": (" ", "Space", 32),
            "Escape": ("Escape", "Escape", 27), "ArrowRight": ("ArrowRight", "ArrowRight", 39),
            "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37),
        }
        name = sys.argv[2]
        key, code, vk = spec.get(name, (name, name, 0))
        t = pick(sys.argv[3] if len(sys.argv) > 3 else None)
        c = CDP(t["webSocketDebuggerUrl"])
        text = key if len(key) == 1 else ""
        c.cmd("Input.dispatchKeyEvent", type="keyDown", key=key, code=code,
              windowsVirtualKeyCode=vk, text=text)
        c.cmd("Input.dispatchKeyEvent", type="keyUp", key=key, code=code,
              windowsVirtualKeyCode=vk)
        print("key:", name)
        c.close()
        return

    if action == "cookies":
        # dump cookies (incl. HttpOnly) via CDP. `driver.py cookies [url] [target_id]`.
        # url filters by domain (Network.getCookies urls=[...]); '-' or empty means every
        # cookie of the current frame. Prints JSON [{name,value,domain,...}].
        url = sys.argv[2] if len(sys.argv) > 2 else ""
        t = pick(sys.argv[3] if len(sys.argv) > 3 else None)
        c = CDP(t["webSocketDebuggerUrl"])
        params = {"urls": [url]} if url and url != "-" else {}
        r = c.cmd("Network.getCookies", **params)
        print(json.dumps(r.get("cookies", []), ensure_ascii=False))
        c.close()
        return

    if action == "shot":
        out = sys.argv[2]
        t = pick(sys.argv[3] if len(sys.argv) > 3 else None)
        c = CDP(t["webSocketDebuggerUrl"])
        import base64
        r = c.cmd("Page.captureScreenshot", format="png")
        open(out, "wb").write(base64.b64decode(r["data"]))
        print(out)
        c.close()
        return

    sys.exit("unknown action: " + action)


if __name__ == "__main__":
    main()
