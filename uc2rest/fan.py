class Fan:
    """The fan of a CAN HAT and its temperature sensors."""

    def __init__(self, parent):
        self._parent = parent

    def get_fan(self, timeout=1):
        """{mode, wiper, manual, rpm, stalled, kick, tempC, curve}"""
        return self._parent.get_json("/fan_get", timeout=timeout)["fan"]

    def get_temp(self, timeout=1):
        """{pcb, air, esp, pcb_ok, air_ok}"""
        return self._parent.get_json("/temp_get", timeout=timeout)["temp"]

    def set_mode(self, mode="auto", wiper=None):
        """mode: 'auto' | 'manual' | 'off'. wiper 0-127 required for manual."""
        fan = {"mode": mode}
        if wiper is not None:
            fan["wiper"] = int(max(0, min(127, wiper)))
        return self._act(fan)

    def set_wiper(self, wiper):
        """Set fan wiper directly (implies manual mode), wiper 0-127."""
        return self.set_mode("manual", wiper)

    def set_kick(self, enabled):
        """Enable (True/1) or disable (False/0) stall-kick-start."""
        return self._act({"kick": 1 if enabled else 0})

    def set_curve(self, curve):
        """curve: list of [thresholdC, wiper] pairs, e.g. [[35,127],[45,80]]"""
        return self._act({"curve": curve})

    def off(self):
        return self.set_mode("off")

    def _act(self, fan):
        return self._parent.post_json("/fan_act", {"fan": fan})
