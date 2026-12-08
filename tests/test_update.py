import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import common
import server
import update


KEY = "ABCDE-FGHIJ-KLMNO-PQRST"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def pe_fixture(version=(1, 26, 0, 0)):
    a, b, c, d = version
    return (b"MZ" + bytes(500) + b"\xbd\x04\xef\xfe" + (0x10000).to_bytes(4, "little")
            + ((a << 16) | b).to_bytes(4, "little") + ((c << 16) | d).to_bytes(4, "little") + bytes(64))


class FakeDisplay:
    """xdotool stand-in: windows come and go according to a script."""

    def __init__(self, script):
        self.script = script  # function(clock_now, actions) -> {id: title}
        self.actions = []
        self.clock = None

    def run(self, args, **kwargs):
        if args[1] == "search":
            windows = self.script(self.clock.now, self.actions)
            self.current = windows
            return Mock(returncode=0, stdout="\n".join(windows))
        if args[1] == "getwindowname":
            return Mock(returncode=0, stdout=self.current[args[2]] + "\n")
        self.actions.append((tuple(args[1:]), kwargs.get("input")))
        return Mock(returncode=0)


class UpdaterTests(unittest.TestCase):
    def test_reads_pe_file_version(self):
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / "game.exe"
            exe.write_bytes(pe_fixture())
            self.assertEqual(update.file_version(exe), "1.26.0.0")
            exe.write_bytes(b"MZ" + bytes(100))
            self.assertIsNone(update.file_version(exe))

    def run_drive(self, script, fingerprints, written=lambda roots, since: 0):
        clock = Clock()
        display = FakeDisplay(script)
        display.clock = clock
        self.display = display
        with (patch.object(update.time, "monotonic", clock.monotonic),
              patch.object(update.time, "time", clock.time),
              patch.object(update.time, "sleep", clock.sleep),
              patch.object(update.subprocess, "run", side_effect=display.run),
              patch.object(update, "fingerprint", side_effect=lambda: fingerprints(clock.now)),
              patch.object(update, "written", side_effect=written),
              contextlib.redirect_stdout(io.StringIO()) as log):
            result = update.drive({}, [Path("game"), Path("prefix")], {"exe": "old"}, KEY, lambda: False)
        return result, display.actions, log.getvalue(), clock.now - 1000

    def test_confirms_dialogs_types_key_on_stdin_and_reports_applied_update(self):
        def script(now, actions):
            confirmed = sum(1 for args, _ in actions if args[-1] == "Return")
            if confirmed == 0:
                return {"11": "Farming Simulator 25 - Update"}
            if confirmed == 1:
                return {"12": "FarmingSimulator2025"}
            if confirmed == 2:
                return {"13": "Farming Simulator 25 - Update"}
            return {}

        def fingerprints(now):
            return {"exe": "new"} if now > 1100 else {"exe": "old"}

        applied, actions, log, elapsed = self.run_drive(script, fingerprints)
        self.assertTrue(applied)
        typed = [(args, data) for args, data in actions if args[0] == "type"]
        self.assertEqual(len(typed), 1)
        self.assertEqual(typed[0][1], KEY.encode())
        self.assertNotIn(KEY, " ".join(" ".join(args) for args, _ in actions))
        self.assertIn("Updater window: Farming Simulator 25 - Update", log)
        self.assertIn("Product key entered in the updater.", log)
        self.assertGreaterEqual(elapsed, update.SETTLE)

    def test_no_confirmation_while_files_are_written(self):
        def script(now, actions):
            return {"11": "Farming Simulator 25 - Update"}

        def written(roots, since, state={"bytes": 0}):
            state["bytes"] += 64 * update.MIB
            return state["bytes"] if roots == [Path("prefix")] else 0

        clock_limit = {"calls": 0}

        def fingerprints(now):
            clock_limit["calls"] += 1
            if clock_limit["calls"] > 40:
                raise RuntimeError("stop")
            return {"exe": "old"}

        with self.assertRaises(RuntimeError):
            self.run_drive(script, fingerprints, written)
        self.assertEqual(self.display.actions, [])

    def test_no_update_offered_returns_false_after_idle(self):
        applied, actions, log, elapsed = self.run_drive(lambda now, actions: {"21": "FarmingSimulator2025"},
                                                        lambda now: {"exe": "old"})
        self.assertFalse(applied)
        self.assertGreaterEqual(elapsed, update.IDLE)
        self.assertLessEqual(sum(1 for args, _ in actions if args[-1] == "Return"), update.MAX_PRESSES)


class ConsoleTests(unittest.TestCase):
    def tearDown(self):
        server.REQUESTS.update = False

    def test_update_command_sets_one_request(self):
        with contextlib.redirect_stdout(io.StringIO()) as log:
            server.console(io.StringIO("\n/help\n/update\r\nupdate\nfoo\n"))
        self.assertTrue(server.REQUESTS.update)
        output = log.getvalue()
        self.assertIn("FS25 update requested", output)
        self.assertIn("already pending", output)
        self.assertIn("Unknown command", output)
        self.assertIn("/update", output)

    def test_start_loop_updates_and_restarts(self):
        calls = []

        def serve(*args):
            calls.append("serve")
            if len(calls) == 1:
                server.REQUESTS.update = True
                return None
            return 0

        def run_update(tag, env):
            calls.append("update")
            server.REQUESTS.update = False

        complete = {"source": "FarmingSimulator25.img", "proton": common.DEFAULT_PROTON}
        with (patch.object(server, "drop_volume_root"),
              patch.object(server, "ensure_installed", return_value=complete),
              patch.object(server, "proton", return_value=Path("/bin/sh")),
              patch.object(server, "secret", return_value=""),
              patch.object(server, "proton_env", return_value={}),
              patch.object(server, "serve", side_effect=serve),
              patch.object(server, "run_update", side_effect=run_update),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(server.start(), 0)
        self.assertEqual(calls, ["serve", "update", "serve"])

    def test_failed_update_keeps_server_startable(self):
        with (patch.object(server, "activate"),
              patch.object(server, "update_game", side_effect=common.Failure("boom")),
              patch.object(server, "valid_game", return_value=True),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            server.REQUESTS.update = True
            server.run_update(common.DEFAULT_PROTON, {})
        self.assertFalse(server.REQUESTS.update)
        self.assertIn("FS25 update failed: boom", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
