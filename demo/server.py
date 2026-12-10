"""A page that only a person can finish: it asks for a code printed on this terminal.

Stands in for a login or a 2FA prompt in the demo. Standard library only.
"""

from __future__ import annotations

import http.server
import secrets
import sys

CODE = f"{secrets.randbelow(10**6):06d}"
PAGE = """<!doctype html>
<title>{title}</title>
<h1>{title}</h1>
<form method="post">
  <label>Code <input name="code" autofocus autocomplete="off"></label>
  <button id="submit">Continue</button>
</form>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def page(self, title: str) -> None:
        body = PAGE.format(title=title).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self.page("Enter the code")

    def do_POST(self) -> None:
        form = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
        self.page("Signed in" if form == f"code={CODE}" else "Wrong code, try again")

    def log_message(self, *args) -> None:
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
    print(f"demo server on http://127.0.0.1:{port} - the code is {CODE}", flush=True)
    http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
