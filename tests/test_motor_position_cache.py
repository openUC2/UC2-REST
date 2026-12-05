"""currentPosition and the position callbacks (no hardware).

The callbacks get the whole position array on every push. Motors the board had not
reported since the client started were 0 there (0 plus the moves sent), so the first push
of another motor showed them at 0: on a FRAME with the board at X 63909 the display jumped
to 0 - offset. A set_position or a re-read after a wrong push did not reach the callbacks.

Run: python -m unittest tests.test_motor_position_cache  (from the repo root)
"""
import unittest
from unittest import mock

import numpy as np

from uc2rest.motor import Motor

BOARD = {0: -26, 1: 63909, 2: 42025, 3: 5000}      # firmware steps by stepperid


class _Parent:
    """UC2Client stand-in: answers /motor_get from ``board``, records the rest."""

    def __init__(self):
        self.serial = mock.Mock(is_connected=False, use_qid_done=True, DEBUG=False)
        self.logger = mock.Mock()
        self.board = dict(BOARD)
        self.sent = []

    def post_json(self, path, payload, accept=None, **kwargs):
        self.sent.append(payload)
        if path == "/motor_get":
            return [{"motor": {"steppers": [{"stepperid": i, "position": p}
                                            for i, p in self.board.items()]}}]
        return {}


def push(stepperid, position):
    return {"steppers": [{"stepperid": stepperid, "position": position, "isDone": 1}], "qid": 3}


class PositionCacheTest(unittest.TestCase):
    def setUp(self):
        self.parent = _Parent()
        self.motor = Motor(parent=self.parent)
        for ax in "AXYZ":
            self.motor.setup_motor(ax, minPos=-1e9, maxPos=1e9, stepSize=1, backlash=0)
        self.seen = []
        self.motor.register_callback("stage", self.seen.append)

    def test_a_read_starts_the_cache(self):
        self.assertFalse(self.motor.positionKnown[:4].any())
        self.motor.get_position()
        self.motor._callback_motor_status(push(3, 5100))          # Z moved
        last = self.seen[-1]
        self.assertEqual(list(last[:4]), [-26, 63909, 42025, 5100])    # X was 0 here
        self.assertTrue(self.motor.positionKnown[:4].all())

    def test_a_read_does_not_overwrite_a_newer_push(self):
        self.motor._callback_motor_status(push(1, 70000))         # pushed after the read was answered
        self.motor.get_position()
        self.assertEqual(self.motor.currentPosition[1], 70000)
        self.assertEqual(self.motor.currentPosition[2], 42025)    # unknown before: taken

    def test_unknown_motors_are_marked_for_the_callbacks(self):
        self.motor._callback_motor_status(push(3, 5100))
        self.assertEqual(list(self.motor.positionKnown[:4]), [False, False, False, True])

    def test_absolute_move_to_zero_is_sent_while_the_position_is_unknown(self):
        self.motor.move_axes({"X": 0}, speed=1000, is_absolute=True)
        moves = [p for p in self.parent.sent if "motor" in p]
        self.assertEqual(moves[-1]["motor"]["steppers"][0]["position"], 0)   # was skipped: cache 0

    def test_set_position_reaches_the_cache_and_the_callbacks(self):
        self.motor.get_position()
        self.motor.set_position(axis=1, position=0)
        self.assertEqual(self.seen[-1][1], 0)
        self.motor._callback_motor_status(push(2, 42000))         # Y moved: X stays 0
        self.assertEqual(self.seen[-1][1], 0)

    def test_a_corrected_push_reaches_the_callbacks(self):
        self.motor.get_position()
        expected = self.motor.currentPosition.copy()
        expected[1] = 64000
        self.motor._callback_motor_status(push(1, -26))           # A's value under X
        self.parent.board[1] = 64000
        n = len(self.seen)
        self.motor._verify_reported_positions([1], expected)
        self.assertEqual(len(self.seen), n + 1)                   # the callbacks hear the correction
        self.assertEqual(self.seen[-1][1], 64000)

    def test_callbacks_get_a_copy(self):
        self.motor._callback_motor_status(push(3, 5100))
        self.motor.currentPosition[3] = 1
        self.assertEqual(self.seen[-1][3], 5100)

    def test_firmware_read_uses_the_step_size_of_the_stepperid(self):
        self.motor.setMotorAxisOrder([1, 0, 2, 3])                # A on id 1, X on id 0
        self.motor.setup_motor(0, minPos=-1e9, maxPos=1e9, stepSize=0.5, backlash=0)
        fw = self.motor._read_firmware_positions()
        self.assertEqual(fw[0], -13)                              # id 0 has 0.5 µm steps
        self.assertEqual(fw[1], 63909)
        self.assertTrue(np.isfinite(list(fw.values())).all())


if __name__ == "__main__":
    unittest.main()
