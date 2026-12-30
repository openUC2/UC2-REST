class DigitalOut:
    """Three outputs, digitaloutid 1 to 3."""

    def __init__(self, parent):
        self._parent = parent

    def set_digitalout(self, digitaloutid=1, digitaloutval=0, timeout=1):
        """0: low, 1: high, -1: a short pulse."""
        return self._parent.post_json("/digitalout_act", {"digitaloutid": digitaloutid, "digitaloutval": digitaloutval}, timeout=timeout)

    def sendTrigger(self, triggerId=1):
        """A short pulse."""
        return self.set_digitalout(triggerId, -1)

    def get_digitalout(self, digitaloutid=1, timeout=1):
        """{"digitaloutid", "digitaloutval", "digitaloutpin"}"""
        return self._parent.post_json("/digitalout_get", {"digitaloutid": digitaloutid}, timeout=timeout)["digitalout"]

    def set_trigger(self, trigger1=False, delayOn1=0, delayOff1=0, trigger2=False, delayOn2=0, delayOff2=0, trigger3=False, delayOn3=0, delayOff3=0):
        """Each output that is on gives a pulse from delayOn to delayOff ms after a start signal."""
        payload = {}
        for i, on, start, stop in ((1, trigger1, delayOn1, delayOff1), (2, trigger2, delayOn2, delayOff2), (3, trigger3, delayOn3, delayOff3)):
            payload.update({f"digitalout{i}IsTrigger": on, f"digitalout{i}TriggerDelayOn": start, f"digitalout{i}TriggerDelayOff": stop})
        return self._parent.post_json("/digitalout_act", payload)

    def reset_triggertable(self):
        return self._parent.post_json("/digitalout_act", {"digitaloutistriggerreset": 1})
