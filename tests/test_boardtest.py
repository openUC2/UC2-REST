"""The tests for a board that is plugged in, uc2rest.boardtest, against simulated boards. No hardware.

Run: python -m unittest tests.test_boardtest  (from the repo root)
"""
import io
import os
import tempfile
import unittest
from unittest import mock

from uc2rest import boardtest
from uc2rest.protocol import PROTOCOL
from uc2rest.simulated import SimulatedBoard


class Simulated(SimulatedBoard):
    """One of the boards that boardtest knows. broken: replies that a fault would give."""

    def __init__(self, kind, nodes=(10, 11, 12, 13), **broken):
        super().__init__(role=kind.role)
        self.nodes = dict.fromkeys(nodes, PROTOCOL)
        own = int(bool(kind.own))
        self.answers = {
            "/state_get": lambda _: {"uc2": PROTOCOL, "firmware": "simulated", "image": "simulated", "board": kind.board,
                                     "role": kind.role, "mac": "AA:BB:CC:DD:EE:FF", "uptime": 1, "heap": 100000,
                                     "dropped": self.dropped},
            "/modules_get": {"modules": {"strobesweep": 1, "motor": own, "home": own, "laser": own, "digitalin": own}},
            "/laser_get": {"laser": {"lasers": [{"LASERid": 1, "LASERval": 0, "LASERmax": 1024}]}},
            "/digitalin_get": lambda request: {"digitalin": {"digitalinid": request.get("digitalinid", 0), "digitalinval": 0}},
            "/route_get": {"routes": [{"type": "motor", "id": axis, "where": "local" if own else "remote"} for axis in range(4)]},
            **broken}
        if kind.role == "standalone":
            self.answers["/can_act"] = {"ok": 0, "error": "unknown_task", "message": "this image has no such task"}


def run(board, **environment):
    """The result of boardtest on this board."""
    with mock.patch.object(boardtest, "port", board), mock.patch.object(boardtest, "SHOW_S", 0.05), \
            mock.patch.dict(os.environ, environment), \
            mock.patch("sys.stderr", io.StringIO()):
        return unittest.TextTestRunner(io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromModule(boardtest))


class BoardTest(unittest.TestCase):
    def test_a_good_board_passes(self):
        for kind in boardtest.BOARDS.values():
            with self.subTest(kind=kind.__name__):
                result = run(Simulated(kind), UC2_HOME="X", UC2_LASER="10")
                self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
                self.assertGreater(result.testsRun, 18)

    def test_a_hat_without_motor_boards_passes(self):
        result = run(Simulated(boardtest.Hat, nodes=()))
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        self.assertFalse(run(Simulated(boardtest.Hat, nodes=(11,)), UC2_AXES="XY").wasSuccessful())     # Y has to be there

    def test_a_fault_is_found(self):
        for task, answer in (("/digitalin_get", {}), ("/modules_get", {"modules": {}}), ("/nonsense", {}),
                             ("/ledarr_act", {"ok": 0, "error": "unreachable", "message": "no LEDs"})):
            with self.subTest(task=task):
                result = run(Simulated(boardtest.V4, **{task: answer}))
                self.assertEqual(len({str(test).split(" (")[0] for test, _ in result.failures + result.errors}), 1)

    def test_an_image_says_where_it_goes(self):
        for name, merged, board in (("esp32_UC2_canopen_master_release.bin", False, "UC2_canopen_master"),
                                    ("esp32_UC2_4.bin", True, "UC2_4"), ("esp32_UC2_canopen_slave_led.bin", False, None)):
            app = b"\xe9".ljust(0x120, b"\0") + name.encode().ljust(64, b"\0")
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder, \
                    mock.patch.object(boardtest, "port", "/dev/ttyX"), mock.patch("subprocess.run") as esptool:
                path = os.path.join(folder, "image.bin")
                with open(path, "wb") as f:
                    f.write(b"\xff" * 0x10000 + app if merged else app)
                if board is None:
                    self.assertRaises(ValueError, boardtest._flash, path)
                    esptool.assert_not_called()
                else:
                    self.assertEqual(boardtest._flash(path), board)
                    self.assertEqual(esptool.call_args[0][0][-3:], ["write_flash", "0x0" if merged else "0x10000", path])


if __name__ == "__main__":
    unittest.main()
