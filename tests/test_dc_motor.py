"""DC motors of the XIAO microscopy board. No hardware.

Run: python -m unittest tests.test_dc_motor  (from the repo root)
"""
import unittest

from uc2rest import Refused, UC2Client
from uc2rest.simulated import SimulatedBoard, _Refusal


class DCMotorTest(unittest.TestCase):
    def client(self, name="xiao_microscopy_board_s3"):
        self.board = SimulatedBoard(role="standalone", axes=(0, 1))
        self.board.answers["/state_get"] = {"uc2": 3, "role": "standalone", "board": name}
        self.board.answers["/motor_act"] = {}
        client = UC2Client(self.board)
        self.addCleanup(client.close)
        return client

    def setUp(self):
        self.motor = self.client().motor

    def stepper(self):
        return self.board.requests[-1]["motor"]["steppers"][0]

    def test_timed_run_carries_duty_and_signed_on_time(self):
        self.motor.run_dc("A", -400, 2500)
        self.assertEqual(self.stepper(), {"stepperid": 0, "speed": 400, "position": -2500})

    def test_endless_run_gets_its_direction_from_position(self):
        self.motor.run_dc("X", -300)
        self.assertEqual(self.stepper(), {"stepperid": 1, "speed": 300, "position": -1, "isforever": 1})
        self.motor.setup_motor("X", 1, direction=-1)        # wired the other way
        self.motor.run_dc("X", -300)
        self.assertEqual(self.stepper()["position"], 1)

    def test_duty_zero_stops(self):
        self.motor.run_dc(0, 0)
        self.assertEqual(self.stepper(), {"stepperid": 0, "speed": 0, "position": 0})

    def test_refused(self):
        def no(request):
            raise _Refusal("bad_request", "no such motor")
        self.board.answers["/motor_act"] = no
        with self.assertRaises(Refused):
            self.motor.run_dc("A", 100, 10)

    def test_never_commands_another_board(self):
        motor = self.client("UC2_canopen_master").motor     # a stage controller
        before = len(self.board.requests)
        with self.assertRaises(RuntimeError):
            motor.run_dc("A", 500, 1000)
        self.assertEqual(len(self.board.requests), before)

    def test_rejects_wrong_values(self):
        for args in (("A", 1024, 10), ("Y", 100, 10)):
            with self.assertRaises(ValueError):
                self.motor.run_dc(*args)

    def test_get_dc(self):
        self.board.answers["/motor_get"] = {"scan": 0, "steppers": [
            {"stepperid": 0, "position": 900, "moving": 1}, {"stepperid": 1, "position": 5, "moving": 0}]}
        self.assertEqual(self.motor.get_dc("A"), {"on_time_ms": 900, "isDone": False})
        self.assertEqual(self.motor.get_dc("X"), {"on_time_ms": 5, "isDone": True})
        self.assertIsNone(self.motor.get_dc("Y"))


if __name__ == "__main__":
    unittest.main()
