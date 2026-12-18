"""LED panel display node (/display_act, /display_get with "node"): payloads, limits and replies,
without hardware.

Run: python -m unittest tests.test_ledpanel  (from the repo root)
"""
import unittest
from unittest import mock

from uc2rest.display import Display
from uc2rest.ledpanel import JSON_MAX, LedPanel, advert_object, compact_size, display_object


class _Parent:
    def __init__(self, reply=None):
        self.serial = mock.Mock()
        self.reply = reply
        self.sent = []

    def post_json(self, path, payload, **kwargs):
        self.sent.append((path, payload, kwargs))
        return self.reply

    def get_json(self, path, **kwargs):
        self.sent.append((path, None, kwargs))
        return self.reply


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
    def test_send_through_master_names_the_node(self):
        parent = _Parent([{"node": 32, "qid": 5, "success": 1}])
        panel = Display(parent).panel()
        self.assertTrue(panel.show_status("Well B3", title="Experiment", progress=40, level="run"))
        path, payload, kwargs = parent.sent[-1]
        self.assertEqual(path, "/display_act")
        self.assertEqual(payload["node"], 32)
        self.assertEqual(payload["display"], {"mode": "status", "title": "Experiment",
                                              "status": "Well B3", "progress": 40, "level": "run"})
        self.assertTrue(kwargs["getReturn"])
        self.assertTrue(kwargs["accept"]({"error": "x"}))
        self.assertFalse(kwargs["accept"]({"steppers": []}))

    def test_own_usb_port_has_no_node(self):
        parent = _Parent([{"qid": 2, "success": 1}])
        panel = LedPanel(Display(parent), node=None)
        self.assertTrue(panel.set_mode("advert"))
        self.assertNotIn("node", parent.sent[-1][1])

    def test_error_reply(self):
        parent = _Parent([{"node": 32, "error": "no answer from the display node", "abort": 0x05040000,
                           "qid": 7}])
        panel = Display(parent).panel()
        self.assertFalse(panel.set_brightness(200))
        self.assertEqual(panel.last_error, "no answer from the display node")
        self.assertFalse(Display(_Parent(None)).panel().clear())

    def test_no_wait(self):
        parent = _Parent(None)
        self.assertIsNone(Display(parent).panel().set_step(2, wait=False))
        self.assertFalse(parent.sent[-1][2]["getReturn"])

    def test_too_long_for_can(self):
        panel = Display(_Parent([{"success": 1}])).panel()
        with self.assertRaises(ValueError):
            panel.send({"status": "x" * 1200})
        # on its own USB port there is no CAN limit
        self.assertTrue(LedPanel(Display(_Parent([{"success": 1}])), node=None).send({"status": "x" * 1200}))

    def test_get_state(self):
        reply = [{"node": 32, "display": {"present": 1, "type": "ledpanel", "mode": "status",
                                          "brightness": 255, "updates": 12}, "qid": 4}]
        parent = _Parent(reply)
        panel = Display(parent).panel()
        self.assertEqual(panel.get_state()["mode"], "status")
        self.assertTrue(panel.is_present())
        self.assertEqual(parent.sent[-1][1], {"task": "/display_get", "node": 32})
        self.assertEqual(Display(_Parent([{"node": 32, "error": "x", "qid": 1}])).panel().get_state(), {})

    def test_show_advert_without_content_keeps_the_stored_one(self):
        parent = _Parent([{"success": 1}])
        Display(parent).panel().show_advert()
        self.assertEqual(parent.sent[-1][1]["display"], {"mode": "advert"})

    def test_node_state_does_not_replace_the_oled_state(self):
        parent = _Parent(None)
        display = Display(parent)
        callback = parent.serial.register_callback.call_args.args[0]
        callback({"node": 32, "display": {"present": 1, "mode": "advert"}})
        self.assertEqual(display._state, {})
        callback({"display": {"present": 1, "name": "openuc2"}})
        self.assertEqual(display._state["name"], "openuc2")


if __name__ == "__main__":
    unittest.main()
