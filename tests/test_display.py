"""Status OLED (/display_act, /display_get) payloads and text handling, without hardware.

Run: python -m unittest tests.test_display  (from the repo root)
"""
import unittest

from uc2rest import NoAnswer, UC2Client
from uc2rest.display import _ascii
from uc2rest.simulated import SimulatedBoard

STATE = {"present": 1, "on": 1, "addr": 60, "name": "openuc2-metal-slope-23501", "status": "",
         "progress": -1, "fw": "v2026.0.0-beta.4", "flip": 0, "contrast": 143, "splash": 0}


class DisplayTest(unittest.TestCase):
    def setUp(self):
        self.board = SimulatedBoard()
        self.client = UC2Client(self.board)
        self.addCleanup(self.client.close)
        self.display = self.client.display

    def test_get_display(self):
        self.board.answers["/display_get"] = {"display": STATE}
        self.assertEqual(self.display.get_display()["name"], "openuc2-metal-slope-23501")
        self.assertTrue(self.display.is_present())
        self.board.answers["/display_get"] = {"display": {"present": 0, "on": 1}}
        self.assertFalse(self.display.is_present())

    def test_firmware_without_display(self):
        self.board.answers["/display_get"] = lambda request: self.board._answer({"task": "/none"})
        self.assertEqual(self.display.get_display(), {})
        self.assertFalse(self.display.is_present())

    def test_no_answer_is_not_no_display(self):
        self.board.silent = True
        with self.assertRaises(NoAnswer):
            self.display.get_display(timeout=0.1)

    def sent(self):
        self.client.serial.ping()               # what was sent without waiting is there now
        return [request["display"] for request in self.board.requests if request["task"] == "/display_act"]

    def test_payloads(self):
        display = self.display
        display.set_name("openuc2-metal-slope-23501")
        display.set_status("Scanning 12/340", progress=3)
        display.set_progress(250)      # clamped
        display.clear_status()
        display.off()
        display.on()
        display.set_flip(True)
        display.set_contrast(999)      # clamped
        display.show_splash()
        self.assertEqual(self.sent(), [
            {"name": "openuc2-metal-slope-23501"}, {"status": "Scanning 12/340", "progress": 3}, {"progress": 100},
            {"status": "", "progress": -1}, {"on": 0}, {"on": 1}, {"flip": 1}, {"contrast": 255}, {"splash": 1}])

    def test_non_ascii_is_transliterated(self):
        self.assertEqual(_ascii("Focus map Z → 12.30 (5.0 µm)"), "Focus map Z > 12.30 (5.0 um)")
        self.assertEqual(_ascii("Größe"), "Grosse")
        self.assertEqual(_ascii("日本"), "")
        self.assertEqual(_ascii("a\tb\nc"), "a b c")
        self.assertEqual(_ascii(None), "")
        self.assertEqual(len(_ascii("x" * 200)), 63)

    def test_progress_garbage_hides_bar(self):
        self.display.set_progress("n/a")
        self.assertEqual(self.sent(), [{"progress": -1}])


if __name__ == "__main__":
    unittest.main()
