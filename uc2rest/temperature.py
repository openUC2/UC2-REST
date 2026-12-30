import threading

from .protocol import UC2Error


class Temperature:
    """A heater with a temperature sensor; the board keeps the temperature with a PID loop."""

    def __init__(self, parent):
        self._parent = parent
        self._temperature = -273.15         # not measured yet
        self._stop = threading.Event()

    def set_temperature(self, active=1, Kp=1000, Ki=0.1, Kd=0.1, target=37, timeout=600000000, updaterate=1000):
        """target in °C. timeout in ms: the board stops heating after it. updaterate: ms between two steps
        of the loop."""
        return self._parent.post_json("/heat_act", {"active": int(active), "Kp": Kp, "Ki": Ki, "Kd": Kd, "target": target,
                                                    "timeout": timeout, "updaterate": updaterate})

    def stop_heating(self):
        return self.set_temperature(active=0)

    def get_temperature(self, timeout=0.5, isBlocking=False):
        """In °C. isBlocking: asks the board, otherwise the value of the last question."""
        if isBlocking:
            self._temperature = self._parent.get_json("/heat_get", timeout=timeout)["heat"]
        return self._temperature

    def start_temperature_polling(self, period=5):
        """Asks the board every `period` seconds, for get_temperature()."""
        self.stop_temperature_polling()
        stop = self._stop = threading.Event()

        def poll():
            while not stop.wait(period):
                try:
                    self.get_temperature(isBlocking=True)
                except UC2Error as e:
                    self._parent.logger.warning("The temperature: %s", e)

        threading.Thread(target=poll, name="uc2-temperature", daemon=True).start()

    def stop_temperature_polling(self):
        self._stop.set()
