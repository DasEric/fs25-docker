import contextlib
import io
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch
import zlib

import common
import server
import update


KEY = "ABCDE-FGHIJ-KLMNO-PQRST"

# Captured from GE-Proton winedbg with winecfg open.
LISTING = """Window handle        Class Name        Style    WndProc          Thread   Text
00010020             #32769            96000000 0000000000000000 00000100 -- Empty --
 000100b8            XaliaOverlayBox   84000000 0000000000000000 00000144 -- Empty --
 000100b6            IME               8c000000 0000000000000000 00000144 Default IME
 0001005a            #32770            94c820c4 0000000000000000 000000f8 Wine configura
  00010078           #32770            50010444 0000000000000000 000000f8 -- Empty --
   0001007a          Button            50000007 0000000000000000 000000f8 Application se
   00010082          Static            50020000 0000000000000000 000000f8 Wine can mimic
   0001008e          Button            58010000 0000000000000000 000000f8 &Remove applic
  00010062           Button            50030001 0000000000000000 000000f8 OK
  00010064           Button            50010000 0000000000000000 000000f8 Cancel
  00020068           Button            48030000 0000000000000000 000000f8 Help
 00020072            Wine IME          84000000 0000000000000000 000000f8 -- Empty --
 00030030            Shell_TrayWnd     04c80000 0000000000000000 00000100 -- Empty --
"""


def detail(kind, text, rect):
    left, top, right, bottom = rect
    return (f"next=0000000000010064  child=0000000000000000  parent=000000000001005A  "
            f"owner=0000000000000000  class='{kind}'\ninst=00006FFFFF000000  active=0000000000010062  "
            f"idmenu=00000001\nstyle=0x50030001  exstyle=0x00000004  wndproc=0000000000000000  "
            f"text='{text}'\nclient={left},{top}-{right},{bottom}  window={left},{top}-{right},{bottom} "
            f"sysmenu=0000000000000000\nExtra bytes: 97 00 00 82 00 00 00 00\n\n")


def node(kind, text, style=0x50010000, rect=(10, 10, 50, 30)):
    return {"handle": "1", "class": kind, "style": style, "text": text, "rect": rect, "children": []}


def dialog(title, *children, handle="100"):
    top = node("#32770", title, 0x94C820C4, (0, 0, 400, 300))
    top.update(handle=handle, children=list(children))
    return top


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class DialogTests(unittest.TestCase):
    def test_tree_keeps_visible_dialogs_and_controls(self):
        tops = update.parse_tree(LISTING)
        self.assertEqual([top["handle"] for top in tops], ["0001005a"])
        self.assertEqual([child["handle"] for child in tops[0]["children"]],
                         ["00010078", "0001007a", "00010082", "0001008e", "00010062", "00010064"])

    def test_details_are_matched_in_order_and_mismatch_is_discarded(self):
        tops = update.parse_tree(LISTING)
        nodes = [tops[0], *tops[0]["children"]]
        kinds = [item["class"] for item in nodes]
        output = "".join(detail(kind, f"text {index}", (index, 2, 3, 4)) for index, kind in enumerate(kinds))
        with patch.object(update, "winedbg", side_effect=[LISTING, output]):
            result = update.dialogs(common.DEFAULT_PROTON, {})
        self.assertEqual(result[0]["text"], "text 0")
        self.assertEqual(result[0]["children"][4]["rect"], (5, 2, 3, 4))
        with patch.object(update, "winedbg", side_effect=[LISTING, output.replace("class='Static'", "class='X'")]):
            with self.assertRaisesRegex(update.Unreadable, "changed"):
                update.dialogs(common.DEFAULT_PROTON, {})
        with patch.object(update, "winedbg", side_effect=update.subprocess.TimeoutExpired("winedbg", 60)):
            with self.assertRaisesRegex(update.Unreadable, "timed out"):
                update.dialogs(common.DEFAULT_PROTON, {})
        with patch.object(update, "winedbg", return_value=""):
            with self.assertRaisesRegex(update.Unreadable, "no window list"):
                update.dialogs(common.DEFAULT_PROTON, {})

    def test_forward_button_prefers_update_and_never_cancels(self):
        top = dialog("Farming Simulator 25", node("Static", "Ein Update ist verfügbar."),
                     node("Button", "&Abbrechen", 0x50010001), node("Button", "OK"),
                     node("Button", "&Aktualisieren"), node("Button", "Weiter", 0x58010000))
        self.assertEqual(update.forward_button(top)["text"], "&Aktualisieren")
        top = dialog("x", node("Button", "Cancel"), node("Button", "Später"), node("Button", "Repair"))
        self.assertIsNone(update.forward_button(top))
        top = dialog("x", node("Button", "I accept", 0x50010009), node("Button", "Next >"))
        self.assertEqual(update.forward_button(top)["text"], "Next >")
        self.assertEqual([item["text"] for item in update.agree_controls(top)], ["I accept"])

    def test_key_field_needs_a_key_hint_and_one_edit(self):
        edit = node("Edit", "")
        self.assertIs(update.key_field(dialog("FarmingSimulator2025 v50006", node("Static", "Product Key:"), edit)), edit)
        self.assertIsNone(update.key_field(dialog("Farming Simulator 25", node("Static", "Path"), edit)))

    def test_describe_lists_texts_and_buttons(self):
        text = update.describe(dialog("Farming &Simulator 25", node("Static", "-- Empty --"),
                                      node("Static", "Neue Version\n1.26"), node("Button", "OK", 0x58010000)))
        self.assertEqual(text, "Updater dialog: Farming Simulator 25\n  Neue Version 1.26\n  [OK] (disabled)")

    def test_xwd_to_png(self):
        header = struct.pack(">25I", 100, 7, 2, 24, 2, 1, 0, 0, 32, 0, 32, 24, 8, 5,
                             0xFF0000, 0xFF00, 0xFF, 8, 256, 0, 2, 1, 0, 0, 0)
        png = update.xwd_to_png(header + bytes([1, 2, 3, 0, 4, 5, 6, 0]))
        self.assertTrue(png.startswith(b"\x89PNG"))
        start = png.index(b"IDAT") + 4
        length = struct.unpack(">I", png[start - 8:start - 4])[0]
        self.assertEqual(zlib.decompress(png[start:start + length]), bytes([0, 3, 2, 1, 6, 5, 4]))


class DriverTests(unittest.TestCase):
    def run_drive(self, rounds, fingerprints, written=lambda roots, since, skip=(): 0):
        clock = Clock()
        clicks, typed = [], []
        screens = self.screens = Mock()
        with (patch.object(update.time, "monotonic", clock.monotonic),
              patch.object(update.time, "time", clock.time),
              patch.object(update.time, "sleep", clock.sleep),
              patch.object(update, "dialogs", side_effect=lambda tag, env: rounds(clock.now, clicks)),
              patch.object(update, "click", side_effect=lambda env, item: clicks.append(item["text"])),
              patch.object(update, "type_key", side_effect=lambda env, item, key: typed.append(key)),
              patch.object(update, "fingerprint", side_effect=lambda: fingerprints(clock.now)),
              patch.object(update, "written", side_effect=written),
              patch.object(update, "visible_windows", return_value=["FarmingSimulator2025 64bit"]),
              contextlib.redirect_stdout(io.StringIO()) as log):
            result = update.drive(common.DEFAULT_PROTON, {}, {"exe": "old"}, KEY, lambda: False, screens)
        return result, clicks, typed, log.getvalue(), clock.now - 1000

    def test_walks_through_key_and_update_dialogs(self):
        key = dialog("FarmingSimulator2025 v50006", node("Static", "Product Key"), node("Edit", ""),
                     node("Button", "OK"), handle="1")
        offer = dialog("Farming Simulator 25", node("Static", "Update 1.26 available"),
                       node("Button", "Update"), node("Button", "Cancel"), handle="2")
        done = dialog("Farming Simulator 25", node("Static", "Installation successful."),
                      node("Button", "Fertig"), handle="3")

        def rounds(now, clicks):
            return [[key], [offer], [done], []][min(len(clicks), 3)]

        applied, clicks, typed, log, elapsed = self.run_drive(
            rounds, lambda now: {"exe": "new" if now > 1050 else "old"})
        self.assertTrue(applied)
        self.assertEqual(clicks, ["OK", "Update", "Fertig"])
        self.assertEqual(typed, [KEY])
        self.assertIn("Update 1.26 available", log)
        self.assertIn("Clicked: [Update]", log)
        self.assertGreaterEqual(elapsed, update.SETTLE)

    def test_dialog_without_forward_button_is_reported_not_clicked(self):
        stuck = dialog("Farming Simulator 25", node("Static", "Downloading..."), node("Button", "Abbrechen"))
        applied, clicks, _, log, elapsed = self.run_drive(lambda now, clicks: [stuck], lambda now: {"exe": "old"})
        self.assertFalse(applied)
        self.assertEqual(clicks, [])
        self.assertEqual(log.count("Updater dialog: Farming Simulator 25"), 1)
        self.assertGreaterEqual(elapsed, update.IDLE)

    def test_unchanged_dialog_is_clicked_a_limited_number_of_times(self):
        stuck = dialog("Farming Simulator 25", node("Button", "OK"))
        _, clicks, _, _, _ = self.run_drive(lambda now, clicks: [stuck], lambda now: {"exe": "old"})
        self.assertEqual(clicks, ["OK"] * update.MAX_CLICKS)

    def test_heartbeat_and_unreadable_dialogs_are_reported(self):
        def rounds(now, clicks):
            raise update.Unreadable("winedbg timed out")

        applied, clicks, _, log, elapsed = self.run_drive(rounds, lambda now: {"exe": "old"})
        self.assertFalse(applied)
        self.assertEqual(log.count("Could not read the updater dialogs: winedbg timed out"), 1)
        self.assertIn("visible windows: FarmingSimulator2025 64bit", log)
        self.assertGreaterEqual(self.screens.take.call_count, update.IDLE // update.HEARTBEAT - 1)

    def test_download_progress_keeps_the_updater_alive(self):
        def written(roots, since, skip=()):
            # A download that runs for 500 s (longer than IDLE) and then stops.
            return 0 if roots == [common.GAME] else int(min(update.time.time() - 1000, 500) * update.MIB)

        applied, _, _, log, elapsed = self.run_drive(
            lambda now, clicks: [], lambda now: {"exe": "new" if now > 1500 else "old"},
            written)
        self.assertTrue(applied)
        self.assertGreater(elapsed, 500)
        self.assertIn("MiB downloaded/unpacked", log)


class ConsoleTests(unittest.TestCase):
    def tearDown(self):
        server.REQUESTS.update = False

    def test_update_command_sets_one_request(self):
        with contextlib.redirect_stdout(io.StringIO()) as log:
            server.console(io.StringIO("﻿/help\n/update\r\nupdate\nfoo\n"))
        self.assertTrue(server.REQUESTS.update)
        output = log.getvalue()
        self.assertIn("FS25 update requested", output)
        self.assertIn("already pending", output)
        self.assertIn("Unknown command", output)
        self.assertNotIn("Unknown command", output.splitlines()[0])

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

    def test_failed_update_keeps_server_startable_and_passes_version(self):
        server.REQUESTS.version = "1.25.1.0"
        with (patch.object(server, "activate"),
              patch.object(server, "update_game", side_effect=common.Failure("boom")) as run,
              patch.object(server, "valid_game", return_value=True),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            server.REQUESTS.update = True
            server.run_update(common.DEFAULT_PROTON, {})
        self.assertFalse(server.REQUESTS.update)
        self.assertEqual(run.call_args.args[3], "1.25.1.0")
        self.assertIn("FS25 update failed: boom", errors.getvalue())

    def test_version_is_read_from_the_web_interface(self):
        client = Mock()
        client.request.return_value = "<td>Game</td><td>Farming Simulator 25 (1.25.1.0)</td>"
        with contextlib.redirect_stdout(io.StringIO()) as log:
            server.report_version(client)
        self.assertEqual(server.REQUESTS.version, "1.25.1.0")
        self.assertIn("FS25 version: 1.25.1.0", log.getvalue())


if __name__ == "__main__":
    unittest.main()
