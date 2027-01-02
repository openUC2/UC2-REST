"""A UC2 board without hardware, to use in place of a serial port:

    UC2Client(serialport="mock")                    a FRAME master with the axes A, X, Y and Z
    UC2Client(serialport=SimulatedBoard(...))       one that a test sets up and looks into

It answers as DOCS/SERIAL_PROTOCOL.md of uc2-esp32 says. Motions take distance / speed, homing
finds the end switches, and a scan goes from place to place and sends its events.
"""
import json
import math
import threading
import time

from .protocol import PROTOCOL

# What a FRAME master can do. Most of it is only answered with ok, see SimulatedBoard.answers.
TASKS = {f"/{name}" for name in (
    "state_act state_get motor_act motor_get home_act can_act modules_get resetnv route_get route_set "
    "laser_act laser_get ledarr_act ledarr_get galvo_act galvo_get gpio_act gpio_get digitalin_get "
    "digitalout_act i2c_act i2c_get fan_act fan_get heat_act heat_get temp_act temp_get display_act "
    "display_get ptz_act ptz_get tmc_act tmc_get message_get bt_scan bt_connect bt_disconnect bt_remove "
    "bt_paireddevices").split()}
HOST_S = 5.0            # so long a scan waits for a host that triggers the camera
TELL_S = 0.2            # between two events with the positions of axes that move


class _Refusal(Exception):
    """error, message"""


class _Motion:
    """One axis on its way."""

    def __init__(self, start, goal, speed, word, group):
        self.start, self.goal, self.speed = start, goal, speed
        self.word = word                # how it ends when it gets there
        self.group = group              # None: the gamepad moves it
        self.since = time.monotonic()
        self.over = self.since + abs(goal - start) / speed

    def at(self, now):
        if now >= self.over:
            return self.goal
        return self.start + math.copysign(self.speed * (now - self.since), self.goal - self.start)


class _Axis:
    def __init__(self):
        self.position = 0               # steps, where it stood last
        self.switches = [-20000, 1000000]       # where its end switches close
        self.guarded = False            # they also stop a move ("hardlimits")
        self.limit = 0
        self.homed = False
        self.motion = None

    def now(self):
        return round(self.motion.at(time.monotonic())) if self.motion else self.position


class _Group:
    """The axes of one request; it is over when all of them are."""

    def __init__(self, qid, axes):
        self.qid = qid                  # None: a move of the scan
        self.ends = dict.fromkeys(axes)

    def word(self):
        return next((end for end in self.ends.values() if end != "reached"), "reached")


class SimulatedBoard:
    port = "mock"
    timeout = 0.1

    def __init__(self, protocol=PROTOCOL, role="master", axes=(0, 1, 2, 3)):
        """protocol None: a firmware from before protocol 3."""
        self.protocol, self.role = protocol, role
        self.axes = {axis: _Axis() for axis in axes}
        self.nodes = dict.fromkeys((10, 11, 12, 13, 30, 60), PROTOCOL)      # axis A is on 10, X on 11, ...
        # task: what it answers besides ok, or a function of the request
        self.answers = {"/modules_get": {"modules": {"strobesweep": 1}}}
        self.requests = []      # every request it got
        self.dropped = 0        # lines that were no JSON
        self.silent = False     # answers nothing
        self.estop = False
        self.dtr = self.rts = True
        self._changed = threading.Condition(threading.RLock())
        self._in, self._out = b"", b""
        self._gone = False
        self._scan = None
        self._locked = False    # "joysticklock"
        self._told = {axis: (0, 0) for axis in axes}        # what the last event said: position, moving
        self._tell = 0.0        # when the next one may come

    def __repr__(self):
        return f"SimulatedBoard({self.role}, protocol {self.protocol})"

    # ---- The port -----------------------------------------------------------------------

    @property
    def in_waiting(self):
        with self._changed:
            self._run()
            return len(self._out)

    def read(self, size=1):
        give_up = time.monotonic() + self.timeout
        with self._changed:
            while True:
                due = self._run()
                if self._gone:
                    raise OSError("the board was unplugged")
                now = time.monotonic()
                if self._out or now >= give_up:
                    data, self._out = self._out[:size], self._out[size:]
                    return data
                self._changed.wait(max(0.0, min(due, give_up) - now))

    def write(self, data):
        with self._changed:
            if self._gone:
                raise OSError("the board was unplugged")
            self._run()
            *lines, self._in = (self._in + data).split(b"\n")
            for line in lines:
                if line.strip():
                    try:
                        request = json.loads(line)
                    except ValueError:
                        self.dropped += 1
                        continue
                    self._take(request)
            self._changed.notify_all()
        return len(data)

    def flush(self):
        pass

    def close(self):
        with self._changed:
            self._in, self._out = b"", b""

    # ---- What a test does to it ---------------------------------------------------------

    def event(self, name, **fields):
        """The board sends this event."""
        with self._changed:
            self._send({"event": name, **fields})
            self._changed.notify_all()

    def restart(self):
        with self._changed:
            for axis in self.axes.values():
                axis.position, axis.homed, axis.limit, axis.motion = 0, False, 0, None
            self._scan, self._locked = None, False
            self.event("start")

    def unplug(self):
        with self._changed:
            self._gone = True
            self._changed.notify_all()

    def drive(self, axis, position, speed=math.inf, bridge=False):
        """The gamepad moves an axis, unless the host has it.
        bridge: the gamepad is at another board on the bus, which asks nobody."""
        with self._changed:
            motion = self.axes[axis].motion
            if not bridge and (self._locked or self._scan or (motion and motion.group)):
                return
            self._start(axis, position, speed, "reached", None)
            self._run()
            self._changed.notify_all()

    # ---- Lines --------------------------------------------------------------------------

    def _send(self, line):
        self._out += json.dumps(line).encode() + b"\n"

    def _take(self, request):
        self.requests.append(request)
        if self.silent:
            return
        if self.protocol is None:
            state = {"identifier_name": "UC2_Feather", "identifier_image": "esp32_UC2_canopen_master_release.bin",
                     "identifier_version": "v2026.1.0", "pindef": "UC2_canopen_master"}
            self._out += b"++\n"
            self._send({"state": state, "qid": request["qid"]})
            self._out += b"--\n"
            return
        try:
            reply = {"ok": 1, **self._answer(request)}
        except _Refusal as refusal:
            reply = {"ok": 0, "error": refusal.args[0], "message": refusal.args[1]}
        self._send({"qid": request["qid"], **reply})

    def _answer(self, request):
        task = request["task"]
        if task in self.answers:
            answer = self.answers[task]
            return answer(request) if callable(answer) else answer
        if task == "/state_get":
            return {"uc2": self.protocol, "firmware": "simulated", "image": "simulated", "board": "simulated",
                    "role": self.role, "node": 1, "node_default": 1, "mac": "AA:BB:CC:DD:EE:FF",
                    "uptime": 1, "heap": 100000, "dropped": self.dropped}
        if task == "/motor_get":
            return {"scan": int(self._scan is not None),
                    "steppers": [self._state(axis) for axis in self.axes]}
        if task == "/motor_act":
            return self._motor(request)
        if task == "/home_act":
            return self._home(request)
        if task == "/laser_act" and "strobe" in request:
            return {"strobe": {"supported": 1, "enabled": request["strobe"]["enable"]}}
        if task == "/can_act" and request.get("scan"):
            scan = [{"canId": node, "uc2": number, "status": 0, "statusStr": "idle",
                     "fwVersion": "simulated", "fwImage": "simulated"} if number else
                    {"canId": node, "status": 1, "statusStr": "unreachable"}
                    for node, number in self.nodes.items()]
            return {"master": {"canId": 1, "uc2": self.protocol, "fwVersion": "simulated"},
                    "scan": scan, "count": len(scan)}
        if task not in TASKS:
            raise _Refusal("unknown_task", f"this image has no {task}")
        return {}

    # ---- Motion -------------------------------------------------------------------------

    def _there(self, axis):
        """The motor board of an axis answers."""
        return self.role != "master" or self.nodes.get(10 + axis) == PROTOCOL

    def _state(self, axis):
        a = self.axes[axis]
        there = self._there(axis)
        return {"stepperid": axis, "position": a.now() if there else None, "moving": int(a.motion is not None),
                "homed": int(a.homed), "limit": a.limit, "fresh": int(there)}

    def _check(self, axes, scan=False):
        for axis in axes:
            if axis not in self.axes:
                raise _Refusal("bad_request", f"there is no axis {axis}")
        if self.estop:
            raise _Refusal("estop", "the emergency stop is pressed")
        if self._scan and not scan:
            raise _Refusal("busy", "a scan is running")
        for axis in axes:
            if not self._there(axis):
                raise _Refusal("unreachable", f"axis {axis}: node {10 + axis} does not answer")

    def _move(self, targets, speeds, qid, scan=False):
        """targets: axis: position, +-inf for a jog"""
        self._check(targets, scan)
        for axis, target in targets.items():
            side = (target > self.axes[axis].now()) - (target < self.axes[axis].now())
            if side and self.axes[axis].limit == side:
                raise _Refusal("limit", f"axis {axis} stands on the end switch of its {'plus' if side > 0 else 'minus'} side")
        group = _Group(qid, targets)
        for axis, target in targets.items():
            a = self.axes[axis]
            low, high = a.switches if a.guarded else (-math.inf, math.inf)
            goal = min(max(target, low), high)
            self._start(axis, goal, speeds[axis], "reached" if goal == target else "limit", group)
        return group

    def _start(self, axis, goal, speed, word, group):
        a = self.axes[axis]
        if a.motion:
            self._finish(axis, "replaced")
        a.motion = _Motion(a.position, goal, speed, word, group)
        if goal != a.position:
            a.limit = 0         # it leaves the switch

    def _finish(self, axis, word):
        a = self.axes[axis]
        group, homing = a.motion.group, a.motion.word == "home"
        a.position, a.motion = a.now(), None
        if word == "home":
            word = "reached"
        a.limit = 0
        if homing and word == "reached":
            a.switches = [place - a.position for place in a.switches]
            a.position, a.homed = 0, True
        elif a.guarded:
            a.limit = (a.position >= a.switches[1]) - (a.position <= a.switches[0])
        if group is None:
            return
        group.ends[axis] = word
        if None in group.ends.values():
            return
        if group.qid is not None:
            self._end(group.qid, group.word(), group.ends)
        elif self._scan:
            self._scan_on(group.word())

    def _end(self, qid, word, ends, **fields):
        """ends: axis: its own word, None in a scan"""
        steppers = [{"stepperid": axis, "position": self.axes[axis].now(), **({"end": end} if end else {})}
                    for axis, end in ends.items()]
        self._send({"qid": qid, "end": word, **fields, "steppers": steppers})

    def _stop(self, axes):
        axes = [axis for axis in axes if axis in self.axes]
        if self._scan and set(axes) & set(self._scan["axes"]):
            scan, self._scan = self._scan, None
            for axis in scan["axes"]:
                if self.axes[axis].motion:
                    self._finish(axis, "stopped")
            self._end(scan["qid"], "stopped", dict.fromkeys(scan["axes"]), **scan["fields"])
        for axis in axes:
            if self.axes[axis].motion:
                self._finish(axis, "stopped")
        for axis in axes:
            if not self._there(axis):
                raise _Refusal("unreachable", f"axis {axis} did not confirm the stop")
        return {"steppers": [{"stepperid": axis, "position": self.axes[axis].position} for axis in axes]}

    def _motor(self, request):
        if "joysticklock" in request:
            self._locked = bool(request["joysticklock"])
        for key in ("hardlimits", "setpos"):
            for s in request.get(key, {}).get("steppers", ()):
                a = self.axes[s["stepperid"]]
                if key == "setpos":
                    if self.role == "master":
                        raise _Refusal("bad_request", "only on the port of the board that has the motor")
                    a.position = s["posval"]
                elif s.get("clear"):
                    a.limit = 0
                elif "enabled" in s:
                    a.guarded = bool(s["enabled"])
        for key, run in (("stagescan", self._stage_scan), ("strobesweep", self._sweep)):
            if key in request:
                if "paused" in request[key]:
                    if self._scan:
                        self._scan["paused"] = bool(request[key]["paused"])
                    return {}
                if "triggered" in request[key]:
                    if self._scan and self._scan.get("asked") == request[key]["triggered"]:
                        self._scan.update(asked=None, due=time.monotonic())
                    return {}
                if request[key].get("stopped"):
                    return self._stop(self._scan["axes"]) if self._scan else {}
                return run(request["qid"], request[key])
        steppers = request.get("motor", {}).get("steppers", ())
        stops = [s["stepperid"] for s in steppers if s.get("isStop")]
        moves = [s for s in steppers if not s.get("isStop") and ("position" in s or s.get("isforever"))]
        if stops and moves:
            raise _Refusal("bad_request", "a stop and a move in one request")
        if stops:
            return self._stop(stops)
        if moves:
            for s in moves:
                if not s.get("speed") or (s["speed"] < 0 and not s.get("isforever")):
                    raise _Refusal("bad_request", f"axis {s['stepperid']}: a move needs a \"speed\" above 0")
                if not s.get("isabs", 1):
                    raise _Refusal("bad_request", f"axis {s['stepperid']}: a \"position\" is absolute, \"isabs\": 0 is gone")
            self._move({s["stepperid"]: math.copysign(math.inf, s["speed"]) if s.get("isforever") else s["position"]
                        for s in moves}, {s["stepperid"]: abs(s["speed"]) for s in moves}, request["qid"])
        return {}

    def _home(self, request):
        steppers = request["home"]["steppers"]
        self._check([s["stepperid"] for s in steppers])
        group = _Group(request["qid"], [s["stepperid"] for s in steppers])
        for s in steppers:
            if s.get("endoffset", 0) * s["direction"] > 0:
                raise _Refusal("bad_request", f"axis {s['stepperid']}: \"endoffset\" would drive it back into its home switch")
        for s in steppers:
            self.axes[s["stepperid"]].homed = False
            here = self.axes[s["stepperid"]].now()
            switch = self.axes[s["stepperid"]].switches[s["direction"] > 0]
            reach = s["speed"] * s["timeout"] / 1000
            if abs(switch - here) <= reach:
                self._start(s["stepperid"], switch, s["speed"], "home", group)
            else:
                self._start(s["stepperid"], here + math.copysign(reach, s["direction"]), s["speed"], "timeout", group)
        return {}

    # ---- Scans --------------------------------------------------------------------------

    def _stage_scan(self, qid, s):
        places = list(self._places(s))
        lights = [({"task": "/laser_act", "LASERid": i, "LASERval": value}, {"task": "/laser_act", "LASERid": i, "LASERval": 0})
                  for i, value in enumerate(s.get("illumination", ())) if value > 0]
        if s.get("led", 0) > 0:
            lights.append(({"task": "/ledarr_act", "led": {"action": "fill", **dict.fromkeys("rgb", s["led"])}},
                           {"task": "/ledarr_act", "led": {"action": "off"}}))
        fields = {"frames": 0}

        def switch(request):
            answer = self._answer(request) if request else {}
            if "error" in answer:
                raise _Refusal("error", answer["message"])

        def steps():        # yields a place to go to, or seconds to wait
            for place in places:
                while self._scan["paused"]:
                    yield 0.01
                if (yield place) != "reached":
                    return
                for on, off in lights or [(None, None)]:
                    switch(on)
                    yield s.get("tPre", 0) / 1000
                    frame = fields["frames"]
                    fields["frames"] += 1
                    self._send({"event": "cam", "frame": frame})
                    if s.get("hostTrigger"):
                        self._scan["asked"] = frame
                        yield HOST_S
                        if self._scan["asked"] is not None:
                            raise _Refusal("error", f"the host did not trigger the camera for frame {frame}")
                    yield (s.get("tTrig", 1) + s.get("tPost", 0)) / 1000
                    switch(off)

        return self._scan_start(qid, {axis for place in places for axis in place}, s.get("speed", 20000), steps(), fields)

    def _places(self, s):
        names = {"x": 1, "y": 2, "z": 3}
        if s.get("coordinates"):
            for place in s["coordinates"]:
                yield {names[name]: place[name] for name in place}
            return
        first = {name: s.get(f"{name}Start", self.axes[axis].now()) for name, axis in names.items() if axis in self.axes}
        count = {name: max(1, s.get(f"n{name.upper()}", 1)) for name in names}
        for iy in range(count["y"]):
            for ix in range(count["x"]):
                column = count["x"] - 1 - ix if s.get("zicZac", 1) and iy % 2 else ix
                for iz in range(count["z"]):
                    index = {"x": column, "y": iy, "z": iz}
                    yield {names[name]: first[name] + index[name] * s.get(f"{name}Step", 0) for name in first
                           if count[name] > 1 or f"{name}Start" in s}

    def _sweep(self, qid, s):
        axis = s["axis"]
        period = s.get("periodUs", 33333) / 1e6
        fields = {"frames": 0, "camera": 0, "flashes": -1, "positions": 0, "latch": int(bool(s.get("latch"))), "strobe": 0}

        def steps():
            start = self.axes[axis].now()
            frames = int(abs(s["target"] - start) / s["speed"] / period) + 1
            if s.get("maxFrames"):
                frames = min(frames, s["maxFrames"])
            yield {axis: s["target"]}
            way = math.copysign(s["speed"] * period, s["target"] - start)
            self._send({"event": "sweep", "n": list(range(1, frames + 1)),
                        "x": [round(start + i * way) for i in range(frames)]})
            fields.update(frames=frames, camera=frames, positions=frames)

        return self._scan_start(qid, {axis}, s["speed"], steps(), fields)

    def _scan_start(self, qid, axes, speed, steps, fields):
        self._check(axes)
        self._scan = {"qid": qid, "axes": sorted(axes), "speed": speed, "steps": steps, "fields": fields,
                      "due": time.monotonic(), "word": "reached", "paused": False}
        return {}

    def _scan_on(self, word=None):
        """The next step of the scan. word: how its move ended"""
        scan = self._scan
        scan["word"] = word or scan["word"]
        scan["due"] = math.inf
        try:
            step = next(scan["steps"]) if word is None else scan["steps"].send(word)
            if isinstance(step, dict):
                self._move(step, dict.fromkeys(step, scan["speed"]), None, scan=True)
            else:
                scan["due"] = time.monotonic() + step
            return
        except StopIteration:
            pass
        except _Refusal as refusal:
            scan["word"] = "limit" if refusal.args[0] == "limit" else "error"
            scan["fields"]["message"] = refusal.args[1]
        self._scan = None
        if scan["word"] != "reached":       # an earlier move may still run
            self._stop(scan["axes"])
        self._end(scan["qid"], scan["word"], dict.fromkeys(scan["axes"]), **scan["fields"])

    def _tell_positions(self):
        """The event with the axes that moved since the last one. Returns when the next is due."""
        now = {axis: (a.now(), int(a.motion is not None)) for axis, a in self.axes.items() if self._there(axis)}
        moved = {axis: at for axis, at in now.items() if at != self._told[axis]}
        if moved and self.protocol and time.monotonic() >= self._tell:
            self._told.update(moved)
            self._tell = time.monotonic() + TELL_S
            self._send({"event": "position", "steppers": [
                {"stepperid": axis, "position": position, "moving": moving} for axis, (position, moving) in moved.items()]})
            moved = {}
        return self._tell if moved or any(moving for _, moving in now.values()) else math.inf

    def _run(self):
        """Does everything that is due. Returns when the next thing is."""
        while True:
            due = [(a.motion.over, axis) for axis, a in self.axes.items() if a.motion]
            if self._scan:
                due.append((self._scan["due"], -1))
            when, axis = min(due, default=(math.inf, -1))
            if when > time.monotonic():
                return min(when, self._tell_positions())
            if axis == -1:
                self._scan_on()
            else:
                self._finish(axis, self.axes[axis].motion.word)
