"""The CLI against a fake CDP endpoint: every tab command, with no browser installed."""

import json
import sys

import pytest
from websocket import WebSocketBadStatusException, create_connection

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the driver reads /proc")


def open_tab(browser, url="https://example.com/"):
    return browser.ok("-c", "work", "open", url).split()[0]


def test_open_and_targets_print_the_stable_line_formats(browser):
    assert (
        browser.ok("-c", "work", "open", "https://example.com/a?b=1&c=2#frag")
        == "PAGE2 https://example.com/a?b=1&c=2#frag\n"
    )
    listing = browser.ok("-c", "work", "targets").splitlines()
    assert listing[1] == f"PAGE2  {'example.com':40}  https://example.com/a?b=1&c=2#frag"


def test_nav_and_js_act_on_the_given_tab_only(browser):
    first, second = open_tab(browser), open_tab(browser)
    assert browser.ok("-c", "work", "nav", "https://docs.example.org/", second) == "loaded: docs.example.org\n"
    assert json.loads(browser.ok("-c", "work", "js", "location.href", first)) == "https://example.com/"
    assert json.loads(browser.ok("-c", "work", "js", "location.href", second)) == "https://docs.example.org/"


def test_a_command_without_a_target_is_refused_instead_of_guessing(browser):
    open_tab(browser)
    result = browser.run("-c", "work", "js", "document.title")
    assert result.returncode == 1
    assert "no target given" in result.stderr


def test_text_reaches_the_page_unchanged_through_the_shell(browser):
    tab = open_tab(browser)
    awkward = 'it\'s "quoted"; $(touch /tmp/x) \\ \u00f1\nsecond line'
    assert json.loads(browser.ok("-c", "work", "js", awkward, tab)) == awkward


def test_click_and_type_arrive_as_input_events(browser):
    tab = open_tab(browser)
    assert browser.ok("-c", "work", "click", "#go", tab) == "clicked #go @ 10,20\n"
    assert browser.ok("-c", "work", "type", "hi", tab) == "typed 2 chars\n"
    events = json.loads(browser.ok("-c", "work", "js", "window.__inputs", tab))
    assert [event["type"] for event in events] == [
        "mouseMoved", "mousePressed", "mouseReleased", "keyDown", "keyUp", "keyDown", "keyUp",
    ]  # fmt: skip
    missing = browser.run("-c", "work", "click", "#missing", tab)
    assert missing.returncode == 1 and "selector not found" in missing.stderr


def test_shot_brings_the_png_to_the_local_path_and_leaves_nothing_behind(browser, tmp_path):
    tab = open_tab(browser)
    output = tmp_path / "page.png"
    assert browser.ok("-c", "work", "shot", str(output), tab) == f"{output}\n"
    assert output.read_bytes().startswith(b"\x89PNG")
    assert list((browser.root / "state" / "shots").iterdir()) == []


def test_cookies_are_filtered_by_url(browser):
    assert [c["name"] for c in json.loads(browser.ok("-c", "work", "cookies", "https://example.com/"))] == ["session"]
    assert json.loads(browser.ok("-c", "work", "cookies", "https://other.test/")) == []


def test_lifecycle_reports_and_stops_the_context(browser):
    assert "CDP OK" in browser.ok("-c", "work", "status")
    browser.ok("-c", "work", "stop")
    assert "CDP down" in browser.ok("-c", "work", "status")
    assert "work\t" in browser.ok("context", "list")


def test_the_endpoint_refuses_a_websocket_that_carries_an_origin(browser):
    port = json.loads(browser.ok("context", "show", "work"))["port"]
    url = f"ws://127.0.0.1:{port}/devtools/browser/fake"
    with pytest.raises(WebSocketBadStatusException):
        create_connection(url, timeout=5)
    create_connection(url, timeout=5, suppress_origin=True).close()


def test_a_missing_browser_is_reported_in_one_line(installation):
    installation.write_config(chrome_bin="no-such-browser")
    result = installation.run("context", "create", "work")
    assert result.returncode == 1
    assert (
        result.stderr
        == "hbrowser: no-such-browser is not installed on the browser host; install Chrome or set chrome_bin\n"
    )
