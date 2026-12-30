"""Moves, stops, end switches and homing, against a simulated board. No hardware.

Run: python -m unittest tests.test_motor  (from the repo root)
"""
import json
import queue
import random
import threading
import time
import unittest
from unittest import mock

from uc2rest import NoAnswer, Refused, UC2Client, motor
from uc2rest.simulated import SimulatedBoard


class NoEnds(SimulatedBoard):
    """Its ends get lost on the way."""

    def _send(self, line):
        if "end" not in line:
            super()._send(line)


class Case(unittest.TestCase):
    board_class = SimulatedBoard

    def setUp(self):
        self.board = self.board_class()
        self.client = UC2Client(self.board)
        self.addCleanup(self.client.close)
        self.motor = self.client.motor

    def sent(self, key="motor"):
        """The steppers of the last request to the motors."""
        return next(request[key]["steppers"] for request in reversed(self.board.requests) if key in request)


class Moves(Case):
    def test_there_and_back(self):
        move = self.motor.move({"X": 1000, 2: -300}, speed=20000)
        self.assertEqual((move.end, dict(move.positions)), ("reached", {1: 1000, 2: -300}))
        self.assertEqual((move.positions["X"], move.positions["Y"], move.positions[2]), (1000, -300, -300))
        self.assertEqual(self.motor.position["X"], 1000)
        self.assertEqual(self.motor.move({"X": 0}, speed=20000).positions["X"], 0)
        self.assertEqual(self.motor.position["Y"], -300)

    def test_length_zero(self):
        self.assertEqual(self.motor.move({"X": 0}).end, "reached")

    def test_what_is_sent(self):
        self.motor.move({"X": 100, "Y": 200}, speed={"X": 20000, "Y": 30000}, acceleration=500000)
        self.assertEqual(self.sent(), [
            {"stepperid": 1, "position": 100, "speed": 20000, "acceleration": 500000},
            {"stepperid": 2, "position": 200, "speed": 30000, "acceleration": 500000}])
        for speed in (0, -5):
            with self.assertRaises(ValueError):
                self.motor.move({"X": 100}, speed=speed)

    def test_units_and_direction(self):
        self.motor.setup_motor("X", 0.3125)
        self.motor.setup_motor("Y", 0.3125, direction=-1)
        self.motor.setup_motor("Z", -0.5)
        move = self.motor.move({"X": 100, "Y": 100, "Z": 100})
        self.assertEqual([s["position"] for s in self.sent()], [320, -320, -200])
        self.assertEqual(dict(move.positions), {1: 100, 2: 100, 3: 100})
        self.assertEqual(self.motor.state("Y")["Y"].position, 100)

    def test_position_during_a_move_is_no_guess(self):
        self.motor.move({"X": 500})
        move = self.motor.move({"X": 20000}, speed=20000, wait=False)
        self.assertEqual(self.motor.position["X"], 500)             # what the board said last, not the target
        self.assertTrue(self.motor.moving["X"])
        self.assertFalse(self.motor.moving["Y"])
        time.sleep(0.1)
        state = self.motor.state()
        self.assertTrue(500 < state["X"].position < 20000 and state["X"].moving)
        self.assertEqual(self.motor.position["X"], state["X"].position)
        self.assertEqual(move.wait(), "reached")
        self.assertEqual((self.motor.position["X"], self.motor.moving["X"]), (20000, False))

    def test_relative(self):
        self.motor.move({"X": 1000})
        self.motor.move({"X": -200}, absolute=False)
        self.assertEqual(self.motor.position["X"], 800)
        first = self.motor.move({"X": 5000}, speed=20000, wait=False)
        second = self.motor.move({"X": 100}, speed=20000, absolute=False, wait=False)       # on top of the target
        self.assertEqual((first.wait(), second.wait()), ("replaced", "reached"))
        self.assertEqual(self.motor.position["X"], 5100)
        self.board.drive(1, 70)                                     # the gamepad, and nobody told us yet
        self.motor.move({"X": 30}, absolute=False)
        self.assertEqual(self.motor.position["X"], 100)

    def test_relative_during_a_jog(self):
        self.motor.jog({"X": 1000})
        time.sleep(0.1)
        self.motor.move({"X": 100}, absolute=False)
        self.assertTrue(190 < self.motor.position["X"] < 300, self.motor.position["X"])

    def test_relative_without_a_position(self):
        self.board.nodes[11] = 0
        self.motor.forget()
        with self.assertRaisesRegex(NoAnswer, "have not reported"):
            self.motor.move({"X": 100}, absolute=False)

    def test_a_stop_nobody_confirms(self):
        self.motor.jog({"X": 1000, "Y": 1000})
        self.board.nodes[11] = 0
        with self.assertRaisesRegex(Refused, "axis 1 did not confirm"):
            self.motor.stop()
        self.assertIsNone(self.board.axes[2].motion)        # the others stand all the same

    def test_replaced(self):
        first = self.motor.move({"X": 100000, "Y": 500}, speed=20000, wait=False)
        second = self.motor.move({"X": 100}, wait=False)
        self.assertEqual((first.wait(), second.wait()), ("replaced", "reached"))
        self.assertEqual([s["end"] for s in first.result["steppers"]], ["replaced", "reached"])

    def test_wait_with_a_timeout(self):
        move = self.motor.move({"X": 4000}, speed=10000, wait=False)
        with self.assertRaisesRegex(TimeoutError, "still move"):
            move.wait(0.1)
        self.assertIsNone(move.end)
        self.assertEqual(move.wait(1), "reached")
        with self.assertRaises(TimeoutError):
            self.motor.move({"X": 0}, speed=1000, timeout=0.05)

    def test_waiting_in_short_steps_leaves_the_board_alone(self):
        move = self.motor.move({"X": 4000}, speed=10000, wait=False)
        asked = len(self.board.requests)
        while move.end is None:
            try:
                move.wait(0.01)
            except TimeoutError:
                pass
        self.assertEqual((move.end, len(self.board.requests)), ("reached", asked))

    def test_on_end(self):
        ends = queue.Queue()

        def back(move):
            ends.put(move.end)
            self.motor.move({"X": 0}, on_end=lambda move: ends.put(move.positions["X"]))
        self.motor.move({"X": 100}, wait=False, on_end=back)
        self.assertEqual((ends.get(timeout=1), ends.get(timeout=1)), ("reached", 0))

    def test_refused(self):
        self.board.estop = True
        with self.assertRaises(Refused) as caught:
            self.motor.move({"X": 100})
        self.assertEqual(caught.exception.error, "estop")
        self.assertFalse(self.motor.moving["X"])
        self.board.estop = False
        with self.assertRaisesRegex(Refused, "no axis 7"):
            self.motor.move({"E": 100})
        with self.assertRaisesRegex(ValueError, "'Q'"):
            self.motor.move({"Q": 100})
        with self.assertRaises(ValueError):
            self.motor.move({12: 100})

    def test_gamepad(self):
        seen = queue.Queue()
        self.motor.register_callback("stage", seen.put)
        self.board.drive(1, 4711)
        self.assertEqual(seen.get(timeout=1)["X"], 4711)
        self.motor.state()
        time.sleep(0.05)
        self.assertTrue(seen.empty())                               # nothing new
        move = self.motor.move({"X": 100000}, wait=False)
        self.board.drive(1, 5000, bridge=True)
        self.assertEqual(move.wait(), "replaced")
        self.board.drive(1, 6000, speed=10000)                      # 0.1 s
        state = self.motor.state()["X"]
        self.assertTrue(state.moving and 5000 <= state.position < 6000 and self.motor.moving["X"])
        self.assertEqual(self.motor.stop("X")["X"], self.motor.position["X"])
        self.assertFalse(self.motor.moving["X"])

    def test_the_board_tells_the_way(self):
        """20 times a second, whoever moves the axis, and nobody asks"""
        def drive():
            self.board.drive(1, 0, speed=10000)
            time.sleep(0.4)
        for name, go in (("the host", lambda: self.motor.move({"X": 3000}, speed=10000)), ("the gamepad", drive)):
            with self.subTest(name):
                way = []
                self.motor.register_callback("way", lambda at: way.append((at["X"], self.motor.moving["X"])))
                asked = len(self.board.requests)
                go()
                time.sleep(0.1)
                self.assertLessEqual(len(self.board.requests) - asked, 1)
                places = [place for place, _ in way]
                self.assertIn(len([p for p in places if 0 < p < 3000]), range(4, 8))        # 0.3 s
                self.assertEqual(places, sorted(places, reverse=name == "the gamepad"))
                self.assertEqual((places[-1], self.motor.moving["X"]), (3000 if name == "the host" else 0, False))

    def test_the_gamepad_waits_for_the_host(self):
        move = self.motor.move({"X": 2000}, wait=False)
        self.board.drive(1, 5000)
        self.board.drive(2, 5000)                                   # an axis that the host does not move
        self.assertEqual((move.wait(), self.motor.state()["Y"].position), ("reached", 5000))
        self.motor.lock_joystick()
        self.board.drive(2, 6000)
        self.assertEqual(self.motor.state()["Y"].position, 5000)
        self.motor.lock_joystick(False)
        self.board.drive(2, 6000)
        self.assertEqual(self.motor.state()["Y"].position, 6000)

    def test_names(self):
        self.motor.set_axis_ids({"T": 0, "Foc": "3"})
        self.motor.move({"T": 5, "foc": 6})
        self.assertEqual((self.motor.position["A"], self.motor.position["Z"]), (5, 6))
        self.assertIsNone(self.motor.position["B"])
        self.assertIsNone(self.motor.position.get("B"))
        self.assertEqual(self.motor.position.get("B", 0), 0)
        self.assertTrue("a" in self.motor.position and "B" not in self.motor.position)


class Stops(Case):
    def test_at_rest(self):
        self.motor.move({"X": 100})
        self.assertEqual(self.motor.stop()["X"], 100)
        self.assertEqual(dict(self.motor.stop("X")), {1: 100})

    def test_stops_what_it_should(self):
        x = self.motor.move({"X": 100000}, wait=False)
        y = self.motor.move({"Y": 2000}, wait=False)
        time.sleep(0.05)
        stands = self.motor.stop("X")["X"]
        self.assertTrue(500 < stands < 5000, stands)
        self.assertEqual((x.wait(), x.positions["X"], y.wait()), ("stopped", stands, "reached"))

    def test_jog(self):
        self.motor.setup_motor("Y", 0.5, direction=-1)
        jog = self.motor.jog({"X": -2000, "Y": 2000})
        self.assertEqual([(s["speed"], s["isforever"]) for s in self.sent()], [(-2000, 1), (-2000, 1)])
        time.sleep(0.1)
        self.assertIsNone(jog.end)
        self.motor.stop(["X", "Y"])
        self.assertEqual(jog.wait(), "stopped")
        self.assertTrue(jog.positions["X"] < -100 and jog.positions["Y"] > 50, jog.positions)

    def test_a_move_from_before_the_stop_does_not_start_after_it(self):
        waiting = threading.Event()

        def motor_get(request):         # the relative move asks where the axis is: now somebody stops
            if threading.current_thread() is mover:
                waiting.set()
                time.sleep(0.2)
            return {"scan": 0, "steppers": [self.board._state(axis) for axis in self.board.axes]}
        moves = []
        mover = threading.Thread(target=lambda: moves.append(self.motor.move({"X": 1000}, absolute=False)))
        self.board.answers["/motor_get"] = motor_get
        mover.start()
        waiting.wait(1)
        self.motor.stop("X")
        mover.join(2)
        self.assertEqual(moves[0].end, "stopped")
        self.assertEqual(self.motor.position["X"], 0)
        self.assertNotIn("position", self.sent()[0])                # the Stop is the last thing that was sent
        self.motor.move({"X": 1000})                                # a later one is another matter

    def test_a_program_that_stops_by_itself(self):
        stopped = []
        for start in (lambda **unless: self.motor.move({"X": 1000}, **unless),
                      lambda **unless: self.motor.jog({"X": 1000}, **unless),
                      lambda **unless: self.motor.home("X", 1000, -1, wait=False, **unless),
                      lambda **unless: self.motor.scan(xstart=0, xstep=10, nx=3, **unless),
                      lambda **unless: self.motor.sweep("X", 1000, 1000, **unless)):
            sent = len(self.board.requests)
            self.assertEqual(start(unless=lambda: True).end, "stopped")
            self.assertEqual(len(self.board.requests), sent)
            stopped.append(start(unless=lambda: False))
            self.motor.stop()
        self.assertTrue(all(move.wait(1) in ("reached", "stopped") for move in stopped))

    def test_race(self):
        """200 times a Stop from another thread, 0 to 5 ms after a move."""
        late, asked, start = 0, threading.Event(), self.motor._start
        self.motor._start = lambda *args, **kwargs: (asked.set(), start(*args, **kwargs))[1]
        for i in range(200):
            asked.clear()
            stopper = threading.Thread(target=lambda: (asked.wait(), time.sleep(random.uniform(0, 0.005)), self.motor.stop()))
            stopper.start()
            move = self.motor.move({"X": 100000 * (-1) ** i}, wait=False)
            stopper.join()
            try:
                self.assertEqual(move.wait(0.2), "stopped")
            except TimeoutError:                # between asked.set() and start() this thread had to wait
                late += 1
                self.motor.stop()
            self.assertFalse(self.motor.state()["X"].moving, i)
        self.assertLess(late, 20)


class EndSwitches(Case):
    def setUp(self):
        super().setUp()
        self.motor.set_hard_limits("X", True, polarity=1)
        self.board.axes[1].switches = [-500, 1000]

    def test_what_is_sent(self):
        self.assertEqual(self.sent("hardlimits"), [{"stepperid": 1, "enabled": 1, "polarity": 1}])
        self.motor.set_hard_limits("X", True)
        self.assertEqual(self.sent("hardlimits"), [{"stepperid": 1, "enabled": 1}])

    def test_into_the_switch(self):
        move = self.motor.move({"X": 2000})
        self.assertEqual((move.end, move.positions["X"]), ("limit", 1000))
        self.assertEqual(self.motor.state()["X"].limit, 1)
        with self.assertRaises(Refused) as caught:
            self.motor.move({"X": 1100})
        self.assertEqual(caught.exception.error, "limit")
        self.assertEqual(self.motor.move({"X": 900}).end, "reached")
        self.assertEqual(self.motor.state()["X"].limit, 0)

    def test_side_of_an_axis_turned_round(self):
        self.motor.setup_motor("X", 1, direction=-1)
        self.motor.move({"X": -2000})
        self.assertEqual(self.motor.state()["X"].limit, -1)
        self.motor.clear_hard_limit("X")
        self.assertEqual(self.motor.state()["X"].limit, 0)


class Homing(Case):
    def test_home(self):
        self.motor.move({"X": 700})
        move = self.motor.home("X", speed=100000, direction=-1, polarity=1)
        self.assertEqual((move.end, move.positions["X"]), ("reached", 0))
        self.assertTrue(self.motor.homed["X"] and self.motor.state()["X"].homed)
        self.assertFalse(self.motor.homed["Y"])
        self.assertEqual(self.sent("home"), [{"stepperid": 1, "speed": 100000, "direction": -1, "timeout": 20000,
                                              "endoffset": 0, "hardhome": 0, "endstoppolarity": 1}])

    def test_two_axes(self):
        self.board.axes[2].switches = [-100, 5000]
        move = self.motor.home(["X", "Y"], speed={"X": 100000, "Y": 20000}, direction={"X": -1, "Y": 1}, wait=False)
        self.assertTrue(self.motor.moving["X"] and self.motor.moving["Y"])
        self.assertEqual(move.wait(), "reached")
        self.assertEqual((self.motor.homed["X"], self.motor.homed["Y"], self.motor.homed["Z"]), (True, True, False))

    def test_no_switch(self):
        self.board.axes[1].homed = True         # from before: a new homing makes it void
        self.assertEqual(self.motor.home("X", speed=1000, direction=-1, timeout=0.2).end, "timeout")
        self.assertFalse(self.motor.homed["X"])

    def test_stop(self):
        move = self.motor.home("X", speed=1000, direction=-1, wait=False)
        self.motor.stop()
        self.assertEqual(move.wait(), "stopped")
        self.assertFalse(self.motor.homed["X"])

    def test_offset_into_the_switch(self):
        with self.assertRaisesRegex(Refused, "endoffset"):
            self.motor.home("X", speed=1000, direction=-1, offset=-100)


class LostEnds(Case):
    """The one fallback: when an end is overdue, the positions decide."""
    board_class = NoEnds

    def wait(self, move):
        move._seconds = 0.2
        with self.assertLogs("uc2rest", "WARNING") as log:
            end = move.wait()
        self.assertIn("did not come", log.output[0])
        return end

    def test_reached(self):
        move = self.motor.move({"X": 100}, wait=False)
        self.assertEqual((self.wait(move), move.positions["X"]), ("reached", 100))
        self.assertFalse(self.motor.moving["X"])

    def test_not_there(self):
        move = self.motor.move({"X": 100000}, wait=False)
        self.motor.stop()
        self.assertEqual(self.wait(move), "error")

    def test_jog(self):
        jog = self.motor.jog({"X": 1000})
        self.motor.stop()
        self.assertEqual(self.wait(jog), "stopped")

    def test_nobody_waits_for_it(self):
        ends = queue.Queue()
        move = self.motor.move({"X": 100}, wait=False, on_end=ends.put)
        time.sleep(0.05)
        with self.assertLogs("uc2rest", "WARNING"):
            self.assertFalse(self.motor.state()["X"].moving)
        self.assertEqual((move.end, self.motor.moving["X"]), ("reached", False))
        self.assertIs(ends.get(timeout=2), move)
        self.assertEqual(self.motor.move({"X": 50}, absolute=False, wait=False)._goal, {1: 150})

    def test_a_scan_between_two_pictures_is_not_over(self):
        scan = self.motor.scan(xstep=10, nx=2, tExposure=200)
        time.sleep(0.1)
        state = self.motor.state()
        self.assertEqual((state["X"].moving, scan.end, self.motor.moving["X"]), (False, None, True))
        self.motor.stop_scan()

    def test_a_move_that_still_runs(self):
        move = self.motor.move({"X": 8000}, speed=20000, wait=False)
        move._seconds = 0.05                                        # overdue, but the board says it moves
        with mock.patch.object(motor, "LOOK_S", 0.1), self.assertLogs("uc2rest", "WARNING"):
            self.assertEqual(move.wait(), "reached")


class Settings(Case):
    def test_what_is_sent(self):
        m = self.motor
        for call, request in (
                (lambda: m.set_motor_enable(1, 0), {"isen": 1, "isenauto": 0}),
                (lambda: m.set_motor_enable(enableauto=True), {"isenauto": 1}),
                (lambda: m.set_joystick_direction("Z", True), {"joystickdir": {"steppers": [{"stepperid": 3, "inverted": 1}]}}),
                (lambda: m.lock_joystick(), {"joysticklock": 1}),
                (lambda: m.set_speed_multiplier("A", 4), {"speedmult": {"steppers": [{"stepperid": 0, "multiplier": 4}]}})):
            call()
            self.assertEqual({k: v for k, v in self.board.requests[-1].items() if k not in ("task", "qid")}, request)
        m.set_tmc_parameters("Y", msteps=16, rms_current=700)
        self.assertEqual({k: v for k, v in self.board.requests[-1].items() if k != "qid"},
                         {"task": "/tmc_act", "axis": 2, "msteps": 16, "rms_current": 700})

    def test_set_position_only_on_the_motors_own_board(self):
        with self.assertRaisesRegex(Refused, "port of the board"):
            self.motor.set_position("X", 0)
        client = UC2Client(SimulatedBoard(role="node", axes=(1,)))
        self.addCleanup(client.close)
        client.motor.setup_motor("X", 0.5)
        client.motor.set_position("X", 100)
        self.assertEqual(client.motor.position["X"], 100)
        self.assertEqual(client.serial.serialdevice.axes[1].position, 200)

    def test_objects_of_an_axis_with_encoder(self):
        self.board.answers["/can_act"] = lambda request: {"value": 7}
        self.assertEqual(self.motor.getAxisFeedback(11)["measuredSteps"], 7)
        self.assertTrue(self.motor.setAxisMode(11, "MONITOR"))
        self.assertEqual(self.board.requests[-1]["sdo"], {"node": 11, "index": 0x2042, "sub": 1, "op": "w", "type": "u8", "value": 1})
        del self.board.answers["/can_act"]
        seen = queue.Queue()
        self.motor.register_axis_event_callback(seen.put)
        self.board.event("axis", node=11, axis=1, fault=2)
        self.assertEqual(seen.get(timeout=1)["fault"], 2)
        self.assertEqual(self.motor.axis_events[-1]["fault"], 2)

    def test_board_without_motors(self):
        board = SimulatedBoard(role="standalone", axes=())
        board.answers["/motor_get"] = lambda request: board._answer({"task": "/none"})
        client = UC2Client(board)
        self.addCleanup(client.close)
        self.assertEqual(client.motor.position, {})
        with self.assertRaises(Refused):
            client.motor.state()


if __name__ == "__main__":
    unittest.main()
