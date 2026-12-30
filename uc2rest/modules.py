class Modules:
    def __init__(self, parent):
        self._parent = parent

    def get_modules(self, timeout=1):
        """What this firmware image can do: {"motor": 1, "laser": 1, "strobesweep": 0, ...}"""
        return self._parent.get_json("/modules_get", timeout=timeout)["modules"]
