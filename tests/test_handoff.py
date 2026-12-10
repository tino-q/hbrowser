"""help-me blocks until a person runs `done` from another process."""

import sys
import time

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the driver uses fcntl and /proc")

NOTIFY_TO_FILE = """
[notifier]
kind = "command"
[notifier.command]
argv = ["sh", "-c", 'printf "%s" "$HBROWSER_BODY" > "$0"', "{path}"]
"""


def wait_for_file(path, timeout=10):
    deadline = time.monotonic() + timeout
    while not path.exists() or not path.read_text():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)
    return path.read_text()


def test_help_me_returns_zero_once_someone_runs_done(installation, tmp_path):
    note = tmp_path / "note.txt"
    installation.write_config(NOTIFY_TO_FILE.format(path=note))
    waiting = installation.popen("help-me", "enter the 2FA code", "--timeout", "30s")
    body = wait_for_file(note)
    assert "enter the 2FA code" in body and "hbrowser done default" in body and "hbrowser vnc-info default" in body
    assert waiting.poll() is None, "help-me must still be blocked"
    installation.ok("done", "default")
    assert waiting.wait(timeout=15) == 0


def test_help_me_gives_up_with_exit_3_and_withdraws_the_request(installation):
    result = installation.run("help-me", "nobody is coming", "--timeout", "1s")
    assert result.returncode == 3
    assert "nobody answered" in result.stderr
    late = installation.run("done", "default")
    assert late.returncode == 1 and "no pending help request" in late.stderr


def test_a_second_question_is_refused_with_one_line_while_the_first_waits(installation):
    waiting = installation.popen("help-me", "first question", "--timeout", "30s")
    deadline = time.monotonic() + 10
    while not (installation.root / "state" / "help" / "default.json").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    second = installation.run("help-me", "second question", "--timeout", "30s")
    assert second.returncode == 1
    assert second.stderr.count("\n") == 1 and "already waiting for a person (first question)" in second.stderr
    installation.ok("done", "default")
    assert waiting.wait(timeout=15) == 0


def test_done_without_a_request_is_an_error(installation):
    result = installation.run("done", "default")
    assert result.returncode == 1 and "no pending help request" in result.stderr


def test_a_failed_notification_leaves_nothing_waiting(installation):
    installation.write_config('[notifier]\nkind = "command"\n[notifier.command]\nargv = ["false"]\n')
    result = installation.run("help-me", "enter the 2FA code", "--timeout", "30s")
    assert result.returncode == 1 and "nothing is waiting" in result.stderr
    assert installation.run("done", "default").returncode == 1


def test_an_unattended_wait_is_capped(installation):
    installation.write_config(help_max_unattended="1s")
    started = time.monotonic()
    result = installation.run("help-me", "enter the 2FA code", "--timeout", "1h")
    assert result.returncode == 3 and "capping --timeout to 1s" in result.stderr
    assert time.monotonic() - started < 20
