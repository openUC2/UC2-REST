"""The update of a node over the CAN bus, and how the port comes back afterwards. No hardware.

Run: python -m unittest tests.test_canota  (from the repo root)
"""
import json
import os
import tempfile
import threading
import unittest
import zlib
from types import SimpleNamespace
from unittest import mock

import uc2rest.canota as canota
from uc2rest import NoAnswer, UC2Client, mserial
from uc2rest.simulated import SimulatedBoard

FIRMWARE = b"\xe9" + bytes(range(256)) * 39 + b"\n"         # three blocks, the last one short


class Master(SimulatedBoard):
    """Passes an image on to a node, as OtaBinaryReceive.cpp of uc2-esp32 does."""

    def __init__(self, ready=True, acknowledges=99, result={"ota_status": "success"}):
        super().__init__()
        self.ready, self.acknowledges, self.result = ready, acknowledges, result
        self.image = self.wanted = None     # wanted: it takes raw bytes now
        self.restarts = 0

    def __setattr__(self, name, value):
        if name == "rts" and value is False and self.rts:
            self.wanted, self.restarts = None, self.restarts + 1
        super().__setattr__(name, value)

    def write(self, data):
        with self._changed:
            if self.wanted is not None:
                before = len(self.image) // canota.CHUNK_SIZE
                self.image += data
                complete = len(self.image) >= self.wanted["size"]
                if (complete or len(self.image) // canota.CHUNK_SIZE > before) and self.acknowledges > 0:
                    self.acknowledges -= 1
                    self._send({"ota_rx": len(self.image)})
                if complete:
                    self.wanted = None
                    self._send({"ota_status": "flashing"})
                    self._send(self.result)
            elif b"/ota_start" in data:
                if self.ready:
                    self.image, self.wanted = b"", json.loads(data)["ota"]
                    self.preamble = self.wanted
                    self._send({"ota_status": "ready", "size": self.wanted["size"]})
                else:
                    self._send({"ota_status": "error", "error": "slave_unreachable"})
            else:
                super().write(data)
            self._changed.notify_all()
        return len(data)


class Update(unittest.TestCase):
    def setUp(self):
        fd, self.firmware = tempfile.mkstemp(suffix=".bin")
        os.write(fd, FIRMWARE)
        os.close(fd)
        self.addCleanup(os.remove, self.firmware)
        self.said, self.progress = [], []
        ports = [SimpleNamespace(device="/dev/ttyUSB0", serial_number=None, hwid="", description="CP2102")]
        for patch in (mock.patch.object(mserial.list_ports, "comports", lambda: ports),
                      mock.patch.object(canota, "READY_TIMEOUT_S", 0.2), mock.patch.object(canota, "ACK_TIMEOUT_S", 0.2),
                      mock.patch.object(canota, "FLASH_TIMEOUT_S", 0.2)):
            patch.start()
            self.addCleanup(patch.stop)

    def update(self, board, during=None):
        board.port = "/dev/ttyUSB0"
        self.client = UC2Client(board)
        self.addCleanup(self.client.close)
        return self.client.canota.start_can_streaming_ota_blocking(
            11, self.firmware, lambda *args: (self.progress.append(args[:3]), during and during()),
            lambda text, ok: self.said.append((ok, text)))

    def test_success(self):
        board = Master()
        self.assertIs(self.update(board), True)
        self.assertEqual(board.image, FIRMWARE)
        self.assertEqual(board.preamble, {"nodeId": 11, "size": len(FIRMWARE), "crc32": f"0x{zlib.crc32(FIRMWARE):08X}"})
        self.assertEqual(self.progress, [(1, 3, 4096), (2, 3, 8192), (3, 3, len(FIRMWARE))])
        self.assertEqual(board.restarts, 0)                 # the master runs on, and the link is back
        self.client.motor.move({"X": 100})

    def test_the_master_ends_it(self):
        for board in (Master(ready=False), Master(result={"ota_status": "error", "error": "wrong_image"})):
            self.assertIs(self.update(board), False)
            self.assertEqual(board.restarts, 0)
            self.assertTrue(self.client.serial.ping())
        self.assertIn((False, "OTA flash failed: {'ota_status': 'error', 'error': 'wrong_image'}"), self.said)

    def test_we_give_up_and_the_master_still_waits_for_bytes(self):
        board = Master(acknowledges=1)
        self.assertIs(self.update(board), False)
        self.assertEqual(self.said[-1], (False, "The master did not report 8192 within 0.2 s"))
        self.assertEqual(board.restarts, 1)
        self.assertTrue(self.client.serial.ping())

    def test_cancel(self):
        board = Master()
        self.assertIs(self.update(board, during=lambda: self.client.canota.cancel_streaming_ota()), False)
        self.assertEqual((len(self.progress), board.restarts), (1, 1))
        self.assertTrue(self.client.serial.ping())
        self.assertTrue(self.client.canota.start_can_streaming_ota_blocking(11, self.firmware))

    def test_nobody_else_writes_into_the_transfer(self):
        board = Master()
        refused = []

        def ask():
            try:
                self.client.get_json("/state_get")
            except NoAnswer as e:
                refused.append(str(e))

        def other_thread():
            thread = threading.Thread(target=ask)
            thread.start()
            thread.join()
        self.assertIs(self.update(board, during=other_thread), True)
        self.assertEqual((board.image, len(refused)), (FIRMWARE, 3))

    def test_no_file(self):
        board = Master()
        client = UC2Client(board)
        self.addCleanup(client.close)
        self.assertIs(client.canota.start_can_streaming_ota_blocking(11, "/no/such/file.bin"), False)
        self.assertNotIn("/ota_start", [request["task"] for request in board.requests])


if __name__ == "__main__":
    unittest.main()
