"""PTZ keyboard interface for the UC2 CAN PTZ-bridge slave.

A low-cost CCTV PTZ joystick keyboard (Pelco-D/P over RS-485) is read by a
dedicated CAN bridge node (XIAO, default CAN node-id 61). The bridge maps the
joystick to motor moves directly on the bus, and forwards every DISCRETE key
(presets, AUX, iris) to the master, which sends an event:

    {"event":"ptz","node":61,"type":6,"name":"iris_open","arg":0,"seq":21}

    type/name:  1 preset_call   2 preset_set   3 preset_clear
                4 aux_on         5 aux_off      6 iris_open
                7 iris_close     8 camera_onoff 9 autoscan
    arg:        preset number (1..255) or AUX number (1..6); 0 otherwise
    seq:        wraps 0..255, one per key event (the master de-dupes on it)

Debug / config endpoints (handled locally on the bridge node):
    {"task":"/ptz_act","debug":2}        raw RS-485 hex dump (wiring bring-up)
    {"task":"/ptz_act","debug":1}        decoded frame JSON
    {"task":"/ptz_act","addr":3}         accept only camera address 3 (0=any)
    {"task":"/ptz_act","timeout":2000}   motion watchdog ms (0=off)
    {"task":"/ptz_get"}                  parser stats + last frame + motion
"""


class PTZ:
    def __init__(self, parent):
        self._parent = parent

    def register_event_callback(self, callback):
        """callback(event) for every key that is pressed (preset call/set/clear, AUX on/off, iris, ...):
        event["name"] and event["arg"] say which."""
        self._parent.serial.register_callback(callback, "ptz")

    def get_status(self, node=None, timeout=1):
        """For looking after the bridge: numbers of its parser (bytesIn/framesOk/resyncs), the last
        frame and the motion it asks for."""
        return self._parent.post_json("/ptz_get", {} if node is None else {"node": node}, timeout=timeout)["ptz"]

    def _act(self, node=None, serial_timeout=1, **fields):
        return self._parent.post_json("/ptz_act", {**({} if node is None else {"node": node}), **fields}, timeout=serial_timeout)

    def set_debug(self, level, node=None, timeout=1):
        """Bridge serial debug verbosity: 0 quiet, 1 decoded frame JSON,
        2 + raw RS-485 hex dump (use for wiring / baud / A-B-swap bring-up)."""
        return self._act(node=node, serial_timeout=timeout, debug=int(level))

    def set_address(self, addr, node=None, timeout=1):
        """Only accept keyboard frames for this Pelco camera address
        (0 = accept any). Handy when several bridges share one keyboard."""
        return self._act(node=node, serial_timeout=timeout, addr=int(addr))

    def set_motion_timeout(self, timeout_ms, node=None, serial_timeout=1):
        """Watchdog (ms): stop all axes if the keyboard goes silent while an
        axis is moving (0 = off). Guards against a lost stop frame."""
        return self._act(node=node, serial_timeout=serial_timeout, timeout=int(timeout_ms))
