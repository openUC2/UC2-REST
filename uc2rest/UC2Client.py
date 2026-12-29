"""
Python client for the UC2 boards (ESP32), over USB.
Copyright 2021 Benedict Diederich, released under LGPL 3.0 or later
"""
import logging

from .analog import Analog
from .camera import Camera
from .camera_trigger import CameraTrigger
from .can import CAN
from .canota import CANOTA
from .digitalin import DigitalIn
from .digitalout import DigitalOut
from .display import Display
from .fan import Fan
from .galvo import Galvo
from .gpio import GPIO
from .gripper import Gripper
from .i2c import I2C
from .laser import Laser
from .lcddisplay import LCDDisplay
from .ledmatrix import LedMatrix
from .message import Message
from .modules import Modules
from .motor import Motor
from .mserial import Serial
from .objective import Objective
from .protocol import PROTOCOL, FirmwareMismatch, NoAnswer, Refused, UC2Error
from .ptz import PTZ
from .state import State
from .temperature import Temperature
from .wifi import Wifi


class UC2Client:
    """One board on a serial port, and what is behind it on the CAN bus.

    Constructing it connects; a board that is not there raises NoAnswer, one with another firmware
    FirmwareMismatch. Every command returns after the board has answered. What the board refuses
    raises Refused.
    """

    def __init__(self, serialport=None, baudrate=115200, NLeds=64, DEBUG=False, device_id=None, requireMaster=False):
        """
        serialport: name of the port; None or "auto": the first one with a UC2 board; "mock": a
            simulated board. A named port is never replaced by another one.
        baudrate: 921600 for a FRAME master and the CAN HAT.
        NLeds: LEDs of the matrix in client.led.
        DEBUG: every line to and from the board goes to the logger "uc2rest".
        device_id: only the board with this USB serial number, or a part of it.
        requireMaster: only a CAN master.
        """
        self.logger = logging.getLogger("uc2rest")
        self.serial = Serial(serialport, baudrate, DEBUG=DEBUG, device_id=device_id, requireMaster=requireMaster)
        self.state = State(self)
        self.led = LedMatrix(self, NLeds=NLeds)
        self.lcd = LCDDisplay(self)
        self.motor = Motor(self)
        self.can = CAN(self)
        self.canota = CANOTA(self)
        self.gripper = Gripper(self)
        self.objective = Objective(self)
        self.temperature = Temperature(self)
        self.fan = Fan(self)
        self.display = Display(self)                # status OLED of the CAN HAT, LED panel
        self.galvo = Galvo(self)
        self.laser = Laser(self)
        self.wifi = Wifi(self)
        self.camera = Camera(self)
        self.analog = Analog(self)
        self.digitalout = DigitalOut(self)
        self.digitalin = DigitalIn(self)
        self.gpio = GPIO(self)                      # emergency stop and collision inputs of the GPIO node
        self.ptz = PTZ(self)                        # PTZ keyboard bridge (CAN node 61)
        self.i2c = I2C(self)                        # sensors on the I2C bus of a node
        self.message = Message(self)
        self.camera_trigger = CameraTrigger(self)
        self.modules = Modules(self)
        self._look_around()

    @property
    def is_connected(self):
        return self.serial.is_connected

    def connect(self, serialport=None, baudrate=None):
        """Connects again, without a port the same way as before."""
        self.serial.reconnect(serialport, baudrate)
        self._look_around()

    @property
    def outdated_nodes(self):
        """The boards on the CAN bus that speak another protocol, as the last can.scan() found them.
        Their motors do not run; client.canota updates them."""
        return [node for node in self.can.scanResults if node.get("uc2") not in (None, 0, PROTOCOL)]

    def _look_around(self):
        self.can.scanResults = []
        if self.serial.info["role"] == "master":
            self.can.scan()
            for node in self.outdated_nodes:
                self.logger.warning("Node %s (%s, %s) speaks protocol %s and not %s: update its firmware",
                                    node["canId"], node.get("fwImage"), node.get("fwVersion"), node["uc2"], PROTOCOL)
        self.motor.forget()

    def post_json(self, path, payload=None, getReturn=True, timeout=1):
        """Sends {"task": path, **payload} and returns the reply of the board.

        Raises Refused, and NoAnswer after timeout seconds. getReturn=False: does not wait and returns
        None; a refusal goes to the log then.
        """
        request = {**(payload or {}), "task": path}
        if getReturn and timeout > 0:
            return self.serial.request(request, timeout)
        self.serial.send(request, waits=False)

    def get_json(self, path, timeout=1):
        return self.post_json(path, timeout=timeout)

    def get_led(self, node, Nx=8, Ny=8):
        """An LED board with its own CAN node id, next to the lamp in self.led. It has the same
        methods, e.g. the light strip of the overview camera (41 LEDs, node 31):

            strip = client.get_led(node=31, Nx=41, Ny=1)
            strip.send_LEDMatrix_full((255, 255, 255))      # Refused when that board does not answer
            strip.send_LEDMatrix_off()
        """
        return LedMatrix(self, node=node, Nx=Nx, Ny=Ny)

    def setDebugging(self, debug=False):
        self.serial.DEBUG = debug

    def close(self):
        self.serial.close()
