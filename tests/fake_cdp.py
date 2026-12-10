"""A stand-in for Chrome's remote debugging endpoint, for tests without a browser.

Speaks just enough HTTP (`/json/*`) and WebSocket CDP for the driver: page
targets, navigation, evaluation, input events, screenshots and cookies. Like
Chrome without --remote-allow-origins, it refuses a WebSocket handshake that
carries an Origin header.

Run it through `fake-chrome` (same directory), which gives the process the
name the driver expects to find behind the debugging port.
"""

from __future__ import annotations

import base64
import hashlib
import json
import socketserver
import struct
import sys
import threading
import urllib.parse

WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# 1x1 transparent PNG.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


class Browser:
    def __init__(self, port: int):
        self.port = port
        self.pages: dict[str, dict] = {}
        self.counter = 0
        self.cookies = [{"name": "session", "value": "1", "domain": "example.com", "path": "/", "secure": False}]
        self.new_page("about:blank")

    def new_page(self, url: str) -> dict:
        self.counter += 1
        page = {"id": f"PAGE{self.counter}", "url": url, "title": title_of(url), "inputs": []}
        self.pages[page["id"]] = page
        return page

    def describe(self, page: dict) -> dict:
        return {
            "id": page["id"],
            "type": "page",
            "title": page["title"],
            "url": page["url"],
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/{page['id']}",
        }


def title_of(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or url


def evaluate(page: dict, expression: str):
    if expression == "document.title":
        return page["title"]
    if expression == "location.href":
        return page["url"]
    if expression == "window.__inputs":
        return page["inputs"]
    if "getBoundingClientRect" in expression:
        if "#missing" in expression:
            return None
        hidden = "#hidden" in expression
        return {
            "x": 0 if hidden else 10,
            "y": 0 if hidden else 20,
            "width": 0 if hidden else 80,
            "height": 0 if hidden else 24,
        }
    if "activeElement" in expression:
        return True
    return expression


def answer(browser: Browser, page: dict | None, method: str, params: dict) -> tuple[dict, list[dict]]:
    """Return (result, events to push after the reply)."""
    if method == "Page.navigate":
        if ".invalid" in params["url"]:
            return {"frameId": page["id"], "errorText": "net::ERR_NAME_NOT_RESOLVED"}, []
        page.update(url=params["url"], title=title_of(params["url"]))
        return {"frameId": page["id"]}, [{"method": "Page.loadEventFired", "params": {"timestamp": 0}}]
    if method == "Runtime.evaluate":
        return {"result": {"type": "object", "value": evaluate(page, params["expression"])}}, []
    if method.startswith("Input."):
        page["inputs"].append({"method": method, **params})
        return {}, []
    if method == "Page.captureScreenshot":
        return {"data": base64.b64encode(PNG).decode()}, []
    if method in ("Storage.getCookies", "Network.getCookies"):
        return {"cookies": browser.cookies}, []
    if method == "Browser.getWindowForTarget":
        return {"windowId": 1, "bounds": {}}, []
    return {}, []


def read_frame(stream) -> tuple[int, bytes] | None:
    head = stream.read(2)
    if len(head) < 2:
        return None
    opcode, length = head[0] & 0x0F, head[1] & 0x7F
    if length == 126:
        length = struct.unpack(">H", stream.read(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", stream.read(8))[0]
    mask = stream.read(4) if head[1] & 0x80 else b""
    payload = stream.read(length)
    if mask:
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return opcode, payload


def text_frame(message: dict) -> bytes:
    payload = json.dumps(message).encode()
    if len(payload) < 126:
        return bytes([0x81, len(payload)]) + payload
    if len(payload) < 65536:
        return bytes([0x81, 126]) + struct.pack(">H", len(payload)) + payload
    return bytes([0x81, 127]) + struct.pack(">Q", len(payload)) + payload


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        request_line = self.rfile.readline().decode().split()
        if len(request_line) < 2:
            return
        headers = {}
        while (line := self.rfile.readline().decode().strip()) != "":
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        path = request_line[1]
        if headers.get("upgrade", "").lower() == "websocket":
            self.websocket(path, headers)
        else:
            self.http(path)

    def reply(self, status: str, body: bytes = b"", content_type: str = "application/json") -> None:
        head = f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        self.wfile.write(head.encode() + body)

    def http(self, path: str) -> None:
        browser: Browser = self.server.browser
        if path == "/json/version":
            body = {
                "Browser": "FakeChrome/1.0",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{browser.port}/devtools/browser/fake",
            }
        elif path == "/json/list":
            body = [browser.describe(page) for page in browser.pages.values()]
        elif path.startswith("/json/new?"):
            body = browser.describe(browser.new_page(urllib.parse.unquote(path.split("?", 1)[1])))
        elif path.startswith("/json/close/"):
            if browser.pages.pop(urllib.parse.unquote(path.rsplit("/", 1)[1]), None) is None:
                self.reply("404 Not Found", b"No such target id", "text/plain")
                return
            self.reply("200 OK", b"Target is closing", "text/plain")
            return
        else:
            self.reply("404 Not Found")
            return
        self.reply("200 OK", json.dumps(body).encode())

    def websocket(self, path: str, headers: dict) -> None:
        if "origin" in headers:
            self.reply(
                "403 Forbidden", b"Rejected an incoming WebSocket connection with an Origin header", "text/plain"
            )
            return
        browser: Browser = self.server.browser
        accept = base64.b64encode(
            hashlib.sha1((headers["sec-websocket-key"] + WEBSOCKET_GUID).encode()).digest()
        ).decode()
        self.wfile.write(
            f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )
        page = browser.pages.get(path.rsplit("/", 1)[1])
        while (frame := read_frame(self.rfile)) is not None:
            opcode, payload = frame
            if opcode == 8:
                return
            if opcode != 1:
                continue
            message = json.loads(payload)
            result, events = answer(browser, page, message["method"], message.get("params", {}))
            self.wfile.write(text_frame({"id": message["id"], "result": result}))
            for event in events:
                self.wfile.write(text_frame(event))
            self.wfile.flush()
            if message["method"] == "Browser.close":
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main(argv: list[str]) -> int:
    port = next(int(arg.split("=", 1)[1]) for arg in argv if arg.startswith("--remote-debugging-port="))
    with Server(("127.0.0.1", port), Handler) as server:
        server.browser = Browser(port)
        server.serve_forever(poll_interval=0.05)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
