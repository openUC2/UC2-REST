"""LED panel display node (/display_act, /display_get with "node"): payloads, limits and replies,
without hardware.

Run: python -m unittest tests.test_ledpanel  (from the repo root)
"""
import unittest

from uc2rest import UC2Client
from uc2rest.ledpanel import JSON_MAX, LedPanel, advert_object, compact_size, display_object
from uc2rest.simulated import SimulatedBoard, _Refusal


class DisplayObjectTest(unittest.TestCase):
    def test_only_given_keys(self):
        self.assertEqual(display_object(), {})
        self.assertEqual(display_object(status="Well B3", progress=40),
                         {"status": "Well B3", "progress": 40})

    def test_limits_and_cleanup(self):
        d = display_object(title="x" * 40, status="Z 12.5 µm → 13 µm", progress=150, brightness=300,
                           idle=-5, steps=["Load the slide", "Focus"] + ["s"] * 20, step=-3,
                           flip=True, on=False)
        self.assertEqual(len(d["title"]), 31)
        self.assertEqual(d["status"], "Z 12.5 um > 13 um")
        self.assertEqual(d["progress"], 100)
        self.assertEqual(d["brightness"], 255)
        self.assertEqual(d["idle"], 0)
        self.assertEqual(len(d["steps"]), 16)
        self.assertEqual(d["steps"][0], "Load the slide")
        self.assertEqual(d["step"], -1)
        self.assertEqual((d["flip"], d["on"]), (1, 0))
        self.assertEqual(display_object(progress=-7)["progress"], -1)

    def test_rejects_unknown_names(self):
        with self.assertRaises(ValueError):
            display_object(mode="fancy")
        with self.assertRaises(ValueError):
            display_object(level="fatal")
        with self.assertRaises(ValueError):
            advert_object(scenes=["logo", "fireworks"])

    def test_advert(self):
        a = advert_object(text="openUC2 FRAME", url="https://openuc2.com/" + "x" * 40,
                          scenes=["ticker", "logo"])
        self.assertEqual(a["text"], ["openUC2 FRAME"])
        self.assertEqual(len(a["url"]), 31)
        self.assertEqual(a["scenes"], ["ticker", "logo"])
        self.assertEqual(len(advert_object(text=["a"] * 6)["text"]), 4)

    def test_full_object_fits_the_can_limit(self):
        # everything at its longest still fits into one transfer
        d = display_object(mode="workflow", title="t" * 31, status="s" * 63, detail="d" * 63,
                           progress=100, level="error", steps=["x" * 15] * 16, step=15,
                           brightness=255, idle=65535, interleave=65535, flip=1, on=1,
                           advert={"text": ["a" * 47] * 4, "url": "u" * 31,
                                   "scenes": ["logo", "cubes", "scope", "ticker"]})
        self.assertLessEqual(compact_size(d), JSON_MAX)


class LedPanelTest(unittest.TestCase):
    def setUp(self):
        self.board = SimulatedBoard()
        self.client = UC2Client(self.board)
        self.addCleanup(self.client.close)
        self.panel = self.client.display.panel()

    def sent(self):
        self.client.serial.ping()
        return [request for request in self.board.requests if request["task"].startswith("/display")][-1]

    def refuse(self, task):
        def no_node(request):
            raise _Refusal("unreachable", "node 32 does not answer")
        self.board.answers[task] = no_node

    def test_send_through_master_names_the_node(self):
        self.assertTrue(self.panel.show_status("Well B3", title="Experiment", progress=40, level="run"))
        self.assertEqual(self.sent()["node"], 32)
        self.assertEqual(self.sent()["display"], {"mode": "status", "title": "Experiment", "status": "Well B3",
                                                  "progress": 40, "level": "run"})

    def test_own_usb_port_has_no_node(self):
        self.assertTrue(LedPanel(self.client.display, node=None).set_mode("advert"))
        self.assertNotIn("node", self.sent())

    def test_refused(self):
        self.refuse("/display_act")
        self.assertFalse(self.panel.set_brightness(200))
        self.assertIn("node 32 does not answer", self.panel.last_error)
        del self.board.answers["/display_act"]
        self.assertTrue(self.panel.set_brightness(200))
        self.assertIsNone(self.panel.last_error)

    def test_no_wait(self):
        self.assertIsNone(self.panel.set_step(2, wait=False))
        self.assertEqual(self.sent()["display"], {"step": 2})

    def test_too_long_for_can(self):
        with self.assertRaises(ValueError):
            self.panel.send({"status": "x" * 1200})
        # on its own USB port there is no CAN limit
        self.assertTrue(LedPanel(self.client.display, node=None).send({"status": "x" * 1200}))

    def test_get_state(self):
        self.board.answers["/display_get"] = {"node": 32, "display": {
            "present": 1, "type": "ledpanel", "mode": "status", "brightness": 255, "updates": 12}}
        self.assertEqual(self.panel.get_state()["mode"], "status")
        self.assertTrue(self.panel.is_present())
        self.assertEqual(self.sent()["node"], 32)
        self.refuse("/display_get")
        self.assertEqual(self.panel.get_state(), {})
        self.assertFalse(self.panel.is_present())

    def test_show_advert_without_content_keeps_the_stored_one(self):
        self.panel.show_advert()
        self.assertEqual(self.sent()["display"], {"mode": "advert"})


if __name__ == "__main__":
    unittest.main()
