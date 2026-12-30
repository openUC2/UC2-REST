class Message:
    """The buttons of the gamepad: 1 triangle, 2 cross, 3 circle, 4 square."""

    def __init__(self, parent):
        self._parent = parent
        self._callbacks = {}        # key: function
        parent.serial.register_callback(self._message, "message")

    def _message(self, event):
        callback = self._callbacks.get(event["key"])
        if callback:
            callback(event["data"])

    def register_callback(self, key, callback):
        """callback(data) when this button is pressed; a key has one callback."""
        self._callbacks[key] = callback

    def trigger_message(self, key=1, value=1):
        """The board sends the event of this button, as if it had been pressed."""
        return self._parent.post_json("/message_act", {"message": {"key": key, "value": value}})
