class DigitalIn:
    def __init__(self, parent):
        self._parent = parent

    def get_digitalin(self, digitalinid=1, timeout=1):
        """{"digitalinid": 1 to 3, "digitalinval": the level, 0 or 1}"""
        return self._parent.post_json("/digitalin_get", {"digitalinid": digitalinid}, timeout=timeout)["digitalin"]
