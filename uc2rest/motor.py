import numpy as np
import collections
import threading
import time
import json


gTIMEOUT = 100 # seconds to wait for a response from the ESP32

# Firmware stepper ids (uc2-esp32 enum Stepper): A=0, X=1, Y=2, Z=3, B..G=4..9.
# 10 = MOTOR_AXIS_COUNT on CAN masters; ids >= 4 are usually CAN satellites (/route_set).
AXIS_NAMES = ("A", "X", "Y", "Z", "B", "C", "D", "E", "F", "G")

class Motor(object):

    # indicate if there is any motion happening
    isRunning = False

    def __init__(self, parent=None):
        self._parent = parent

        # do we have a coreXY setup?
        self.isCoreXY = False

        # Every per-axis array is indexed by firmware stepperid.
        self.nMotors = len(AXIS_NAMES)
        self.homed = {}        # stepperid -> the board's "homed" flag of the last /motor_get
        # axis name -> stepperid; add or remap names with set_axis_ids()
        self.axisIds = {name: i for i, name in enumerate(AXIS_NAMES)}
        # ids that stop() without an axis addresses. The firmware does not bounds-check
        # stepperid on every build, so never send ids nobody has commanded.
        self._usedIds = set(range(4))
        self.lastDirection = np.zeros((self.nMotors))
        self.backlash = np.zeros((self.nMotors))
        self.stepSize = np.ones((self.nMotors))       # physical units per step, > 0
        self.minPos = np.full(self.nMotors, -np.inf)  # soft limits from setup_motor (informational)
        self.maxPos = np.full(self.nMotors, np.inf)
        self.currentDirection = np.zeros((self.nMotors))
        # Last position per stepperid (physical units): what the board reported, or the target
        # of a move sent since. positionKnown[i] is False until the board reported motor i (a
        # push or a /motor_get answer); until then currentPosition[i] is 0 plus the moves sent,
        # not where the motor is (the board keeps its position over a client restart).
        self.currentPosition = np.zeros((self.nMotors))
        self.positionKnown = np.zeros(self.nMotors, dtype=bool)
        # Serializes storing reported positions and calling the position callbacks, so the
        # callbacks see them in the order they were stored (serial thread vs. caller threads).
        self._positionLock = threading.RLock()

        # Per-axis hardware-direction sign (+1 or -1).
        # Applied internally at the firmware boundary: outbound commands are
        # multiplied by this sign before being sent, and inbound positions are
        # multiplied by this sign before being reported. This lets callers keep
        # a consistent physical/user coordinate frame while motor.py absorbs
        # any wiring polarity flips. Configured via setup_motor() (either via
        # an explicit `direction` argument or by passing a negative stepSize).
        self.direction = np.ones((self.nMotors), dtype=np.int8)

        self.DEFAULT_ACCELERATION = 1000000

        # register a callback function for the motor status on the serial loop
        if hasattr(self._parent, "serial"):
            self._parent.serial.register_callback(self._callback_motor_status, pattern="steppers")
            # Register callback for stagescan completion signal: {"stagescan":{},"qid":0,"success":1}
            self._parent.serial.register_callback(self._callback_stagescan_complete, pattern="stagescan")
            # Register callback for async closed-loop axis fault events (design v2):
            # {"axisEvent":{"axis":n,"fault":"STALL","posErrSteps":-142,...}}
            self._parent.serial.register_callback(self._callback_axis_event, pattern="axisEvent")
            # Strobed sweep reports/completion: {"strobesweep":{"n":[..],"x":[..]}} / {"strobesweep":true,...}
            self._parent.serial.register_callback(self._callback_strobesweep, pattern="strobesweep")
            # /modules_get answers carry no qid, so they are caught by pattern
            self._parent.serial.register_callback(self._callback_modules, pattern="modules")
        # announce a function that is called when we receive a position update through the callback
        self._callbackPerKey = {}
        self.nCallbacks = 10
        self._callbackPerKey = self.init_callback_functions(nCallbacks=self.nCallbacks) # only one is used for now
        print(self._callbackPerKey)
        
        # Stage scan completion state
        self._stagescan_complete = False
        self._stagescan_callbacks = []  # List of callbacks to call when stagescan completes
        # Closed-loop axis fault event listeners (design v2, WP9)
        self._axis_event_callbacks = []  # called with the fault dict on STALL/LOST_STEPS/…
        self.axis_events = collections.deque(maxlen=50)  # the latest axis fault events
        self.last_move_fault = None  # axisEvent that ended the last blocking move, else None
        # Strobed sweep state
        self._strobesweep_callbacks = []
        self._strobesweep_axis = 1
        self._strobesweep_running = False
        self._isDcBoard = False     # see is_dc_board()
        self._modules = None
        self._modules_event = threading.Event()
        # move motor to wake them up #FIXME: Should not be necessary!
        #self.move_stepper(steps=(1,1,1,1), speed=(1000,1000,1000,1000), is_absolute=(False,False,False,False))
        #self.move_stepper(steps=(-1,-1,-1,-1), speed=(1000,1000,1000,1000), is_absolute=(False,False,False,False))

    def init_callback_functions(self, nCallbacks=10):
        ''' initialize the callback functions '''
        _callbackPerKey = {}
        self.nCallbacks = nCallbacks
        for i in range(nCallbacks):
            _callbackPerKey[i] = []
        return _callbackPerKey
            
    def _callback_motor_status(self, data):
        ''' cast the json in the form:
        {
        "qid":	0,
        "steppers":	[{
                "stepperid":	1,
                "position":	1000,
                "isDone":	1
            }]
        }
        into the position array of the motors '''
        try:
            reported = {}
            for stepper in data["steppers"]:
                # Intermediate status frames during a move carry only
                # {stepperid, isDone} with no "position" key — skip them instead
                # of raising KeyError 'position' (which previously aborted the
                # whole callback and left currentPosition stale).
                if "position" not in stepper:
                    continue
                stepperID = stepper["stepperid"]
                if not 0 <= stepperID < self.nMotors:
                    continue
                # Hardware returns raw steps in firmware frame; convert to physical units
                # in user frame: phys = hw_steps * stepSize * direction. The direction sign
                # hides any wiring polarity flip from the caller.
                reported[stepperID] = (
                    stepper["position"]
                    * self.stepSize[stepperID]
                    * self.direction[stepperID]
                )
            if reported:
                self._store_positions(reported)
        except Exception as e:
            print("Error in _callback_motor_status: ", e)

    def _store_positions(self, positions, only_unknown=False):
        '''Store positions the board reported ({stepperid: physical units}) and call every
        position callback with a copy of currentPosition. ``only_unknown``: keep the ids the
        board reported before (a /motor_get answer may be older than a push stored meanwhile).'''
        with self._positionLock:
            if only_unknown:
                positions = {i: v for i, v in positions.items() if not self.positionKnown[i]}
                if not positions:
                    return
            for stepperID, value in positions.items():
                self.currentPosition[stepperID] = value
                self.positionKnown[stepperID] = True
            snapshot = self.currentPosition.copy()
            for callback in list(self._callbackPerKey.values()):
                if callable(callback):
                    try:
                        callback(snapshot)  # array indexed by stepperid
                    except Exception as e:
                        print("Error in a position callback: ", e)

    def _callback_stagescan_complete(self, data):
        """
        Callback for stagescan completion signal from firmware.
        
        Expected JSON format:
        {
            "stagescan": {},
            "qid": 0,
            "success": 1
        }
        
        Args:
            data: JSON data dictionary from firmware
        """
        try:
            # Check if this is a completion signal (success key present)
            if "success" in data:
                self._stagescan_complete = True
                success = data.get("success", 0)
                self._parent.logger.debug(f"Stage scan complete signal received: success={success}")
                
                # Call all registered completion callbacks
                for callback in self._stagescan_callbacks:
                    try:
                        callback(data)
                    except Exception as e:
                        self._parent.logger.error(f"Error in stagescan completion callback: {e}")
            else:
                self._parent.logger.debug("Received stagescan data without completion signal.")
        except Exception as e:
            print(f"Error in _callback_stagescan_complete: {e}")

    def register_stagescan_callback(self, callback):
        """
        Register a callback function to be called when stagescan completes.
        
        Args:
            callback: Function to call with completion data
        """
        if callback not in self._stagescan_callbacks:
            self._stagescan_callbacks.append(callback)
    
    def unregister_stagescan_callback(self, callback):
        """
        Unregister a stagescan completion callback.
        
        Args:
            callback: Function to unregister
        """
        if callback in self._stagescan_callbacks:
            self._stagescan_callbacks.remove(callback)

    def reset_stagescan_complete(self):
        """Reset the stagescan completion flag."""
        self._stagescan_complete = False
    
    def is_stagescan_complete(self):
        """Check if stagescan has completed."""
        return self._stagescan_complete

    def wait_for_stagescan_complete(self, timeout=300):
        """
        Wait for stagescan to complete with timeout.
        
        Args:
            timeout: Maximum time to wait in seconds
            
        Returns:
            True if completed, False if timeout
        """
        start_time = time.time()
        while not self._stagescan_complete:
            if time.time() - start_time > timeout:
                return False
            time.sleep(0.1)
        return True

    def register_callback(self, key, callbackfct):
        ''' register a position callback under any key (e.g. a stage name); every registered
        callback is called with a copy of the position array, indexed by stepperid, whenever
        the board reports positions. Entries with positionKnown False are not positions. '''
        self._callbackPerKey[key] = callbackfct

    # ========================================================================
    # Closed-loop / encoder feedback (design v2, WP9)
    #
    # All values are in STEPS — do NOT convert to µm here; µm conversion stays
    # in the higher-level ImSwitch code. Every method is safe when the firmware
    # lacks encoder support: it returns sensible defaults and never raises.
    #
    # The firmware exposes per-axis feedback in the CANopen AXIS OD block
    # (0x2040-0x204B) on each motor slave, addressed as (node, sub-index). The
    # sub-index is the slave's motor axis id (usually 1). Reach it through the
    # master's generic SDO bridge (/can_act {"sdo":{...}}).
    # ========================================================================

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
        """Low-level SDO read/write to a slave AXIS OD entry via the master.

        Returns the integer value on a successful read, True on a successful
        write, and None on any failure (never raises), so callers can degrade
        gracefully when the firmware has no encoder/axis support.
        """
        sdo = {"node": int(node), "index": int(index), "sub": int(sub),
               "op": op, "type": ctype}
        if op == "w":
            sdo["value"] = int(value)
        payload = {"task": "/can_act", "sdo": sdo}
        try:
            resp = self._parent.post_json("/can_act", payload, getReturn=True,
                                          timeout=timeout, nResponses=1)
        except Exception as e:
            self._parent.logger.debug(f"axis SDO transport error: {e}")
            return None
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            return None
        return True if op == "w" else resp.get("value", None)

    def _callback_axis_event(self, data):
        """Serial callback for async axis fault events from firmware:
        {"axisEvent":{"axis":n,"fault":"STALL","posErrSteps":-142,
                      "commandedSteps":..,"measuredSteps":..,"node":..}}
        Forwards the inner fault dict to every registered listener so ImSwitch
        can react to STALL / LOST_STEPS / DIVERGENCE during long acquisitions.
        """
        try:
            event = data.get("axisEvent", data) if isinstance(data, dict) else data
            if isinstance(event, dict):
                self.axis_events.append(dict(event, time=time.time()))
            for callback in list(self._axis_event_callbacks):
                try:
                    callback(event)
                except Exception as e:
                    self._parent.logger.error(f"Error in axis event callback: {e}")
        except Exception as e:
            print(f"Error in _callback_axis_event: {e}")

    @staticmethod
    def _axis_fault_in(replies):
        """The axisEvent dict among a blocking request's replies, else None."""
        if not isinstance(replies, list):
            return None
        for reply in replies:
            if isinstance(reply, dict) and isinstance(reply.get("axisEvent"), dict):
                return reply["axisEvent"]
        return None

    def register_axis_event_callback(self, callback):
        """Register a callback invoked with the fault dict on every axis event."""
        if callback not in self._axis_event_callbacks:
            self._axis_event_callbacks.append(callback)

    def unregister_axis_event_callback(self, callback):
        """Unregister a previously registered axis-event callback."""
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


    def setTrigger(self, axis="X", pin=1, offset=0, period=1):
        # {"task": "/motor_act", "setTrig": {"steppers": [{"stepperid": 1, "trigPin": 1, "trigOff":0, "trigPer":1}]}}
        axis = self.axis_id(axis)
        path = "/motor_act"
        payload = {
            "task": path,
            "setTrig":{
                "steppers": [
                {
                 "stepperid": axis,
                 "trigPin": pin,
                 "trigOff": offset,
                 "trigPer": period
                 }]
            }}
        r = self._parent.post_json(path, payload)
        return r

    # {"task": "/motor_act", "stagescan": {"nStepsLine": 50, "dStepsLine": 1, "nTriggerLine": 1, "nStepsPixel": 50, "dStepsPixel": 1, "nTriggerPixel": 1, "delayTimeStep": 10, "stopped": 0, "nFrames": 50}}"}}
    def startStageScanning(self, nStepsLine=100, dStepsLine=1, nTriggerLine=1, nStepsPixel=100, dStepsPixel=1, nTriggerPixel=1, delayTimeStep=10, nFrames=5, isBlocking = False):
        """Start a firmware-driven XY stage scan.

        .. warning:: **Raw hardware-step values.**
            All step parameters (``dStepsLine``, ``dStepsPixel``) are forwarded
            to the firmware without applying the per-axis direction sign, because
            the scan API does not carry explicit axis labels and the firmware
            assigns axes internally.  Callers that have configured an inverted
            axis via :meth:`setup_motor` must negate the relevant ``dSteps*``
            argument themselves before calling this method.
        """
        path = "/motor_act"
        payload = {
            "task": path,
            "stagescan":{
                "nStepsLine": nStepsLine,
                "dStepsLine": dStepsLine,
                "nTriggerLine": nTriggerLine,
                "nStepsPixel": nStepsPixel,
                "dStepsPixel": dStepsPixel,
                "nTriggerPixel": nTriggerPixel,
                "delayTimeStep": delayTimeStep,
                "stopped": 0,
                "nFrames": nFrames
            }}
        r = self._parent.post_json(path, payload, getReturn=isBlocking)
        return r

    def stopStageScanning(self):
        self.startStageScanning(stopped=1)

    def setIsCoreXY(self, isCoreXY = False):
        self.isCoreXY = isCoreXY

    def setMotorAxisOrder(self, order=[0,1,2,3]):
        ''' legacy: order[i] is the stepperid of axis A, X, Y, Z (i = 0..3) '''
        self.set_axis_ids(dict(zip(("A", "X", "Y", "Z"), order)))

    def set_axis_ids(self, ids):
        ''' add or remap axis names, e.g. {"T": 4} or {"X": 5}; names are case-insensitive '''
        for name, stepperid in ids.items():
            self.axisIds[str(name).strip().upper()] = self.axis_id(int(stepperid))

    def axis_id(self, axis):
        ''' firmware stepperid of an axis name ("X", "B", ...) or id (int) '''
        if isinstance(axis, str):
            name = axis.strip().upper()
            if name not in self.axisIds:
                raise ValueError(f"Unknown axis {axis!r}; known: {', '.join(self.axisIds)}")
            return self.axisIds[name]
        stepperid = int(axis)
        if not 0 <= stepperid < self.nMotors:
            raise ValueError(f"stepperid {stepperid} out of range 0-{self.nMotors - 1}")
        return stepperid

    xyztTo1230 = axis_id  # legacy name

    # { "task": "/motor_act", "focusscan": { "zStart": 0, "zStep": 50, "nZ": 20, "tPre": 80, "tTrig": 20, "tPost": 0, "led": 0, "illumination": [0, 255, 0, 0], "speed": 20000, "acceleration": 1000000, "qid": 42 }}
    def startFocusScanning(self, zStart=0, zStep=50, nZ=20, tPre=80, tTrig=20, tPost=0, led=0, illumination=[0, 255, 0, 0], speed=20000, acceleration=1000000, qid=42):
        path = "/motor_act"
        payload = {
            "task": path,
            "focusscan": {
                "zStart": zStart,
                "zStep": zStep,
                "nZ": nZ,
                "tPre": tPre,
                "tTrig": tTrig,
                "tPost": tPost,
                "led": led,
                "illumination": illumination,
                "speed": speed,
                "acceleration": acceleration,
                "qid": qid
            }
        }
        r = self._parent.post_json(path, payload)
        return r
    
    def stopFocusScanning(self):
        path = "/motor_act"
        payload = {
            "task": path,
            "focusscan": {
                "stopped": 1
            }
        }
        r = self._parent.post_json(path, payload)
        return r
    '''################################################################################################################################################
    HIGH-LEVEL Functions that rely on basic REST-API functions
    ################################################################################################################################################'''
    def setup_motor(self, axis, minPos, maxPos, stepSize, backlash, direction=None):
        """Configure one motor axis.

        The ``stepSize`` is stored internally as a positive magnitude (physical
        units per step). The wiring polarity is tracked separately in
        ``self.direction[stepperid]`` so the user/physical coordinate frame stays
        consistent in both directions of communication.

        Parameters
        ----------
        axis : str or int
            Axis name ("A", "X", "Y", "Z", "B" ... "G" or one added with
            set_axis_ids) or firmware stepperid.
        minPos, maxPos : float
            Soft limits in physical (user-frame) units.
        stepSize : float
            Physical units per step. A negative value is interpreted as a
            request to flip the hardware direction for this axis (equivalent
            to passing ``direction=-1``) and is split into magnitude + sign.
        backlash : float
            Backlash in hardware steps (sign handled internally).
        direction : int or None, optional
            Explicit hardware-direction sign (+1 or -1). If ``None`` it is
            derived from the sign of ``stepSize`` (default +1).
        """
        # Split sign from magnitude. An explicit `direction` always wins;
        # otherwise the sign of stepSize is consumed and stepSize becomes
        # a positive scale factor.
        if direction is None:
            sign = -1 if stepSize < 0 else 1
        else:
            sign = -1 if direction < 0 else 1

        axisIdx = self.axis_id(axis)
        self.direction[axisIdx] = sign
        self.stepSize[axisIdx] = abs(stepSize)
        self.minPos[axisIdx] = minPos
        self.maxPos[axisIdx] = maxPos
        self.backlash[axisIdx] = backlash

    def set_backlash(self, axis, backlash):
        """Set the per-axis backlash (in hardware steps) used as a reversal overshoot.

        ``axis`` may be a name (\"X\", \"B\", ...) or a stepperid.
        The value is stored in :attr:`backlash` and consumed by
        :meth:`move_stepper`, which adds ``direction * backlash`` extra steps
        whenever the axis changes direction, taking up the mechanical slack so the
        stage still reaches the commanded target. Pass ``0`` to disable
        compensation for that axis. Typically fed from a camera-based backlash
        measurement (microns) after converting to steps with the axis step size.
        """
        idx = self.axis_id(axis)
        self.backlash[idx] = backlash
        return float(self.backlash[idx])

    def get_backlash(self, axis):
        """Return the per-axis backlash (in hardware steps)."""
        return float(self.backlash[self.axis_id(axis)])

    def signed_step_size(self, axis):
        """Return stepSize * direction for an axis.

        This combines the magnitude scale (µm/step) with the wiring-polarity
        sign into a single signed scalar, preserving the behaviour that existed
        before the direction field was introduced (when callers passed a
        negative stepSize to setup_motor() to flip polarity).

        Parameters
        ----------
        axis : str or int
            Axis name (\"X\", \"B\", ...) or stepperid.

        Returns
        -------
        float
            Positive if the axis is not inverted, negative if it is.
            ``phys = hw_steps * signed_step_size(axis)``
            ``hw_steps = phys / signed_step_size(axis)``
        """
        idx = self.axis_id(axis)
        return self.stepSize[idx] * int(self.direction[idx])

    def cartesian2corexy(self, x, y):
        # convert cartesian coordinates to coreXY coordinates
        # https://www.corexy.com/theory.html
        x1 = (x+y)/np.sqrt(2)
        y1 = (x-y)/np.sqrt(2)
        return x1, y1

    def move_x(self, steps=0, speed=1000, acceleration=None, is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        if self.isCoreXY:
            # have to turn two motors to move in X direction
            xTemp, yTemp =  self.cartesian2corexy(steps, 0)
            return self.move_xy(steps=(xTemp, yTemp), speed=(speed,speed), is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)
        else:
            return self.move_axis_by_name(axis="X", steps=steps, speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_y(self, steps=0, speed=1000, acceleration=None,  is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        if self.isCoreXY:
            # have to turn two motors to move in Y direction
            xTemp, yTemp =  self.cartesian2corexy(0,steps)
            return self.move_xy(steps=(xTemp, yTemp), speed=(speed,speed), is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)
        else:
            return self.move_axis_by_name(axis="Y", steps=steps, speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_z(self, steps=0, speed=1000, acceleration=None,  is_blocking=False, is_absolute=False, is_dualaxis = False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        if is_dualaxis:
            return self.move_az(steps=(steps, steps), speed=(speed,speed), acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)
        else:
            return self.move_axis_by_name(axis="Z", steps=steps, speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_a(self, steps=0, speed=1000, acceleration=None, is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        return self.move_axis_by_name(axis="A", steps=steps, speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_xyz(self, steps=(0,0,0), speed=(1000,1000,1000), acceleration=None, is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        if acceleration is None:
            acceleration = self.DEFAULT_ACCELERATION
        return self.move_axes(dict(zip("XYZ", steps)), speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_xy(self, steps=(0,0), speed=(1000,1000), acceleration=None, is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        if acceleration is None and not self.isCoreXY:
            acceleration = 100000
        return self.move_axes(dict(zip("XY", steps)), speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_az(self, steps=(0,0), speed=(1000,1000), acceleration=None, is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        return self.move_axes(dict(zip("AZ", steps)), speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_xyza(self, steps=(0,0,0,0), speed=(1000,1000,1000,1000), acceleration=None, is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        ''' steps, speed, acceleration in the order A, X, Y, Z '''
        return self.move_axes(dict(zip("AXYZ", steps)), speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_axis_by_name(self, axis="X", steps=100, speed=1000, acceleration=None, is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        ''' move one axis, given by name ("X", "B", ...) or stepperid '''
        return self.move_axes({axis: steps}, speed=speed, acceleration=acceleration, is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_axes(self, steps, speed=1000, acceleration=None, is_blocking=False, is_absolute=False, is_enabled=True, timeout=gTIMEOUT, is_reduced=False):
        '''
        Move several axes in one command.
        steps: {axis: value}, axis = name ("X", "B", ...) or stepperid; value in physical units.
        speed, acceleration: one value for all axes, a sequence in the order of steps, or {axis: value}.
        Relative moves leave axes with 0 steps alone.
        '''
        axes = list(steps)

        def spread(values, fill):
            if isinstance(values, dict):
                values = [values[a] for a in axes]
            out = [fill] * self.nMotors
            if values is None or np.isscalar(values):
                values = [values] * len(axes)
            for axis, value in zip(axes, values):
                out[self.axis_id(axis)] = value
            return out

        _steps = np.array(spread(list(steps.values()), 0), dtype=float)
        _speed = spread(speed, 0)
        if not is_absolute:
            _speed = [0 if s == 0 else v for s, v in zip(_steps, _speed)]
        return self.move_stepper(_steps, speed=_speed, acceleration=spread(acceleration, None), is_blocking=is_blocking, is_absolute=is_absolute, is_enabled=is_enabled, timeout=timeout, is_reduced=is_reduced)

    def move_forever(self, speed=(0,0,0,0), is_stop=False, is_blocking=False):
        '''
        Run axes at constant speed until stopped.
        speed: {axis: speed} (axis = name or stepperid), or legacy (A, X, Y, Z) / (A, X, Y), or one value for A/X/Y/Z.
        {"task":"/motor_act", "motor": {"steppers": [{"stepperid": 3, "isforever": 1, "speed": 2000}]}}
        '''
        if not isinstance(speed, dict):
            if np.isscalar(speed):
                speed = (speed,) * 4
            speed = dict(zip("AXYZ", speed))
        motorPropList = []
        for axis, value in speed.items():
            i = self.axis_id(axis)
            self._usedIds.add(i)
            # Apply per-axis direction sign so that a user-frame positive speed
            # moves the stage in the user-positive direction even on inverted axes.
            motorPropList.append({"stepperid": i,
                                  "isforever": int(not is_stop),
                                  "speed": int(value) * int(self.direction[i])})

        path = "/motor_act"
        payload = {
            "task":path,
            "motor":
            {
                "steppers": motorPropList
            }
        }

        r = self._parent.post_json(path, payload, timeout=0, getReturn=is_blocking)
        return r

    def stop(self, axis=None):
        ''' stop one axis, a list of axes, or (None) A/X/Y/Z and every axis commanded so far '''
        if axis is None:
            ids = sorted(self._usedIds)
        elif isinstance(axis, (list, tuple)):
            ids = [self.axis_id(a) for a in axis]
        else:
            ids = [self.axis_id(axis)]

        motorPropList = [{"stepperid": i, "isstop": True} for i in ids]

        path = "/motor_act"
        payload = {
            "task":path,
            "motor":
            {
                "steppers": motorPropList
            }
        }
        # ensure that nothing blocks this command!
        if self.isRunning:
            self._parent.serial.breakCurrentCommunication()
        r = self._parent.post_json(path, payload, getReturn=False, timeout=0)
        return r

    # ========================================================================
    # DC motors: the openUC2 XIAO microscopy board
    # (github.com/youseetoo/openuc2-seeed-xiaos3-microscopy-board, from 2026-12-08)
    #
    # Two H-bridges, stepperid 0 and 1. The board speaks the same /motor_act, but there
    # "speed" is the PWM duty (0..1023) and "position" the on-time in ms, whose sign is the
    # direction. move_stepper()/move_forever() compute with steps: their timeouts are wrong
    # here and move_forever() cannot run backwards. Use run_dc() and get_dc().
    # ========================================================================
    DC_BOARD_PINDEF = "xiao_microscopy_board"

    def is_dc_board(self):
        '''True when this client's board is the XIAO microscopy board (read from /state_get;
        a positive answer is remembered).'''
        if not self._isDcBoard:
            info = self._parent.state.get_firmware_info(timeout=1)
            self._isDcBoard = str(info.get("pindef", "")).startswith(self.DC_BOARD_PINDEF)
        return self._isDcBoard

    def run_dc(self, axis="A", duty=1023, on_time_ms=None, timeout=1):
        '''
        Run a DC motor of the XIAO microscopy board; returns at once.
        axis: "A"/0 or "X"/1.
        duty: PWM duty -1023..1023, negative runs backwards, 0 stops the motor.
        on_time_ms: the board itself stops the motor after this time; None runs until
            run_dc(axis, 0). A later call replaces a running one.
        Returns True when the board acknowledged the command, False when no answer came.
        Raises RuntimeError on any other board, where the same command would move a stage axis
        by on_time_ms steps.
        '''
        i = self.axis_id(axis)
        if i > 1:
            raise ValueError(f"the XIAO microscopy board has motors 0 and 1, not {i}")
        duty = int(round(duty))
        if abs(duty) > 1023:
            raise ValueError(f"duty {duty} outside -1023..1023")
        if not self.is_dc_board():
            raise RuntimeError("DC motor commands need the openUC2 XIAO microscopy board; "
                               "this is another board, or it does not answer")
        sign = (1 if duty >= 0 else -1) * int(self.direction[i])
        stepper = {"stepperid": i, "speed": abs(duty), "position": 0}
        if duty != 0 and on_time_ms is None:
            stepper.update(isforever=1, position=sign)
        elif duty != 0:
            stepper["position"] = sign * abs(int(round(on_time_ms)))
        self._usedIds.add(i)
        r = self._parent.post_json("/motor_act", {"task": "/motor_act", "motor": {"steppers": [stepper]}},
                                   getReturn=True, nResponses=1, timeout=timeout,
                                   accept=lambda x: isinstance(x, dict) and x.get("success") == 1)
        return isinstance(r, list)

    def get_dc(self, axis="A", timeout=1):
        '''{"on_time_ms": signed ms the motor ran since the board started, "isDone": False while
        it runs} of a DC motor of the XIAO microscopy board, or None when no answer came.'''
        i = self.axis_id(axis)
        reply = self._post_motor_get({"task": "/motor_get"}, timeout)
        for s in reply.get("motor", {}).get("steppers", []):
            if s.get("stepperid") == i and "position" in s:
                return {"on_time_ms": s["position"] * int(self.direction[i]), "isDone": bool(s.get("isDone", 1))}
        return None

    def compute_travel_time(self, steps, max_speed, acceleration):
        import math
        """
        Calculate approximate travel time for a stepper motor 
        with trapezoidal velocity profile.

        steps       : total distance in steps
        max_speed   : maximum speed in steps/second
        acceleration: acceleration in steps/second^2
        """
        # Distance to accelerate from 0 to max_speed:
        dist_accel = (max_speed ** 2) / (2.0 * acceleration)

        # If distance is too short to reach max speed -> triangular profile
        if steps < 2 * dist_accel:
            # T = 2 * sqrt( distance / acceleration )
            return 2.0 * math.sqrt(steps / acceleration)
        else:
            # Time to accelerate to max_speed
            t_accel = max_speed / acceleration
            # Distance spent accelerating
            d_accel = dist_accel
            # Distance spent decelerating (same as accelerating)
            d_decel = dist_accel
            # Remaining distance at constant speed
            d_const = steps - d_accel - d_decel
            # Time at constant speed
            t_const = d_const / max_speed
            # Total time
            return t_accel + t_const + t_accel



    def move_stepper(self, steps=(0,0,0,0), speed=(1000,1000,1000,1000), is_absolute=(False,False,False,False), timeout=gTIMEOUT, acceleration=(None, None, None, None), is_blocking=True, is_enabled=True, is_reduced=False):
        '''
        This tells the motor to run at a given speed for a specific number of steps; Multiple motors can run simultaneously

        Every argument is indexed by stepperid (A=0, X=1, Y=2, Z=3, B..G=4..9). Shorter
        sequences are padded; a single value applies to the first len(steps) ids.
        Positions are in physical units (see setup_motor). Prefer move_axes() for named axes.
        '''
        n = self.nMotors
        nGiven = len(steps)

        def pad(values, fill):
            values = [values] * nGiven if values is None or np.isscalar(values) else list(values)
            return values + [fill] * (n - len(values))

        steps = np.array(pad(steps, 0), dtype=float)
        speed = pad(speed, 0)
        acceleration = pad(acceleration, None)

        # determine the axis to operate
        axisToMove = [i for i in range(n) if abs(speed[i]) > 0]
        if not axisToMove:
            return "{'return':-1}"
        if np.isscalar(is_absolute):
            isAbsoluteArray = np.zeros(n, dtype=bool)
            isAbsoluteArray[axisToMove] = bool(is_absolute)
        else:
            isAbsoluteArray = np.array(pad(is_absolute, False), dtype=bool)

        # Store the target position in physical units BEFORE conversion to hardware steps
        targetPositionPhysical = steps.copy()

        # Convert from physical (user-frame) units to firmware (hardware-frame) steps.
        # Apply the per-axis direction sign so wiring polarity is hidden from callers:
        #   hw_steps = phys / |stepSize| * direction
        # (For relative moves this flips the requested delta; for absolute targets it
        # flips the absolute position the firmware should drive to.)
        steps = steps * self.direction / self.stepSize

        # detect change in direction and compute distances in HARDWARE STEPS for travel time calculation
        absoluteDistances_steps = np.zeros(n)
        for iMotor in axisToMove:
            if isAbsoluteArray[iMotor]:
                # hardware-frame direction of travel, same convention as relative moves
                currentSteps = self.currentPosition[iMotor] / self.stepSize[iMotor] * self.direction[iMotor]
                self.currentDirection[iMotor] = np.sign(steps[iMotor] - currentSteps)
                absoluteDistances_steps[iMotor] = abs(steps[iMotor] - currentSteps)
            else:
                self.currentDirection[iMotor] = np.sign(steps[iMotor])
                absoluteDistances_steps[iMotor] = abs(steps[iMotor])

            if self.currentDirection[iMotor] != 0 and self.lastDirection[iMotor] != self.currentDirection[iMotor]:
                # we want to overshoot a bit (backlash is in steps, so apply AFTER conversion to steps)
                steps[iMotor] = steps[iMotor] + self.currentDirection[iMotor]*self.backlash[iMotor]
                if not isAbsoluteArray[iMotor]:
                    absoluteDistances_steps[iMotor] = abs(steps[iMotor])
                self.lastDirection[iMotor] = self.currentDirection[iMotor]

        # Speed and acceleration are already in firmware step units (the same raw
        # values sent to the device), and absoluteDistances_steps is in hardware
        # steps too, so the time estimate is unit-consistent WITHOUT any stepSize
        # division. Find the axis that will take the longest.
        max_travel_time = 0
        for iMotor in axisToMove:
            accel = abs(acceleration[iMotor]) if acceleration[iMotor] else 20000  # safe default (firmware steps/s^2)
            if absoluteDistances_steps[iMotor] > 0:
                max_travel_time = max(max_travel_time, self.compute_travel_time(
                    absoluteDistances_steps[iMotor], abs(speed[iMotor]), accel))

        # Set timeout based on calculated travel time (add 2 seconds safety margin)
        if max_travel_time > 0:
            timeout = np.uint8(abs(timeout) > 0) * (max_travel_time + 2)
        else:
            timeout = np.uint8(abs(timeout) > 0) * 3  # Minimum 3 seconds if no movement detected

        # only consider those actions that are necessary
        motorPropList = []
        for iMotor in axisToMove:
            if not (isAbsoluteArray[iMotor] or abs(steps[iMotor]) > 0):
                continue
            # if we are absolute and the last target position is the same as the current one, we don't need to move
            # Compare in physical units: targetPositionPhysical vs currentPosition (only a
            # position the board reported: an unknown one is 0, which skipped moves to 0)
            if isAbsoluteArray[iMotor] and self.positionKnown[iMotor] and \
                    abs(targetPositionPhysical[iMotor] - self.currentPosition[iMotor]) < 1:
                if self._parent.serial.DEBUG: self._parent.logger.debug(f"Motor {iMotor} is already at target position {targetPositionPhysical[iMotor]}")
                continue
            accel = acceleration[iMotor] if acceleration[iMotor] is not None else self.DEFAULT_ACCELERATION
            motorPropList.append({"stepperid": iMotor,
                                  "position": int(round(steps[iMotor])),
                                  "speed": int(speed[iMotor]),
                                  "isabs": int(isAbsoluteArray[iMotor]),
                                  "isaccel": 1,
                                  "isen": int(is_enabled),
                                  "redu": int(is_reduced),
                                  "accel": int(accel),
                                  "acceleration": int(accel)})
            self._usedIds.add(iMotor)
        if len(motorPropList)==0:
            return "{'return':-1}"
        path = "/motor_act"
        payload = {
            "task":path,
            "motor":
            {
                "steppers": motorPropList
            }
        }

        # Update currentPosition to track expected position in physical (user-frame) units.
        # ``steps`` is in hardware/firmware frame at this point, so we convert back with
        #   phys = hw_steps * stepSize * direction
        with self._positionLock:
            for iMotor in axisToMove:
                physical = steps[iMotor] * self.stepSize[iMotor] * self.direction[iMotor]
                if isAbsoluteArray[iMotor]:
                    self.currentPosition[iMotor] = physical
                else:
                    self.currentPosition[iMotor] = self.currentPosition[iMotor] + physical

        # drive motor
        self.isRunning = True
        is_blocking =  is_blocking and self._parent.serial.is_connected
        timeout = timeout if is_blocking else 0
        if self._parent.serial.use_qid_done:
            nResponses = 1  # QID mode: firmware handles completion tracking
        else:
            nResponses = len(payload["motor"]["steppers"]) + 1
        # if we get a return, we will receive the latest position feedback from the driver  by means of the axis that moves the longest
        expectedPosition = self.currentPosition.copy()  # callbacks overwrite currentPosition while we wait
        if is_blocking and timeout > 0:
            # The firmware sometimes acknowledges a short move ({"isDone":0}) but
            # never sends the final {"isDone":1} / {"state":"done"} (seen on
            # 3-step Z moves). Waiting for the full timeout then stalls the
            # caller for seconds. Wait only about as long as the move should
            # take; if no completion arrives, ask the controller where the axes
            # are and return as soon as they sit at their targets.
            expected_wait = min(timeout, 1.5 * max_travel_time + 0.5)
            r = self._parent.post_json(path, payload, getReturn=True, timeout=expected_wait, nResponses=nResponses)
            if isinstance(r, str) and expected_wait < timeout:
                movedIDs = [m["stepperid"] for m in motorPropList]
                if self._wait_until_at_target(movedIDs, timeout - expected_wait, expectedPosition):
                    if self._parent.serial.DEBUG:
                        self._parent.logger.debug(f"No completion message for {movedIDs}; position poll confirms target reached")
                    r = [{"qid": -1, "state": "done", "source": "position_poll"}]
            if isinstance(r, list):
                self._verify_reported_positions([m["stepperid"] for m in motorPropList], expectedPosition)
            # Firmware with encoder feedback ends a move that stalls or loses
            # steps with an {"axisEvent":{...,"qid":<this move>}}; it arrives
            # among this request's replies (uc2-esp32 feat/collision-detector-cap).
            self.last_move_fault = self._axis_fault_in(r)
            if self.last_move_fault:
                self._parent.logger.warning(f"Move ended by an axis fault: {self.last_move_fault}")
        else:
            r = self._parent.post_json(path, payload, getReturn=is_blocking, timeout=timeout, nResponses=nResponses)

        # Reset busy flag
        self.isRunning = False

        return r

    def _post_motor_get(self, payload, timeout, ids=None):
        '''Send a /motor_get and return its answer (a dict), or {} when none came: frames that
        only share its qid (position pushes) are skipped, see _is_motor_get_reply.'''
        accept = lambda x: self._is_motor_get_reply(x, ids)
        try:
            r = self._parent.post_json("/motor_get", payload, getReturn=True, nResponses=1, timeout=timeout,
                                       accept=accept)
        except TypeError:       # a parent without the accept argument: take the first frame, but check it
            r = self._parent.post_json("/motor_get", payload, getReturn=True, nResponses=1, timeout=timeout)
        if isinstance(r, dict):
            r = [r]
        if not isinstance(r, list):     # "communication interrupted by timeout ...", "Failed to Send"
            return {}
        return next((x for x in r if accept(x)), {})

    def _read_firmware_positions(self, timeout=1):
        '''{stepperid: physical position} from /motor_get, or {} if no reply.'''
        reply = self._post_motor_get({"task": "/motor_get", "position": True}, timeout)
        # stepSize is indexed by stepperid (stepSizeA/X/Y/Z follow the axis names, which
        # setMotorAxisOrder can map to other ids)
        return {st["stepperid"]: st["position"] * self.stepSize[st["stepperid"]] * self.direction[st["stepperid"]]
                for st in reply.get("motor", {}).get("steppers", [])
                if "position" in st and 0 <= st["stepperid"] < 4}

    def _verify_reported_positions(self, stepperIDs, expectedPosition):
        '''The firmware occasionally reports another axis's position under a
        stepper id (e.g. the A axis value in the isDone of an X or Z move).
        Stored as-is, it poisons currentPosition: the next absolute move to
        the same target is not skipped, its timeout is estimated from the
        bogus distance (20 s for a 0.3 um Z step), and the firmware - already
        at target - never confirms it. On such a mismatch re-read the real
        position, and tell the position callbacks (they were handed the wrong value).'''
        suspect = [sid for sid in stepperIDs
                   if abs(self.currentPosition[sid] - expectedPosition[sid]) > 2 * abs(self.stepSize[sid])]
        if not suspect:
            return
        try:
            fw = self._read_firmware_positions()
        except Exception:
            fw = {}
        for sid in suspect:
            self._parent.logger.warning(
                f"Motor {sid}: move reported position {self.currentPosition[sid]:.2f}, commanded "
                f"{expectedPosition[sid]:.2f}; /motor_get says {fw.get(sid)}")
        self._store_positions({sid: fw.get(sid, expectedPosition[sid]) for sid in suspect})

    def _wait_until_at_target(self, stepperIDs, timeout, expectedPosition, poll_interval=0.1):
        '''Poll /motor_get until the given steppers are at the commanded
        positions (within 1.5 steps). Returns True when reached, False on timeout.'''
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                # Not get_position(): it returns zeros when the reply is lost,
                # which would falsely "reach" a target of 0.
                fw = self._read_firmware_positions()
                if fw and all(sid in fw and abs(fw[sid] - expectedPosition[sid]) <= 1.5 * abs(self.stepSize[sid])
                              for sid in stepperIDs):
                    self._store_positions({sid: fw[sid] for sid in stepperIDs})
                    return True
            except Exception:
                pass
            time.sleep(poll_interval)
        return False

    def isBusy(self, steps, timeout=1):
        path = "/motor_get"
        payload = {
            "task":path,
            "isbusy": 1
        }
        r = self._parent.post_json(path, payload, timeout=timeout)
        try:
            return any(s.get("isbusy", 0) for s in r["motor"]["steppers"])
        except Exception as e:
            return False



    def set_motor(self, stepperid = 0, position = None, stepPin=None, dirPin=None, enablePin=None, maxPos=None, minPos=None, acceleration=None, isEnable=None, isBlocking=True, timeout=2):
        path = "/motor_set"
        payload = {"task":path,
                    "motor":{
                    "steppers": [
                        {   "stepperid": self.axis_id(stepperid)}]
                    }}

        if stepPin is not None: payload['motor']["steppers"][0]["step"] = stepPin
        if dirPin is not None: payload['motor']["steppers"][0]["dir"] = dirPin
        if enablePin is not None: payload['motor']["steppers"][0]["enable"] = enablePin
        if maxPos is not None: payload['motor']["steppers"][0]["max_pos"] = maxPos
        if minPos is not None: payload['motor']["steppers"][0]["min_pos"] = minPos
        if position is not None: payload['motor']["steppers"][0]["position"] = position
        if acceleration is not None: payload['motor']["steppers"][0]["acceleration"] = acceleration
        if isEnable is not None: payload['motor']["steppers"][0]["isen"] = isEnable

        # send command
        r = self._parent.post_json(path, payload, timeout=1)

        # wait until job has been done
        time0=time.time()
        if isBlocking:
            while self.isBusy((0,0,0,0)):
                time.sleep(0.1)
                if time.time()-time0>timeout:
                    break

        return r

    def set_motor_currentPosition(self, axis=0, currentPosition=10000):
        axis = self.axis_id(axis)

        r = self.set_motor(stepperid = axis, position = currentPosition)
        return r

    def set_motor_acceleration(self, axis=0, acceleration=40000):
        axis = self.axis_id(axis)

        path = "/motor_act"
        payload = {
            "task": path,
            "motor":
            {
            "steppers": [
            { "stepperid":axis, "isaccel":1, "accel":acceleration}
            ]
            }
            }
        r = self._parent.post_json(path, payload)
        return r


    def set_motor_enable(self, enable=None, enableauto=None):
        """
        turns on/off enable pin overrides motor settings - god for cooling puproses
        eanbaleauto  turns on/off timer of the accelstepper library
        """
        path = "/motor_act"
        payload = {
            "task": path
        }
        if enable is not None:
            payload["isen"] = enable
        if enableauto is not None:
            payload["isenauto"] = enableauto
        if not enableauto:
            enable = True
        r = self._parent.post_json(path, payload)
        return r

    @staticmethod
    def _is_motor_get_reply(r, ids=None):
        '''A /motor_get answer, not a position push of one motor ({"steppers":[{..,"isDone":..}]}),
        which the firmware tags with the qid of that motor's last move - after the 254-command
        qid wrap that can be ours. Taken as the answer it reported every other axis as 0
        (ImSwitch FRAME calibration 2026-11-12: "X reads 728.2 after a move to 19394.5").
        Answers: {"motor":{"steppers":[...]}}; for a request filtered to stepper ``ids`` (CAN
        builds) also {"steppers":[...]} listing all of them.'''
        if not isinstance(r, dict):
            return False
        if isinstance(r.get("motor"), dict):
            return "steppers" in r["motor"]
        st = r.get("steppers")
        if not ids or not isinstance(st, list):
            return False
        return set(ids) <= {s.get("stepperid") for s in st if isinstance(s, dict)}

    def get_position(self, axis=None, timeout=1, missing=0.0):
        '''
        Positions in physical units as an array indexed by stepperid (``missing`` where unknown:
        no reply, or the axis not in it; pass np.nan to tell a lost reading from position 0).
        axis None: what a bare /motor_get lists (the board's own axes); a name, id or a list
        of them asks for exactly those axes, which CAN axes (e.g. ids 4-9 on a HAT) need.
        '''
        path = "/motor_get"
        payload = {
            "task":path,
            "position":True,
        }
        if axis is not None:
            axes = axis if isinstance(axis, (list, tuple)) else [axis]
            payload["motor"] = {"steppers": [{"stepperid": self.axis_id(a)} for a in axes]}
        _position = np.full(self.nMotors, missing, dtype=float)

        r = self._post_motor_get(payload, timeout,
                                 ids=None if axis is None else [s["stepperid"] for s in payload["motor"]["steppers"]])
        # bare request: {"motor":{"steppers":[...]}}, filtered request (CAN builds): {"steppers":[...]}
        reported = {}
        for istepper in r.get("motor", r).get("steppers", []) if isinstance(r, dict) else []:
            stepperID = istepper.get("stepperid", -1)
            if 0 <= stepperID < self.nMotors and "homed" in istepper:
                # the board's own word: False after it restarted without homing, whatever
                # the position register says (ImSwitch then trusts no turret slot)
                self.homed[stepperID] = bool(istepper["homed"])
            if 0 <= stepperID < self.nMotors and "position" in istepper:
                # phys = hw_steps * stepSize * direction (apply wiring sign at boundary)
                reported[stepperID] = _position[stepperID] = (
                    istepper["position"]
                    * self.stepSize[stepperID]
                    * self.direction[stepperID]
                )
        # the first report of a motor starts currentPosition (it was 0, not the board's value)
        self._store_positions(reported, only_unknown=True)
        return _position

    def set_position(self, axis=1, position=0, timeout=1):
        '''
        Tell the firmware what the current position register should be for an
        axis.  ``position`` is in **user-frame physical units** (same frame as
        ``get_position()``).  The direction sign and step size are applied
        internally so the firmware stores the corresponding hardware-step value:

            hw_steps = round(position / signed_step_size(axis))

        Special cases:
        - ``position=0`` always maps to hw 0 regardless of direction (used
          after homing to reset the step counter to zero).
        - ``set_motor()`` / ``set_motor_currentPosition()`` are lower-level
          helpers that accept raw hardware step values directly and do *not*
          apply the direction conversion.

        Firmware payload: {"task":"/motor_act", "setpos": {"steppers": [{"stepperid":1, "posval": 0}]}}
        '''
        path = "/motor_act"
        axis = self.axis_id(axis)

        # Convert user-frame physical position to firmware hardware steps.
        ss = self.signed_step_size(axis)
        # Avoid division by zero for degenerate configurations.
        hw_position = int(round(position / ss)) if ss != 0 else 0

        payload = {
            "task": path,
            "setpos":{
                "steppers": [
                {
                 "stepperid": axis,
                 "posval": hw_position
                 }]
            }}
        r = self._parent.post_json(path, payload, timeout=timeout)
        if not isinstance(r, str):      # a str is "Failed to Send" / a timeout
            # the board counts from here now; without this the next push of another motor
            # handed the callbacks this motor's old position
            self._store_positions({axis: hw_position * ss})
        return r

    def set_soft_limits(self, axis=1, min_pos=None, max_pos=None, is_enabled=None, timeout=1):
        '''
        Set soft limits for a motor axis. Soft limits prevent motor movement beyond specified boundaries.
        
        Parameters:
        -----------
        axis : int or str
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z")
        min_pos : int, optional
            Minimum position limit in steps
        max_pos : int, optional  
            Maximum position limit in steps
        is_enabled : bool or int, optional
            Enable (1/True) or disable (0/False) soft limits for this axis
        timeout : int
            Command timeout in seconds
            
        Returns:
        --------
        Response from ESP32
        
        Example:
        --------
        # Set limits for X-axis
        motor.set_soft_limits(axis="X", min_pos=-10000, max_pos=10000, is_enabled=True)
        # Disable limits for Z-axis
        motor.set_soft_limits(axis="Z", is_enabled=False)
        
        Note:
        -----
        Soft limits are automatically ignored during homing operations.
        '''
        axis = self.axis_id(axis)
        
        path = "/motor_act"
        payload = {
            "task": path,
            "softlimits": {
                "steppers": [{
                    "stepperid": axis
                }]
            }
        }
        
        if min_pos is not None:
            payload["softlimits"]["steppers"][0]["min"] = int(min_pos)
        if max_pos is not None:
            payload["softlimits"]["steppers"][0]["max"] = int(max_pos)
        if is_enabled is not None:
            payload["softlimits"]["steppers"][0]["isen"] = int(is_enabled)
            
        r = self._parent.post_json(path, payload, timeout=timeout)
        return r

    def get_soft_limits(self, axis=None, timeout=1):
        '''
        Get current soft limits configuration for all axes or a specific axis.
        
        Parameters:
        -----------
        axis : int or str, optional
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z"). If None, returns all axes.
        timeout : int
            Command timeout in seconds
            
        Returns:
        --------
        dict : Soft limits configuration
            Contains min, max, and isen (enabled) for each axis
            
        Example:
        --------
        # Get limits for all axes
        limits = motor.get_soft_limits()
        # Get limits for X-axis only  
        x_limits = motor.get_soft_limits(axis="X")
        '''
        motors = self.get_motors(timeout=timeout)
        
        if motors and "steppers" in motors:
            if axis is not None:
                axis = self.axis_id(axis)
                # Find the specific axis
                for stepper in motors["steppers"]:
                    if stepper.get("stepperid") == axis:
                        return {
                            "axis": axis,
                            "min": stepper.get("min", 0),
                            "max": stepper.get("max", 0),
                            "enabled": stepper.get("isen", 0)
                        }
            else:
                # Return all axes
                result = []
                for stepper in motors["steppers"]:
                    result.append({
                        "axis": stepper.get("stepperid"),
                        "min": stepper.get("min", 0),
                        "max": stepper.get("max", 0),
                        "enabled": stepper.get("isen", 0)
                    })
                return result
        return None

    def enable_soft_limits(self, axis, timeout=1):
        '''
        Enable soft limits for a specific axis.
        
        Parameters:
        -----------
        axis : int or str
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z")
        timeout : int
            Command timeout in seconds
        '''
        return self.set_soft_limits(axis=axis, is_enabled=True, timeout=timeout)

    def disable_soft_limits(self, axis, timeout=1):
        '''
        Disable soft limits for a specific axis.
        
        Parameters:
        -----------
        axis : int or str
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z")
        timeout : int
            Command timeout in seconds
        '''
        return self.set_soft_limits(axis=axis, is_enabled=False, timeout=timeout)

    def set_joystick_direction(self, axis, inverted=False, timeout=1):
        '''
        Set joystick direction inversion for a specific motor axis.
        When inverted is True, joystick movements for this axis will be reversed.
        
        Parameters:
        -----------
        axis : int or str
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z")
        inverted : bool or int
            True/1 to invert joystick direction, False/0 for normal direction
        timeout : int
            Command timeout in seconds
            
        Returns:
        --------
        Response from ESP32
        
        Example:
        --------
        # Invert joystick direction for X-axis
        motor.set_joystick_direction(axis="X", inverted=True)
        # Set normal direction for Y-axis  
        motor.set_joystick_direction(axis="Y", inverted=False)
        '''
        axis = self.axis_id(axis)
        # {"task":"/motor_act", "joystickdir": {"steppers": [{"stepperid": 1, "inverted": 1}]}}
        path = "/motor_act"
        payload = {
            "task": path,
            "joystickdir": {
                "steppers": [{
                    "stepperid": axis,
                    "inverted": int(inverted)
                }]
            }
        }
        
        r = self._parent.post_json(path, payload, timeout=timeout)
        return r

    def get_joystick_direction(self, axis=None, timeout=1):
        '''
        Get joystick direction configuration for axes.
        
        Parameters:
        -----------
        axis : int or str, optional
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z"). If None, returns all axes.
        timeout : int
            Command timeout in seconds
            
        Returns:
        --------
        dict or bool : Joystick direction configuration
            Returns inverted status for the specified axis or all axes
            
        Example:
        --------
        # Get direction for X-axis
        x_inverted = motor.get_joystick_direction(axis="X")
        # Get direction for all axes
        all_directions = motor.get_joystick_direction()
        '''
        motors = self.get_motors(timeout=timeout)
        
        if motors and "steppers" in motors:
            if axis is not None:
                axis = self.axis_id(axis)
                # Find the specific axis
                for stepper in motors["steppers"]:
                    if stepper.get("stepperid") == axis:
                        return stepper.get("joystickDirectionInverted", False)
            else:
                # Return all axes
                result = []
                for stepper in motors["steppers"]:
                    result.append({
                        "axis": stepper.get("stepperid"),
                        "inverted": stepper.get("joystickDirectionInverted", False)
                    })
                return result
        return None

    def set_speed_multiplier(self, axis, multiplier=1, timeout=1):
        '''
        Set the joystick-jog speed multiplier for a specific motor axis.
        Scales how fast the stage moves per joystick tick on the device.

        Parameters:
        -----------
        axis : int or str
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z")
        multiplier : int or float
            Speed multiplier applied on the device for joystick jogging
        timeout : int
            Command timeout in seconds

        Returns:
        --------
        Response from ESP32

        Example:
        --------
        # Triple the joystick jog speed for the X-axis
        motor.set_speed_multiplier(axis="X", multiplier=3)
        '''
        axis = self.axis_id(axis)
        # {"task":"/motor_act", "speedmult": {"steppers": [{"stepperid": 1, "multiplier": 15}]}}
        path = "/motor_act"
        payload = {
            "task": path,
            "speedmult": {
                "steppers": [{
                    "stepperid": axis,
                    "multiplier": multiplier
                }]
            }
        }

        r = self._parent.post_json(path, payload, timeout=timeout)
        return r

    def get_speed_multiplier(self, axis=None, timeout=1):
        '''
        Get the joystick-jog speed multiplier configuration for axes.

        Parameters:
        -----------
        axis : int or str, optional
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z"). If None, returns all axes.
        timeout : int
            Command timeout in seconds

        Returns:
        --------
        int/float or list : Speed multiplier for the specified axis, or all axes

        Example:
        --------
        # Get multiplier for X-axis
        x_mult = motor.get_speed_multiplier(axis="X")
        # Get multiplier for all axes
        all_mult = motor.get_speed_multiplier()
        '''
        motors = self.get_motors(timeout=timeout)

        if motors and "steppers" in motors:
            if axis is not None:
                axis = self.axis_id(axis)
                for stepper in motors["steppers"]:
                    if stepper.get("stepperid") == axis:
                        return stepper.get("speedMultiplier", 1)
            else:
                result = []
                for stepper in motors["steppers"]:
                    result.append({
                        "axis": stepper.get("stepperid"),
                        "multiplier": stepper.get("speedMultiplier", 1)
                    })
                return result
        return None

    def get_motor(self, axis=1, timeout=1):
        path = "/motor_get"
        payload = {
            "task":path,
        }
        r = self._parent.post_json(path, payload, timeout=timeout)
        try:
            stepperid = self.axis_id(axis)
            return next(st for st in r.get("motor", r)["steppers"] if st.get("stepperid") == stepperid)
        except Exception:
            return False

    def get_motors(self, timeout=1):
        path = "/motor_get"

        r = self._parent.get_json(path, timeout=timeout)
        try: return r["steppers"]
        except: return False


    def set_direction(self, axis=1, sign=1, timeout=1):
        return False
    
    # ------------------------------------------------------------------
    # Strobed sweep (firmware /motor_act "strobesweep"): constant-velocity move
    # with one camera trigger + LED flash per frame, positions latched by the
    # motor node. See ImSwitch docs/STROBED_STAGEMAP_SYNC.md.
    # ------------------------------------------------------------------
    def _axis_step_size(self, axis):
        return self.stepSize[axis]

    def _callback_modules(self, data):
        modules = data.get("modules")
        if isinstance(modules, dict):
            self._modules = modules
            self._modules_event.set()

    def get_firmware_modules(self, timeout=1.0):
        """Module flags reported by /modules_get, or None when the firmware did not answer."""
        self._modules_event.clear()
        self._parent.post_json("/modules_get", {"task": "/modules_get"}, getReturn=False)
        if not self._modules_event.wait(timeout):
            return None
        return self._modules

    def has_strobe_sweep(self, timeout=1.0):
        """True when the firmware can run strobed sweeps. Older firmware lacks the flag -> False."""
        modules = self.get_firmware_modules(timeout=timeout)
        return bool(modules) and int(modules.get("strobesweep", 0)) == 1

    def _callback_strobesweep(self, data):
        payload = data.get("strobesweep")
        if isinstance(payload, dict):
            ax = self._strobesweep_axis
            step_size = self._axis_step_size(ax)
            sign = self.direction[ax]
            steps = [int(v) for v in payload.get("x", [])]
            event = {
                "type": "report",
                "n": [int(v) for v in payload.get("n", [])],
                # physical units in the user frame, same conversion as motor positions
                "x": [s * step_size * sign for s in steps],
                "x_steps": steps,
            }
        else:
            event = {"type": "done"}
            event.update({k: v for k, v in data.items() if k != "strobesweep"})
            self._strobesweep_running = False
        for callback in list(self._strobesweep_callbacks):
            try:
                callback(event)
            except Exception as e:
                self._parent.logger.error(f"Error in strobesweep callback: {e}")

    def register_strobesweep_callback(self, callback):
        """Called with {"type": "report", "n", "x", "x_steps"} batches and one {"type": "done", ...}."""
        if callback not in self._strobesweep_callbacks:
            self._strobesweep_callbacks.append(callback)

    def unregister_strobesweep_callback(self, callback):
        if callback in self._strobesweep_callbacks:
            self._strobesweep_callbacks.remove(callback)

    def is_strobe_sweep_running(self):
        return self._strobesweep_running

    def start_strobe_sweep(self, axis="X", target=0.0, speed=10000, period_us=33333, trig_us=100,
                           laser=-1, delay_us=None, width_us=None, latch=True, report=16,
                           acceleration=None, max_frames=0, is_absolute=True, timeout=2.0):
        """Start a strobed constant-velocity sweep; returns the firmware acknowledgement.

        target: end position in physical units (user frame); relative to the
            current position when is_absolute is False. Converted to steps with
            stepSize and direction exactly like move_stepper.
        speed: passed through unchanged, like the speed of move_stepper.
        period_us: frame period; trig_us: camera trigger pulse width.
        laser: firmware logical laser id for the flash, -1 = none.
        delay_us, width_us: if both are given (and laser >= 0) the firmware enables
            the strobe for this sweep and disables it afterwards; otherwise it uses
            whatever set_strobe configured.
        latch: latch the axis position on every frame (reported via callbacks).
        max_frames: > 0 runs exactly that many frames, even without motion.
        Returns immediately; progress arrives through register_strobesweep_callback.
        """
        ax = self.axis_id(axis)
        if not is_absolute:
            target = float(self.currentPosition[ax]) + float(target)
        target_steps = int(round(float(target) * self.direction[ax] / self._axis_step_size(ax)))
        sweep = {
            "axis": ax,
            "target": target_steps,
            "speed": int(speed),
            "periodUs": int(period_us),
            "trigUs": int(trig_us),
            "laser": int(laser) if laser is not None else -1,
            "latch": 1 if latch else 0,
            "report": int(report),
            "maxFrames": int(max_frames),
        }
        if acceleration is not None:
            sweep["acceleration"] = int(acceleration)
        if delay_us is not None and width_us is not None:
            sweep["delayUs"] = int(delay_us)
            sweep["widthUs"] = int(width_us)
        self._strobesweep_axis = ax
        self._strobesweep_running = True
        path = "/motor_act"
        return self._parent.post_json(path, {"task": path, "strobesweep": sweep}, timeout=timeout)

    def stop_strobe_sweep(self):
        path = "/motor_act"
        return self._parent.post_json(path, {"task": path, "strobesweep": {"stopped": 1}}, getReturn=False)

    def stop_stage_scanning(self):
        # {"task":"/motor_act", "stagescan":{ "stopped":1 }}
        path = "/motor_act"
        payload = {
            "task": path,
            "stagescan": {
                "stopped": 1
            }
        }
        r = self._parent.post_json(path, payload)
        return r
    
    def start_stage_scanning(self, xstart=0, xstep=1000, nx=20, ystart=0, ystep=1000, ny=10, zstart=0, zstep=1000, nz=10,
                             tsettle=5, tExposure=50, illumination=(0, 0, 0, 0, 0), led=0, speed=20000, acceleration=None,
                             tTrig=None, zicZac=True, nonstop=False):
        '''Hardware-triggered grid scan run entirely by the firmware.

        {"task": "/motor_act", "stagescan": {"xStart": 0, "yStart": 0, "zStart": 0, "xStep": 500, "yStep": 500,
         "zStep": 500, "nX": 10, "nY": 10, "nZ": 10, "tPre": 50, "tPost": 50, "illumination": [0, 1, 0, 0, 0],
         "led": 255, "speed": 20000, "acceleration": 1000000}}

        Positions are in physical units and converted to steps here. The firmware walks
        rows outer, X reversed on odd rows (zicZac), then Z, and fires one camera trigger per
        light channel (illumination[0..4] > 0 in ascending order, then led > 0); with no light
        set it triggers once per position. Returns immediately; completion arrives as
        {"stagescan":{...},"success":1} (see register_stagescan_callback).

        tsettle: ms to wait after a move before the trigger (firmware "tPre")
        tExposure: ms to wait after the trigger, i.e. the exposure (firmware "tPost")
        tTrig: trigger pulse width in ms (None = firmware default)
        nonstop: sweep each row continuously and trigger on the fly instead of stop-and-go
        '''
        if acceleration is None:
            acceleration = self.DEFAULT_ACCELERATION
        illumination = list(illumination) if illumination is not None else []
        illumination = (illumination + [0] * 5)[:5]  # firmware channels 0..4, unused ones stay 0
        path = "/motor_act"
        payload = {
            "task": path,
            "stagescan": {
                "xStart": xstart / self.stepSizeX,
                "xStep": xstep / self.stepSizeX,
                "nX": nx,
                "yStart": ystart / self.stepSizeY,
                "yStep": ystep / self.stepSizeY,
                "nY": ny,
                "zStart": zstart / self.stepSizeZ,
                "zStep": zstep / self.stepSizeZ,
                "nZ": nz,
                "tPre": tsettle,
                "tPost": tExposure,
                "illumination": illumination,
                "led": led if led is not None else 0,
                "speed": speed,
                "acceleration": acceleration,  # the firmware key; "accel" was never read
                "zicZac": 1 if zicZac else 0,
                "nonstop": 1 if nonstop else 0,
            }
        }
        if tTrig is not None:
            payload["stagescan"]["tTrig"] = tTrig
        self._stagescan_complete = False
        r = self._parent.post_json(path, payload)
        return r

    def start_stage_scanning_by_coordinates(self, coordinates, tPre=50, tPost=50, led=100, illumination=[50, 75, 100, 125], stopped=0): 
        '''
        Example: {"task": "/motor_act", "stagescan": {"coordinates": [{"x": 100, "y": 200, "z": 0}, {"x": 300, "y": 400, "z": 0}, {"x": 500, "y": 600, "z": 0}], "tPre": 50, "tPost": 50, "led": 100, "illumination": [50, 75, 100, 125], "stopped": 0}}
        
        coordinates: list of dictionaries with x, y and z coordinates
        tPre: time before exposure in ms
        tPost: exposure time - time after action
        led: led value for illumination
        illumination: list of values for each channel of the illumination
        stopped: 0 for start, 1 for stop
        '''
        path = "/motor_act"
        payload = {
            "task": path,
            "stagescan": {
                "coordinates": coordinates,
                "tPre": tPre,
                "tPost": tPost,
                "led": led,
                "illumination": illumination,
                "stopped": stopped
            }
        }
        r = self._parent.post_json(path, payload)
        return r
            
    def set_tmc_parameters(self, axis=0, msteps=None, rms_current=None, stall_value=None, sgthrs=None, semin=None, semax=None, blank_time=None, toff=None, timeout=1):
        ''' set the TMC parameters for a specific axis 
        msteps: microsteps
        rms_current: current in mA
        sgthrs: stallguard threshold
        semin: minimum current
        semax: maximum current
        blank_time: blank time
        toff: off time
        #   {"task":"/tmc_act", "msteps":32, "rms_current":600, "sgthrs":100, "semin":5, "semax":2, "blank_time":24, "toff":4, "axis":1}
        '''
        if axis is not None:
            axis = self.axis_id(axis)
        path = "/tmc_act"
        payload = {}
        if axis is not None:
            payload["axis"] = axis
        if msteps is not None:
            payload["msteps"] = msteps
        if rms_current is not None:
            payload["rms_current"] = rms_current
        if sgthrs is not None:
            payload["sgthrs"] = sgthrs
        if semin is not None:
            payload["semin"] = semin
        if semax is not None:
            payload["semax"] = semax
        if blank_time is not None:
            payload["blank_time"] = blank_time
        if toff is not None:
            payload["toff"] = toff

        r = self._parent.post_json(path, payload, timeout=timeout)
        return r

    def get_tmc_parameters(self, axis=0, timeout=1):
        ''' Read the TMC parameters for a specific axis back from the device.

        Sends {"task":"/tmc_get", "axis":<n>} and parses the response. Returns a
        dict with msteps/rms_current/sgthrs/semin/semax/blank_time/toff, or None
        if the firmware does not implement TMC readback (older firmwares only
        accept /tmc_act). Callers should fall back to their last-applied values
        in that case.
        '''
        if axis is not None:
            axis = self.axis_id(axis)
        path = "/tmc_get"
        payload = {"task": path}
        if axis is not None:
            payload["axis"] = axis
        try:
            r = self._parent.post_json(path, payload, timeout=timeout)
            if isinstance(r, list):
                r = r[0] if r else {}
            if not isinstance(r, dict):
                return None
            # firmware may nest the values under "tmc" or return them flat
            tmc = r.get("tmc", r)
            if not isinstance(tmc, dict):
                return None
            keys = ("msteps", "rms_current", "sgthrs", "semin", "semax", "blank_time", "toff")
            if not any(k in tmc for k in keys):
                # nothing TMC-shaped came back -> readback unsupported
                return None
            return {k: tmc[k] for k in keys if k in tmc}
        except Exception as e:
            self._parent.logger.debug(f"get_tmc_parameters failed: {e}")
            return None

    # camelCase alias used by the ImSwitch ESP32StageManager
    def getTMCSettings(self, axis=0, timeout=1):
        return self.get_tmc_parameters(axis=axis, timeout=timeout)

    def set_hard_limits(self, axis=1, enabled=True, polarity=0, timeout=1):
        '''
        Configure hard limits (emergency stop) for a motor axis.
        Hard limits immediately stop the motor when an endstop is triggered during normal operation.
        This is different from homing - the motor will stop and position will be set to 999999 (error state).
        User must perform homing to clear the error state.
        
        Parameters:
        -----------
        axis : int or str
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z")
        enabled : bool or int
            True/1 to enable hard limit protection (default), False/0 to disable
        polarity : int
            Endstop polarity configuration:
            0 = Normally Open (NO) - endstop signal is LOW when not pressed, HIGH when pressed
            1 = Normally Closed (NC) - endstop signal is HIGH when not pressed, LOW when pressed
        timeout : int
            Command timeout in seconds
            
        Returns:
        --------
        Response from ESP32
        
        Example:
        --------
        # Enable hard limit protection for X-axis with normally open endstop
        motor.set_hard_limits(axis="X", enabled=True, polarity=0)
        # Disable hard limit protection for Z-axis
        motor.set_hard_limits(axis="Z", enabled=False)
        # Configure hard limit for normally closed endstop
        motor.set_hard_limits(axis="Y", enabled=True, polarity=1)
        
        Note:
        -----
        - Hard limits are enabled by default on startup
        - When triggered, motor position is set to 999999 to indicate error state
        - Homing automatically clears the hard limit triggered flag
        - Hard limits are ignored during homing operations
        '''
        axis = self.axis_id(axis)
        
        path = "/motor_act"
        payload = {
            "task": path,
            "hardlimits": {
                "steppers": [{
                    "stepperid": axis,
                    "enabled": int(enabled),
                    "polarity": int(polarity)
                }]
            }
        }
        
        r = self._parent.post_json(path, payload, timeout=timeout)
        return r

    def clear_hard_limit(self, axis=1, timeout=1):
        '''
        Clear the hard limit triggered flag for a motor axis.
        This is typically done automatically during homing, but can be called manually if needed.
        
        Parameters:
        -----------
        axis : int or str
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z")
        timeout : int
            Command timeout in seconds
            
        Returns:
        --------
        Response from ESP32
        
        Example:
        --------
        motor.clear_hard_limit(axis="X")
        
        Note:
        -----
        After clearing the flag, you should perform homing to establish a known position.
        '''
        axis = self.axis_id(axis)
        
        path = "/motor_act"
        payload = {
            "task": path,
            "hardlimits": {
                "steppers": [{
                    "stepperid": axis,
                    "clear": 1
                }]
            }
        }
        
        r = self._parent.post_json(path, payload, timeout=timeout)
        return r

    def get_hard_limits(self, axis=None, timeout=1):
        '''
        Get hard limit configuration and status for axes.
        
        Parameters:
        -----------
        axis : int or str, optional
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z"). If None, returns all axes.
        timeout : int
            Command timeout in seconds
            
        Returns:
        --------
        dict or list : Hard limit configuration
            Contains enabled, polarity, and triggered status for the specified axis or all axes
            
        Example:
        --------
        # Get hard limit status for X-axis
        x_limits = motor.get_hard_limits(axis="X")
        # Returns: {"axis": 1, "enabled": True, "polarity": 0, "triggered": False}
        
        # Get hard limit status for all axes
        all_limits = motor.get_hard_limits()
        
        # Check if any axis has triggered a hard limit
        for limit in motor.get_hard_limits():
            if limit["triggered"]:
                print(f"Hard limit triggered on axis {limit['axis']}! Homing required.")
        '''
        motors = self.get_motors(timeout=timeout)
        
        if motors and "steppers" in motors:
            if axis is not None:
                axis = self.axis_id(axis)
                # Find the specific axis
                for stepper in motors["steppers"]:
                    if stepper.get("stepperid") == axis:
                        return {
                            "axis": axis,
                            "enabled": bool(stepper.get("hardLimitEnabled", True)),
                            "polarity": stepper.get("hardLimitPolarity", 0),
                            "triggered": bool(stepper.get("hardLimitTriggered", False))
                        }
            else:
                # Return all axes
                result = []
                for stepper in motors["steppers"]:
                    result.append({
                        "axis": stepper.get("stepperid"),
                        "enabled": bool(stepper.get("hardLimitEnabled", True)),
                        "polarity": stepper.get("hardLimitPolarity", 0),
                        "triggered": bool(stepper.get("hardLimitTriggered", False))
                    })
                return result
        return None

    def is_hard_limit_triggered(self, axis=None, timeout=1):
        '''
        Check if a hard limit has been triggered for one or more axes.
        
        Parameters:
        -----------
        axis : int or str, optional
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z"). If None, checks all axes.
        timeout : int
            Command timeout in seconds
            
        Returns:
        --------
        bool : True if hard limit is triggered for the specified axis
        dict : If axis is None, returns {axis_id: triggered_status} for all axes
            
        Example:
        --------
        # Check if X-axis hard limit is triggered
        if motor.is_hard_limit_triggered(axis="X"):
            print("X-axis hard limit triggered! Performing homing...")
            motor.home_x()
            
        # Check all axes
        triggered = motor.is_hard_limit_triggered()
        for ax, is_triggered in triggered.items():
            if is_triggered:
                print(f"Axis {ax} needs homing!")
        '''
        limits = self.get_hard_limits(axis=axis, timeout=timeout)
        
        if limits is None:
            return None
            
        if axis is not None:
            return limits.get("triggered", False)
        else:
            result = {}
            for limit in limits:
                result[limit["axis"]] = limit["triggered"]
            return result

    def enable_hard_limits(self, axis=None, timeout=1):
        '''
        Enable hard limit protection for one or all axes.
        
        Parameters:
        -----------
        axis : int or str, optional
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z"). If None, enables for X, Y, Z.
        timeout : int
            Command timeout in seconds
        '''
        if axis is not None:
            return self.set_hard_limits(axis=axis, enabled=True, timeout=timeout)
        else:
            # Enable for X, Y, Z axes
            for ax in ["X", "Y", "Z"]:
                self.set_hard_limits(axis=ax, enabled=True, timeout=timeout)

    def disable_hard_limits(self, axis=None, timeout=1):
        '''
        Disable hard limit protection for one or all axes.
        Use with caution - the motor will not stop if an endstop is hit during normal operation.
        
        Parameters:
        -----------
        axis : int or str, optional
            Motor axis (0/"A", 1/"X", 2/"Y", 3/"Z"). If None, disables for X, Y, Z.
        timeout : int
            Command timeout in seconds
        '''
        if axis is not None:
            return self.set_hard_limits(axis=axis, enabled=False, timeout=timeout)
        else:
            # Disable for X, Y, Z axes
            for ax in ["X", "Y", "Z"]:
                self.set_hard_limits(axis=ax, enabled=False, timeout=timeout)


def _legacy_step_size(name):
    return property(lambda self: float(self.stepSize[self.axis_id(name)]),
                    lambda self, value: self.stepSize.__setitem__(self.axis_id(name), value))

# Legacy attributes stepSizeA/X/Y/Z read and write the stepSize array
for _name in ("A", "X", "Y", "Z"):
    setattr(Motor, f"stepSize{_name}", _legacy_step_size(_name))
