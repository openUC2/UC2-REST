"""The line to one board: writes requests and sorts what comes back into replies, ends and events.
The protocol is described in DOCS/SERIAL_PROTOCOL.md of uc2-esp32."""
import contextlib
import itertools
import json
import logging
import os
import queue
import sys
import threading
import time

import serial
from serial.tools import list_ports

from .protocol import PROTOCOL, FirmwareMismatch, NoAnswer, Refused, UC2Error

ANSWER_S = 5.0      # what does not answer /state_get within this time is no UC2 board. A FRAME master needs 3.1 s to start
LINE_MAX = 8191     # bytes; the board drops a longer line without a word


class Request:
    """One request on its way, until its reply came, and for a motion its end."""

    def __init__(self, timeout, motion, waits):
        self.timeout = timeout      # s that the board may take for the reply
        self.motion = motion        # not None: an end follows the reply
        self.waits = waits          # somebody looks at the reply
        self.sent = time.monotonic()
        self.reply = None           # the line with "ok"
        self.lost = None            # why no reply will come any more
        self.replied = threading.Event()


class Serial:
    def __init__(self, port=None, baudrate=115200, DEBUG=False, device_id=None, requireMaster=False):
        """Connects at once, see connect().

        device_id: only the board with this USB serial number (or part of it, of the port name or of
            the hardware id).
        requireMaster: only the CAN master, not one of the boards behind it.
        """
        self.baudrate = baudrate
        self.DEBUG = DEBUG
        self.device_id = device_id
        self.requireMaster = requireMaster
        self._logger = logging.getLogger("uc2rest")
        self.serialdevice = None
        self.serialport = None
        self.is_connected = False
        self.info = {}              # what the board said it is, the reply to /state_get
        # on_line(line, motion) gets every reply, end and event in the thread that reads, before anybody
        # else hears of it. motion: what send() was given. {"lost": why}: its end will never come.
        self.on_line = None

        # Time-based, so that the end of a motion from before our start never fits a request of ours
        self._qids = itertools.count(int(time.time()) % 1_000_000_000 + 1)
        self._open = {}             # qid: Request, in the order of sending
        self._table = threading.Lock()      # _open and _answered_at
        self._answered_at = 0.0     # when the last reply came
        self._writing = threading.Lock()
        self._unfinished = False    # the last line may not have reached the port as a whole
        self._reader = None
        self._closing = False
        self._last_byte = 0.0
        self._port = port           # what connect() was asked for
        self._old = None            # what a board with the old protocol said about itself
        self._callbacks = {}        # event: [function]
        self._calls = None
        self._caller = None
        self._on_write = self._on_read = None
        self.connect(port)

    # ---- Connecting ---------------------------------------------------------------------

    def connect(self, port=None, baudrate=None):
        """Opens the port and stays connected only to a board that speaks this protocol.

        port: its name (also /dev/serial/by-id/...); "mock" for a simulated board; an open port, e.g.
            a SimulatedBoard; None or "auto" for the first USB serial port with a UC2 board.
        Raises NoAnswer or FirmwareMismatch. A named port is never replaced by another one.
        """
        self.close()
        self._port = port
        self.baudrate = baudrate or self.baudrate
        self._calls = queue.Queue()
        self._caller = threading.Thread(target=self._call_back, args=(self._calls,), name="uc2-events", daemon=True)
        self._caller.start()
        if isinstance(port, str) and port == "mock":
            from .simulated import SimulatedBoard
            port = SimulatedBoard()
        try:
            if port is None or port == "auto":
                self._search()
            else:
                self._attach(port)
        except BaseException:
            self.close()
            raise

    def reconnect(self, port=None, baudrate=None):
        """connect() again, without a port the same way as before."""
        self.connect(self._port if port is None else port, baudrate)

    def close(self):
        self.is_connected = False
        self._detach()
        if self._caller is not None:
            self._calls.put(None)
            if self._caller is not threading.current_thread():      # a callback may close
                self._caller.join(timeout=2)
            self._caller = None
        self._lose("the connection was closed")

    def _search(self):
        mismatch, tried = None, []
        for port in self._candidates():
            try:
                return self._attach(port.device)
            except FirmwareMismatch as e:
                mismatch = mismatch or e
            except UC2Error as e:
                tried.append(str(e))
            self._detach()
        if mismatch:
            raise mismatch
        which = f" with the deviceID {self.device_id}" if self.device_id else ""
        raise NoAnswer(f"No UC2 board{which} found. " + ("; ".join(tried) or "There is no USB serial port"))

    def _attach(self, port):
        if isinstance(port, str):
            if self.device_id and not self._is_device(self._port_info(port)):
                raise NoAnswer(f"{port} is not the board with the deviceID {self.device_id}")
            try:
                self.serialdevice = serial.Serial(port, self.baudrate, timeout=0.1, write_timeout=1, exclusive=True)
            except (OSError, ValueError) as e:
                there = ", ".join(p.device for p in list_ports.comports()) or "none"
                raise NoAnswer(f"Could not open {port}: {e}. Serial ports here: {there}") from e
        else:
            self.serialdevice = port
        self.serialport = str(getattr(self.serialdevice, "port", port))
        self._meet()
        self._logger.info("Connected to %s: %s %s", self.serialport, self.info.get("image"), self.info.get("firmware"))

    def _meet(self):
        self._old = None
        self._last_byte = time.monotonic()
        self._reader = threading.Thread(target=self._read, name="uc2-read", daemon=True)
        self._reader.start()
        self._ask_who()
        self.is_connected = True

    @contextlib.contextmanager
    def borrowed(self):
        """The open port itself, for a transfer that is not made of lines (CANOTA). Afterwards the
        board is asked again who it is, and restarted if it does not answer."""
        if not self.is_connected:
            raise NoAnswer("No connection to a UC2 board")
        self.is_connected = False
        self._stop_reading()
        try:
            yield self.serialdevice
        finally:
            try:
                self._meet()
            except BaseException:
                self.close()
                raise

    def _stop_reading(self):
        reader, self._reader = self._reader, None
        if reader is not None:
            self._closing = True
            reader.join(timeout=2)
            self._closing = False

    def _detach(self):
        self._stop_reading()
        if self.serialdevice is not None:
            try:
                self.serialdevice.close()
            except Exception as e:      # unplugged; pyserial has several, by platform
                self._logger.debug("Closing %s: %s", self.serialport, e)
            self.serialdevice = None

    def _ask_who(self):
        """The first request. Whatever else goes to a board with another protocol could do harm."""
        with self._writing:
            self.serialdevice.write(b"\n")      # ends a line that a program before us left unfinished
        give_up = time.monotonic() + ANSWER_S
        restarted = False
        while True:
            request = self._write({"task": "/state_get"}, 0.5)
            request.replied.wait(0.5)
            if self._old is not None:
                time.sleep(0.2)                 # the rest of its answer
                raise FirmwareMismatch(self.serialport, self._old)
            if request.reply:
                break
            self._forget(request)
            now = time.monotonic()
            if now > self._last_byte + 1 and not restarted:
                restarted = self._restart_board()       # it hangs, or waits for the rest of an update
                give_up = now + ANSWER_S
            if now > give_up or not self._reader.is_alive():
                raise NoAnswer(f"No UC2 board answers on {self.serialport} at {self.baudrate} baud")
        self.info = {k: v for k, v in request.reply.items() if k not in ("qid", "ok")}
        if self.info.get("uc2") != PROTOCOL:
            raise FirmwareMismatch(self.serialport, self.info)
        if self.requireMaster and self.info.get("role") != "master":
            raise NoAnswer(f"The board on {self.serialport} is not the CAN master ({self.info.get('image')})")

    def _restart_board(self):
        """The reset pulse of boards with a USB-UART bridge. An ESP32-S3 on its own USB does not
        come back from it."""
        port = self._port_info(self.serialport)
        if port is None or port.description == "USB JTAG/serial debug unit":
            return True
        self._logger.debug("%s is silent: restarting the board", self.serialport)
        self.serialdevice.dtr = False
        self.serialdevice.rts = True
        time.sleep(0.1)
        self.serialdevice.rts = False
        return True

    @staticmethod
    def _port_info(name):
        """The entry of list_ports, also for a link such as /dev/serial/by-id/..., or None."""
        names = (name, os.path.realpath(name)) if name.startswith("/dev/") else (name,)
        return next((p for p in list_ports.comports() if p.device in names), None)

    def _is_device(self, port):
        wanted = str(self.device_id).lower()
        return port is not None and any(
            text and wanted in str(text).lower() for text in (port.serial_number, port.device, port.hwid))

    def _candidates(self):
        """The ports that may have a UC2 board, by the names the systems give to USB serial ports."""
        if sys.platform.startswith("win"):
            names, chips = ["COM"], ["CH340", "CP2102", "USB Serial"]
        elif sys.platform.startswith("darwin"):
            names = ["/dev/cu.SLAB", "/dev/cu.wchusb", "/dev/cu.usbmodem", "/dev/cu.usbserial-"]
            chips = ["CH340", "CP2102", "USB-Serial", "USB Serial"]
        else:
            names = ["/dev/ttyUSB", "/dev/ttyACM"]
            chips = ["CH340", "CP2102", "USB2.0-Serial", "USB-Serial"]
        ports = list_ports.comports()
        # With the WCH driver macOS lists a CH340/CH9102 twice, as cu.wchusbserial* (WCH) and as
        # cu.usbserial-* (Apple): use the first. Without it there is only the second.
        twice = any(p.device.startswith("/dev/cu.wchusb") for p in ports)
        for p in ports:
            if self.device_id and not self._is_device(p):
                continue
            if twice and p.device.startswith("/dev/cu.usbserial-"):
                continue
            if p.device.startswith(tuple(names)) or str(p.description).startswith(tuple(chips)):
                yield p

    # ---- Requests -----------------------------------------------------------------------

    def request(self, payload, timeout=1.0):
        """Sends a request and returns its reply. Raises Refused or NoAnswer."""
        return self.reply(self.send(payload, timeout))

    def send(self, payload, timeout=1.0, motion=None, waits=True, unless=None):
        """Writes a request and returns it without waiting.

        motion: an end follows the reply; on_line gets this object along with both.
        waits=False: nobody will look at the reply, so a refusal goes to the log.
        unless: asked right before the line is written; True: nothing is sent and None comes back.
        """
        if not self.is_connected:
            raise NoAnswer("No connection to a UC2 board")
        return self._write(payload, timeout, motion, waits, unless)

    def _write(self, payload, timeout, motion=None, waits=True, unless=None):
        with self._writing:
            if unless and unless():
                return None
            qid = next(self._qids)
            line = json.dumps({**payload, "qid": qid}).encode() + b"\n"
            if len(line) > LINE_MAX:
                raise ValueError(f"The request {payload.get('task')} has {len(line)} bytes, {LINE_MAX} fit")
            request = Request(timeout, motion, waits)
            with self._table:
                self._open[qid] = request
            try:
                self.serialdevice.write(b"\n" + line if self._unfinished else line)
                self._unfinished = False
            except serial.SerialTimeoutException as e:
                # pyserial looks at the clock after it has handed the bytes over: a computer that stood
                # still gets this although the line is on its way. Whether it is, the reply tells.
                self._unfinished = True
                self._logger.warning("%s took its time to take %s: %s", self.serialport, payload.get("task"), e)
            except Exception as e:      # unplugged; pyserial has several, by platform
                self._forget(request)
                raise NoAnswer(f"Could not write to {self.serialport}: {e}") from e
        if self.DEBUG:
            self._logger.info("> %s", line.decode().rstrip())
        if self._on_write:
            self.later(self._on_write, line.decode())
        return request

    def reply(self, request):
        """Waits for the reply of a request and returns it. Raises Refused or NoAnswer.

        Only time in which this program runs counts: a computer without free memory stood still
        for 7 s, and the reply that had long come was still unread in the port."""
        now = time.monotonic()
        still = now - request.sent      # s that do not count
        while True:
            step = min(0.1, max(0.01, self._due(request) + still - now))
            if request.replied.wait(step):
                break
            still += max(0.0, time.monotonic() - now - step)
            now = time.monotonic()
            if now >= self._due(request) + still:
                self._forget(request)
                raise NoAnswer(f"The board on {self.serialport} did not answer in {request.timeout:g} s")
        if request.reply is None:
            raise NoAnswer(f"No answer: {request.lost}")
        if not request.reply["ok"]:
            raise Refused(request.reply)
        return request.reply

    def _forget(self, request):
        """What still comes for it is too late."""
        with self._table:
            self._open = {qid: r for qid, r in self._open.items() if r is not request}

    def _due(self, request):
        """When the reply is overdue. The board works on one request after the other, so the time
        of a request starts when the one before it has its reply."""
        with self._table:
            due = self._answered_at
            for r in self._open.values():
                if r.reply is None:
                    due = max(due, r.sent) + r.timeout
                if r is request:
                    break
            return due

    def ping(self, timeout=0.5):
        """Does the board answer?"""
        try:
            return bool(self.request({"task": "/state_get"}, timeout))
        except UC2Error:
            return False

    # ---- What the board sends -----------------------------------------------------------

    def _read(self):
        rest, why = b"", "the connection was closed"
        device = self.serialdevice
        try:
            while not self._closing:
                data = device.read(device.in_waiting or 1)
                if not data:
                    continue
                self._last_byte = time.monotonic()
                *lines, rest = (rest + data).split(b"\n")
                for line in lines:
                    try:
                        self._sort(line.strip(b"\r\0 "))
                    except Exception:
                        self._logger.exception("Could not make sense of the line %s", line)
        except Exception as e:          # unplugged; pyserial has several, by platform
            if not self._closing:
                why = f"the connection to {self.serialport} is gone: {e}"
                self._logger.error("%s", why)
        self.is_connected = False
        self._lose(why)

    def _sort(self, raw):
        if not raw:
            return
        if self.DEBUG:
            self._logger.info("< %s", raw.decode(errors="replace"))
        if self._on_read:
            self.later(self._on_read, raw.decode(errors="replace"))
        try:
            line = json.loads(raw)
        except ValueError:
            line = None                 # a log line of a debug image, or from before the board started
        if raw == b"++":
            self._old = self._old or {}
        elif not isinstance(line, dict):
            pass
        elif "event" in line:
            if line["event"] == "start":
                self._lose("the board has started again")
            if line.get("lost"):
                self._logger.warning("The board could not send %s events", line["lost"])
            self._tell(line, None)
            for function in list(self._callbacks.get(line["event"], ())):
                self.later(function, line)
        elif "ok" in line or "end" in line:
            self._answer(line)
        elif isinstance(line.get("state"), dict) and "identifier_name" in line["state"]:
            state = line["state"]       # the answer of a firmware from before protocol 3
            self._old = {"image": state.get("identifier_image"), "firmware": state.get("identifier_version"),
                         "board": state.get("pindef"), "node": state.get("CAN_SLAVE")}

    def _answer(self, line):
        with self._table:
            request = self._open.get(line.get("qid"))
            if "end" not in line:
                self._answered_at = time.monotonic()
            if request and ("end" in line or request.motion is None or not line["ok"]):
                del self._open[line["qid"]]
        self._tell(line, request and request.motion)
        if request and "ok" in line:
            if not line["ok"] and not request.waits:
                self._logger.warning("%s", Refused(line))
            request.reply = line
            request.replied.set()

    def _tell(self, line, motion):
        if self.on_line:
            self.on_line(line, motion)

    def _lose(self, why):
        """Nothing will come any more for what is open."""
        with self._table:
            lost, self._open = self._open, {}
        for request in lost.values():
            if request.motion is not None:
                self._tell({"lost": why}, request.motion)
            request.lost = why
            request.replied.set()

    # ---- Callbacks ----------------------------------------------------------------------
    # They run one after the other in a thread of their own, so they may talk to the board.

    def register_callback(self, callback, event):
        """callback(line) for every event of this name (DOCS/SERIAL_PROTOCOL.md)."""
        if callback not in self._callbacks.setdefault(event, []):
            self._callbacks[event].append(callback)

    def unregister_callback(self, callback, event):
        if callback in self._callbacks.get(event, ()):
            self._callbacks[event].remove(callback)

    def setWriteCallback(self, callback):
        """callback(text) for every line written, None for no one."""
        self._on_write = callback

    def setReadCallback(self, callback):
        """callback(text) for every line read, None for no one."""
        self._on_read = callback

    def later(self, function, *args):
        """Calls a function from the thread of the callbacks."""
        self._calls.put((function, args))

    def _call_back(self, calls):
        while True:
            call = calls.get()
            if call is None:
                return
            function, args = call
            try:
                function(*args)
            except Exception:
                self._logger.exception("A callback failed: %s", function)
