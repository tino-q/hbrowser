"""What the driver exposes on the browser host: the CDP socket and its settings."""

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).parents[1] / "src" / "hbrowser" / "driver" / "hbrowser_driver.py"


def load_driver(environ: dict):
    with mock.patch.dict(os.environ, environ):
        spec = importlib.util.spec_from_file_location("hbrowser_driver_under_test", MODULE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class OriginTests(unittest.TestCase):
    def test_chrome_is_never_started_accepting_any_origin(self):
        driver = load_driver({"HBROWSER_CHROME_FLAGS": '["--lang=de"]'})
        record = {"port": 9223, "data_dir": "/nonexistent/profile", "display_name": "a", "active": True}
        with mock.patch.object(driver, "inspect_process", return_value=("down", None, [])), \
             mock.patch.object(driver, "profile_lock_state", return_value="free"), \
             mock.patch.object(driver, "ensure_private_dir"), \
             mock.patch.object(driver.Path, "open", mock.mock_open()), \
             mock.patch.object(driver.subprocess, "Popen") as popen, \
             mock.patch.object(driver, "wait_for", return_value=True):  # fmt: skip
            driver.start_instance(record)
        command = popen.call_args.args[0]
        self.assertIn("--remote-debugging-port=9223", command)
        self.assertIn("--lang=de", command)
        self.assertEqual([flag for flag in command if flag.startswith("--remote-allow-origins")], [])

    def test_the_driver_connects_without_an_origin_header(self):
        driver = load_driver({})
        with mock.patch.object(driver, "create_connection") as connect:
            driver.CDP("ws://127.0.0.1:9223/devtools/page/A")
        self.assertIs(connect.call_args.kwargs["suppress_origin"], True)


class EnvironmentTests(unittest.TestCase):
    def test_settings_arrive_as_environment_variables(self):
        driver = load_driver({
            "HBROWSER_KEYMAP": "de",
            "HBROWSER_GEOMETRY": "1280x800",
            "HBROWSER_MAX_CHROME": "3",
            "HBROWSER_INPUT_PAUSE_MS": "0",
            "HBROWSER_DISPLAY_RANGE": "20-21",
            "HBROWSER_SANDBOX_DISPLAY_RANGE": "60-61",
            "HBROWSER_CHROME_FLAGS": '["--lang=de"]',
        })  # fmt: skip
        self.assertEqual(driver.XVNC_KEYMAP, "de")
        self.assertEqual((driver.SCREEN_WIDTH, driver.SCREEN_HEIGHT), (1280, 800))
        self.assertIn("--window-size=1280,800", driver.XVNC_CHROME_FLAGS)
        self.assertEqual(driver.MAX_CHROME, 3)
        self.assertEqual((driver.FIRST_DISPLAY, driver.LAST_DISPLAY), (20, 21))
        self.assertEqual((driver.FIRST_SANDBOX_DISPLAY, driver.LAST_SANDBOX_DISPLAY), (60, 61))
        self.assertEqual(driver.EXTRA_CHROME_FLAGS, ["--lang=de"])
        with mock.patch.object(driver.time, "sleep") as sleep:
            driver.input_pause()
        sleep.assert_not_called()

    def test_input_events_are_spaced_by_a_fixed_pause(self):
        driver = load_driver({"HBROWSER_INPUT_PAUSE_MS": "50"})
        with mock.patch.object(driver.time, "sleep") as sleep:
            driver.input_pause()
            driver.input_pause()
        self.assertEqual(sleep.call_args_list, [mock.call(0.05), mock.call(0.05)])

    def test_the_driver_runs_as_a_lone_file_on_the_oldest_supported_python(self):
        # The browser host has no hbrowser package: the file must not import it or tomllib.
        source = MODULE_PATH.read_text(encoding="utf-8")
        self.assertNotRegex(source, r"(?m)^\s*(import tomllib|from hbrowser|import hbrowser)")
        result = subprocess.run(
            [
                sys.executable,
                "-S",
                "-c",
                f"import ast,sys; ast.parse(open({str(MODULE_PATH)!r}).read(), feature_version=(3, 10))",
            ]
        )
        self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
