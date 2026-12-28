"""GPIO / collision-detector interface for the UC2 CAN GPIO slave.

The CAN master exposes the GPIO slave (XIAO node, default CAN node-id 60)
through two serial endpoints:

    {"task":"/gpio_get"}
        -> {"gpio":{"node":60,"mean":585,"filtered":584,"raw":581,
                    "reference":585,"threshold":150,"sensitivity":4,
                    "trip":0,"estop":0},"ok":1,"qid":N}

    {"task":"/gpio_act","threshold":150,"sensitivity":4,
     "reference":585,"calibrate":1}          (all value fields optional)

Collision detection runs ON THE SLAVE (50 Hz), in one of two modes:

    AUTO (mode 0, default): the rest level is a slowly adapting baseline and
        sigma the learned noise; a collision = 2 samples deviating more than
        min(6 sigma, threshold) counts from it. threshold 0 = no cap.
        calibrate() re-zeroes the baseline at the current level.
    MANUAL (mode 1): a collision = `sensitivity` consecutive samples deviating
        more than `threshold` counts from the fixed reference. calibrate()
        takes the rolling mean as the new reference.

Either way rising OR falling counts. Sensor values are never streamed on the
CAN bus: /gpio_get reads them on demand. Only when a collision or the emergency
stop begins or ends the master sends an event by itself:

    {"event":"gpio","node":60,"trip":1,"estop":0,"flags":3,"filtered":2365,"raw":2937,...}

"stopped":1 in it: the master's own collision stop (set_autostop) has already
cut the bus power.
"""


class GPIO:
    def __init__(self, parent):
        self._parent = parent

    def register_collision_callback(self, callback):
        """callback(event) when a collision or the emergency stop of the node begins or ends:
        event["trip"], event["estop"], ... are 1 or 0."""
        self._parent.serial.register_callback(callback, "gpio")

    def get_status(self, node=None, timeout=1):
        """Asks the collision detector: mean (rolling average), filtered, raw, baseline, sigma,
        mode (0=auto/1=manual), reference, threshold, sensitivity, trip, estop."""
        return self._parent.post_json("/gpio_get", self._to(node), timeout=timeout)["gpio"]

    @staticmethod
    def _to(node):
        return {} if node is None else {"node": node}

    def _act(self, node=None, timeout=1, **fields):
        return self._parent.post_json("/gpio_act", {**self._to(node), **fields}, timeout=timeout)
    def set_threshold(self, threshold, node=None, timeout=1):
        """Deviation (ADC counts) that is a collision: the band around the
        reference in MANUAL, the cap of the 6-sigma band in AUTO (0 = no
        cap). Persisted in the slave's NVS."""
        return self._act(node=node, timeout=timeout, threshold=int(threshold))

    def set_sensitivity(self, sensitivity, node=None, timeout=1):
        """Number of CONSECUTIVE out-of-band samples (at 50 Hz) required to
        trip — and in-band samples to clear. 3-4 rejects single-sample spikes
        while confirming a real collision within ~60-80 ms."""
        return self._act(node=node, timeout=timeout, sensitivity=int(sensitivity))

    def set_reference(self, reference, node=None, timeout=1):
        """Explicitly set the idle baseline (ADC counts). Typically you poll
        get_status()["mean"] while the system is idle and write that value
        here — or simply use calibrate()."""
        return self._act(node=node, timeout=timeout, reference=int(reference))

    def calibrate(self, node=None, timeout=1):
        """MANUAL: take the CURRENT rolling mean as the new reference
        (persisted in NVS). AUTO: re-zero the baseline at the current level,
        e.g. after a collision left the sensor at a new rest value (firmware
        from 2026-11-30 on; older AUTO firmware copied the baseline into the
        unused reference). Do this while idle and collision-free."""
        return self._act(node=node, timeout=timeout, calibrate=1)

    def set_autostop(self, enabled, timeout=1):
        """Arm/disarm the CAN master's own collision stop: armed, a trip of
        the collision sensor makes the master cut the CAN-bus power at once
        (every motor, light and laser on the bus stops), without waiting for
        the host. Runtime only, off after a master reboot. Firmware without it
        ignores the field (the answer then has no "autostop")."""
        return self._act(timeout=timeout, autostop=1 if enabled else 0)

    def rezero(self, node=None, timeout=1):
        """AUTO: start the baseline again at the current sensor level.
        Same request as calibrate(); the name says what it does in AUTO."""
        return self.calibrate(node=node, timeout=timeout)

    def set_mode(self, mode, node=None, timeout=1):
        """Select the detection mode (persisted on the slave in NVS).

        mode: "auto"  (default, recommended) — adaptive baseline + robust
              sigma z-score, capped at `threshold`: tracks a slowly
              drifting background, trips on a deflection. No calibration.
        mode: "manual" — fixed reference +/- threshold. Deterministic;
              requires the reference to be calibrated to the idle level.

        Accepts "auto"/"manual" or 0/1."""
        if isinstance(mode, str):
            mval = 1 if mode.lower() == "manual" else 0
        else:
            mval = 1 if int(mode) else 0
        return self._act(node=node, timeout=timeout, mode=mval)
