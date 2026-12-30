import time


class CameraTrigger:
    """Tells of every picture that a stage scan (Motor.scan) triggers.

        client.camera_trigger.register_callback("camera", lambda info: camera.snap(info["frame"]))
    """

    def __init__(self, parent):
        self._parent = parent
        self._callbacks = {}
        self._count = 0
        parent.serial.register_callback(self._cam, "cam")

    def _cam(self, event):
        self._count += 1
        info = {"frame": event["frame"], "frame_id": self._count, "timestamp": time.time()}
        for callback in list(self._callbacks.values()):
            callback(info)

    def register_callback(self, key, callback):
        """callback(info) for every picture. info: "frame" counts from 0 in every scan, "frame_id" from 1
        since reset_trigger_count(), "timestamp" is when the event came here. A key has one callback."""
        self._callbacks[key] = callback

    def unregister_callback(self, key):
        self._callbacks.pop(key, None)

    def get_trigger_count(self):
        return self._count

    def reset_trigger_count(self):
        self._count = 0
