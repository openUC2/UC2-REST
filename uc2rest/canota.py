import json
import threading
import time
import zlib
from pathlib import Path

from .protocol import UC2Error

CHUNK_SIZE = 4096           # bytes per block, as many as the master buffers
READY_TIMEOUT_S = 15.0      # for "ready"; the master looks for the node for up to 10 s
ACK_TIMEOUT_S = 30.0        # for the receipt of a block; before the second one the node erases its flash
FLASH_TIMEOUT_S = 600.0     # for the result; checking and restarting the node


class CANOTA:
    """Updates the firmware of a node over the CAN bus: this computer sends the image to the master,
    the master passes it on. The lines of this transfer are not those of the serial protocol, so a
    new master can update an old node (main/src/canopen/OtaBinaryReceive.h of uc2-esp32): after
    ``/ota_start`` the master answers ``{"ota_status":"ready"}`` and takes the raw bytes in blocks of
    CHUNK_SIZE, each acknowledged with ``{"ota_rx": <bytes so far>}``. At the end comes
    ``{"ota_status":"success"|"error"}``. Meanwhile the port belongs to this class.
    """

    def __init__(self, parent):
        self._parent = parent
        self._cancel_event = threading.Event()
        self._unread = b""

    def cancel_streaming_ota(self):
        """Ends a running transfer at the next block; the node keeps its firmware. Without effect once
        the master has all of it."""
        self._cancel_event.set()

    def start_can_streaming_ota(self, can_id, firmware_path, progress_callback=None, status_callback=None):
        """Sends an image to a node and returns the thread that does it; its .result is True or False.

        can_id: node id, e.g. 11 for the motor X. firmware_path: the app image (.bin).
        progress_callback(block, blocks, bytes, KB/s), status_callback(text, ok)
        """
        def work():
            thread.result = self._update(can_id, firmware_path, progress_callback or (lambda *_: None),
                                         status_callback or (lambda *_: None))
        self._cancel_event.clear()
        thread = threading.Thread(target=work, name="uc2-update", daemon=True)
        thread.result = False
        thread.start()
        return thread

    def start_can_streaming_ota_blocking(self, can_id, firmware_path, progress_callback=None, status_callback=None):
        """The same, but waits for the end and returns the result."""
        thread = self.start_can_streaming_ota(can_id, firmware_path, progress_callback, status_callback)
        thread.join()
        return thread.result

    def _update(self, can_id, firmware_path, progress, say):
        try:
            firmware = Path(firmware_path).read_bytes()
            with self._parent.serial.borrowed() as port:
                self._transfer(port, can_id, firmware, progress, say)
        except (OSError, UC2Error) as e:
            say(str(e), False)
            return False
        say("OTA flash successful, the node restarts", True)
        return True

    def _transfer(self, port, can_id, firmware, progress, say):
        blocks = [firmware[i:i + CHUNK_SIZE] for i in range(0, len(firmware), CHUNK_SIZE)]
        crc32 = f"0x{zlib.crc32(firmware):08X}"
        say(f"Asking node {can_id} to take {len(firmware)} bytes, CRC32 {crc32}", True)
        self._unread = b""
        port.write(json.dumps({"task": "/ota_start", "ota": {
            "nodeId": can_id, "size": len(firmware), "crc32": crc32}}).encode() + b"\n")
        self._expect(port, "ready", READY_TIMEOUT_S)
        began, sent = time.monotonic(), 0
        for number, block in enumerate(blocks, 1):
            port.write(block)
            sent += len(block)
            self._expect(port, sent, ACK_TIMEOUT_S)
            progress(number, len(blocks), sent, sent / 1024 / max(time.monotonic() - began, 0.001))
        say(f"Sent in {time.monotonic() - began:.1f} s, waiting for the node", True)
        self._expect(port, "success", FLASH_TIMEOUT_S)

    def _expect(self, port, wanted, seconds):
        """Reads the lines of the master up to this status, or the receipt of so many bytes."""
        give_up = time.monotonic() + seconds
        while time.monotonic() < give_up:
            if self._cancel_event.is_set() and wanted != "success":
                raise UC2Error("Upload cancelled by user")
            line, end, rest = self._unread.partition(b"\n")
            if not end:
                self._unread += port.read(port.in_waiting or 1)
                continue
            self._unread = rest
            try:
                said = json.loads(line)
            except ValueError:
                continue                    # a log line of a debug image
            if not isinstance(said, dict):
                continue
            if said.get("ota_status") == "error":
                raise UC2Error(f"OTA flash failed: {said}")
            if wanted in (said.get("ota_status"), said.get("ota_rx")):
                return
        raise UC2Error(f"The master did not report {wanted!r} within {seconds:g} s")
