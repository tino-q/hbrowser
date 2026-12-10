import contextlib
import importlib.util
import io
import json
import multiprocessing
import os
import stat
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).parents[1] / "src" / "hbrowser" / "driver" / "hbrowser_driver.py"
spec = importlib.util.spec_from_file_location("hbrowser_driver", MODULE_PATH)
cdp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cdp)


def concurrent_create(name, state, profiles, ready, go):
    os.environ["HBROWSER_STATE_DIR"] = state
    os.environ["HBROWSER_PROFILE_ROOT"] = profiles
    ready.put(True)
    go.wait()
    with mock.patch.object(cdp, "start_instance"):
        cdp.create_context(name)


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "HBROWSER_STATE_DIR": str(root / "state"),
                "HBROWSER_PROFILE_ROOT": str(root / "profiles"),
                "HBROWSER_DEFAULT_DATA_DIR": "/srv/hbrowser/default-profile",
            },
            clear=False,
        )
        self.env.start()
        # The machine that runs the tests has no Xvnc; the driver only asks whether it is installed.
        installed = mock.patch.object(cdp.shutil, "which", return_value="/usr/bin/tool")
        installed.start()
        self.addCleanup(installed.stop)
        os.environ.pop("HBROWSER_PORT", None)
        os.environ.pop("HBROWSER_CONTEXT", None)

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def record(self, name="alpha", active=True, port=9223):
        return {
            "display_name": name.title(),
            "port": port,
            "data_dir": str(cdp.profile_root() / name),
            "active": active,
            "description": "test",
        }


class NameAndSelectionTests(IsolatedTest):
    def test_protocol_version_is_available_without_a_context(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cdp.main(["protocol-version"]), 0)
        self.assertEqual(output.getvalue(), f"{cdp.PROTOCOL_VERSION}\n")

    def test_unknown_or_inactive_context_never_falls_back_to_default(self):
        cdp.save_registry({"version": 1, "contexts": {"old": self.record("old", active=False)}})
        for name in ("unknown", "old"):
            with (
                self.subTest(name=name),
                mock.patch.object(cdp, "perform_action") as action,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(cdp.main(["-c", name, "targets"]), 1)
                action.assert_not_called()

    def test_names_are_case_insensitive(self):
        self.assertEqual(cdp.normalize_name("AlPha_2-X"), "alpha_2-x")

    def test_invalid_names(self):
        for value in ("", "2alpha", "with space", "\u00e1", "a" * 33, "a/b"):
            with self.subTest(value=value), self.assertRaises(cdp.HBrowserError):
                cdp.normalize_name(value)

    def test_context_precedence(self):
        self.assertEqual(cdp.select_context(None, {}), ("default", False))
        self.assertEqual(cdp.select_context(None, {"HBROWSER_CONTEXT": "ALPHA"}), ("alpha", True))
        self.assertEqual(cdp.select_context("Other", {"HBROWSER_CONTEXT": "alpha"}), ("other", True))

    def test_default_uses_the_configured_profile_directory(self):
        self.assertEqual(cdp.default_context()["port"], 9222)
        self.assertEqual(cdp.default_context()["data_dir"], "/srv/hbrowser/default-profile")

    def test_default_accepts_port_override(self):
        with mock.patch.dict(os.environ, {"HBROWSER_PORT": "9333"}):
            self.assertEqual(cdp.default_context()["port"], 9333)
            cdp.reject_named_port_override("default")

    def test_named_context_rejects_port_override(self):
        with self.assertRaisesRegex(cdp.HBrowserError, "only for context 'default'"):
            cdp.reject_named_port_override("alpha", {"HBROWSER_PORT": "9222"})


class RegistryTests(IsolatedTest):
    def test_atomic_registry_write_and_private_modes(self):
        data = {"version": 1, "contexts": {"alpha": self.record()}}
        cdp.save_registry(data)
        self.assertEqual(cdp.load_registry(), data)
        self.assertEqual(stat.S_IMODE(cdp.registry_path().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(cdp.state_dir().stat().st_mode), 0o700)
        self.assertEqual(list(cdp.state_dir().glob(".contexts.*")), [])

    def test_failed_replace_preserves_existing_registry(self):
        original = {"version": 1, "contexts": {"alpha": self.record()}}
        cdp.save_registry(original)
        with mock.patch.object(cdp.os, "replace", side_effect=OSError("disk failed")):
            with self.assertRaisesRegex(OSError, "disk failed"):
                cdp.save_registry({"version": 1, "contexts": {}})
        self.assertEqual(cdp.load_registry(), original)
        self.assertEqual(list(cdp.state_dir().glob(".contexts.*")), [])

    def test_missing_registry_recovers_empty(self):
        self.assertEqual(cdp.load_registry(), {"version": 1, "contexts": {}})

    def test_invalid_registry_fails_actionably(self):
        cdp.ensure_private_dir(cdp.state_dir())
        cdp.registry_path().write_text("{")
        with self.assertRaisesRegex(cdp.HBrowserError, "cannot read context registry"):
            cdp.load_registry()

    def test_port_allocation_never_reuses_tombstone(self):
        registry = {"version": 1, "contexts": {"old": self.record("old", False, 9223)}}
        with mock.patch.object(cdp, "port_is_free", return_value=True):
            self.assertEqual(cdp.allocate_port(registry), 9224)

    def test_port_allocation_skips_occupied(self):
        with mock.patch.object(cdp, "port_is_free", side_effect=lambda port: port != 9223):
            self.assertEqual(cdp.allocate_port(cdp.empty_registry()), 9224)

    def test_concurrent_creates_allocate_different_ports(self):
        ready = multiprocessing.Queue()
        go = multiprocessing.Event()
        args = (str(cdp.state_dir()), str(cdp.profile_root()), ready, go)
        processes = [multiprocessing.Process(target=concurrent_create, args=(name, *args)) for name in ("one", "two")]
        for process in processes:
            process.start()
        ready.get(timeout=5)
        ready.get(timeout=5)
        go.set()
        for process in processes:
            process.join(5)
            self.assertEqual(process.exitcode, 0)
        ports = {item["port"] for item in cdp.load_registry()["contexts"].values()}
        self.assertEqual(ports, {9223, 9224})

    def test_create_alpha_has_initial_manifest_and_deterministic_path(self):
        with mock.patch.object(cdp, "start_instance"):
            first = cdp.create_context("Alpha")
            second = cdp.create_context("alpha")
        self.assertEqual(first["port"], second["port"])
        self.assertEqual(first["data_dir"], str(cdp.profile_root() / "alpha"))
        self.assertEqual(first["description"], "")
        self.assertNotIn("expected_sessions", first)
        self.assertTrue(Path(first["data_dir"]).is_dir())

    def test_create_and_remove_reject_default(self):
        with self.assertRaises(cdp.HBrowserError):
            cdp.create_context("default")
        with self.assertRaises(cdp.HBrowserError):
            cdp.remove_context("DEFAULT")

    def test_remove_tombstones_without_deleting_profile(self):
        record = self.record()
        profile = Path(record["data_dir"])
        profile.mkdir(parents=True)
        marker = profile / "Cookies"
        marker.write_text("opaque")
        cdp.save_registry({"version": 1, "contexts": {"alpha": record}})
        with mock.patch.object(cdp, "stop_instance"):
            cdp.remove_context("alpha")
        self.assertFalse(cdp.load_registry()["contexts"]["alpha"]["active"])
        self.assertEqual(marker.read_text(), "opaque")

    def test_failed_stop_does_not_tombstone(self):
        cdp.save_registry({"version": 1, "contexts": {"alpha": self.record()}})
        with mock.patch.object(cdp, "stop_instance", side_effect=cdp.HBrowserError("stuck")):
            with self.assertRaises(cdp.HBrowserError):
                cdp.remove_context("alpha")
        self.assertTrue(cdp.load_registry()["contexts"]["alpha"]["active"])

    def test_failed_start_keeps_reserved_context_for_recovery(self):
        with mock.patch.object(cdp, "start_instance", side_effect=cdp.HBrowserError("launch failed")):
            with self.assertRaises(cdp.HBrowserError):
                cdp.create_context("recoverable")
        record = cdp.load_registry()["contexts"]["recoverable"]
        self.assertEqual(record["port"], 9223)
        self.assertTrue(record["active"])


class ProcessTests(IsolatedTest):
    def fake_proc(self, port=9223, pid=123, args=None):
        root = Path(self.temp.name) / "proc"
        (root / "net").mkdir(parents=True)
        (root / str(pid) / "fd").mkdir(parents=True)
        inode = "555"
        header = "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode"
        row = f"0: 0100007F:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 {inode}"
        (root / "net/tcp").write_text(header + "\n" + row + "\n")
        (root / "net/tcp6").write_text(header + "\n")
        os.symlink(f"socket:[{inode}]", root / str(pid) / "fd/4")
        args = args or ["chrome", f"--remote-debugging-port={port}", f"--user-data-dir={cdp.profile_root() / 'alpha'}"]
        (root / str(pid) / "cmdline").write_bytes(b"\0".join(part.encode() for part in args) + b"\0")
        (root / str(pid) / "stat").write_text(f"{pid} (proc) S 1 0 0")
        os.environ["HBROWSER_PROC_ROOT"] = str(root)
        self.addCleanup(os.environ.pop, "HBROWSER_PROC_ROOT", None)
        return root

    def test_detects_expected_process(self):
        self.fake_proc()
        self.assertEqual(cdp.inspect_process(9223, str(cdp.profile_root() / "alpha")), ("owned", 123, [123]))

    def test_detects_chrome_rewritten_single_argument_cmdline(self):
        command = f"chrome --remote-debugging-port=9223 --user-data-dir={cdp.profile_root() / 'alpha'}"
        self.fake_proc(args=[command])
        self.assertEqual(cdp.inspect_process(9223, str(cdp.profile_root() / "alpha")), ("owned", 123, [123]))

    def test_rejects_profile_with_common_prefix(self):
        command = f"chrome --remote-debugging-port=9223 --user-data-dir={cdp.profile_root() / 'alpha-other'}"
        self.fake_proc(args=[command])
        self.assertEqual(cdp.inspect_process(9223, str(cdp.profile_root() / "alpha")), ("conflict", None, [123]))

    def test_detects_conflicting_process(self):
        self.fake_proc(args=["python", "server.py"])
        self.assertEqual(cdp.inspect_process(9223, str(cdp.profile_root() / "alpha")), ("conflict", None, [123]))

    def test_detects_free_port(self):
        root = Path(self.temp.name) / "proc-empty"
        (root / "net").mkdir(parents=True)
        (root / "net/tcp").write_text("header\n")
        (root / "net/tcp6").write_text("header\n")
        os.environ["HBROWSER_PROC_ROOT"] = str(root)
        self.addCleanup(os.environ.pop, "HBROWSER_PROC_ROOT", None)
        self.assertEqual(cdp.inspect_process(9223, "x"), ("down", None, []))

    def test_verification_rejects_conflict_before_http(self):
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("conflict", None, [9])),
            mock.patch.object(cdp, "browser_version") as http,
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "conflict"):
                cdp.verified_instance(self.record())
            http.assert_not_called()

    def test_verification_distinguishes_down_and_unhealthy(self):
        with mock.patch.object(cdp, "inspect_process", return_value=("down", None, [])):
            with self.assertRaisesRegex(cdp.HBrowserError, "down"):
                cdp.verified_instance(self.record())
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("owned", 8, [8])),
            mock.patch.object(cdp, "browser_version", return_value=None),
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "not responding"):
                cdp.verified_instance(self.record())


class ProfileLockTests(IsolatedTest):
    def test_stale_chrome_locks_are_removed_for_recovery(self):
        profile = cdp.profile_root() / "alpha"
        profile.mkdir(parents=True)
        os.symlink("host-999999", profile / "SingletonLock")
        os.symlink("/tmp/stale-socket", profile / "SingletonSocket")
        os.symlink("stale-cookie", profile / "SingletonCookie")
        with mock.patch.object(cdp, "pid_alive", return_value=False):
            self.assertEqual(cdp.profile_lock_state(str(profile)), "stale")
            cdp.clear_stale_profile_locks(str(profile))
        for name in cdp.SINGLETON_FILES:
            self.assertFalse(os.path.lexists(profile / name))

    def test_live_chrome_lock_is_preserved(self):
        profile = cdp.profile_root() / "alpha"
        profile.mkdir(parents=True)
        lock = profile / "SingletonLock"
        os.symlink("host-123", lock)
        arguments = ["chrome", f"--user-data-dir={profile}"]
        with (
            mock.patch.object(cdp, "pid_alive", return_value=True),
            mock.patch.object(cdp, "process_arguments", return_value=arguments),
        ):
            self.assertEqual(cdp.profile_lock_state(str(profile)), "live")
            cdp.clear_stale_profile_locks(str(profile))
        self.assertTrue(os.path.lexists(lock))


class ManifestTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.registry = {"version": 1, "contexts": {"alpha": self.record()}}
        cdp.save_registry(self.registry)

    def test_description_persists(self):
        cdp.update_description("ALPHA", "Shared team profile")
        record = cdp.load_registry()["contexts"]["alpha"]
        self.assertEqual(record["description"], "Shared team profile")

    def test_show_manifest_does_not_inspect_browser(self):
        with mock.patch.object(cdp, "inspect_process") as inspect, contextlib.redirect_stdout(io.StringIO()) as output:
            cdp.show_context("alpha")
        inspect.assert_not_called()
        shown = json.loads(output.getvalue())
        self.assertEqual(shown["description"], "test")
        self.assertNotIn("expected_sessions", shown)

    def test_list_exposes_manifest_summary_and_hides_tombstones_by_default(self):
        alpha = self.record("alpha")
        alpha["description"] = "Personal profile for the example account"
        old = self.record("old", active=False, port=9224)
        cdp.save_registry({"version": 1, "contexts": {"alpha": alpha, "old": old}})
        with (
            mock.patch.object(cdp, "context_state", return_value="down"),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            cdp.list_contexts()
        text = output.getvalue()
        self.assertIn(
            "default\t9222\tdown\t/srv/hbrowser/default-profile\tdescription=Default profile on the physical screen.",
            text,
        )
        self.assertIn("description=Personal profile for the example account", text)
        self.assertNotIn("old\t", text)
        with (
            mock.patch.object(cdp, "context_state", return_value="down"),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            cdp.list_contexts(include_all=True)
        self.assertIn("old\t9224\tinactive", output.getvalue())


class OutputCompatibilityTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.record_value = self.record()
        self.targets = [
            {
                "id": "ABCDEF1234567890",
                "title": "Inbox",
                "url": "https://www.example.com/v2/",
                "type": "page",
                "webSocketDebuggerUrl": "ws://page",
            },
            {
                "id": "XYZ",
                "title": "A" * 45,
                "url": "https://example.com/",
                "type": "page",
                "webSocketDebuggerUrl": "ws://page2",
            },
        ]

    def capture(self, action, args):
        output = io.StringIO()
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "pages", return_value=self.targets),
            contextlib.redirect_stdout(output),
        ):
            cdp.perform_action(self.record_value, action, args)
        return output.getvalue()

    def test_targets_output_is_byte_compatible(self):
        expected = "ABCDEF1234567890  Inbox                                     https://www.example.com/v2/\nXYZ  AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA  https://example.com/\n"
        self.assertEqual(self.capture("targets", []), expected)

    def test_open_output_is_byte_compatible(self):
        output = io.StringIO()
        result = {"id": "ABCDEF1234567890", "url": "https://x.com/home"}
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "http", return_value=result),
            contextlib.redirect_stdout(output),
        ):
            cdp.perform_action(self.record_value, "new", ["https://x.com/home"])
        self.assertEqual(output.getvalue(), "ABCDEF1234567890 https://x.com/home\n")

    def test_open_sends_the_whole_url_to_chrome(self):
        url = "https://www.example.com/rooms/1?check_in=2026-11-24&check_out=2026-11-27&q=a%26b#f"
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "http", return_value={"id": "T", "url": url}) as http,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            cdp.perform_action(self.record_value, "new", [url])
        path = http.call_args.args[1]
        query = path.removeprefix("/json/new?")
        self.assertNotIn("&", query)
        self.assertNotIn("#", query)
        self.assertEqual(urllib.parse.unquote(query), url)

    def test_screenshot_paths_are_unique_and_private(self):
        first, second = cdp.new_screenshot_path(), cdp.new_screenshot_path()
        self.assertNotEqual(first, second)
        self.assertEqual(Path(first).parent, cdp.state_dir() / "shots")
        self.assertEqual(stat.S_IMODE(Path(first).parent.stat().st_mode), 0o700)


class FakeConnection:
    def __init__(self, replies=None):
        self.replies = replies or {}
        self.calls = []
        self.closed = False

    def cmd(self, method, **params):
        self.calls.append((method, params))
        return self.replies.get(method, {})

    def close(self):
        self.closed = True


class LifecycleTests(IsolatedTest):
    def test_clean_stop_uses_browser_close_and_waits_for_all_conditions(self):
        record = self.record()
        connection = FakeConnection()

        def wait_for_release(predicate, timeout):
            for alive, free, locked, expected in (
                (True, True, False, False),
                (False, False, False, False),
                (False, True, True, False),
                (False, True, False, True),
            ):
                with (
                    mock.patch.object(cdp, "pid_alive", return_value=alive),
                    mock.patch.object(cdp, "port_is_free", return_value=free),
                    mock.patch.object(cdp, "profile_locked", return_value=locked),
                ):
                    self.assertEqual(predicate(), expected)
            return True

        with (
            mock.patch.object(cdp, "inspect_process", return_value=("owned", 42, [42])),
            mock.patch.object(cdp, "browser_version", return_value={"webSocketDebuggerUrl": "ws://browser"}),
            mock.patch.object(cdp, "browser_connection", return_value=connection),
            mock.patch.object(cdp, "wait_for", side_effect=wait_for_release) as wait,
        ):
            cdp.stop_instance(record)
        self.assertEqual(connection.calls, [("Browser.close", {})])
        self.assertTrue(connection.closed)
        wait.assert_called_once()

    def test_clean_stop_timeout_does_not_signal_without_force(self):
        record = self.record()
        connection = FakeConnection()
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("owned", 42, [42])),
            mock.patch.object(cdp, "browser_version", return_value={"webSocketDebuggerUrl": "ws://browser"}),
            mock.patch.object(cdp, "browser_connection", return_value=connection),
            mock.patch.object(cdp, "wait_for", return_value=False),
            mock.patch.object(cdp, "signal_validated") as send_signal,
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "did not stop cleanly"):
                cdp.stop_instance(record)
        send_signal.assert_not_called()

    def test_force_sends_sigterm_after_clean_stop_timeout(self):
        record = self.record()
        connection = FakeConnection()
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("owned", 42, [42])),
            mock.patch.object(cdp, "browser_version", return_value={"webSocketDebuggerUrl": "ws://browser"}),
            mock.patch.object(cdp, "browser_connection", return_value=connection),
            mock.patch.object(cdp, "wait_for", side_effect=[False, True]),
            mock.patch.object(cdp, "signal_validated") as send_signal,
        ):
            cdp.stop_instance(record, force=True)
        send_signal.assert_called_once_with(42, record, cdp.signal.SIGTERM)

    def test_force_refuses_to_signal_a_reused_pid(self):
        record = self.record()
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("owned", 42, [42])),
            mock.patch.object(cdp, "browser_version", return_value=None),
            mock.patch.object(cdp, "wait_for", return_value=False),
            mock.patch.object(cdp, "process_matches", return_value=False),
            mock.patch.object(cdp.os, "kill") as kill,
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "changed identity"):
                cdp.stop_instance(record, force=True)
            kill.assert_not_called()

    def test_force_escalates_when_browser_close_transport_fails(self):
        record = self.record()
        connection = mock.Mock()
        connection.cmd.side_effect = OSError("socket closed")
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("owned", 42, [42])),
            mock.patch.object(cdp, "browser_version", return_value={"webSocketDebuggerUrl": "ws://browser"}),
            mock.patch.object(cdp, "browser_connection", return_value=connection),
            mock.patch.object(cdp, "wait_for", side_effect=[False, True]),
            mock.patch.object(cdp, "signal_validated") as send_signal,
        ):
            cdp.stop_instance(record, force=True)
        send_signal.assert_called_once_with(42, record, cdp.signal.SIGTERM)

    def test_non_force_reports_browser_close_transport_failure(self):
        record = self.record()
        connection = mock.Mock()
        connection.cmd.side_effect = OSError("socket closed")
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("owned", 42, [42])),
            mock.patch.object(cdp, "browser_version", return_value={"webSocketDebuggerUrl": "ws://browser"}),
            mock.patch.object(cdp, "browser_connection", return_value=connection),
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "could not close"):
                cdp.stop_instance(record)

    def test_focus_only_activates_while_maximize_targets_exact_window(self):
        record = self.record()
        target = {"id": "T", "type": "page", "webSocketDebuggerUrl": "ws://page", "url": "x"}
        focus = FakeConnection({"Browser.getWindowForTarget": {"windowId": 7}})
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "pick", return_value=target),
            mock.patch.object(cdp, "browser_connection", return_value=focus),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            cdp.perform_action(record, "focus", ["T"])
        self.assertEqual(focus.calls, [("Target.activateTarget", {"targetId": "T"})])

        maximize = FakeConnection({"Browser.getWindowForTarget": {"windowId": 7}})
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "pick", return_value=target),
            mock.patch.object(cdp, "browser_connection", return_value=maximize),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            cdp.perform_action(record, "maximize", ["T"])
        self.assertEqual(
            maximize.calls,
            [
                ("Target.activateTarget", {"targetId": "T"}),
                ("Browser.getWindowForTarget", {"targetId": "T"}),
                ("Browser.setWindowBounds", {"windowId": 7, "bounds": {"windowState": "maximized"}}),
            ],
        )

    def test_status_reports_verified_process_with_dead_cdp(self):
        cdp.save_registry({"version": 1, "contexts": {"alpha": self.record()}})
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("owned", 42, [42])),
            mock.patch.object(cdp, "browser_version", return_value=None),
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "PID 42.*not responding"):
                cdp.lifecycle("alpha", "status")


class DisplayTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.xtmp = Path(self.temp.name) / "xtmp"
        (self.xtmp / ".X11-unix").mkdir(parents=True)
        os.environ["HBROWSER_X_TMP"] = str(self.xtmp)
        self.addCleanup(os.environ.pop, "HBROWSER_X_TMP", None)

    def fake_pid(self, pid, args):
        root = Path(self.temp.name) / "proc"
        (root / str(pid)).mkdir(parents=True)
        (root / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in args) + b"\0")
        (root / str(pid) / "stat").write_text(f"{pid} (proc) S 1 0 0")
        os.environ["HBROWSER_PROC_ROOT"] = str(root)
        self.addCleanup(os.environ.pop, "HBROWSER_PROC_ROOT", None)

    def test_allocation_never_reuses_a_display_even_from_removed_contexts_or_live_x(self):
        old = dict(self.record("old", active=False, port=9224), display=":10", vnc_port=5910)
        (self.xtmp / ".X11-lock").write_text("")
        (self.xtmp / ".X11-unix" / "X11").write_text("")
        self.assertEqual(cdp.allocate_display({"version": 1, "contexts": {"old": old}}), 12)

    def test_set_display_assigns_once_refuses_default_and_running_contexts(self):
        cdp.save_registry({"version": 1, "contexts": {"alpha": self.record(), "beta": self.record("beta", port=9228)}})
        with self.assertRaisesRegex(cdp.HBrowserError, "always uses the physical screen"):
            cdp.assign_display("default")
        with mock.patch.object(cdp, "context_state", return_value="up"):
            with self.assertRaisesRegex(cdp.HBrowserError, "stop it first"):
                cdp.assign_display("alpha")
        self.assertNotIn("display", cdp.load_registry()["contexts"]["alpha"])
        with mock.patch.object(cdp, "context_state", return_value="down"):
            first = cdp.assign_display("alpha")
            again = cdp.assign_display("alpha")
        self.assertEqual((first["display"], first["vnc_port"]), (":10", 5910))
        self.assertEqual(again["display"], ":10")

    def test_off_returns_to_the_physical_screen_and_keeps_number_and_mode(self):
        cdp.save_registry({"version": 1, "contexts": {"beta": self.record("beta", port=9228), "alpha": self.record()}})
        with mock.patch.object(cdp, "context_state", return_value="down"):
            on = cdp.assign_display("beta", view_only=True)
            off = cdp.assign_display("beta", off=True)
            other = cdp.assign_display("alpha")
            back = cdp.assign_display("beta")
        self.assertTrue(on["vnc_view_only"])
        self.assertIsNone(cdp.display_number(off))
        self.assertEqual(other["display"], ":11")
        self.assertEqual(back["display"], ":10")
        self.assertTrue(back["vnc_view_only"], "volver a su display no le saca el solo-mirar")

    def test_view_only_is_removed_only_explicitly(self):
        cdp.save_registry({"version": 1, "contexts": {"beta": self.record("beta", port=9228)}})
        with mock.patch.object(cdp, "context_state", return_value="down"):
            cdp.assign_display("beta", view_only=True)
            self.assertTrue(cdp.assign_display("beta")["vnc_view_only"])
            self.assertNotIn("vnc_view_only", cdp.assign_display("beta", full=True))

    def test_a_context_can_be_created_directly_on_a_virtual_screen(self):
        # On a host without a physical screen the first start on :0 would fail.
        with mock.patch.object(cdp, "start_instance") as start:
            record = cdp.create_context("alpha", virtual_screen=True)
            again = cdp.create_context("alpha", virtual_screen=True)
            plain = cdp.create_context("beta")
        self.assertEqual((record["display"], record["vnc_port"]), (":10", 5910))
        self.assertEqual(start.call_args_list[0].args[0]["display"], ":10")
        self.assertEqual(again["display"], ":10")
        self.assertNotIn("display", plain)

    def test_a_running_context_is_not_given_a_screen_it_is_not_on(self):
        with mock.patch.object(cdp, "start_instance"):
            cdp.create_context("alpha")
        with mock.patch.object(cdp, "context_state", return_value="up"), mock.patch.object(cdp, "start_instance"):
            with self.assertRaisesRegex(cdp.HBrowserError, "stop it first"):
                cdp.create_context("alpha", virtual_screen=True)
        self.assertNotIn("display", cdp.load_registry()["contexts"]["alpha"])

    def test_without_xvnc_nothing_is_created_or_changed(self):
        cdp.save_registry({"version": 1, "contexts": {"beta": self.record("beta", port=9228)}})
        before = cdp.load_registry()
        with (
            mock.patch.object(cdp.shutil, "which", return_value=None),
            mock.patch.object(cdp, "context_state", return_value="down"),
        ):
            for attempt in (
                lambda: cdp.create_context("alpha", virtual_screen=True),
                lambda: cdp.assign_display("beta"),
                lambda: cdp.start_sandbox("me", "why"),
            ):
                with self.assertRaisesRegex(cdp.HBrowserError, "virtual screens need Xvnc and setxkbmap"):
                    attempt()
        self.assertEqual(cdp.load_registry(), before)

    def test_changing_the_display_takes_down_a_leftover_xvnc(self):
        cdp.save_registry(
            {"version": 1, "contexts": {"beta": dict(self.record("beta", port=9228), display=":10", vnc_port=5910)}}
        )
        with mock.patch.object(cdp, "context_state", return_value="down"), mock.patch.object(cdp, "stop_xvnc") as stop:
            cdp.assign_display("beta", off=True)
        stop.assert_called_once_with(10)

    def test_a_leftover_xvnc_without_view_only_flags_is_restarted(self):
        self.fake_pid(90, ["Xvnc", ":10"])
        (self.xtmp / ".X10-lock").write_text("90\n")
        (self.xtmp / ".X11-unix" / "X10").write_text("")

        def comes_back(*args, **kwargs):
            (self.xtmp / ".X10-lock").write_text("90\n")
            (self.xtmp / ".X11-unix" / "X10").write_text("")

        with (
            mock.patch.object(cdp, "stop_xvnc", side_effect=lambda n: cdp.clear_stale_display(n)) as stop,
            mock.patch.object(cdp.subprocess, "Popen", side_effect=comes_back) as popen,
            mock.patch.object(cdp.subprocess, "run", return_value=mock.Mock(returncode=0)),
        ):
            cdp.ensure_xvnc(10, view_only=True)
        stop.assert_called_once_with(10)
        self.assertIn("-AcceptKeyEvents=0", popen.call_args.args[0])
        self.fake_pid(91, ["Xvnc", ":11", *cdp.xvnc_view_only_args()])
        (self.xtmp / ".X11-lock").write_text("91\n")
        with (
            mock.patch.object(cdp, "stop_xvnc") as stop,
            mock.patch.object(cdp.subprocess, "Popen") as popen,
            mock.patch.object(cdp.subprocess, "run", return_value=mock.Mock(returncode=0)),
        ):
            cdp.ensure_xvnc(11, view_only=True)
        stop.assert_not_called()
        popen.assert_not_called()

    def test_vnc_control_expires_on_its_own(self):
        record = dict(self.record(), display=":10", vnc_view_only=True)
        values = {p: "0" for p in cdp.VIEW_ONLY_PARAMS}

        def fake_run(argv, **kwargs):
            if "-set" in argv:
                param, value = argv[-1].split("=")
                values[param] = value
            return mock.Mock(returncode=0, stdout=values.get(argv[-1], "") + "\n", stderr="")

        with (
            mock.patch.object(cdp, "xvnc_state", return_value=("owned", 90)),
            mock.patch.object(cdp.subprocess, "run", side_effect=fake_run),
            mock.patch.object(cdp.subprocess, "Popen") as timer,
        ):
            self.assertEqual(cdp.vnc_control(record, "alpha", "on", 15), "on")
            self.assertIn("vnc-control expire", timer.call_args.args[0][-1])
            self.assertEqual(cdp.vnc_control(record, "alpha", "expire"), "on", "must stay open before the deadline")
            cdp.vnc_control_deadline_path("alpha").write_text(str(int(cdp.time.time()) - 1))
            self.assertEqual(cdp.vnc_control(record, "alpha", "expire"), "off")
            self.assertIsNone(cdp.vnc_control_deadline("alpha"))
            values["AcceptPointerEvents"] = "1"
            self.assertEqual(cdp.vnc_control(record, "alpha", "status"), "on", "open if any parameter stayed open")

    def test_view_only_xvnc_refuses_input_from_vnc_clients(self):
        self.fake_pid(90, ["Xvnc", ":10"])

        def comes_up(args, **kwargs):
            (self.xtmp / ".X10-lock").write_text("90\n")
            (self.xtmp / ".X11-unix" / "X10").write_text("")

        with (
            mock.patch.object(cdp.subprocess, "Popen", side_effect=comes_up) as popen,
            mock.patch.object(cdp.subprocess, "run", return_value=mock.Mock(returncode=0)),
        ):
            cdp.ensure_xvnc(10, view_only=True)
        argv = popen.call_args.args[0]
        for param in ("-AcceptKeyEvents=0", "-AcceptPointerEvents=0", "-AcceptCutText=0"):
            self.assertIn(param, argv)
        self.assertIn("AcceptKeyEvents", next(a for a in argv if a.startswith("-AllowOverride=")))

    def test_vnc_control_only_on_view_only_displays(self):
        with self.assertRaisesRegex(cdp.HBrowserError, "no view-only display"):
            cdp.vnc_control(dict(self.record(), display=":10"), "alpha", "on")
        record = dict(self.record(), display=":10", vnc_view_only=True)
        with (
            mock.patch.object(cdp, "xvnc_state", return_value=("owned", 90)),
            mock.patch.object(
                cdp.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="1\n", stderr="")
            ) as run,
            mock.patch.object(cdp.subprocess, "Popen"),
        ):
            self.assertEqual(cdp.vnc_control(record, "alpha", "on"), "on")
        sets = [c.args[0] for c in run.call_args_list if "-set" in c.args[0]]
        self.assertIn(["vncconfig", "-display", ":10", "-set", "AcceptKeyEvents=1"], sets)
        # vncconfig exits 0 even when Xvnc rejects the change: what counts is the value read back.
        with (
            mock.patch.object(cdp, "xvnc_state", return_value=("owned", 90)),
            mock.patch.object(cdp.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="0\n", stderr="")),
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "could not set"):
                cdp.vnc_control(record, "alpha", "on")

    def launch(self, record):
        with (
            mock.patch.object(cdp, "inspect_process", return_value=("down", None, [])),
            mock.patch.object(cdp, "profile_lock_state", return_value="free"),
            mock.patch.object(cdp, "ensure_xvnc") as xvnc,
            mock.patch.object(cdp.subprocess, "Popen") as popen,
            mock.patch.object(cdp, "wait_for", return_value=True),
        ):
            cdp.start_instance(record)
        return xvnc, popen.call_args

    def test_chrome_starts_on_its_xvnc_with_gpu_flags_or_on_the_physical_screen(self):
        xvnc, call = self.launch(dict(self.record(), display=":10", vnc_port=5910))
        xvnc.assert_called_once_with(10, view_only=False)
        self.assertEqual(
            self.launch(dict(self.record(), display=":10", vnc_port=5910, vnc_view_only=True))[0].call_args,
            mock.call(10, view_only=True),
        )
        self.assertEqual(call.kwargs["env"]["DISPLAY"], ":10")
        self.assertNotIn("XAUTHORITY", call.kwargs["env"])
        self.assertIn("--use-angle=vulkan", call.args[0])

        sandbox = self.launch(dict(self.record(), display=":50", vnc_port=5950, sandbox=True))[1].args[0]
        self.assertIn(cdp.SANDBOX_CHROME_FLAGS[0], sandbox)

        xvnc, call = self.launch(self.record())
        xvnc.assert_not_called()
        self.assertEqual(call.kwargs["env"]["DISPLAY"], ":0")
        self.assertNotIn("--use-angle=vulkan", call.args[0])
        self.assertIn("--disable-features=IntensiveWakeUpThrottling", call.args[0])

    def test_xvnc_state_tells_ours_from_stale_and_foreign(self):
        lock = self.xtmp / ".X10-lock"
        self.assertEqual(cdp.xvnc_state(10), ("down", None))
        lock.write_text("      77\n")
        self.fake_pid(5, ["sleep", "1"])
        self.assertEqual(cdp.xvnc_state(10), ("stale", 77))
        self.fake_pid(77, ["/usr/bin/Xvnc", ":10", "-geometry", "1920x1200"])
        self.assertEqual(cdp.xvnc_state(10), ("owned", 77))
        lock.write_text("5\n")
        self.assertEqual(cdp.xvnc_state(10), ("conflict", 5))

    def test_ensure_xvnc_cleans_stale_locks_and_waits_for_its_own_xvnc(self):
        (self.xtmp / ".X10-lock").write_text("77\n")
        (self.xtmp / ".X11-unix" / "X10").write_text("")
        self.fake_pid(90, ["Xvnc", ":10"])

        def xvnc_comes_up(args, **kwargs):
            self.assertFalse((self.xtmp / ".X10-lock").exists(), "stale lock must go before launching")
            (self.xtmp / ".X10-lock").write_text("90\n")
            (self.xtmp / ".X11-unix" / "X10").write_text("")

        with (
            mock.patch.object(cdp.subprocess, "Popen", side_effect=xvnc_comes_up) as popen,
            mock.patch.object(cdp.subprocess, "run", return_value=mock.Mock(returncode=0)) as keymap,
        ):
            cdp.ensure_xvnc(10)
        self.assertEqual(popen.call_args.args[0][:2], ["Xvnc", ":10"])
        command = popen.call_args.args[0]
        # Loopback VNC only, and no X11 over TCP: the screen is reachable through SSH or not at all.
        self.assertIn("-localhost", command)
        self.assertEqual(command[command.index("-nolisten") + 1], "tcp")
        # A viewer must not shrink the screen: Chrome would not follow and would be cut off.
        self.assertIn("-AcceptSetDesktopSize=0", popen.call_args.args[0])
        self.assertEqual(keymap.call_args.args[0], ["setxkbmap", "-display", ":10", "us"])

    def test_foreign_or_other_users_displays_are_never_touched(self):
        self.fake_pid(5, ["Xvnc", ":10"])
        (self.xtmp / ".X10-lock").write_text("5\n")
        with mock.patch.object(cdp.os, "getuid", return_value=4242):
            self.assertEqual(cdp.xvnc_state(10), ("conflict", 5))
            (self.xtmp / ".X10-lock").unlink()
            (self.xtmp / ".X11-unix" / "X10").write_text("")
            self.assertEqual(cdp.xvnc_state(10)[0], "conflict")
            with mock.patch.object(cdp.subprocess, "Popen") as popen, mock.patch.object(cdp.os, "kill") as kill:
                with self.assertRaisesRegex(cdp.HBrowserError, "not its Xvnc"):
                    cdp.ensure_xvnc(10)
                with self.assertRaisesRegex(cdp.HBrowserError, "not its Xvnc"):
                    cdp.stop_xvnc(10)
        popen.assert_not_called()
        kill.assert_not_called()
        self.assertTrue((self.xtmp / ".X11-unix" / "X10").exists())

    def test_a_zombie_counts_as_dead(self):
        self.fake_pid(77, ["Xvnc", ":10"])
        self.assertTrue(cdp.pid_alive(77))
        (Path(os.environ["HBROWSER_PROC_ROOT"]) / "77" / "stat").write_text("77 (Xvnc) Z 1 0 0")
        self.assertFalse(cdp.pid_alive(77))

    def test_wrong_keyboard_layout_is_an_error_not_silent(self):
        with (
            mock.patch.object(cdp, "xvnc_state", return_value=("owned", 90)),
            mock.patch.object(cdp.subprocess, "run", return_value=mock.Mock(returncode=1, stderr="bad")),
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "setxkbmap"):
                cdp.ensure_xvnc(10)

    def test_xvnc_survives_when_chrome_refuses_to_stop(self):
        with (
            mock.patch.object(cdp, "stop_instance", side_effect=cdp.HBrowserError("did not stop cleanly")),
            mock.patch.object(cdp, "stop_xvnc") as stop_xvnc,
        ):
            with self.assertRaises(cdp.HBrowserError):
                cdp.stop_context(dict(self.record(), display=":10"))
        stop_xvnc.assert_not_called()

    def test_stop_takes_down_xvnc_only_after_chrome_and_only_for_own_displays(self):
        order = []
        with (
            mock.patch.object(cdp, "stop_instance", side_effect=lambda r, force=False: order.append("chrome")),
            mock.patch.object(cdp, "stop_xvnc", side_effect=lambda n: order.append(n)),
        ):
            cdp.stop_context(dict(self.record(), display=":10"))
            cdp.stop_context(self.record())
        self.assertEqual(order, ["chrome", 10, "chrome"])

    def test_maximize_on_xvnc_sets_explicit_bounds(self):
        target = {"id": "T", "type": "page", "webSocketDebuggerUrl": "ws://page", "url": "x"}
        connection = FakeConnection({"Browser.getWindowForTarget": {"windowId": 7}})
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "pick", return_value=target),
            mock.patch.object(cdp, "browser_connection", return_value=connection),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            cdp.perform_action(dict(self.record(), display=":10"), "maximize", ["T"])
        self.assertEqual(
            connection.calls[-1],
            (
                "Browser.setWindowBounds",
                {
                    "windowId": 7,
                    "bounds": {"left": 0, "top": 0, "width": cdp.SCREEN_WIDTH, "height": cdp.SCREEN_HEIGHT},
                },
            ),
        )

    def test_xrun_refuses_physical_screen_contexts_and_runs_on_the_own_display(self):
        with self.assertRaisesRegex(cdp.HBrowserError, "no display of its own"):
            cdp.xrun(self.record(), "alpha", "true")
        with mock.patch.object(cdp, "xvnc_state", return_value=("down", None)):
            with self.assertRaisesRegex(cdp.HBrowserError, "not running"):
                cdp.xrun(dict(self.record(), display=":10"), "alpha", "true")
        with (
            mock.patch.object(cdp, "xvnc_state", return_value=("owned", 90)),
            mock.patch.object(cdp.subprocess, "run", return_value=mock.Mock(returncode=3)) as run,
        ):
            self.assertEqual(cdp.xrun(dict(self.record(), display=":10"), "alpha", "xdotool key a"), 3)
        self.assertEqual(run.call_args.kwargs["env"]["DISPLAY"], ":10")


class SandboxTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        os.environ["HBROWSER_SANDBOX_ROOT"] = str(Path(self.temp.name) / "sandboxes")
        self.addCleanup(os.environ.pop, "HBROWSER_SANDBOX_ROOT", None)
        os.environ["HBROWSER_X_TMP"] = str(Path(self.temp.name) / "xtmp")
        self.addCleanup(os.environ.pop, "HBROWSER_X_TMP", None)
        patches = [
            mock.patch.object(cdp, "context_state", return_value="down"),
            mock.patch.object(cdp, "port_is_free", return_value=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def start(self, owner="claude", purpose="buscar depto"):
        with mock.patch.object(cdp, "start_instance") as start:
            slug = cdp.start_sandbox(owner, purpose)
        return slug, start

    def stop_cleanly(self, slug):
        with mock.patch.object(cdp, "stop_context"), mock.patch.object(cdp, "profile_locked", return_value=False):
            cdp.stop_sandbox(slug)

    def test_start_records_who_and_why_on_its_own_display_and_launches_chrome(self):
        slug, start = self.start()
        self.assertRegex(slug, r"^sbx-[a-z0-9]{8}$")
        record = cdp.load_registry()["contexts"][slug]
        self.assertEqual(
            (record["owner"], record["purpose"], record["sandbox"], record["active"]),
            ("claude", "buscar depto", True, True),
        )
        self.assertIn(cdp.display_number(record), range(50, 90))
        self.assertTrue(Path(record["data_dir"]).is_relative_to(cdp.sandbox_root()))
        start.assert_called_once()
        self.assertTrue(cdp.used_marker(slug).exists())
        prefs = json.loads((Path(record["data_dir"]) / "Default" / "Preferences").read_text())
        self.assertFalse(prefs["translate"]["enabled"])

    def test_soft_cap_refuses_without_closing_anything(self):
        registry = {
            "version": 1,
            "contexts": {
                f"sbx-{i:08d}": dict(self.record(f"sbx-{i:08d}", port=9300 + i), sandbox=True)
                for i in range(cdp.MAX_CHROME - 1)
            },
        }
        cdp.save_registry(registry)
        with (
            mock.patch.object(cdp, "context_state", return_value="up"),
            mock.patch.object(cdp, "start_instance") as start,
            mock.patch.object(cdp, "stop_context") as stop,
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, f"soft cap {cdp.MAX_CHROME}"):
                cdp.start_sandbox("claude", "otra")
        start.assert_not_called()
        stop.assert_not_called()
        self.assertEqual(len(cdp.load_registry()["contexts"]), cdp.MAX_CHROME - 1)

    def test_failed_start_is_rolled_back(self):
        with (
            mock.patch.object(cdp, "start_instance", side_effect=cdp.HBrowserError("Chrome did not become healthy")),
            mock.patch.object(cdp, "stop_context"),
            mock.patch.object(cdp, "profile_locked", return_value=False),
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "healthy"):
                cdp.start_sandbox("claude", "x")
        ((slug, record),) = cdp.load_registry()["contexts"].items()
        self.assertFalse(record["active"])
        self.assertFalse(Path(record["data_dir"]).exists())

    def test_stop_during_start_never_leaves_an_unreachable_chrome(self):
        real_lock, sneaked = cdp.context_lock, []

        def stop_sneaks_in(slug, exclusive):
            if not sneaked:
                sneaked.append(slug)
                self.stop_cleanly(slug)
            return real_lock(slug, exclusive)

        with (
            mock.patch.object(cdp, "context_lock", side_effect=stop_sneaks_in),
            mock.patch.object(cdp, "start_instance") as start,
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "stopped while starting"):
                cdp.start_sandbox("claude", "x")
        start.assert_not_called()

    def test_failed_rollback_is_reported_not_swallowed(self):
        with (
            mock.patch.object(cdp, "start_instance", side_effect=cdp.HBrowserError("Chrome did not become healthy")),
            mock.patch.object(cdp, "stop_context", side_effect=cdp.HBrowserError("profile remains locked")),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            with self.assertRaisesRegex(cdp.HBrowserError, "healthy"):
                cdp.start_sandbox("claude", "x")
        self.assertIn("rollback", err.getvalue())
        self.assertIn("hbrowser sandbox stop sbx-", err.getvalue())

    def test_cap_counts_sandboxes_still_starting_and_only_live_contexts(self):
        contexts = {"alpha": self.record("alpha"), "old": self.record("old", active=False, port=9224)}
        contexts.update(
            {f"sbx-{i:08d}": dict(self.record(f"sbx-{i:08d}", port=9300 + i), sandbox=True) for i in range(4)}
        )
        cdp.save_registry({"version": 1, "contexts": contexts})
        states = {"alpha": "up", "old": "up", "default": "down"}
        with mock.patch.object(
            cdp,
            "context_state",
            side_effect=lambda r: states[r["data_dir"].rsplit("/", 1)[-1]] if r["port"] != 9222 else states["default"],
        ):
            self.assertEqual(cdp.running_contexts(), 1)
        self.assertEqual(cdp.active_sandboxes(cdp.load_registry()), 4)

    def test_a_stopped_sandbox_says_so(self):
        slug, _ = self.start()
        self.stop_cleanly(slug)
        with self.assertRaisesRegex(cdp.HBrowserError, "stopped and deleted"):
            cdp.stop_sandbox(slug)

    def test_stop_deletes_profile_recycles_display_but_never_the_port(self):
        first, _ = self.start()
        before = cdp.load_registry()["contexts"][first]
        (Path(before["data_dir"]) / "Cookies").write_text("secret")
        self.stop_cleanly(first)
        tomb = cdp.load_registry()["contexts"][first]
        self.assertFalse(Path(before["data_dir"]).exists())
        self.assertFalse(tomb["active"])
        self.assertNotIn("display", tomb)
        self.assertFalse(cdp.used_marker(first).exists())
        second, _ = self.start()
        after = cdp.load_registry()["contexts"][second]
        self.assertEqual(after["display"], before["display"])
        self.assertNotEqual(after["port"], before["port"])

    def test_profile_survives_when_chrome_refuses_to_stop(self):
        slug, _ = self.start()
        data_dir = Path(cdp.load_registry()["contexts"][slug]["data_dir"])
        with mock.patch.object(cdp, "stop_context", side_effect=cdp.HBrowserError("did not stop cleanly")):
            with self.assertRaises(cdp.HBrowserError):
                cdp.stop_sandbox(slug)
        self.assertTrue(data_dir.exists())
        self.assertTrue(cdp.load_registry()["contexts"][slug]["active"])

    def test_purge_never_deletes_outside_the_sandbox_root(self):
        outside = Path(self.temp.name) / "precious"
        outside.mkdir()
        cdp.sandbox_root().mkdir(parents=True)
        (cdp.sandbox_root() / "sbx-aaaaaaaa").symlink_to(outside)
        for data_dir in (cdp.sandbox_root() / "sbx-aaaaaaaa", cdp.sandbox_root(), Path(self.temp.name)):
            with self.subTest(data_dir=data_dir):
                with self.assertRaisesRegex(cdp.HBrowserError, "refusing to delete"):
                    cdp.purge_sandbox_profile({"data_dir": str(data_dir)})
        self.assertTrue(outside.exists())

    def test_ids_are_validated_before_any_use_and_names_are_reserved(self):
        for bad in ("../profiles/alpha", "sbx-ABCDEFGH", "alpha", "sbx-123"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(cdp.HBrowserError, "not a sandbox id"):
                    cdp.stop_sandbox(bad)
        with self.assertRaisesRegex(cdp.HBrowserError, "reserved for sandboxes"):
            cdp.create_context("sbx-abcdefgh")
        slug, _ = self.start()
        with self.assertRaisesRegex(cdp.HBrowserError, "hbrowser sandbox stop"):
            cdp.remove_context(slug)

    def test_context_list_hides_sandboxes_and_sandbox_list_shows_owner(self):
        slug, _ = self.start()
        with contextlib.redirect_stdout(io.StringIO()) as contexts:
            cdp.list_contexts()
        with contextlib.redirect_stdout(io.StringIO()) as sandboxes:
            cdp.list_sandboxes()
        self.assertNotIn(slug, contexts.getvalue())
        self.assertIn(f"{slug}\tdown\t:50\towner=claude", sandboxes.getvalue())
        self.assertIn("purpose=buscar depto", sandboxes.getvalue())

    def test_using_a_sandbox_refreshes_its_last_used_mark(self):
        slug, _ = self.start()
        os.utime(cdp.used_marker(slug), (0, 0))
        with cdp.resolved_context(slug):
            pass
        self.assertGreater(cdp.used_marker(slug).stat().st_mtime, 0)


class HelpTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, cdp, "HELP_POLL_SECONDS", cdp.HELP_POLL_SECONDS)
        cdp.HELP_POLL_SECONDS = 0.01

    def test_a_human_marking_done_releases_every_waiter_on_that_request(self):
        cdp.request_help("alpha", self.record(), "enter the 2FA code", 60)
        with (
            mock.patch.object(cdp.time, "sleep", side_effect=lambda s: cdp.mark_help_done("alpha")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cdp.wait_for_help("alpha", 60), 0)
            # A second waiter on the same request (a wait-human that joined it) is released too.
            self.assertEqual(cdp.wait_for_help("alpha", 60), 0)
        with self.assertRaisesRegex(cdp.HBrowserError, "already answered"):
            cdp.mark_help_done("alpha")

    def test_a_second_question_is_refused_while_one_is_waiting(self):
        cdp.request_help("alpha", self.record(), "enter the 2FA code", 60)
        with self.assertRaisesRegex(cdp.HBrowserError, "already waiting for a person \\(enter the 2FA code\\)"):
            cdp.request_help("alpha", self.record(), "approve the payment", 60)
        self.assertEqual(cdp.pending_help("alpha")["reason"], "enter the 2FA code")
        cdp.mark_help_done("alpha")
        cdp.request_help("alpha", self.record(), "approve the payment", 60)
        self.assertEqual(cdp.pending_help("alpha")["reason"], "approve the payment")

    def test_a_waiter_never_withdraws_or_answers_for_a_newer_request(self):
        cdp.request_help("alpha", self.record(), "enter the 2FA code", 60)

        def replaced(_seconds):
            cdp.cancel_help("alpha")
            cdp.request_help("alpha", self.record(), "approve the payment", 60)

        with mock.patch.object(cdp.time, "sleep", side_effect=replaced):
            with self.assertRaisesRegex(cdp.HBrowserError, "replaced by a newer one"):
                cdp.wait_for_help("alpha", 60)
        self.assertEqual(cdp.pending_help("alpha")["reason"], "approve the payment")

    def test_a_request_outlives_the_time_it_takes_to_notify_someone(self):
        request = cdp.request_help("alpha", self.record(), "enter the 2FA code", 1)
        self.assertGreaterEqual(request["deadline"] - request["since"], 60)

    def test_timeout_exits_nonzero_and_withdraws_the_request(self):
        cdp.request_help("alpha", self.record(), "enter the 2FA code", 1)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cdp.wait_for_help("alpha", 0.05), 3)
        self.assertIn("withdrawn", err.getvalue())
        self.assertIsNone(cdp.pending_help("alpha"))

    def test_a_stale_done_from_a_dead_help_me_never_releases_a_new_wait(self):
        cdp.request_help("alpha", self.record(), "enter the 2FA code", 60)
        cdp.mark_help_done("alpha")
        request = cdp.pending_help("alpha")
        request["deadline"] = int(cdp.time.time()) - 1
        cdp.write_help("alpha", request)
        with self.assertRaisesRegex(cdp.HBrowserError, "expired"):
            cdp.wait_for_help("alpha", 60)
        self.assertIsNone(cdp.pending_help("alpha"))

    def test_waiting_or_marking_without_a_request_is_an_error(self):
        with self.assertRaisesRegex(cdp.HBrowserError, "no pending help"):
            cdp.wait_for_help("alpha", 1)
        with self.assertRaisesRegex(cdp.HBrowserError, "no pending help"):
            cdp.mark_help_done("alpha")
        cdp.request_help("alpha", self.record(), "enter the 2FA code", 60)
        with mock.patch.object(cdp.time, "sleep", side_effect=lambda s: cdp.cancel_help("alpha")):
            with self.assertRaisesRegex(cdp.HBrowserError, "cancelled"):
                cdp.wait_for_help("alpha", 60)


def page(target_id, url):
    return {
        "id": target_id,
        "title": target_id,
        "url": url,
        "type": "page",
        "webSocketDebuggerUrl": "ws://" + target_id,
    }


class TargetSelectionTests(unittest.TestCase):
    def pick(self, pages, target_id=None):
        with mock.patch.object(cdp, "pages", return_value=pages):
            return cdp.pick(9222, target_id)

    def test_explicit_target_is_returned_among_many(self):
        tabs = [page("A", "https://one.test/"), page("B", "https://x/")]
        self.assertEqual(self.pick(tabs, "B")["id"], "B")

    def test_unknown_target_fails(self):
        with self.assertRaisesRegex(cdp.HBrowserError, "not found"):
            self.pick([page("A", "https://x/")], "Z")

    def test_without_target_never_guesses_a_real_page(self):
        # A command without a target once landed on a tab that a scheduled job was using.
        for tabs in ([page("A", "https://one.test/")], [page("A", "https://one.test/"), page("B", "about:blank")]):
            with self.assertRaisesRegex(cdp.HBrowserError, "no target given(.|\n)*A  "):
                self.pick(tabs)

    def test_without_target_uses_lone_blank_page(self):
        self.assertEqual(self.pick([page("A", "about:blank")])["id"], "A")

    def test_no_pages_fails(self):
        with self.assertRaisesRegex(cdp.HBrowserError, "no page targets"):
            self.pick([])


class CookieTests(IsolatedTest):
    COOKIES = [
        {"name": "host", "value": "1", "domain": "app.example.com", "path": "/", "secure": True},
        {"name": "dom", "value": "2", "domain": ".example.com", "path": "/", "secure": False},
        {"name": "other_host", "value": "3", "domain": "www.example.com", "path": "/", "secure": False},
        {"name": "deep", "value": "4", "domain": "app.example.com", "path": "/v2", "secure": False},
        {"name": "lookalike", "value": "5", "domain": ".evilexample.com", "path": "/", "secure": False},
    ]

    def names(self, url):
        return [c["name"] for c in self.COOKIES if cdp.cookie_matches(c, url)]

    def test_url_matching_follows_cookie_scope(self):
        self.assertEqual(self.names("https://app.example.com"), ["host", "dom"])
        self.assertEqual(self.names("https://app.example.com/v2/reservations"), ["host", "dom", "deep"])
        self.assertEqual(self.names("https://app.example.com/v2x"), ["host", "dom"])
        self.assertEqual(self.names("http://app.example.com/"), ["dom"])

    def test_cookies_without_target_read_profile_without_touching_tabs(self):
        connection = FakeConnection({"Storage.getCookies": {"cookies": self.COOKIES}})
        output = io.StringIO()
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "pages", return_value=[page("A", "https://one.test/"), page("B", "https://x/")]),
            mock.patch.object(cdp, "browser_connection", return_value=connection),
            mock.patch.object(cdp, "CDP") as page_connection,
            contextlib.redirect_stdout(output),
        ):
            cdp.perform_action(self.record(), "cookies", ["https://app.example.com"])
        self.assertEqual([c["name"] for c in json.loads(output.getvalue())], ["host", "dom"])
        page_connection.assert_not_called()
        self.assertTrue(connection.closed)

    def test_cookies_without_target_require_a_url(self):
        with mock.patch.object(cdp, "verified_instance", return_value=(1, {})):
            with self.assertRaisesRegex(cdp.HBrowserError, "URL is required"):
                cdp.perform_action(self.record(), "cookies", [])

    def test_partitioned_cookies_are_not_sent_as_first_party(self):
        cookie = {
            "name": "partitioned",
            "value": "x",
            "domain": ".example.com",
            "path": "/",
            "secure": True,
            "partitionKey": {"topLevelSite": "https://other.example", "hasCrossSiteAncestor": False},
        }
        self.assertFalse(cdp.cookie_matches(cookie, "https://app.example.com"))

    def test_cookies_with_target_keep_per_page_lookup(self):
        connection = FakeConnection({"Network.getCookies": {"cookies": [{"name": "a"}]}})
        output = io.StringIO()
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "pages", return_value=[page("A", "https://one.test/"), page("B", "https://x/")]),
            mock.patch.object(cdp, "CDP", return_value=connection),
            contextlib.redirect_stdout(output),
        ):
            cdp.perform_action(self.record(), "cookies", ["https://one.test/", "B"])
        self.assertEqual(connection.calls, [("Network.getCookies", {"urls": ["https://one.test/"]})])

    def test_cookies_without_scheme_fail_instead_of_returning_nothing(self):
        with mock.patch.object(cdp, "verified_instance", return_value=(1, {})):
            with self.assertRaisesRegex(cdp.HBrowserError, "scheme"):
                cdp.perform_action(self.record(), "cookies", ["app.example.com"])

    def test_wrapper_argv_without_target_fails_for_every_page_action(self):
        # The wrapper passes "" when no target is given (hbrowser: "${2:-}").
        tabs = [page("A", "https://one.test/"), page("B", "https://x/")]
        for action, args in (
            ("nav", ["-", ""]),
            ("eval", ["-", ""]),
            ("click", ["-", ""]),
            ("key", ["k", ""]),
            ("type", ["-", ""]),
            ("title", [""]),
            ("shot-auto", [""]),
            ("focus", [""]),
        ):
            with (
                self.subTest(action=action),
                mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
                mock.patch.object(cdp, "pages", return_value=tabs),
                mock.patch.object(cdp, "CDP") as page_connection,
                mock.patch.object(cdp, "browser_connection") as browser,
            ):
                with self.assertRaisesRegex(cdp.HBrowserError, "no target given"):
                    cdp.perform_action(self.record(), action, args)
                page_connection.assert_not_called()
                browser.assert_not_called()


class InputTests(IsolatedTest):
    """Clicks and typing must reach the page as real input, not as JS-built events."""

    def run_action(self, action, args, focused_editable=True, point=None):
        connection = FakeConnection({"Runtime.evaluate": {"result": {"value": point or focused_editable}}})
        with (
            mock.patch.object(cdp, "verified_instance", return_value=(1, {})),
            mock.patch.object(cdp, "pages", return_value=[page("A", "https://x/")]),
            mock.patch.object(cdp, "CDP", return_value=connection),
            mock.patch.object(cdp.time, "sleep"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            cdp.perform_action(self.record(), action, args)
        return [(method, params) for method, params in connection.calls if method.startswith("Input.")]

    def test_click_moves_the_mouse_to_the_element_before_pressing(self):
        events = self.run_action("click", ["#ok", "A"], point={"x": 10, "y": 20, "width": 80, "height": 24})
        self.assertEqual([p["type"] for _, p in events], ["mouseMoved", "mousePressed", "mouseReleased"])
        self.assertTrue(all((p["x"], p["y"]) == (10, 20) for _, p in events))

    def test_type_sends_each_character_as_a_key_press_including_uppercase_accents(self):
        # xdotool can lowercase an accented capital on some layouts; CDP must not.
        events = self.run_action("type", ["\u00d1u \u00c1", "A"])
        downs = [p["text"] for _, p in events if p["type"] == "keyDown"]
        self.assertEqual(downs, ["\u00d1", "u", " ", "\u00c1"])
        self.assertEqual([p["type"] for _, p in events], ["keyDown", "keyUp"] * 4)

    def test_type_turns_a_newline_into_enter(self):
        events = self.run_action("type", ["a\nb", "A"])
        enter = [p for _, p in events if p["type"] == "keyDown"][1]
        self.assertEqual((enter["key"], enter["text"], enter["windowsVirtualKeyCode"]), ("Enter", "\r", 13))

    def test_type_maps_crlf_to_one_enter_and_tab_to_the_tab_key(self):
        events = self.run_action("type", ["a\r\nb\tc", "A"])
        keys = [p["key"] for _, p in events if p["type"] in ("keyDown", "rawKeyDown")]
        self.assertEqual(keys, ["a", "Enter", "b", "Tab", "c"])

    def test_keys_without_text_are_raw_key_downs(self):
        # A keyDown that carries no text is what Chrome expects as rawKeyDown (Backspace, Tab, arrows).
        down = self.run_action("key", ["Backspace", "A"])[0][1]
        self.assertEqual(down["type"], "rawKeyDown")

    def test_type_without_a_focused_field_fails_without_sending_keys(self):
        with self.assertRaisesRegex(cdp.HBrowserError, "focus"):
            self.run_action("type", ["secret", "A"], focused_editable=False)

    def test_key_knows_the_form_keys(self):
        for name, vk in (("Enter", 13), ("Tab", 9), ("Backspace", 8)):
            with self.subTest(key=name):
                down = self.run_action("key", [name, "A"])[0][1]
                self.assertEqual((down["key"], down["windowsVirtualKeyCode"]), (name, vk))


if __name__ == "__main__":
    unittest.main()
