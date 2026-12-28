class Laser:
    """The lasers and other lights with a PWM output. channel is the LASERid, 0 to 9."""

    def __init__(self, parent):
        self._parent = parent
        self._callbacks = {}        # channel: function
        parent.serial.register_callback(self._switched, "laser")

    def _switched(self, event):
        callback = self._callbacks.get(event["LASERid"])
        if callback:
            callback(event["LASERval"])

    def register_callback(self, channel, callback):
        """callback(value) when the gamepad has switched this laser; a channel has one callback."""
        self._callbacks[channel] = callback

    def set_laser(self, channel=1, value=0, despeckleAmplitude=0., despecklePeriod=10, is_blocking=False):
        """value: 0 to get_laser_max(). is_blocking: waits until the board has done it, and raises Refused
        when it could not."""
        return self._parent.post_json("/laser_act", {
            "LASERid": {"R": 1, "G": 2, "B": 3}.get(channel, channel),
            "LASERval": value,
            "LASERdespeckle": int(value * despeckleAmplitude),
            "LASERdespecklePeriod": int(despecklePeriod)}, getReturn=is_blocking)

    def get_laser(self, channel=None, timeout=1):
        """The parameters of the lasers, {channel: {"LASERid": 1, "LASERval": 0, "LASERmax": 1024, "LASERRes": 10,
        "LASERFreq": 5000, ...}}, or those of one channel, None if there is no such laser.
        One on the CAN bus has "node", and "error" if that board did not answer."""
        lasers = {laser["LASERid"]: laser
                  for laser in self._parent.get_json("/laser_get", timeout=timeout)["laser"]["lasers"]}
        return lasers if channel is None else lasers.get(channel)

    def get_laser_max(self, channel=1, timeout=1):
        """Maximum PWM value of a laser (2**resolution, i.e. fully on), None if unknown."""
        return (self.get_laser(channel, timeout=timeout) or {}).get("LASERmax")

    def set_laser_pwm(self, channel=1, frequency=None, resolution=None, value=0, timeout=1):
        """Change PWM frequency (Hz) and/or resolution (bits) of a laser; LASERmax becomes 2**resolution.
        The firmware needs a LASERval with it, so the laser is set to `value` (default off) afterwards.
        Only on-board lasers: CAN slaves ignore LASERFreq/LASERRes.
        """
        payload = {"LASERid": channel, "LASERval": int(value)}
        if frequency is not None:
            payload["LASERFreq"] = int(frequency)
        if resolution is not None:
            payload["LASERRes"] = int(resolution)
        return self._parent.post_json("/laser_act", payload, timeout=timeout)

    def set_strobe(self, channel, enable=True, delay_us=0, width_us=20, timeout=2.0):
        """One flash of this laser with every picture of Motor.sweep(), delay_us after the trigger.

        Returns {"strobe": {"supported": 1, "enabled": 1, "remote": 1, "node": 30, "delayUs": 1200,
        "widthUs": 20, "count": 0}, ...}. Refused when it cannot; its .reply has "strobe" then, too.
        """
        return self._parent.post_json("/laser_act", {
            "LASERid": int(channel),
            "strobe": {"enable": int(bool(enable)), "delayUs": int(delay_us), "widthUs": int(width_us)}}, timeout=timeout)

    def set_servo(self, channel=1, value=0, is_blocking=False):
        """A servo motor on the output of a laser."""
        return self._parent.post_json("/laser_act", {"LASERid": channel, "LASERval": value, "servo": 1}, getReturn=is_blocking)
