"""Which board UC2-REST connects to, and what becomes of requests, events and lost connections.
Against simulated boards, no hardware.

Run: python -m unittest tests.test_connection  (from the repo root)
"""
import json
import queue
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import serial

from uc2rest import FirmwareMismatch, NoAnswer, Refused, UC2Client, mserial
from uc2rest.simulated import SimulatedBoard


class Slow(SimulatedBoard):
    """Works on one request after the other like a real board, and takes its time for some tasks."""

    def __init__(self, **seconds):
        super().__init__()
        self.seconds = seconds              # e.g. fan_get=0.5
        self._work = queue.Queue()
        threading.Thread(target=self._loop, daemon=True).start()

    def write(self, data):
        self._work.put(data)
        return len(data)

    def _loop(self):
        while True:
            data = self._work.get()
            if data.strip():
                time.sleep(self.seconds.get(json.loads(data)["task"][1:], 0))
            super().write(data)


class Hanging(SimulatedBoard):
    """Answers nothing until its reset line was pulsed, and then not before it has started."""
    start_s = 0

    def __init__(self):
        super().__init__()
        self.silent, self.pulses = True, 0

    def write(self, data):
        if self.pulses and time.monotonic() >= self.ready:
            self.silent = False
        return super().write(data)

    def __setattr__(self, name, value):
        if name == "rts" and value is False and self.rts:
            self.ready, self.pulses = time.monotonic() + self.start_s, self.pulses + 1
        super().__setattr__(name, value)


class WhichBoard(unittest.TestCase):
    """The table of the hand-over: a named port is that port or an error, without a name it is the
    first board that fits."""

    def connect(self, ports, serialport=None, serials={}, answer_s=0.2, **kwargs):
        """A client on a computer with these serial ports, {name: board, or the error of opening it}."""
        self.opened, self.closed = [], []

        def open_port(name, baudrate, **options):
            self.opened.append(name)
            board = ports.get(name, FileNotFoundError(f"no such port {name}"))
            if isinstance(board, Exception):
                raise board
            board.port = name
            board.close = lambda: self.closed.append(name)
            return board
        listed = [SimpleNamespace(device=name, serial_number=serials.get(name), hwid="", description="USB Serial")
                  for name in ports]
        for patch in (mock.patch.object(mserial.serial, "Serial", open_port),
                      mock.patch.object(mserial.list_ports, "comports", lambda: listed),
                      mock.patch.object(mserial, "ANSWER_S", answer_s)):
            patch.start()
            self.addCleanup(patch.stop)
        client = UC2Client(serialport, **kwargs)
        self.addCleanup(client.close)
        return client

    def silent(self):
        board = SimulatedBoard()
        board.silent = True
        return board

    def test_named_port(self):
        client = self.connect({"/dev/ttyUSB0": SimulatedBoard(), "/dev/ttyUSB1": SimulatedBoard()}, "/dev/ttyUSB1")
        self.assertTrue(client.is_connected)
        self.assertEqual((client.serial.serialport, self.opened), ("/dev/ttyUSB1", ["/dev/ttyUSB1"]))

    def test_named_port_is_never_replaced(self):
        with self.assertRaisesRegex(NoAnswer, "COM3.*Serial ports here: /dev/ttyUSB0"):
            self.connect({"/dev/ttyUSB0": SimulatedBoard()}, "COM3")
        self.assertEqual(self.opened, ["COM3"])
        with self.assertRaisesRegex(NoAnswer, "No UC2 board answers on /dev/ttyUSB1"):
            self.connect({"/dev/ttyUSB0": SimulatedBoard(), "/dev/ttyUSB1": self.silent()}, "/dev/ttyUSB1")
        self.assertEqual((self.opened, self.closed), (["/dev/ttyUSB1"], ["/dev/ttyUSB1"]))

    def test_without_a_name_the_first_that_answers(self):
        for name in (None, "auto"):
            client = self.connect({"/dev/ttyUSB0": PermissionError("in use"), "/dev/ttyUSB1": self.silent(),
                                   "/dev/ttyACM0": SimulatedBoard(), "/dev/ttyACM1": SimulatedBoard()}, name)
            self.assertEqual(client.serial.serialport, "/dev/ttyACM0")
            self.assertEqual(self.closed, ["/dev/ttyUSB1"])

    def test_no_board(self):
        with self.assertRaisesRegex(NoAnswer, "There is no USB serial port"):
            self.connect({})
        with self.assertRaisesRegex(NoAnswer, "/dev/ttyUSB0"):
            self.connect({"/dev/ttyUSB0": self.silent()})

    def test_old_firmware(self):
        for name in ("/dev/ttyUSB0", None):
            with self.assertRaisesRegex(FirmwareMismatch, "from before protocol 3.*tools/flash_frame.py") as caught:
                self.connect({"/dev/ttyUSB0": SimulatedBoard(protocol=None)}, name)
            self.assertEqual(caught.exception.info["image"], "esp32_UC2_canopen_master_release.bin")
            self.assertEqual(caught.exception.port, "/dev/ttyUSB0")
            self.assertEqual(self.closed, ["/dev/ttyUSB0"])

    def test_another_protocol(self):
        with self.assertRaisesRegex(FirmwareMismatch, "speaks protocol 4, this UC2-REST needs protocol 3") as caught:
            self.connect({"/dev/ttyUSB0": SimulatedBoard(protocol=4)}, "/dev/ttyUSB0")
        self.assertEqual(caught.exception.info["uc2"], 4)

    def test_search_goes_on_after_a_board_that_does_not_fit(self):
        client = self.connect({"/dev/ttyUSB0": SimulatedBoard(protocol=None), "/dev/ttyUSB1": SimulatedBoard()})
        self.assertEqual(client.serial.serialport, "/dev/ttyUSB1")

    def test_only_a_master(self):
        with self.assertRaisesRegex(NoAnswer, "not the CAN master"):
            self.connect({"/dev/ttyACM0": SimulatedBoard(role="node")}, "/dev/ttyACM0", requireMaster=True)
        client = self.connect({"/dev/ttyACM0": SimulatedBoard(role="node"), "/dev/ttyUSB0": SimulatedBoard()},
                              requireMaster=True)
        self.assertEqual(client.serial.serialport, "/dev/ttyUSB0")

    def test_device_id(self):
        def both():
            return {"/dev/ttyACM0": SimulatedBoard(), "/dev/ttyACM1": SimulatedBoard()}
        serials = {"/dev/ttyACM0": "STAGE", "/dev/ttyACM1": "PUMP"}
        self.assertEqual(self.connect(both(), serials=serials, device_id="pump").serial.serialport, "/dev/ttyACM1")
        self.assertEqual(self.opened, ["/dev/ttyACM1"])
        with self.assertRaisesRegex(NoAnswer, "not the board with the deviceID PUMP"):
            self.connect(both(), "/dev/ttyACM0", serials=serials, device_id="PUMP")
        with self.assertRaisesRegex(NoAnswer, "with the deviceID LASER"):
            self.connect(both(), serials=serials, device_id="LASER")
        self.assertEqual(self.opened, [])

    def test_link_to_a_port(self):
        with mock.patch.object(mserial.os.path, "realpath", {"/dev/serial/by-id/usb-1": "/dev/ttyACM1"}.get):
            client = self.connect({"/dev/ttyACM1": SimulatedBoard(), "/dev/serial/by-id/usb-1": SimulatedBoard()},
                                  "/dev/serial/by-id/usb-1", serials={"/dev/ttyACM1": "PUMP"}, device_id="PUMP")
        self.assertTrue(client.is_connected)

    def test_a_board_that_hangs_gets_a_reset_pulse(self):
        board = Hanging()
        self.connect({"/dev/ttyUSB0": board}, "/dev/ttyUSB0", answer_s=3)
        self.assertEqual(board.pulses, 1)

    def test_a_board_gets_the_time_to_start(self):
        board = Hanging()
        board.start_s = 3.2                             # a FRAME master: 3.1 s from the pulse to the first answer
        self.connect({"/dev/ttyUSB0": board}, "/dev/ttyUSB0", answer_s=mserial.ANSWER_S)
        self.assertEqual(board.pulses, 1)

    def test_outdated_node(self):
        board = SimulatedBoard()
        board.nodes.update({11: 2, 30: 0})              # X has an old firmware, the LED board is off
        with self.assertLogs("uc2rest", "WARNING") as log:
            client = self.connect({"/dev/ttyUSB0": board}, "/dev/ttyUSB0")
        self.assertIn("Node 11", log.output[0])
        self.assertEqual([node["canId"] for node in client.outdated_nodes], [11])
        self.assertIsNone(client.motor.position["X"])
        with self.assertRaises(Refused) as caught:
            client.motor.move({"X": 100})
        self.assertEqual(caught.exception.error, "unreachable")
        client.motor.move({"Y": 100})
        board.nodes[11] = 3                             # it was updated
        client.can.scan()
        self.assertEqual(client.outdated_nodes, [])
        client.motor.move({"X": 100})


class Requests(unittest.TestCase):
    def client(self, board):
        client = UC2Client(board)
        self.addCleanup(client.close)
        return client

    def test_refused(self):
        client = self.client(SimulatedBoard())
        with self.assertRaisesRegex(Refused, "unknown_task") as caught:
            client.post_json("/no_such_task")
        self.assertEqual(caught.exception.reply["ok"], 0)
        with self.assertLogs("uc2rest", "WARNING") as log:      # nobody waits: at least the log says it
            self.assertIsNone(client.post_json("/no_such_task", getReturn=False))
            client.post_json("/state_get")
        self.assertIn("unknown_task", log.output[0])

    def test_no_answer_leaves_nothing_behind(self):
        board = SimulatedBoard()
        client = self.client(board)
        board.silent = True
        began = time.monotonic()
        with self.assertRaisesRegex(NoAnswer, "0.2 s"):
            client.post_json("/fan_get", timeout=0.2)
        self.assertLess(time.monotonic() - began, 0.4)
        self.assertFalse(client.serial.ping(0.1))
        board.silent = False
        self.assertTrue(client.serial.ping())
        self.assertTrue(client.is_connected)

    def test_time_in_which_the_program_stands_still_does_not_count(self):
        """No memory left: everything stood still for 7 s, and a scan ended with "did not answer in
        3 s" although the reply was waiting in the port (FRAME, 2027-01-01)."""
        client = self.client(SimulatedBoard())
        for before in (True, False):        # it stands still before the wait begins, or during it
            request = mserial.Request(0.3, None, True)
            with client.serial._table:
                client.serial._open[before] = request
            wait, slept = request.replied.wait, []

            def stall(timeout):
                if not slept:
                    slept.append(time.sleep(0.5))
                    threading.Timer(0.1, client.serial._answer, [{"qid": before, "ok": 1}]).start()
                    return False
                return wait(timeout)
            if before:
                time.sleep(0.5)
                threading.Timer(0.1, client.serial._answer, [{"qid": before, "ok": 1}]).start()
            else:
                request.replied.wait = stall
            self.assertEqual(client.serial.reply(request)["ok"], 1)

    def test_a_write_that_took_too_long_may_have_arrived(self):
        """The computer stood still for 5 s while it wrote: pyserial said "Write timeout", the board
        made the move, and the scan ended there (FRAME, 2027-01-02)."""
        board = SimulatedBoard()
        client = self.client(board)
        write, lines = board.write, []

        def late(data, arrives):
            lines.append(data)
            write(data if arrives else data[:10])
            raise serial.SerialTimeoutException("Write timeout")
        with self.assertLogs("uc2rest", "WARNING"):
            board.write = lambda data: late(data, True)
            self.assertEqual(client.serial.request({"task": "/state_get"}, 0.5)["ok"], 1)
            board.write = lambda data: late(data, False)        # only a part of it: nobody answers
            with self.assertRaises(NoAnswer):
                client.serial.request({"task": "/state_get"}, 0.3)
        board.write = write                                     # the rest does not spoil the next one
        self.assertEqual(client.serial.request({"task": "/state_get"}, 0.5)["ok"], 1)

    def test_a_request_waits_its_turn(self):
        client = self.client(Slow(fan_get=0.5))
        first = client.serial.send({"task": "/fan_get"}, 1)
        client.serial.request({"task": "/state_get"}, 0.2)      # its 0.2 s begin after the fan's reply
        self.assertEqual(client.serial.reply(first)["ok"], 1)
        with self.assertRaises(NoAnswer):
            client.serial.request({"task": "/fan_get"}, 0.2)
        time.sleep(0.4)                                         # that reply comes too late for anybody
        client.serial.request({"task": "/state_get"}, 0.2)

    def test_every_thread_gets_its_own_reply(self):
        board = SimulatedBoard()
        board.answers["/fan_get"] = lambda request: {"fan": request["n"]}
        client = self.client(board)
        wrong = []

        def ask(thread):
            for i in range(50):
                n = 1000 * thread + i
                if client.post_json("/fan_get", {"n": n})["fan"] != n:
                    wrong.append(n)
        threads = [threading.Thread(target=ask, args=(i,)) for i in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(wrong, [])
        qids = [request["qid"] for request in board.requests]
        self.assertEqual(qids, list(range(qids[0], qids[0] + len(qids))))       # they count up, nothing wraps

    def test_too_long(self):
        client = self.client(SimulatedBoard())
        with self.assertRaisesRegex(ValueError, "8191"):
            client.post_json("/galvo_act", {"points": [0] * 5000})
        self.assertTrue(client.serial.ping())

    def test_lines_that_are_no_messages(self):
        board = SimulatedBoard()
        client = self.client(board)
        with board._changed:
            board._out += b"rst:0x1 (POWERON)\r\n\0\xff\xfe{\n[1, 2]\n{\"state\": 5}\n17\n{}\n"
        self.assertTrue(client.serial.ping())

    def test_debug_shows_every_line(self):
        client = self.client(SimulatedBoard())
        written, read = [], []
        client.serial.setWriteCallback(written.append)
        client.serial.setReadCallback(read.append)
        client.setDebugging(True)
        with self.assertLogs("uc2rest", "DEBUG") as log:
            client.get_json("/state_get")
        client.close()
        self.assertEqual([json.loads(text)["task"] for text in written], ["/state_get"])
        self.assertEqual([json.loads(text)["ok"] for text in read], [1])
        self.assertEqual(len(log.output), 2)


class Events(unittest.TestCase):
    def setUp(self):
        self.board = SimulatedBoard()
        self.client = UC2Client(self.board)
        self.addCleanup(self.client.close)
        self.seen = queue.Queue()

    def test_callbacks(self):
        def broken(event):
            raise RuntimeError("no")
        self.client.serial.register_callback(broken, "gpio")
        self.client.serial.register_callback(self.seen.put, "gpio")
        self.client.serial.register_callback(self.seen.put, "gpio")     # once is enough
        with self.assertLogs("uc2rest", "ERROR"):
            self.board.event("gpio", node=60, estop=1)
            self.assertEqual(self.seen.get(timeout=1), {"event": "gpio", "node": 60, "estop": 1})
        for callback in (broken, self.seen.put):
            self.client.serial.unregister_callback(callback, "gpio")
        self.board.event("gpio", node=60, estop=0)
        self.board.event("message", key=1, data=1)
        time.sleep(0.05)
        self.assertTrue(self.seen.empty())

    def test_a_callback_may_talk_to_the_board(self):
        self.client.message.register_callback(4, lambda data: self.seen.put(self.client.motor.move({"X": data}).end))
        self.board.event("message", key=4, data=100)
        self.assertEqual(self.seen.get(timeout=2), "reached")

    def test_a_callback_may_close(self):
        self.client.message.register_callback(1, lambda data: self.seen.put(self.client.close()))
        self.board.event("message", key=1, data=1)
        self.assertIsNone(self.seen.get(timeout=1))
        self.assertFalse(self.client.is_connected)

    def test_lost_events_are_in_the_log(self):
        with self.assertLogs("uc2rest", "WARNING") as log:
            self.board.event("cam", frame=7, lost=3)
            self.client.serial.ping()
        self.assertIn("could not send 3 events", log.output[0])

    def test_emergency_stop(self):
        self.client.state.register_emergency_callback(self.seen.put)
        with self.assertLogs("uc2rest", "WARNING"):
            self.board.event("estop", active=1)
            self.assertEqual(self.seen.get(timeout=1)["active"], 1)
        self.assertTrue(self.client.state.is_emergency_active())


class Lost(unittest.TestCase):
    """The board starts again, is unplugged, or lends its port to an update."""

    def setUp(self):
        self.board = SimulatedBoard()
        self.client = UC2Client(self.board)
        self.addCleanup(self.client.close)

    def test_restart(self):
        self.client.motor.move({"X": 100})
        move = self.client.motor.move({"X": 100000}, speed=1000, wait=False)
        self.board.silent = True
        request = self.client.serial.send({"task": "/fan_get"}, 5)
        self.board.silent = False
        self.board.restart()
        with self.assertRaisesRegex(NoAnswer, "started again"):
            self.client.serial.reply(request)
        with self.assertRaisesRegex(NoAnswer, "started again"):
            move.wait()
        time.sleep(0.05)
        self.assertEqual(self.client.motor.position["X"], 0)        # asked again, the 100 are history
        self.assertFalse(self.client.motor.moving["X"])
        self.client.motor.move({"X": 50})

    def test_unplugged(self):
        move = self.client.motor.move({"X": 100000}, speed=1000, wait=False)
        with self.assertLogs("uc2rest", "ERROR"):
            self.board.unplug()
            with self.assertRaises(NoAnswer):
                move.wait()
        self.assertFalse(self.client.is_connected)
        with self.assertRaisesRegex(NoAnswer, "No connection"):
            self.client.get_json("/state_get")
        self.board._gone = False
        self.client.connect()
        self.assertTrue(self.client.is_connected)
        self.client.motor.move({"X": 10})

    def test_borrowed(self):
        with self.client.serial.borrowed() as port:
            self.assertIs(port, self.board)
            with self.assertRaises(NoAnswer):
                self.client.get_json("/state_get")
        self.client.get_json("/state_get")

    def test_borrowed_and_never_given_back(self):
        with mock.patch.object(mserial, "ANSWER_S", 0.2), self.assertRaises(NoAnswer):
            with self.client.serial.borrowed():
                self.board.silent = True
        self.assertFalse(self.client.is_connected)


if __name__ == "__main__":
    unittest.main()
