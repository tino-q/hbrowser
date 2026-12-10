import http.server
import json
import threading

import pytest

from hbrowser import notify
from hbrowser.config import Notifier

HOSTILE_REASON = "please log in; rm -rf ~ $(reboot) @everyone `id`"


@pytest.fixture
def webhook():
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(500 if self.path.endswith("/broken") else 204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/hook/s3cr3t-path", received
    server.shutdown()


def message(reason=HOSTILE_REASON):
    return notify.help_message("sbx-abcd1234", reason, "2030-01-01 10:15 UTC", "ssh -N -L 5950:127.0.0.1:5950 host")


def test_the_message_tells_the_person_what_to_run():
    built = message("enter the 2FA code")
    assert built.done_command == "hbrowser done sbx-abcd1234"
    assert built.done_command in built.body and built.view_command in built.body and "enter the 2FA code" in built.body


def test_the_reason_is_cut_before_it_leaves_the_machine():
    assert "x" * 300 in message("x" * 5000).body
    assert "x" * 301 not in message("x" * 5000).body


def test_json_posts_the_message_as_data(webhook, tmp_path):
    url, received = webhook
    url_file = tmp_path / "webhook-url"
    url_file.write_text(url + "\n")
    url_file.chmod(0o600)
    notify.send(Notifier(kind="json", url_file=str(url_file)), message())
    path, body = received[0]
    assert path == "/hook/s3cr3t-path"
    assert set(body) == {"title", "body", "context", "deadline_utc", "done_command", "view_command"}
    assert HOSTILE_REASON in body["body"]


def test_a_webhook_file_others_can_read_is_refused(webhook, tmp_path):
    url, received = webhook
    url_file = tmp_path / "webhook-url"
    url_file.write_text(url)
    url_file.chmod(0o644)
    with pytest.raises(notify.NotifyError, match="chmod 600"):
        notify.send(Notifier(kind="json", url_file=str(url_file)), message())
    assert received == []


def test_a_failing_webhook_is_reported_without_its_url(webhook):
    url, _ = webhook
    for target in (url + "/broken", "http://127.0.0.1:1/hook/s3cr3t-path"):
        with pytest.raises(notify.NotifyError) as error:
            notify.send(Notifier(kind="json", url_env="HOOK"), message(), environ={"HOOK": target})
        assert "s3cr3t" not in str(error.value) and "127.0.0.1" in str(error.value)


def test_a_url_that_is_not_http_is_refused_without_echoing_it():
    for bad in ("file:///etc/hostname", "http://[bad/s3cr3t-path", "s3cr3t-path"):
        with pytest.raises(notify.NotifyError) as error:
            notify.send(Notifier(kind="json", url_env="HOOK"), message(), environ={"HOOK": bad})
        assert "s3cr3t" not in str(error.value) and "hostname" not in str(error.value)


def test_command_runs_without_a_shell_and_gets_the_text_as_environment(tmp_path):
    output = tmp_path / "seen.json"
    script = "import json, os, sys; json.dump({'argv': sys.argv[1:], 'body': os.environ['HBROWSER_BODY'], 'done': os.environ['HBROWSER_DONE_COMMAND']}, open(sys.argv[1], 'w'))"
    notifier = Notifier(kind="command", argv=("python3", "-c", script, str(output), "$(not expanded)"))
    notify.send(notifier, message(), environ={"PATH": "/usr/bin:/bin"})
    seen = json.loads(output.read_text())
    assert seen["argv"] == [str(output), "$(not expanded)"]
    assert HOSTILE_REASON in seen["body"]
    assert seen["done"] == "hbrowser done sbx-abcd1234"


def test_a_failing_command_is_an_error():
    with pytest.raises(notify.NotifyError, match="exited with 1"):
        notify.send(Notifier(kind="command", argv=("false",)), message(), environ={"PATH": "/usr/bin:/bin"})
    with pytest.raises(notify.NotifyError, match="could not run"):
        notify.send(Notifier(kind="command", argv=("no-such-notifier",)), message(), environ={"PATH": "/usr/bin:/bin"})
