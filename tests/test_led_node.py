"""The lamp and a second LED board with its own CAN node id. No hardware.

Run: python -m unittest tests.test_led_node  (from the repo root)
"""
import unittest

from uc2rest import Refused, UC2Client
from uc2rest.simulated import SimulatedBoard, _Refusal

OFF, WHITE = (0, 0, 0), (255, 255, 255)


class LedNodeTest(unittest.TestCase):
    def setUp(self):
        self.leds = {30: OFF, 31: OFF}          # lamp and light strip
        self.board = SimulatedBoard()
        self.board.answers["/ledarr_act"] = self.switch
        self.client = UC2Client(self.board)
        self.addCleanup(self.client.close)
        self.strip = self.client.get_led(node=31, Nx=41, Ny=1)

    def switch(self, request):
        node, led = request.get("node", 30), request["led"]
        if node not in self.leds:
            raise _Refusal("unreachable", f"node {node} does not answer")
        self.leds[node] = (led.get("r", 0), led.get("g", 0), led.get("b", 0))
        return {}

    def test_strip_and_lamp_switch_separately(self):
        self.strip.send_LEDMatrix_full(WHITE)
        self.assertEqual(self.leds, {30: OFF, 31: WHITE})
        self.client.led.setAll(1, intensity=(9, 9, 9))
        self.strip.send_LEDMatrix_off()
        self.assertEqual(self.leds, {30: (9, 9, 9), 31: OFF})

    def test_board_missing(self):
        del self.leds[31]
        with self.assertRaisesRegex(Refused, "node 31 does not answer"):
            self.strip.setAll(1, intensity=WHITE)
        self.assertEqual(self.leds, {30: OFF})

    def test_payload(self):
        self.client.led.send_LEDMatrix_rings(radius=2, intensity=(1, 2, 3))
        self.assertEqual({**self.board.requests[-1], "qid": 0},
                         {"task": "/ledarr_act", "qid": 0, "led": {"action": "rings", "radius": 2, "r": 1, "g": 2, "b": 3}})

    def test_strip_is_one_row(self):
        self.strip.setSingle(7, 1)               # no zig-zag between rows
        self.assertEqual(self.board.requests[-1]["led"]["ledIndex"], 7)
        self.assertEqual(self.strip.NLeds, 41)


if __name__ == "__main__":
    unittest.main()
