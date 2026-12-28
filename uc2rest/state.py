class State:
    """The board itself: what it is, restart, power of the CAN bus, emergency stop."""

    def __init__(self, parent):
        self._parent = parent
        self.emergency_active = False       # as the board told last
        parent.serial.register_callback(self._estop, "estop")

    def get_state(self, timeout=1):
        """What the board says about itself: "uc2" (the number of its protocol), "firmware" (version),
        "image", "board", "role" ("master", "node" or "standalone"), "node" (its CAN id), "mac",
        "uptime", "heap", "dropped", and with the hardware for it "power" and "estop"."""
        return self._parent.get_json("/state_get", timeout=timeout)

    def espRestart(self):
        """Restarts the board. client.serial gets its event "start" when it is back."""
        return self._parent.post_json("/state_act", {"restart": 1})

    def pairBT(self):
        """Looks for a Bluetooth gamepad and connects to it. Takes several seconds."""
        self._parent.post_json("/bt_scan", {"connect": 1}, getReturn=False)

    # ---- Power of the CAN bus ------------------------------------------------------------

    def set_power(self, power=1, timeout=1):
        """Switches the power of all boards on the CAN bus on or off."""
        return self._parent.post_json("/state_act", {"power": int(bool(power))}, timeout=timeout)

    def get_power(self, timeout=1):
        """1 on, 0 off, None: this board does not switch it."""
        return self.get_state(timeout).get("power")

    # ---- Emergency stop -------------------------------------------------------------------

    def set_estop_polarity(self, polarity=0, timeout=1):
        """The level of the pressed button: 0 low, 1 high. The board keeps it."""
        return self._parent.post_json("/state_act", {"estopPolarity": int(bool(polarity))}, timeout=timeout)

    def get_estop(self, timeout=1):
        """{"active": 0 or 1, "polarity": 0 or 1, "raw": level of the pin}; None: this board has no input
        for it."""
        return self.get_state(timeout).get("estop")

    def _estop(self, event):
        self.emergency_active = bool(event["active"])
        if self.emergency_active:
            self._parent.logger.warning("The emergency stop is pressed")
        else:
            self._parent.logger.info("The emergency stop is released")

    def is_emergency_active(self):
        return self.emergency_active

    def register_emergency_callback(self, callback):
        """callback(event) when the emergency stop is pressed or released: event["active"]."""
        self._parent.serial.register_callback(callback, "estop")

    def unregister_emergency_callback(self, callback):
        self._parent.serial.unregister_callback(callback, "estop")
