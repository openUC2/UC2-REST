"""Stage scans and sweeps, against a simulated board. No hardware.

Run: python -m unittest tests.test_scan  (from the repo root)
"""
import queue
import time
import unittest
from unittest import mock

from uc2rest import Refused, UC2Client
from uc2rest.simulated import SimulatedBoard


class Scan(unittest.TestCase):
    def setUp(self):
        self.board = SimulatedBoard()
        self.client = UC2Client(self.board)
        self.addCleanup(self.client.close)
        self.motor = self.client.motor
        self.places = []                # where the axes X, Y and Z were at every picture, in steps
        send = self.board._send

        def note(line):
            if line.get("event") == "cam":
                self.places.append(tuple(self.board.axes[axis].now() for axis in (1, 2, 3)))
            send(line)
        self.board._send = note

    def scan(self, **kwargs):
        return self.motor.scan(**{"tsettle": 0, "tExposure": 1, "speed": 100000, **kwargs})

    def sent(self):
        return self.board.requests[-1]["stagescan"]

    def test_grid(self):
        pictures = queue.Queue()
        self.client.camera_trigger.register_callback("camera", pictures.put)
        move = self.scan(xstart=100, xstep=50, nx=3, ystart=200, ystep=10, ny=2, wait=True)
        self.assertEqual((move.end, move.result["frames"]), ("reached", 6))
        self.assertEqual(self.places, [(100, 200, 0), (150, 200, 0), (200, 200, 0),
                                       (200, 210, 0), (150, 210, 0), (100, 210, 0)])
        self.assertEqual(move.positions, {1: 100, 2: 210})
        seen = [pictures.get(timeout=1) for _ in range(6)]
        self.assertEqual([(p["frame"], p["frame_id"]) for p in seen], [(i, i + 1) for i in range(6)])
        self.assertEqual(self.client.camera_trigger.get_trigger_count(), 6)

    def test_start_at_zero_is_zero(self):
        self.motor.move({"X": 500, "Y": 500})
        self.scan(xstart=0, xstep=10, nx=2, wait=True)      # Y is not part of it and stays
        self.assertEqual(self.places, [(0, 500, 0), (10, 500, 0)])

    def test_z_stack_from_where_it_stands(self):
        self.motor.move({"Z": 40})
        self.scan(zstep=5, nz=3, wait=True)
        self.assertEqual(self.places, [(0, 0, 40), (0, 0, 45), (0, 0, 50)])

    def test_direction_and_units(self):
        """An axis that is turned round scans the way the stage does, not the motor."""
        self.motor.setup_motor("X", 0.5, direction=-1)
        self.motor.setup_motor("Y", 0.25)
        self.scan(xstart=100, xstep=50, nx=2, ystart=10, wait=True)
        self.assertEqual(self.places, [(-200, 40, 0), (-300, 40, 0)])
        self.places.clear()
        move = self.scan(coordinates=[{"x": 10, "y": 20}, {"x": 20, "y": 30}], wait=True)
        self.assertEqual(self.places, [(-20, 80, 0), (-40, 120, 0)])
        self.assertEqual(move.positions, {1: 20, 2: 30})

    def test_one_picture_with_each_light(self):
        move = self.scan(xstart=0, xstep=10, nx=2, illumination=(0, 100, 200), led=30, wait=True)
        self.assertEqual(move.result["frames"], 6)
        self.assertEqual((self.board.requests[-1]["stagescan"]["illumination"], self.sent()["led"]), ([0, 100, 200, 0, 0], 30))

    def test_waits_for_a_host_that_triggers_the_camera(self):
        """It is late now and then: the stage stands until then, and exposes for the whole time after."""
        late, triggered = {1: 0.2}, []

        def trigger(info):
            time.sleep(late.get(info["frame"], 0))
            triggered.append((self.board.axes[1].now(), time.monotonic()))
            self.motor.scan_triggered(info["frame"])
        self.client.camera_trigger.register_callback("camera", trigger)
        move = self.scan(xstart=0, xstep=100, nx=3, tExposure=50, host_trigger=True, wait=True)
        self.assertEqual((move.end, move.result["frames"]), ("reached", 3))
        self.assertEqual([x for x, _ in triggered], [0, 100, 200])
        self.assertGreater(min(b - a for (_, a), (_, b) in zip(triggered, triggered[1:])), 0.05)

    @mock.patch("uc2rest.simulated.HOST_S", 0.05)
    def test_ends_when_the_host_does_not_trigger(self):
        move = self.scan(xstart=0, xstep=100, nx=3, host_trigger=True, wait=True)
        self.assertEqual((move.end, move.result["frames"], move.result["message"]),
                         ("error", 1, "the host did not trigger the camera for frame 0"))

    def test_ends_at_a_light_that_does_not_switch(self):
        def laser(request):
            asked.append((request["LASERid"], request["LASERval"]))
            return {"ok": 0, "error": "unreachable", "message": "node 30 does not answer"} if len(asked) == 6 else {}
        asked = []
        self.board.answers["/laser_act"] = laser
        move = self.scan(xstart=0, xstep=100, nx=3, illumination=(0, 5, 0, 7), wait=True)
        self.assertEqual((move.end, move.result["frames"], move.result["message"]), ("error", 3, "node 30 does not answer"))
        self.assertEqual(asked, [(1, 5), (1, 0), (3, 7), (3, 0), (1, 5), (1, 0)])

    @mock.patch("uc2rest.motor.LOOK_S", 2)
    def test_goes_on_while_the_board_or_the_computer_is_slow(self):
        def slow(request):
            time.sleep(1.2)
            return {"scan": 1, "steppers": []}
        self.board.answers["/motor_get"] = slow
        move = self.scan(xstart=0, xstep=100, nx=2, tExposure=2000)
        self.assertEqual(move.wait(), "reached")
        self.assertIn("/motor_get", [request["task"] for request in self.board.requests[-2:]])

    def test_busy(self):
        first = self.scan(xstart=0, xstep=100, nx=5, tExposure=20)
        for other in (lambda: self.scan(xstart=5000, nx=1), lambda: self.motor.move({"X": 7}),
                      lambda: self.motor.home("Y", speed=100, direction=-1)):
            with self.assertRaises(Refused) as caught:
                other()
            self.assertEqual(caught.exception.error, "busy")
        self.assertEqual((first.wait(), first.result["frames"], first.positions["X"]), ("reached", 5, 400))
        self.motor.move({"X": 7})

    def test_stop(self):
        for stop in (self.motor.stop_scan, self.motor.stop, lambda: self.motor.stop("X")):
            move = self.scan(xstart=0, xstep=1000, nx=50, speed=10000)
            time.sleep(0.15)
            stop()
            self.assertEqual(move.wait(1), "stopped")
            self.assertTrue(0 < move.result["frames"] < 5)
            self.assertFalse(self.motor.state()["X"].moving)
        self.motor.stop_scan()                              # none runs: nothing happens

    def test_pause(self):
        move = self.scan(xstart=0, xstep=10, nx=3, tExposure=50)
        self.motor.pause_scan()
        time.sleep(0.2)
        self.assertEqual((self.places, move.end), ([(0, 0, 0)], None))      # the picture it had begun
        self.motor.pause_scan(False)
        self.assertEqual((move.wait(2), move.result["frames"]), ("reached", 3))
        move = self.scan(xstart=0, xstep=10, nx=3, tExposure=50)
        self.motor.pause_scan()
        self.motor.stop_scan()
        self.assertEqual(move.wait(1), "stopped")

    def test_ends_at_the_first_move_that_does_not_arrive(self):
        self.motor.set_hard_limits("X", True)
        self.board.axes[1].switches = [-10, 250]
        move = self.scan(xstart=0, xstep=100, nx=5, wait=True)
        self.assertEqual((move.end, move.result["frames"], move.positions["X"]), ("limit", 3, 250))

    def test_stops_what_moved_before_when_it_cannot_go_on(self):
        self.motor.set_hard_limits("Y", True)
        self.motor.move({"Y": -20000}, speed=10**9)         # into the end switch
        jog = self.motor.jog({"X": 1000})
        self.assertEqual(self.scan(xstart=0, xstep=10, nx=2, ystart=-30000).wait(), "limit")
        self.assertEqual(jog.wait(1), "stopped")
        self.assertFalse(self.motor.state()["X"].moving)

    def test_sweep(self):
        frames = queue.Queue()
        self.motor.setup_motor("X", 0.5, direction=-1)
        move = self.motor.sweep("X", 100, speed=2000, period_us=20000, laser=4, delay_us=1200, width_us=20,
                                on_frames=lambda numbers, positions: frames.put((numbers, positions)))
        sweep = self.board.requests[-1]["strobesweep"]
        self.assertEqual({k: sweep[k] for k in ("axis", "target", "laser", "delayUs", "widthUs")},
                         {"axis": 1, "target": -200, "laser": 4, "delayUs": 1200, "widthUs": 20})
        self.assertEqual(move.wait(), "reached")
        numbers, positions = frames.get(timeout=1)
        self.assertEqual((numbers, positions), ([1, 2, 3, 4, 5, 6], [0, 20, 40, 60, 80, 100]))
        self.assertEqual((move.result["frames"], move.positions["X"]), (6, 100))

    def test_has_sweep(self):
        self.assertTrue(self.motor.has_sweep())     # the simulated board can, and says so
        for value in (0, 1):
            self.board.answers["/modules_get"] = {"modules": {"motor": 1, "strobesweep": value}}
            self.assertEqual(self.motor.has_sweep(), bool(value))


if __name__ == "__main__":
    unittest.main()
