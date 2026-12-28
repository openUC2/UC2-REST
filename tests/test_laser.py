"""Lasers: parameters, PWM, strobe, and the gamepad. No hardware.

Run: python -m unittest tests.test_laser  (from the repo root)
"""
import queue
import unittest

from uc2rest import Refused, UC2Client
from uc2rest.simulated import SimulatedBoard, _Refusal


class LaserTest(unittest.TestCase):
    def setUp(self):
        self.board = SimulatedBoard()
        self.board.answers["/laser_get"] = {"laser": {"lasers": [
            {"LASERid": 1, "LASERval": 300, "LASERmax": 1024, "LASERRes": 10, "LASERFreq": 5000},
            {"LASERid": 2, "node": 30, "error": "SDO read failed"}]}}
        self.client = UC2Client(self.board)
        self.addCleanup(self.client.close)
        self.laser = self.client.laser

    def sent(self):
        self.client.serial.ping()
        request = [r for r in self.board.requests if r["task"] == "/laser_act"][-1]
        return {key: value for key, value in request.items() if key not in ("task", "qid")}

    def test_parameters(self):
        self.assertEqual(self.laser.get_laser_max(1), 1024)
        self.assertEqual(self.laser.get_laser(1)["LASERRes"], 10)
        self.assertIsNone(self.laser.get_laser_max(2))      # its board did not answer
        self.assertIsNone(self.laser.get_laser(3))
        self.assertEqual(sorted(self.laser.get_laser()), [1, 2])

    def test_set(self):
        self.laser.set_laser("G", 500, despeckleAmplitude=0.1)
        self.assertEqual(self.sent(), {"LASERid": 2, "LASERval": 500, "LASERdespeckle": 50, "LASERdespecklePeriod": 10})
        self.laser.set_laser_pwm(1, resolution=12)
        self.assertEqual(self.sent(), {"LASERid": 1, "LASERval": 0, "LASERRes": 12})

    def test_board_that_does_not_answer(self):
        def unreachable(request):
            raise _Refusal("unreachable", "node 20 does not answer")
        self.board.answers["/laser_act"] = unreachable
        with self.assertRaisesRegex(Refused, "node 20"):
            self.laser.set_laser(1, 100, is_blocking=True)
        with self.assertLogs("uc2rest", "WARNING"):         # not waited for: the log has it
            self.laser.set_laser(1, 100)
            self.client.serial.ping()

    def test_strobe(self):
        self.board.answers["/laser_act"] = {"strobe": {"supported": 1, "enabled": 1}}
        self.assertEqual(self.laser.set_strobe(4, delay_us=1200)["strobe"]["enabled"], 1)
        self.assertEqual(self.sent(), {"LASERid": 4, "strobe": {"enable": 1, "delayUs": 1200, "widthUs": 20}})

    def test_gamepad(self):
        one, two = queue.Queue(), queue.Queue()
        self.laser.register_callback(1, one.put)
        self.laser.register_callback(2, two.put)
        self.board.event("laser", LASERid=1, LASERval=512)
        self.board.event("laser", LASERid=3, LASERval=7)
        self.assertEqual(one.get(timeout=1), 512)
        self.assertTrue(two.empty())                        # the others hear nothing of it


if __name__ == "__main__":
    unittest.main()
