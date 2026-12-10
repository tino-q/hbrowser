from hbrowser import doctor
from hbrowser.client import packaged_protocol
from hbrowser.config import Config, Host, Notifier

HEALTHY = {
    "python": [3, 12],
    "websocket": True,
    "chrome": "/usr/bin/google-chrome-stable",
    "tools": {"Xvnc": True, "setxkbmap": True, "vncconfig": True, "xdotool": True},
    "protocol": packaged_protocol(),
    "login_users": ["hbrowser"],
    "foreign_displays": [],
}
SSH = Config(host=Host(address="192.0.2.10"))


def statuses(checks):
    return {check.name: check.status for check in checks}


def test_a_healthy_browser_host_passes_every_check():
    assert set(statuses(doctor.host_checks(SSH, HEALTHY)).values()) == {"ok"}


def test_each_missing_piece_fails_with_the_command_that_fixes_it():
    facts = {**HEALTHY, "python": [3, 9], "websocket": False, "chrome": None, "protocol": ""}
    checks = {check.name: check for check in doctor.host_checks(SSH, facts)}
    assert {name: checks[name].status for name in ("python", "websocket-client", "chrome", "driver")} == {
        "python": "fail", "websocket-client": "fail", "chrome": "fail", "driver": "fail",
    }  # fmt: skip
    assert "apt install python3-websocket" in checks["websocket-client"].detail
    assert "hbrowser provision" in checks["driver"].detail


def test_a_shared_machine_is_a_warning_because_the_screens_are_open_to_local_users():
    shared = statuses(doctor.host_checks(SSH, {**HEALTHY, "login_users": ["hbrowser", "someone"]}))
    foreign = statuses(doctor.host_checks(SSH, {**HEALTHY, "foreign_displays": ["X0"]}))
    assert shared["single user"] == foreign["single user"] == "warn"


def test_missing_virtual_screen_tools_only_warn():
    checks = statuses(doctor.host_checks(SSH, {**HEALTHY, "tools": {**HEALTHY["tools"], "Xvnc": False}}))
    assert checks["virtual screens"] == "warn"


def test_the_agent_side_checks_the_key_and_the_webhook_file(tmp_path):
    key, hook = tmp_path / "key", tmp_path / "hook"
    config = Config(
        host=Host(address="192.0.2.10", identity_file=str(key)), notifier=Notifier(kind="json", url_file=str(hook))
    )
    assert statuses(doctor.agent_checks(config)) == {"ssh key": "fail", "notifier": "fail"}
    for path in (key, hook):
        path.write_text("x")
        path.chmod(0o644)
    assert statuses(doctor.agent_checks(config)) == {"ssh key": "fail", "notifier": "fail"}
    for path in (key, hook):
        path.chmod(0o600)
    assert statuses(doctor.agent_checks(config)) == {"ssh key": "ok", "notifier": "ok"}


def test_doctor_runs_end_to_end_and_exits_nonzero_only_on_failures(installation):
    result = installation.run("doctor")
    assert "OK    browser host: reachable" in result.stdout
    assert "OK    websocket-client" in result.stdout
    assert result.returncode == 0, result.stdout


def test_an_unreachable_browser_host_is_one_clear_failure(installation):
    installation.write_config('python = "/nonexistent/python3"')
    result = installation.run("doctor")
    assert result.returncode == 1
    assert "FAIL  browser host: could not run /nonexistent/python3" in result.stdout
