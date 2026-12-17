"""DC motors of the XIAO microscopy board, and picking one of several boards. No hardware.

Run: python -m unittest tests.test_dc_motor  (from the repo root)
"""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from uc2rest import mserial
from uc2rest.motor import Motor


class _Board:
    """A UC2Client stand-in that answers like the board named by ``pindef``."""

    def __init__(self, pindef="xiao_microscopy_board_s3"):
        self.serial, self.logger = mock.Mock(), mock.Mock()
        self.state = SimpleNamespace(get_firmware_info=lambda timeout=1: {"pindef": pindef})
        self.sent = []
        self.frames = [{"qid": 1, "success": 1}]

    def post_json(self, path, payload, accept=None, **kwargs):
        self.sent.append(payload)
        hits = [f for f in self.frames if accept is None or accept(f)]
        return hits or "communication interrupted by timeout"


class DCMotorTest(unittest.TestCase):
    def setUp(self):
        self.board = _Board()
        self.motor = Motor(parent=self.board)

    def stepper(self):
        return self.board.sent[-1]["motor"]["steppers"][0]

    def test_timed_run_carries_duty_and_signed_on_time(self):
        self.assertTrue(self.motor.run_dc("A", -400, 2500))
        self.assertEqual(self.stepper(), {"stepperid": 0, "speed": 400, "position": -2500})

    def test_endless_run_gets_its_direction_from_position(self):
        self.motor.run_dc("X", -300)
        self.assertEqual(self.stepper(), {"stepperid": 1, "speed": 300, "position": -1, "isforever": 1})
        self.motor.setup_motor("X", 0, 0, stepSize=1, backlash=0, direction=-1)   # wired the other way
        self.motor.run_dc("X", -300)
        self.assertEqual(self.stepper()["position"], 1)

    def test_duty_zero_stops(self):
        self.motor.run_dc(0, 0)
        self.assertEqual(self.stepper(), {"stepperid": 0, "speed": 0, "position": 0})

    def test_without_acknowledgement_it_says_so(self):
        for self.board.frames in ([], [{"qid": 1, "success": -1}]):
            self.assertFalse(self.motor.run_dc("A", 100, 10))

    def test_never_commands_another_board(self):
        for pindef in ("UC2_canopen_master", ""):      # a stage controller; no answer
            board = _Board(pindef)
            with self.assertRaises(RuntimeError):
                Motor(parent=board).run_dc("A", 500, 1000)
            self.assertEqual(board.sent, [])

    def test_rejects_wrong_values(self):
        for args in (("A", 1024, 10), ("Y", 100, 10)):
            with self.assertRaises(ValueError):
                self.motor.run_dc(*args)

    def test_get_dc(self):
        self.board.frames = [{"steppers": [{"stepperid": 0, "position": 1, "isDone": 1}], "qid": 1},   # a push
                             {"motor": {"steppers": [{"stepperid": 0, "position": 900, "isDone": 0},
                                                     {"stepperid": 1, "position": 5, "isDone": 1}]}, "qid": 1}]
        self.assertEqual(self.motor.get_dc("A"), {"on_time_ms": 900, "isDone": False})
        self.board.frames = []
        self.assertIsNone(self.motor.get_dc("A"))


def _port(device, serial_number):
    return SimpleNamespace(device=device, serial_number=serial_number, hwid="", description="", manufacturer="")


class PickBoardTest(unittest.TestCase):
    """Two boards are connected: the stage controller and the pump."""

    def open(self, port, device_id, available):
        tried = []

        def connect(link, p, **kwargs):
            tried.append(p.device)
            link.serialdevice = mock.Mock()
            return True
        with mock.patch.object(mserial.list_ports, "comports", lambda **kw: available), \
                mock.patch.object(mserial.Serial, "tryToConnect", connect), \
                mock.patch.object(mserial.Serial, "_freeSerialBuffer"), \
                mock.patch.object(mserial.Serial, "_process_commands"):
            link = mserial.Serial(port, device_id=device_id)
        return tried, link.is_connected

    def test_device_id_wins_over_a_port_name_that_moved(self):
        both = [_port("/dev/ttyACM0", "STAGE"), _port("/dev/ttyACM1", "PUMP")]
        self.assertEqual(self.open("/dev/ttyACM0", "PUMP", both), (["/dev/ttyACM1"], True))
        self.assertEqual(self.open("auto", "PUMP", both), (["/dev/ttyACM1"], True))

    def test_a_missing_pinned_board_is_not_replaced(self):
        self.assertEqual(self.open("/dev/ttyACM0", "PUMP", [_port("/dev/ttyACM0", "STAGE")]), ([], False))

    def test_by_id_link_names_its_tty(self):
        link = mserial.Serial.__new__(mserial.Serial)
        with tempfile.TemporaryDirectory(dir="/dev/shm" if os.path.isdir("/dev/shm") else None) as folder:
            by_id = os.path.join(folder, "usb-Espressif-if00")
            os.symlink("/dev/ttyACM1", by_id)
            if not by_id.startswith("/dev/"):
                self.skipTest("needs a writable folder under /dev")
            with mock.patch.object(mserial.list_ports, "comports",
                                   lambda **kw: [_port("/dev/ttyACM0", "a"), _port("/dev/ttyACM1", "b")]):
                self.assertEqual(link.get_port_info(by_id).device, "/dev/ttyACM1")

    def test_firmware_without_readable_replies_is_named(self):
        link = mserial.Serial.__new__(mserial.Serial)
        link.DEBUG, link._logger = False, mock.Mock()
        ser = mock.Mock(port="/dev/ttyACM0")
        with mock.patch.object(link, "_write"), mock.patch.object(
                link, "_read", side_effect=[b"HTTP server + UC2 serial ready\r\n",
                                            b'{"task":"/state_get","qid":0,"return":1}\n']):
            self.assertFalse(link.checkFirmware(ser))
        self.assertIn("update it", link._logger.error.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
