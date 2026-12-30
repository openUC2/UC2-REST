"""Tests of a board that is plugged in. Every one asks it something and compares the reply.

    python -m unittest -v uc2rest.boardtest

First close ImSwitch and whatever else uses the board, and take out the sample and lenses that are
close to it: every motor goes 32 steps (10 µm on a FRAME) there and back, and the LEDs are on for half
a second. Lasers stay off and nothing is homed, unless you say so below.

The board is found on its own, and the tests for its kind run, the others are skipped:

    Hat         the CAN HAT: main board of a CAN bus, the motors are on other boards
    V4          the UC2 v4 board with four motors of its own
    V4Can       the same board with its firmware for the CAN bus: own motors, and boards behind it

Settings are environment variables, e.g. UC2_AXES=XYZ python -m unittest -v uc2rest.boardtest

    UC2_PORT    name of the serial port. Without it: the first USB port with a UC2 board
    UC2_FLASH   an image to flash first, e.g. esp32_UC2_4_merged.bin from the firmware's release. Its
                name inside says for which board it is. "merged" also wipes the settings of the board.
                Needs pip install esptool
    UC2_AXES    the axes that have to be there. Without it all of a V4, and of a Hat those that answer
    UC2_STEPS   how far a motor goes. 3200 is one turn of most motors, for a board on the bench
    UC2_HOME    the axes to home, none without it. They need end switches
    UC2_LASER   how bright every laser is for half a second. Without it they are only switched off
"""
import os
import re
import statistics
import subprocess
import sys
import time
import unittest

from serial.tools import list_ports

from .protocol import PROTOCOL, NoAnswer, Refused
from .UC2Client import UC2Client

STEPS = int(os.environ.get("UC2_STEPS", 32))
SHOW_S = 0.5                    # how long a move takes, and a light is on
RESTART_S = 10                  # a board is back after it
port = os.environ.get("UC2_PORT")
client = None                   # connected by setUpModule


def _usb_ports():
    return [found.device for found in list_ports.comports() if found.vid]


def _flash(path):
    """Writes an image over USB and returns the name of the board it is for."""
    global port
    with open(path, "rb") as f:
        image = f.read()
    merged = image[0] != 0xE9           # with bootloader and partitions, else the program alone
    name = image[(0x10000 if merged else 0) + 0x120:][:63].split(b"\0")[0].decode("ascii", "replace")
    board = re.sub(r"^esp32_|(_release|_debug)?\.bin$", "", name)
    if board not in BOARDS:
        raise ValueError(f"{path} is no image for {', '.join(BOARDS)}, or one from before protocol 3. It says: {name!r}")
    if port is None:
        if len(_usb_ports()) != 1:
            raise NoAnswer(f"Name the port of the board with UC2_PORT, there are: {_usb_ports()}")
        port, = _usb_ports()
    subprocess.run([sys.executable, "-m", "esptool", "--chip", "esp32", "--port", port, "--baud", "921600",
                    "write_flash", "0x0" if merged else "0x10000", path], check=True)
    return board


def setUpModule():
    global client
    path, tried = os.environ.get("UC2_FLASH"), []
    flashed = _flash(path) if path else None
    for baudrate in sorted({kind.baudrate for name, kind in BOARDS.items() if flashed in (None, name)}, reverse=True):
        try:
            client = UC2Client(serialport=port, baudrate=baudrate)
            break
        except NoAnswer as e:
            tried.append(f"{baudrate} baud: {e}")
    else:
        raise NoAnswer("; ".join(tried))
    unittest.addModuleCleanup(client.close)
    info = client.serial.info
    print(f"{info['board']} on {client.serial.serialport}, firmware {info['firmware']}, {info['mac']}", file=sys.stderr)
    if flashed not in (None, info["board"]):
        raise AssertionError(f"After flashing the image for {flashed} it still says {info['board']}")


class _Board:
    board = role = baudrate = None
    own = ""                    # the axes whose motors are on the board itself
    lights = False              # so are the LEDs; else they are on a board behind it

    @classmethod
    def setUpClass(cls):
        if client.serial.info["board"] != cls.board:
            raise unittest.SkipTest(f"for the board {cls.board}")
        cls.motor, cls.speed, cls.dropped = client.motor, STEPS / SHOW_S, client.serial.info["dropped"]
        cls.start = {axis: s.position for axis, s in cls.motor.state().items() if s.fresh}
        there = "".join(name for name in "AXYZ" if cls.motor.axis_id(name) in cls.start)
        cls.axes = os.environ.get("UC2_AXES", "").upper() or cls.own or there

    def ask(self, task, timeout=2, **fields):
        return client.serial.request({"task": task, **fields}, timeout)

    def refused(self, word, call, *args, **kwargs):
        """The board refuses it with this word and says why."""
        with self.assertRaises(Refused) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.error, word, caught.exception)
        self.assertTrue(caught.exception.reply["message"])

    def ends(self, move, end, **positions):
        """The motion ends with this word, and at these places."""
        self.assertEqual(move.wait(10), end, move.result)
        self.assertEqual({axis: move.positions[axis] for axis in positions}, positions)

    def need_motors(self):
        if not self.axes:
            self.skipTest("no motor board answers on the CAN bus")

    # ---- Who is there

    def test_01_autoconnect(self):
        """It is found without the name of its port"""
        if client.serial.serialport not in _usb_ports():
            self.skipTest(f"{client.serial.serialport} is no USB port")
        client.close()
        try:
            found = UC2Client(baudrate=self.baudrate)
            found.close()
            self.assertEqual(found.serial.info["mac"], client.serial.info["mac"], "another UC2 board is plugged in, too")
        finally:
            client.connect()

    def test_02_state(self):
        """/state_get says what it is"""
        state = self.ask("/state_get")
        self.assertEqual((state["uc2"], state["board"], state["role"]), (PROTOCOL, self.board, self.role))
        self.assertRegex(state["mac"], r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")
        self.assertGreater(state["heap"], 20000)

    def test_03_modules(self):
        """/modules_get lists what sits on the board itself"""
        modules = client.modules.get_modules()
        self.assertEqual({name: modules[name] for name in ("strobesweep", "motor", "home", "laser", "digitalin")},
                         {"strobesweep": 1, **dict.fromkeys(("motor", "home", "laser", "digitalin"), int(bool(self.own)))})

    def test_04_refusals(self):
        """A request that makes no sense is refused with the right word"""
        x = {"stepperid": 1, "speed": 1000}
        for word, task, fields in (
                ("unknown_task", "/nonsense", {}),
                ("bad_request", "/motor_act", {"motor": {"steppers": [{**x, "stepperid": 99, "position": 0}]}}),
                ("bad_request", "/motor_act", {"motor": {"steppers": [{"stepperid": 1, "position": 0}]}}),         # no speed
                ("bad_request", "/motor_act", {"motor": {"steppers": [{**x, "position": 0, "isabs": 0}]}}),        # gone
                ("bad_request", "/motor_act", {"motor": {"steppers": [{**x, "isforever": 1}, {"stepperid": 1, "isStop": 1}]}})):
            with self.subTest(task=task, **fields):
                self.refused(word, self.ask, task, **fields)

    def test_05_rubbish(self):
        """A line that is no JSON is dropped and counted, and the next request is answered"""
        before = self.ask("/state_get")["dropped"]
        client.serial.serialdevice.write(b'rubbish\n{"task": "/state_get", "qid"\n')
        type(self).dropped = self.ask("/state_get")["dropped"]
        self.assertEqual(self.dropped, before + 2)

    def test_06_every_question(self):
        """Every command that only asks something gets an answer, and the board does not restart over it"""
        uptime = self.ask("/state_get")["uptime"]
        for name in ("modules", "config", "motor", "laser", "ledarr", "galvo", "tmc", "digitalin", "digitalout", "gpio", "i2c",
                     "signal", "message", "display", "can", "route", "fan", "temp", "heat", "ds18b20"):
            with self.subTest(task=f"/{name}_get"):
                try:
                    self.ask(f"/{name}_get", 5)
                except Refused:             # it has no such thing, or that is on another board
                    pass
        self.assertGreaterEqual(self.ask("/state_get")["uptime"], uptime)

    # ---- Motors

    def test_10_positions(self):
        """/motor_get has the place of every axis"""
        self.need_motors()
        for axis, state in self.motor.state(list(self.axes)).items():
            with self.subTest(axis=axis):
                self.assertTrue(state.fresh)
                self.assertIsNotNone(state.position)
                self.assertFalse(state.moving)

    def test_11_absent_motors(self):
        """A command to an axis whose motor board is not there is refused with "unreachable\""""
        absent = [name for name in "AXYZ" if name not in self.axes and self.motor.axis_id(name) not in self.start]
        if self.own or not absent:
            self.skipTest("all four axes are there")
        for axis in absent:
            with self.subTest(axis=axis):
                self.refused("unreachable", self.motor.stop, axis)

    def test_12_there_and_back(self):
        """Every axis goes there and back, and says both times that it got there"""
        self.need_motors()
        for axis in self.axes:
            with self.subTest(axis=axis):
                here = self.motor.state(axis)[axis].position
                self.ends(self.motor.move({axis: STEPS}, self.speed, absolute=False), "reached", **{axis: here + STEPS})
                self.ends(self.motor.move({axis: here}, self.speed), "reached", **{axis: here})
                self.ends(self.motor.move({axis: here}, self.speed), "reached", **{axis: here})     # it is there already

    def test_13_all_at_once(self):
        """All axes in one request have one end"""
        self.need_motors()
        here = {axis: self.motor.state(axis)[axis].position for axis in self.axes}
        there = {axis: place + STEPS for axis, place in here.items()}
        self.ends(self.motor.move(there, self.speed), "reached", **there)
        self.ends(self.motor.move(here, self.speed), "reached", **here)

    def test_14_stop(self):
        """Stop ends an endless jog, and says where the axis stands"""
        self.need_motors()
        for axis in self.axes:
            with self.subTest(axis=axis):
                here = self.motor.state(axis)[axis].position
                jog = self.motor.jog({axis: self.speed})
                time.sleep(SHOW_S / 2)
                self.assertTrue(self.motor.state(axis)[axis].moving)
                began = time.monotonic()
                self.motor.stop(axis)
                self.assertLess(time.monotonic() - began, 0.5)
                stood = self.motor.state(axis)[axis].position
                self.ends(jog, "stopped", **{axis: stood})
                self.assertGreater(stood, here)
                self.ends(self.motor.move({axis: here}, self.speed), "reached", **{axis: here})

    def test_15_replaced(self):
        """A newer move takes an axis over"""
        self.need_motors()
        axis = self.axes[0]
        here = self.motor.state(axis)[axis].position
        first = self.motor.move({axis: here + STEPS}, self.speed, wait=False)
        time.sleep(SHOW_S / 2)
        second = self.motor.move({axis: here}, self.speed, wait=False)
        self.assertEqual((first.wait(10), second.wait(10)), ("replaced", "reached"))
        self.assertEqual(self.motor.state(axis)[axis].position, here)

    def test_16_gamepad_lock(self):
        """The gamepad can be locked and freed"""
        self.motor.lock_joystick(True)
        self.motor.lock_joystick(False)

    def test_17_scan(self):
        """The board scans 2 x 2 places on its own, waits in a pause, and triggers the camera at each"""
        if not {"X", "Y"} <= set(self.axes):
            self.skipTest("needs X and Y")
        here, frames, step = {axis: self.motor.state(axis)[axis].position for axis in "XY"}, [], max(1, STEPS // 2)
        client.camera_trigger.register_callback("boardtest", lambda info: frames.append(info["frame"]))
        try:
            scan = self.motor.scan(here["X"], step, 2, here["Y"], step, 2, tsettle=200 * SHOW_S,
                                   tExposure=200 * SHOW_S, speed=self.speed)
            self.motor.pause_scan()
            time.sleep(3 * SHOW_S)
            self.assertEqual((scan.end, len(frames)), (None, 1), "a paused scan waits after its picture")
            self.refused("busy", self.motor.move, {"X": here["X"]}, self.speed)
            self.motor.pause_scan(False)
            self.assertEqual(scan.wait(20), "reached", scan.result)
            self.assertEqual((scan.result["frames"], frames), (4, [0, 1, 2, 3]))
        finally:
            client.camera_trigger.unregister_callback("boardtest")
            self.motor.stop_scan()
            self.motor.move(here, self.speed)

    @unittest.skipUnless(os.environ.get("UC2_HOME"), "UC2_HOME names no axis")
    def test_18_home(self):
        """The axes of UC2_HOME find their end switch, and it is 0"""
        for axis in os.environ["UC2_HOME"].upper():
            with self.subTest(axis=axis):
                self.assertEqual(self.motor.home(axis, speed=5000, direction=-1, timeout=60).end, "reached")
                state = self.motor.state(axis)[axis]
                self.assertEqual((state.position, state.homed), (0, True))
                self.start[self.motor.axis_id(axis)] = 0

    def test_19_the_way(self):
        """The board tells by itself where an axis is that moves"""
        self.need_motors()
        axis, way = self.axes[0], []
        here = self.motor.state(axis)[axis].position
        self.motor.register_callback("way", lambda at: way.append(at[axis]))
        self.ends(self.motor.move({axis: here + STEPS}, self.speed), "reached", **{axis: here + STEPS})
        self.ends(self.motor.move({axis: here}, self.speed), "reached", **{axis: here})
        self.assertGreaterEqual(len([place for place in way if here < place < here + STEPS]), int(5 * SHOW_S))

    # ---- Lights and inputs

    def _switch(self, own, call, *args, **kwargs):
        """A light that is on a board behind this one may be missing."""
        try:
            call(*args, **kwargs)
        except Refused as e:
            if own or e.error != "unreachable":
                raise
            self.skipTest(str(e))

    def test_20_leds(self):
        """The LEDs are on for half a second, dim"""
        self._switch(self.lights, client.led.send_LEDMatrix_full, (20, 20, 20))
        time.sleep(SHOW_S)
        client.led.send_LEDMatrix_off()

    def test_21_lasers(self):
        """Every laser can be switched, and is off at the end"""
        lasers, value = client.laser.get_laser(), int(os.environ.get("UC2_LASER", 0))
        self.assertTrue(lasers)
        for channel, laser in lasers.items():
            with self.subTest(laser=channel):
                self._switch("node" not in laser, client.laser.set_laser, channel, value, is_blocking=True)
                time.sleep(SHOW_S if value else 0)
                client.laser.set_laser(channel, 0, is_blocking=True)

    def test_22_inputs(self):
        """The digital inputs can be read"""
        for number in 1, 2, 3:
            with self.subTest(input=number):
                self.assertIn(client.digitalin.get_digitalin(number)["digitalinval"], (0, 1))

    # ---- The CAN bus

    def test_30_bus(self):
        """The bus scan finds only boards with firmware that fits, and other requests do not wait for it"""
        if self.role != "master":
            return self.refused("unknown_task", self.ask, "/can_act", scan=True)
        began = time.monotonic()
        found = client.can.scan()
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(found["master"]["uc2"], PROTOCOL)
        self.assertEqual([node["canId"] for node in client.outdated_nodes], [], "these boards need new firmware")
        client.serial.send({"task": "/can_act", "scan": True}, waits=False)
        began = time.monotonic()
        self.ask("/motor_get")
        self.assertLess(time.monotonic() - began, 0.5)

    def test_31_routes(self):
        """The board drives its own axes itself and sends the others over the CAN bus"""
        motors = {route["id"]: route["where"] for route in self.ask("/route_get")["routes"] if route["type"] == "motor"}
        self.assertEqual({name: motors[self.motor.axis_id(name)] for name in "AXYZ"},
                         {name: "local" if name in self.own else "remote" for name in "AXYZ"})

    # ---- Time and restart

    def test_40_answers_in_time(self):
        """It answers within 60 ms, and no request got lost on the way"""
        times = []
        for _ in range(50):
            began = time.monotonic()
            self.ask("/motor_get")
            times.append(time.monotonic() - began)
        self.assertLess(statistics.median(times), 0.06)
        self.assertEqual(self.ask("/state_get")["dropped"], self.dropped)

    def test_41_restart(self):
        """After a restart it is back within 10 s, and knows where its axes stand"""
        before = {axis: s.position for axis, s in self.motor.state().items() if s.fresh}
        client.state.espRestart()
        began, state = time.monotonic(), {"uptime": 1e9}
        while state["uptime"] > time.monotonic() - began + 1:
            self.assertLess(time.monotonic() - began, RESTART_S, "it does not come back")
            try:
                state = self.ask("/state_get", 1)
            except NoAnswer:
                pass
        while True:
            now = {axis: s.position for axis, s in self.motor.state().items() if s.fresh}
            if now == before or time.monotonic() - began > RESTART_S:
                break
            time.sleep(0.2)
        self.assertEqual(now, before)


class Hat(_Board, unittest.TestCase):
    board, role, baudrate = "UC2_canopen_master", "master", 921600


class V4(_Board, unittest.TestCase):
    board, role, baudrate, own, lights = "UC2_4", "standalone", 115200, "AXYZ", True


class V4Can(_Board, unittest.TestCase):
    board, role, baudrate, own = "UC2_canopen_standalone_v4", "master", 115200, "AXYZ"


BOARDS = {kind.board: kind for kind in (Hat, V4, V4Can)}

if __name__ == "__main__":
    unittest.main()
