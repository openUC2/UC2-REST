"""LED boards with their own CAN node id next to the lamp (no hardware).

A stand-in for the CAN master answers on the serial line the way the firmware does: the new one
forwards "node", the one from before 2026-12 ignores it and switches the lamp.

Run: python -m unittest tests.test_led_node  (from the repo root)
"""
import json
import queue
import threading
import unittest
from unittest import mock

from uc2rest.ledmatrix import LedMatrix
from uc2rest.mserial import Serial
from uc2rest.UC2Client import UC2Client

OFF, WHITE = (0, 0, 0), (255, 255, 255)


class Master:
    """Serial device: lamp on node 30, light strip on node 31."""

    def __init__(self, forwards=True, strip=True):
        self.forwards = forwards            # firmware that knows "node"
        self.leds = {30: OFF}
        if strip:
            self.leds[31] = OFF
        self.received = []
        self.lines = queue.Queue()

    def readline(self):
        try:
            return self.lines.get(timeout=0.02)
        except queue.Empty:
            return b""

    def send(self, frame):
        for line in ("++", json.dumps(frame), "--"):
            self.lines.put(line.encode() + b"\n")

    def write(self, data):
        cmd = json.loads(data)
        self.received.append(cmd)
        qid, led = cmd["qid"], cmd.get("led")
        node = cmd.get("node") if self.forwards else None
        ok = led is not None and (node or 30) in self.leds
        if led is not None:
            if ok:
                self.leds[node or 30] = (led.get("r", 0), led.get("g", 0), led.get("b", 0))
            self.send({"qid": qid, "state": "done"})
        reply = {"return": int(ok)}
        if self.forwards:
            reply["qid"] = qid
        if node:
            reply["node"] = node
        self.send(reply)


class LedNodeTest(unittest.TestCase):
    def client(self, master):
        """A UC2Client whose real serial layer talks to the stand-in."""
        s = Serial.__new__(Serial)
        s._logger = mock.Mock()
        s.identifier_counter, s.manufacturer, s.DEBUG = 100, "test", False
        s.is_connected, s.running, s.resetLastCommand, s.use_qid_done = True, True, False, False
        s.timeReturnReceived = 1
        s.cmdWriteCallBackFct = s.cmdReadCallBackFct = None
        s.responses, s.commands, s.callBackList = {}, {}, []
        s.lock, s.serialReadLock, s.serialWriteLock = (threading.Lock() for _ in range(3))
        s.serialdevice = master
        reader = threading.Thread(target=s._process_commands, daemon=True)
        reader.start()
        self.addCleanup(reader.join, 2)
        self.addCleanup(setattr, s, "running", False)
        c = UC2Client.__new__(UC2Client)
        c.serial, c.logger = s, mock.Mock()
        c.led = LedMatrix(c)
        return c

    def test_strip_and_lamp_switch_separately(self):
        master = Master()
        c = self.client(master)
        strip = c.get_led(node=31, Nx=41, Ny=1)
        strip.send_LEDMatrix_full(WHITE)
        self.assertTrue(strip.confirmed)
        self.assertEqual(master.leds, {30: OFF, 31: WHITE})
        c.led.setAll(1, intensity=(9, 9, 9))
        strip.send_LEDMatrix_off()
        self.assertEqual(master.leds, {30: (9, 9, 9), 31: OFF})
        # the master is asked once; every command to the strip names the node, the lamp's does not
        self.assertEqual([("led" in m, m.get("node")) for m in master.received],
                         [(False, 31), (True, 31), (True, None), (True, 31)])

    def test_strip_board_missing(self):
        master = Master(strip=False)
        c = self.client(master)
        strip = c.get_led(node=31, Nx=41, Ny=1)
        strip.setAll(1, intensity=WHITE)
        self.assertIs(strip.confirmed, False)
        self.assertEqual(master.leds, {30: OFF})

    def test_old_master_does_not_light_the_lamp(self):
        master = Master(forwards=False)
        c = self.client(master)
        strip = c.get_led(node=31, Nx=41, Ny=1)
        strip.setAll(1, intensity=WHITE)
        self.assertIs(strip.confirmed, False)
        self.assertEqual(master.leds, {30: OFF, 31: OFF})
        c.logger.error.assert_called_once()
        # the lamp still works right after it, and the strip as soon as the master is updated
        c.led.setAll(1, intensity=(5, 5, 5))
        self.assertEqual(master.leds[30], (5, 5, 5))
        master.forwards = True
        strip.setAll(1, intensity=WHITE)
        self.assertTrue(strip.confirmed)
        self.assertEqual(master.leds[31], WHITE)

    def test_lamp_commands_are_unchanged(self):
        parent = mock.Mock()
        LedMatrix(parent).send_LEDMatrix_rings(radius=2, intensity=(1, 2, 3))
        parent.post_json.assert_called_once_with(
            "/ledarr_act",
            {"task": "/ledarr_act", "qid": 0,
             "led": {"action": "rings", "radius": 2, "r": 1, "g": 2, "b": 3}},
            getReturn=True, timeout=2)

    def test_strip_is_one_row(self):
        master = Master()
        strip = self.client(master).get_led(node=31, Nx=41, Ny=1)
        strip.setSingle(7, 1)                    # no zig-zag between rows
        self.assertEqual(master.received[-1]["led"]["ledIndex"], 7)
        self.assertEqual(strip.NLeds, 41)


if __name__ == "__main__":
    unittest.main()
