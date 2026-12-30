"""The motors of a board: moves, homing and scans.

Axes are called by name or stepperid. Positions are in the units of setup_motor(), usually µm,
speeds and accelerations in steps/s and steps/s².

    motor.move({"X": 1000, "Y": 500}, speed=20000)                  goes there and waits
    move = motor.move({"Z": -5}, absolute=False, wait=False)        by -5, does not wait
    move.wait()                                                     "reached", or how else it ended
    motor.stop()                                                    from any thread, at any time
"""
import collections
import logging
import threading
import time
import typing

from .protocol import NoAnswer, Refused, UC2Error

AXES = {"A": 0, "X": 1, "Y": 2, "Z": 3, "B": 4, "C": 5, "D": 6, "E": 7, "F": 8, "G": 9}     # name: stepperid
ACCELERATION = 1000000  # steps/s², where none is given
ANSWER_S = 3.0          # for the reply to a motion: over CAN every axis takes several messages
LOOK_S = 5.0            # how often to look after a motion whose end is overdue


class AxisState(typing.NamedTuple):
    position: typing.Optional[float]    # None: its motor board has not reported yet
    moving: bool
    homed: bool                         # since the motor board started
    limit: int                          # the side that an end switch locks: -1, 0 or 1
    fresh: bool                         # False: the motor board has not reported for 2 s


class PerAxis(dict):
    """Values by stepperid. The name of the axis works as well; an axis without a value has None."""

    def __init__(self, axis_id, values=()):
        super().__init__(values)
        self._axis_id = axis_id

    def get(self, axis, default=None):
        return super().get(self._axis_id(axis), default)

    __getitem__ = get

    def __contains__(self, axis):
        return super().__contains__(self._axis_id(axis))


class Move:
    """A motion that the board has accepted.

    end: None while it runs, then "reached", "stopped", "limit", "replaced", "timeout" or "error"
        (DOCS/SERIAL_PROTOCOL.md of uc2-esp32).
    positions: where its axes came to rest; empty when a Stop came first and it was never sent.
    result: all that the board said at the end, for a scan also "frames" and "message".
    """

    def __init__(self, motor, axes, goal, seconds, on_end, on_frames, homing):
        self.axes = axes
        self.end = None
        self.positions = PerAxis(motor.axis_id)
        self.result = {}
        self._motor = motor
        self._goal = goal           # axis: steps; {}: a jog; None: a scan
        self._seconds = seconds     # how long it takes at most, as far as we know
        self._look = None           # when to ask the board next if it is over
        self._on_end = on_end
        self._on_frames = on_frames
        self._homing = homing
        self._over = threading.Event()

    def __repr__(self):
        return f"Move({self.axes}, end={self.end})"

    def wait(self, timeout=None):
        """Waits for the end and returns it.

        timeout: s; without one it waits as long as the axes move. Raises TimeoutError when they
        still do after it, and NoAnswer when the board is gone. The board is asked only when the end
        is overdue, so a loop may wait in short steps.
        """
        if self._look is None:
            self._look = time.monotonic() + self._seconds
        give_up = float("inf") if timeout is None else time.monotonic() + timeout
        while not self._over.wait(max(0.0, min(self._look, give_up) - time.monotonic())):
            if time.monotonic() < self._look:
                raise TimeoutError(f"The axes {self.axes} still move after {timeout:g} s")
            self._motor._look_after(self)
            self._look = time.monotonic() + LOOK_S
        if self.end is None:
            raise NoAnswer(f"The end of the motion is unknown: {self.result['lost']}")
        return self.end


class Motor:
    def __init__(self, parent):
        self._parent = parent
        self._serial = parent.serial
        self._logger = logging.getLogger("uc2rest")
        self.axisIds = dict(AXES)           # name: stepperid, see set_axis_ids()
        self._scale = collections.defaultdict(lambda: 1.0)      # stepperid: units per step, negative: turned round
        self._last = {}                     # stepperid: its entry of "steppers", as the board reported it last
        self._running = {}                  # stepperid: the Move that the host has started
        self._table = threading.Lock()      # _last and _running
        self._sending = threading.Lock()    # one motion after the other: works out steps, sends, has the reply
        self._stops = collections.Counter()         # stepperid: how many Stops there were
        self._callbacks = {}
        self.axis_events = collections.deque(maxlen=50)         # the latest faults of axes with an encoder
        self._axis_event_callbacks = []
        self._serial.on_line = self._on_line
        self._serial.register_callback(self.forget, "start")
        self._serial.register_callback(self._axis_event, "axis")

    # ---- Axes and units -----------------------------------------------------------------

    def setup_motor(self, axis, stepSize, direction=None):
        """stepSize: units per step. A negative one, or direction=-1, turns the axis round."""
        turned = (stepSize if direction is None else direction) < 0
        self._scale[self.axis_id(axis)] = -abs(stepSize) if turned else abs(stepSize)

    def set_axis_ids(self, ids):
        """Adds names of axes or gives them to others, e.g. {"T": 4}."""
        for name, stepperid in ids.items():
            self.axisIds[str(name).strip().upper()] = self.axis_id(int(stepperid))

    def axis_id(self, axis):
        """The stepperid of an axis, by its name or itself."""
        if isinstance(axis, str):
            stepperid = self.axisIds.get(axis.strip().upper())
            if stepperid is None:
                raise ValueError(f"Unknown axis {axis!r}; known: {', '.join(self.axisIds)}")
            return stepperid
        if not 0 <= int(axis) < len(AXES):
            raise ValueError(f"There is no axis {axis}, they go from 0 to {len(AXES) - 1}")
        return int(axis)

    def _ids(self, axes):
        return [self.axis_id(axis) for axis in (axes if isinstance(axes, (list, tuple, set, dict)) else [axes])]

    def _steps(self, axis, value):
        return int(round(value / self._scale[axis]))

    def _units(self, axis, steps):
        return steps * self._scale[axis]

    def _each(self, value, default=None):
        """A value for all axes, or {axis: value}, as a function of the stepperid."""
        if isinstance(value, dict):
            values = {self.axis_id(axis): v for axis, v in value.items()}
            return lambda axis: values.get(axis, default)
        return lambda axis: default if value is None else value

    @staticmethod
    def cartesian2corexy(x, y):
        """The two belts of a CoreXY stage for a position (https://www.corexy.com/theory.html)."""
        return (x + y) / 2 ** 0.5, (x - y) / 2 ** 0.5

    # ---- What the board reports ---------------------------------------------------------

    @property
    def position(self):
        """Where the axes are, as reported last: the board tells it 20 times a second while they move,
        and when they stand."""
        with self._table:
            return PerAxis(self.axis_id, {axis: self._units(axis, s["position"])
                                          for axis, s in self._last.items() if s.get("position") is not None})

    @property
    def moving(self):
        with self._table:
            return PerAxis(self.axis_id, {axis: axis in self._running or bool(self._last[axis].get("moving"))
                                          for axis in {*self._last, *self._running}})

    @property
    def homed(self):
        with self._table:
            return PerAxis(self.axis_id, {axis: bool(s.get("homed")) for axis, s in self._last.items()})

    def state(self, axes=None, timeout=1.0):
        """Asks the board: an AxisState for every axis it can move, or for these. A motion that is
        over by that, and whose end got lost, ends here."""
        reply = self._ask(timeout)
        wanted = None if axes is None else self._ids(axes)
        state = PerAxis(self.axis_id)
        for s in reply["steppers"]:
            axis = s["stepperid"]
            if wanted is None or axis in wanted:
                state[axis] = AxisState(
                    None if s["position"] is None else self._units(axis, s["position"]), bool(s["moving"]),
                    bool(s["homed"]), s["limit"] * (1 if self._scale[axis] > 0 else -1), bool(s["fresh"]))
        return state

    def _ask(self, timeout=1.0):
        with self._table:
            started = set(self._running.values())
        reply = self._serial.request({"task": "/motor_get"}, timeout)
        for move in started:
            self._settle(move, reply)
        return reply

    def register_callback(self, key, callback):
        """callback(positions) whenever the board has reported new ones; a key has one callback."""
        self._callbacks[key] = callback

    def _on_line(self, line, motion):
        """Every line of the board, in the thread that reads: before anybody who waits for it."""
        with self._table:
            before = {axis: s.get("position") for axis, s in self._last.items()}
            # a main board from before 2026-12-30 names the axis of a "position" event without a list
            for s in line.get("steppers") or ([line] if line.get("event") == "position" else ()):
                known = self._last.setdefault(s["stepperid"], {})
                known["position"] = s["position"]
                known["moving"] = s.get("moving", 0)    # the end of a motion does not say it: the axis stands
                if "homed" in s:
                    known["homed"] = s["homed"]
                elif motion is not None and motion._homing and s.get("end") == "reached":
                    known["homed"] = 1
            changed = before != {axis: s.get("position") for axis, s in self._last.items()}
            if motion is not None:
                self._note(line, motion)
            elif line.get("event") == "sweep":
                for axis, move in self._running.items():
                    if move._on_frames:
                        self._serial.later(move._on_frames, line["n"], [self._units(axis, steps) for steps in line["x"]])
        if changed:
            for callback in list(self._callbacks.values()):
                self._serial.later(self._report, callback)

    def _note(self, line, move):
        """The board has accepted a motion, or it is over, or lost."""
        if line.get("ok"):
            self._running.update(dict.fromkeys(move.axes, move))
        elif ("end" in line or "lost" in line) and not move._over.is_set():
            self._running = {axis: m for axis, m in self._running.items() if m is not move}
            move.end, move.result = line.get("end"), line
            move.positions.update({s["stepperid"]: self._units(s["stepperid"], s["position"])
                                   for s in line.get("steppers", ())})
            move._over.set()
            if move._on_end:
                self._serial.later(move._on_end, move)

    def _report(self, callback):
        callback(self.position)

    def forget(self, _=None):
        """The board has started again, or it is another one: where are its axes? Those on CAN report
        within a second after a start, as events."""
        with self._table:
            self._last = {}
        try:
            self.state()
        except Refused:
            pass        # a board without motors
        except NoAnswer as e:
            self._logger.warning("The positions of the axes: %s", e)

    # ---- Motion -------------------------------------------------------------------------

    def move(self, targets, speed=20000, acceleration=None, absolute=True, wait=True, timeout=None, on_end=None, unless=None):
        """Moves axes together, {axis: position}. Returns the Move.

        absolute=False: by so much, from where the axis is going at the moment or stands.
        speed, acceleration: for all axes or {axis: value}.
        wait=False: comes back when the board has accepted it. timeout: see Move.wait().
        on_end: called with the Move when it is over.
        unless: a function asked at the moment of sending; when it says True nothing is sent and the Move
            has ended as "stopped". For a program with a Stop of its own, which calls stop() after it.
        Raises Refused when the board does not start it: nothing moves then.
        """
        targets = {self.axis_id(axis): value for axis, value in targets.items()}
        speeds = {axis: int(self._each(speed, 20000)(axis)) for axis in targets}
        accelerations = {axis: int(self._each(acceleration)(axis) or ACCELERATION) for axis in targets}
        if min(speeds.values()) <= 0:
            raise ValueError("The speed of a move is above 0")

        def request():
            goal = {axis: self._steps(axis, value) for axis, value in targets.items()}
            if absolute:
                here = {axis: self._last.get(axis, {}).get("position") for axis in goal}
            else:
                goal, here = self._add(goal)
            seconds = max(abs(goal[axis] - (here[axis] or 0)) / speeds[axis] + speeds[axis] / accelerations[axis] for axis in goal)
            return goal, 1.5 * seconds + 2, {"motor": {"steppers": [
                {"stepperid": axis, "position": goal[axis], "speed": speeds[axis], "acceleration": accelerations[axis]}
                for axis in goal]}}

        move = self._start(list(targets), request, on_end, unless=unless)
        if wait:
            move.wait(timeout)
        return move

    def _add(self, distances):
        """Relative targets: from the target of the motion that runs, else from where the axis stands."""
        with self._table:
            base = {axis: (self._running[axis]._goal or {}).get(axis) for axis in distances if axis in self._running}
        if None in [base.get(axis) for axis in distances]:
            self._ask()
            with self._table:
                here = {axis: self._last.get(axis, {}).get("position") for axis in distances}
            base = {axis: here[axis] if base.get(axis) is None else base[axis] for axis in distances}
        unknown = [axis for axis in distances if base[axis] is None]
        if unknown:
            raise NoAnswer(f"The motor boards of the axes {unknown} have not reported where they are")
        return {axis: base[axis] + steps for axis, steps in distances.items()}, base

    def jog(self, speeds, acceleration=None, on_end=None, unless=None):
        """Turns axes until they are stopped, {axis: speed}; the sign of the speed is the direction."""
        speeds = {self.axis_id(axis): speed for axis, speed in speeds.items()}
        acceleration = self._each(acceleration)
        return self._start(list(speeds), lambda: ({}, LOOK_S, {"motor": {"steppers": [
            {"stepperid": axis, "isforever": 1, "speed": int(speed) * (1 if self._scale[axis] > 0 else -1),
             "acceleration": int(acceleration(axis) or ACCELERATION)} for axis, speed in speeds.items()]}}), on_end, unless=unless)

    def _start(self, axes, request, on_end, on_frames=None, unless=None):
        """Sends a motion and returns its Move once the board has accepted it.

        request(): its goal in steps, the time it takes at most, and what to send. Called when no other
        motion is being sent.
        """
        stops = sum(self._stops[axis] for axis in axes)

        def stopped():
            return sum(self._stops[axis] for axis in axes) != stops or bool(unless and unless())

        with self._sending:
            goal, seconds, payload = request()
            homing = "home" in payload
            move = Move(self, axes, goal, seconds, on_end, on_frames, homing)
            sent = self._serial.send({"task": "/home_act" if homing else "/motor_act", **payload}, ANSWER_S, motion=move, unless=stopped)
            if sent is not None:
                self._serial.reply(sent)
                return move
        with self._table:       # a Stop came after the caller had asked for this: it must not start
            self._note({"end": "stopped"}, move)
        return move

    def stop(self, axes=None):
        """Stops these axes, or all: moves, homing and scans. Returns where they stand.

        A motion that was asked for before and is not sent yet will not start.
        """
        axes = list(range(len(AXES))) if axes is None else self._ids(axes)
        for axis in axes:
            self._stops[axis] += 1
        reply = self._serial.request({"task": "/motor_act", "motor": {
            "steppers": [{"stepperid": axis, "isStop": 1} for axis in axes]}}, ANSWER_S)
        return PerAxis(self.axis_id, {s["stepperid"]: self._units(s["stepperid"], s["position"]) for s in reply["steppers"]})

    def home(self, axes, speed, direction, timeout=20, polarity=None, offset=0, hard=False, wait=True, on_end=None,
             unless=None):
        """Drives axes to their end switch and calls that place 0. Returns the Move.

        Each value is for all axes or {axis: value}. Direction and offset are those of the motor:
        setup_motor() does not turn them round.
        direction: the side of the switch, -1 or 1.
        timeout: s until it gives up; the end is "timeout" then.
        polarity: the level of the pressed switch, 0 or 1; None: as the motor board has it.
        offset: steps to go from there, away from the switch.
        hard: squares up an axis with two motors at the mechanical stop first.
        """
        speed, direction, timeout = self._each(speed), self._each(direction), self._each(timeout, 20)
        polarity, offset, hard = self._each(polarity), self._each(offset, 0), self._each(hard, False)
        axes = self._ids(axes)

        def request():
            entries = []
            for axis in axes:
                s = {"stepperid": axis, "speed": int(speed(axis)), "direction": int(direction(axis)),
                     "timeout": int(timeout(axis) * 1000), "endoffset": int(offset(axis)), "hardhome": int(bool(hard(axis)))}
                if polarity(axis) is not None:
                    s["endstoppolarity"] = int(polarity(axis))
                entries.append(s)
            cycles = 2 if any(hard(axis) for axis in axes) else 1
            seconds = cycles * max(timeout(axis) for axis in axes) + LOOK_S
            return {axis: int(offset(axis)) for axis in axes}, seconds, {"home": {"steppers": entries}}

        move = self._start(axes, request, on_end, unless=unless)
        if wait:
            move.wait()
        return move

    def _look_after(self, move):
        """The end of a motion is overdue: is it over? A computer that is busy for a second does not
        make the board "gone"."""
        self._settle(move, self._ask(LOOK_S))

    def _settle(self, move, reply):
        """The board sends the end of a motion before a reply to /motor_get that says it is over."""
        steppers = {s["stepperid"]: s for s in reply["steppers"] if s["stepperid"] in move.axes}
        if (reply["scan"] if move._goal is None else any(s["moving"] for s in steppers.values())):
            return
        if move._over.wait(0.5):        # the end was on its way
            return
        if not move._goal:
            end = "error" if move._goal is None else "stopped"
        else:
            there = all(axis in steppers and steppers[axis]["position"] is not None and
                        abs(steppers[axis]["position"] - steps) <= 1 for axis, steps in move._goal.items())
            end = "reached" if there else "error"
        self._logger.warning("The end of the motion of the axes %s did not come. By their positions it is %r", move.axes, end)
        with self._table:
            self._note({"end": end, "steppers": list(steppers.values()), "message": "the end did not come"}, move)

    # ---- Scans --------------------------------------------------------------------------

    def scan(self, xstart=None, xstep=0, nx=1, ystart=None, ystep=0, ny=1, zstart=None, zstep=0, nz=1, coordinates=None,
             tsettle=5, tExposure=50, tTrig=1, illumination=(), led=0, speed=20000, acceleration=ACCELERATION,
             zicZac=True, nonstop=False, host_trigger=False, wait=False, on_end=None, unless=None):
        """The board goes from place to place (axes X, Y and Z) and triggers the camera. Returns a Move;
        its result has "frames", the number of pictures triggered.

        Every picture also gives the event "cam" with its number (UC2Client.camera_trigger).
        A grid goes row by row in Y, in it column by column in X (odd rows backwards with zicZac), at
        each place through Z. An axis without a start and with one place stays where it is; with more
        it starts from there.
        coordinates: [{"x": 10, "y": 20, "z": 0}, ...] instead of the grid, z may be left out.
        tsettle, tTrig, tExposure: ms after the light is on, of the trigger pulse, and until the light
            goes off.
        illumination, led: brightness of the lasers 0 to 4 and of the LED array; one picture with each
            that is above 0, or one without any.
        nonstop: does not stop in a row but triggers on the way. Without light and Z.
        host_trigger: for a camera without a cable to the board. Trigger it when "cam" comes, then call
            scan_triggered(): until then the stage stands and the light is on, and tExposure begins.
        The first move that does not get where it should ends the scan, and so does a light that does
        not switch.
        """
        names = {"x": 1, "y": 2, "z": 3}        # the firmware scans with these stepperids, whatever we call them
        request = {"tPre": tsettle, "tTrig": tTrig, "tPost": tExposure, "speed": int(speed), "acceleration": int(acceleration),
                   "illumination": (list(illumination or ()) + [0] * 5)[:5], "led": int(led or 0),
                   "zicZac": int(zicZac), "nonstop": int(nonstop), "hostTrigger": int(host_trigger)}
        if coordinates:
            request["coordinates"] = [{name: self._steps(names[name], value) for name, value in place.items()}
                                      for place in coordinates]
            axes = sorted({names[name] for place in coordinates for name in place})
        else:
            axes = []
            for name, start, step, n in (("x", xstart, xstep, nx), ("y", ystart, ystep, ny), ("z", zstart, zstep, nz)):
                if start is not None:
                    request[f"{name}Start"] = self._steps(names[name], start)
                request[f"{name}Step"], request[f"n{name.upper()}"] = self._steps(names[name], step), int(n)
                if start is not None or n > 1:
                    axes.append(names[name])
        move = self._start(axes, lambda: (None, LOOK_S, {"stagescan": request}), on_end, unless=unless)
        if wait:
            move.wait()
        return move

    def scan_triggered(self, frame):
        """The host has triggered the camera for this frame of a scan with host_trigger."""
        self._serial.request({"task": "/motor_act", "stagescan": {"triggered": int(frame)}}, ANSWER_S)

    def pause_scan(self, paused=True):
        """The scan waits before its next move, with the lights off, until pause_scan(False)."""
        self._serial.request({"task": "/motor_act", "stagescan": {"paused": int(paused)}}, ANSWER_S)

    def stop_scan(self):
        """Stops the scan or the sweep that runs, and its axes."""
        for axis in range(len(AXES)):
            self._stops[axis] += 1
        self._serial.request({"task": "/motor_act", "stagescan": {"stopped": 1}}, ANSWER_S)

    def sweep(self, axis, target, speed, period_us=33333, trig_us=100, laser=None, delay_us=None, width_us=None,
              latch=True, report=16, acceleration=None, max_frames=0, on_frames=None, on_end=None, unless=None):
        """Triggers the camera every period_us while one axis moves to the target, each picture with one
        short flash. Returns a Move; its result has "frames", "camera", "flashes", "positions", "latch"
        and "strobe" (main/src/motor/StrobeSweep.h of uc2-esp32).

        on_frames(numbers, positions): called with every `report` pictures, where the axis was at each.
        laser, delay_us, width_us: the flash, delay_us after the trigger. Without the times those of
            Laser.set_strobe().
        latch: the motor board notes the position at the very moment of the trigger.
        max_frames: above 0 it takes this many pictures, also when the axis does not move.
        """
        axis = self.axis_id(axis)
        sweep = {"axis": axis, "target": self._steps(axis, target), "speed": int(speed), "periodUs": int(period_us),
                 "trigUs": int(trig_us), "laser": -1 if laser is None else int(laser), "latch": int(latch),
                 "report": int(report), "maxFrames": int(max_frames)}
        if acceleration is not None:
            sweep["acceleration"] = int(acceleration)
        if delay_us is not None and width_us is not None:
            sweep["delayUs"], sweep["widthUs"] = int(delay_us), int(width_us)
        return self._start([axis], lambda: (None, LOOK_S, {"strobesweep": sweep}), on_end, on_frames, unless)

    def has_sweep(self):
        """This firmware can do sweep()."""
        return bool(self._serial.request({"task": "/modules_get"})["modules"].get("strobesweep"))

    # ---- Settings -----------------------------------------------------------------------

    def _set(self, key, axis, **values):
        self._serial.request({"task": "/motor_act", key: {"steppers": [{"stepperid": self.axis_id(axis), **values}]}})

    def set_motor_enable(self, enable=None, enableauto=None):
        """enable: the drivers of the motors on or off. enableauto: off while a motor stands."""
        settings = {"isen": enable, "isenauto": enableauto}
        self._serial.request({"task": "/motor_act", **{key: int(value) for key, value in settings.items() if value is not None}})

    def set_hard_limits(self, axis, enabled=True, polarity=None):
        """The end switches stop this axis in every motion, not only in homing.
        polarity: the level of the pressed switch, 0 or 1; None: as it is."""
        self._set("hardlimits", axis, enabled=int(enabled), **({} if polarity is None else {"polarity": int(polarity)}))

    def clear_hard_limit(self, axis):
        """Frees the side that an end switch has locked. The axis can also just move away from it."""
        self._set("hardlimits", axis, clear=1)

    def set_joystick_direction(self, axis, inverted=False):
        """The gamepad drives this axis the other way round."""
        self._set("joystickdir", axis, inverted=int(inverted))

    def lock_joystick(self, locked=True):
        """The gamepad at the main board moves nothing, until lock_joystick(False) or a restart of the
        board. Without the lock it moves only the axes that we do not move."""
        self._serial.request({"task": "/motor_act", "joysticklock": int(locked)})

    def set_speed_multiplier(self, axis, multiplier=1):
        """How fast the gamepad drives this axis."""
        self._set("speedmult", axis, multiplier=multiplier)

    def set_position(self, axis, position=0):
        """Calls the place where the axis stands `position`. Only on the USB port of the board that has
        the motor."""
        axis = self.axis_id(axis)
        self._set("setpos", axis, posval=self._steps(axis, position))
        self.state()

    def set_tmc_parameters(self, axis=0, msteps=None, rms_current=None, sgthrs=None, semin=None, semax=None, blank_time=None, toff=None):
        """The motor driver of an axis: microsteps, current in mA, and values of its data sheet (TMC2209)."""
        values = {"msteps": msteps, "rms_current": rms_current, "sgthrs": sgthrs, "semin": semin, "semax": semax,
                  "blank_time": blank_time, "toff": toff}
        self._serial.request({"task": "/tmc_act", "axis": self.axis_id(axis),
                              **{key: value for key, value in values.items() if value is not None}})

    def get_tmc_parameters(self, axis=0):
        """What set_tmc_parameters() sets, as the driver has it. Only on the USB port of the board that
        has the motor, the others refuse it."""
        reply = self._serial.request({"task": "/tmc_get", "axis": self.axis_id(axis)})
        return {"rms_current": reply["rmscurr"], **{key: reply[key] for key in ("msteps", "sgthrs", "semin", "semax", "blank_time", "toff")}}

    # ---- Axes with an encoder -----------------------------------------------------------
    # Everything here is in motor steps. The values are objects of the CANopen dictionary of the
    # motor board, which the master reads and writes for us: node is the CAN id of the board, axis
    # the sub-index there, 1 on a board with one motor. A board without an encoder gives the
    # defaults instead of an exception.

    # AXIS OD indices (mirror lib/uc2_od + tools/canopen registry, base 0x2040)
    _AXIS_MEASURED_STEPS        = 0x2040
    _AXIS_POSITION_ERROR_STEPS  = 0x2041
    _AXIS_MODE                  = 0x2042
    _AXIS_HEALTH                = 0x2043
    _AXIS_FAULT                 = 0x2044
    _AXIS_RESET                 = 0x2045
    _AXIS_CALIBRATED            = 0x2046
    _AXIS_REFERENCED            = 0x2047
    _AXIS_CALIBRATE             = 0x2048
    _AXIS_COUNTS_PER_STEP_Q16   = 0x2049
    _AXIS_BACKLASH_STEPS        = 0x204A
    _AXIS_RAW_COUNTS            = 0x204B

    _AXIS_MODE_NAMES  = {0: "OPEN_LOOP", 1: "MONITOR", 2: "CORRECT", 3: "SERVO"}
    _AXIS_HEALTH_NAMES = {0: "OK", 1: "DEGRADED", 2: "FAULT"}
    _AXIS_FAULT_NAMES = {0: "NONE", 1: "STALL", 2: "LOST_STEPS", 3: "DIVERGENCE",
                         4: "TIMEOUT", 5: "CAL_INVALID", 6: "CAL_FAILED", 7: "ENC_NOISE"}
    _AXIS_RESET_POLICIES = {"TRUST_ENCODER": 1, "TRUST_STEPS": 2, "FORCE_REHOME": 3}

    def _axis_sdo(self, node, index, sub, op, ctype="i32", value=None, timeout=2):
        """Reads (op "r") or writes ("w") one of these objects. The value, or True after writing;
        None when the board does not have it or does not answer."""
        sdo = {"node": int(node), "index": int(index), "sub": int(sub), "op": op, "type": ctype}
        if op == "w":
            sdo["value"] = int(value)
        try:
            reply = self._serial.request({"task": "/can_act", "sdo": sdo}, timeout)
        except UC2Error as e:
            self._logger.debug("Object %#06x of node %s: %s", index, node, e)
            return None
        return True if op == "w" else reply.get("value")

    def _axis_event(self, event):
        self.axis_events.append(dict(event, time=time.time()))
        for callback in list(self._axis_event_callbacks):
            callback(event)

    def register_axis_event_callback(self, callback):
        """callback(event) for every fault of an axis: "node", "axis", "fault", "posErrSteps", ..."""
        if callback not in self._axis_event_callbacks:
            self._axis_event_callbacks.append(callback)

    def unregister_axis_event_callback(self, callback):
        if callback in self._axis_event_callbacks:
            self._axis_event_callbacks.remove(callback)

    def setAxisMode(self, node, mode, axis=1):
        """Set the closed-loop mode of a motor-slave axis.

        :param node: CAN node id of the motor slave
        :param mode: 0/1/2/3 or "OPEN_LOOP"/"MONITOR"/"CORRECT"/"SERVO"
        :param axis: OD sub-index (the slave's motor axis id, usually 1)
        :return: True on success, False otherwise (never raises)
        """
        if isinstance(mode, str):
            inv = {v: k for k, v in self._AXIS_MODE_NAMES.items()}
            mode = inv.get(mode.upper(), 0)
        ok = self._axis_sdo(node, self._AXIS_MODE, axis, "w", "u8", int(mode))
        return ok is True

    def getAxisFeedback(self, node, axis=1):
        """Read a motor-slave axis's live feedback (all values in STEPS).

        :return: dict with commandedSteps, measuredSteps, positionErrorSteps,
            mode, health, fault (ints + *_name), calibrated, referenced,
            rawCounts. When the firmware has no encoder support the read fails
            and OPEN_LOOP / zero-error defaults are returned; never raises.
        """
        measured = self._axis_sdo(node, self._AXIS_MEASURED_STEPS, axis, "r", "i32")
        if measured is None:
            # No encoder / no axis support — uniform, non-raising default.
            return {"commandedSteps": 0, "measuredSteps": 0, "positionErrorSteps": 0,
                    "mode": 0, "mode_name": "OPEN_LOOP", "health": 0, "health_name": "OK",
                    "fault": 0, "fault_name": "NONE", "calibrated": False,
                    "referenced": False, "rawCounts": 0}
        posErr    = self._axis_sdo(node, self._AXIS_POSITION_ERROR_STEPS, axis, "r", "i32") or 0
        mode      = self._axis_sdo(node, self._AXIS_MODE, axis, "r", "u8") or 0
        health    = self._axis_sdo(node, self._AXIS_HEALTH, axis, "r", "u8") or 0
        fault     = self._axis_sdo(node, self._AXIS_FAULT, axis, "r", "u8") or 0
        calibrated = self._axis_sdo(node, self._AXIS_CALIBRATED, axis, "r", "u8") or 0
        referenced = self._axis_sdo(node, self._AXIS_REFERENCED, axis, "r", "u8") or 0
        rawCounts = self._axis_sdo(node, self._AXIS_RAW_COUNTS, axis, "r", "i32") or 0
        return {
            "commandedSteps": int(measured) - int(posErr),
            "measuredSteps": int(measured),
            "positionErrorSteps": int(posErr),
            "mode": int(mode), "mode_name": self._AXIS_MODE_NAMES.get(int(mode), "?"),
            "health": int(health), "health_name": self._AXIS_HEALTH_NAMES.get(int(health), "?"),
            "fault": int(fault), "fault_name": self._AXIS_FAULT_NAMES.get(int(fault), "?"),
            "calibrated": bool(calibrated), "referenced": bool(referenced),
            "rawCounts": int(rawCounts),
        }

    def resetAxis(self, node, policy="TRUST_ENCODER", axis=1):
        """Clear a latched fault and re-establish the axis origin.

        :param policy: "TRUST_ENCODER"|"TRUST_STEPS"|"FORCE_REHOME" or 1/2/3
        :return: True on success (never raises)
        """
        if isinstance(policy, str):
            policy = self._AXIS_RESET_POLICIES.get(policy.upper(), 1)
        ok = self._axis_sdo(node, self._AXIS_RESET, axis, "w", "u8", int(policy))
        return ok is True

    def getAxisCalibration(self, node, axis=1):
        """Read the persisted calibration of a motor-slave axis.

        :return: dict with countsPerStepQ16 (signed Q16.16), backlashSteps,
            calibrated. None fields default to 0/False; never raises.
        """
        cps = self._axis_sdo(node, self._AXIS_COUNTS_PER_STEP_Q16, axis, "r", "i32")
        backlash = self._axis_sdo(node, self._AXIS_BACKLASH_STEPS, axis, "r", "i32")
        calibrated = self._axis_sdo(node, self._AXIS_CALIBRATED, axis, "r", "u8")
        return {
            "countsPerStepQ16": int(cps) if cps is not None else 0,
            "countsPerStep": (int(cps) / 65536.0) if cps is not None else 0.0,
            "backlashSteps": int(backlash) if backlash is not None else 0,
            "calibrated": bool(calibrated) if calibrated is not None else False,
        }

    def calibrateAxis(self, node, axis=1, wait=True, timeout=30, **params):
        """Trigger the firmware sign/scale/backlash calibration routine.

        The routine runs ON the slave (it moves the motor through probe moves);
        `params` are accepted for API forward-compatibility but the firmware
        currently uses its built-in defaults. With ``wait=True`` this polls until
        the axis reports calibrated (or ``timeout`` s) and returns the resulting
        calibration dict; otherwise returns {"status": "triggered"}.
        """
        ok = self._axis_sdo(node, self._AXIS_CALIBRATE, axis, "w", "u8", 1)
        if ok is not True:
            return {"status": "error", "error": "calibration trigger failed (no encoder?)"}
        if not wait:
            return {"status": "triggered"}
        start = time.time()
        while time.time() - start < timeout:
            cal = self.getAxisCalibration(node, axis)
            fb = self.getAxisFeedback(node, axis)
            if cal["calibrated"] or fb["fault_name"] in ("CAL_FAILED",):
                cal["status"] = "ok" if cal["calibrated"] else "failed"
                cal["fault"] = fb["fault_name"]
                return cal
            time.sleep(0.5)
        return {"status": "timeout"}

    # ---- DC motors of the XIAO microscopy board -----------------------------------------
    # github.com/youseetoo/openuc2-seeed-xiaos3-microscopy-board: two H-bridges, stepperid 0 and 1.
    # It has the same /motor_act, but there "speed" is the PWM duty (0 to 1023) and "position" the
    # time in ms, whose sign is the direction. move() and jog() compute with steps: use these.
    DC_BOARD = "xiao_microscopy_board"

    def is_dc_board(self):
        return str(self._serial.info.get("board", "")).startswith(self.DC_BOARD)

    def run_dc(self, axis="A", duty=1023, on_time_ms=None):
        """Runs a DC motor and comes back at once.

        axis: "A" or "X".
        duty: -1023 to 1023, negative runs backwards, 0 stops the motor.
        on_time_ms: the board stops the motor after this time; None: runs until run_dc(axis, 0).
        A later call replaces one that runs. Raises RuntimeError on any other board, where the same
        command would move a stage.
        """
        axis = self.axis_id(axis)
        duty = round(duty)
        if axis > 1:
            raise ValueError(f"The XIAO microscopy board has the motors 0 and 1, not {axis}")
        if abs(duty) > 1023:
            raise ValueError(f"The duty {duty} is not within -1023 to 1023")
        if not self.is_dc_board():
            raise RuntimeError("DC motors need the openUC2 XIAO microscopy board, this is another board")
        sign = (1 if duty >= 0 else -1) * (1 if self._scale[axis] > 0 else -1)
        stepper = {"stepperid": axis, "speed": abs(duty), "position": 0}
        if duty and on_time_ms is None:
            stepper.update(isforever=1, position=sign)
        elif duty:
            stepper["position"] = sign * abs(round(on_time_ms))
        self._serial.request({"task": "/motor_act", "motor": {"steppers": [stepper]}})

    def get_dc(self, axis="A"):
        """{"on_time_ms": how long the motor ran since the board started, negative backwards,
        "isDone": False while it runs}"""
        axis = self.axis_id(axis)
        for s in self._serial.request({"task": "/motor_get"})["steppers"]:
            if s["stepperid"] == axis:
                return {"on_time_ms": s["position"] * (1 if self._scale[axis] > 0 else -1), "isDone": not s["moving"]}
        return None
