import time
import json
import re
import zlib
import threading
from pathlib import Path

try:
    import serial
    HAS_SERIAL = True
except ImportError:
    HAS_SERIAL = False


# ============================================================================
# CANopen OTA (serial -> ESP32 master -> CAN) protocol constants
# ----------------------------------------------------------------------------
# Mirrors tools/ota/canopen_ota_serial.py in uc2-ESP. The master accepts a
# JSON preamble ``/ota_start`` and then expects the raw firmware bytes
# streamed over serial. After each CHUNK_SIZE bytes it answers with
# ``{"ota_rx": <total_bytes>}`` until the final ``{"ota_status": "success"}``.
# ============================================================================

STREAMING_BAUD = 921600       # fallback only: streaming must use the master's UART rate,
                              # so the parent link's baudrate is the default
CHUNK_SIZE = 4096             # bytes per ACK-paced write
READY_TIMEOUT_S = 15.0        # wait for {"ota_status":"ready"}; longer than the master's
                              # 10 s waitForNodeReachable, so a late "ready" is not missed
FLASH_TIMEOUT_S = 600.0       # SDO domain transfer can take minutes
ACK_TIMEOUT_S = 30.0          # per-chunk wait for {"ota_rx": N}
INTER_CHUNK_DELAY_S = 0.0     # >0 only if host overruns master's UART

# Match standalone JSON objects on a single line.
_JSON_LINE_RE = re.compile(rb"\{[^\n]*\}")


class CANOTA(object):
    """Updates the firmware of a node over the CAN bus: laptop -> serial -> master -> CAN -> node."""

    def __init__(self, parent=None):
        self._parent = parent
        # Threading event: set to True to request cancellation of any running
        # streaming upload.
        self._cancel_event = threading.Event()

    def cancel_streaming_ota(self):
        """Request cancellation of any running streaming upload.

        The upload worker checks this flag at every chunk boundary and will
        abort cleanly (restoring the parent serial connection) on the next
        iteration.
        """
        self._cancel_event.set()

    def start_can_streaming_ota(self, can_id: int, firmware_path: str,
                                 progress_callback=None, status_callback=None,
                                 port: str = None, baud: int = None):
        """
        Upload firmware to a CAN slave via the CANopen OTA path
        (laptop -> serial -> ESP32 master -> CAN -> slave).

        :param can_id: Target slave CANopen node ID (e.g., 11 for Motor X)
        :param firmware_path: Path to the firmware binary (.bin file)
        :param progress_callback: Function(chunk_idx, total_chunks, bytes_sent, speed_kbps)
        :param status_callback: Function(status_str, success_bool)
        :param port: Serial port (default: use parent's port)
        :param baud: Baud rate for streaming. The master never switches baud,
            so this must be its UART rate (default: the parent link's baudrate,
            STREAMING_BAUD without a parent). The parent link is restored at
            its own baudrate afterwards.
        :return: Thread handle; join + read .result for success/failure.
        """
        if not HAS_SERIAL:
            if status_callback:
                status_callback("Serial library not available", False)
            return False

        firmware_path = Path(firmware_path)
        if not firmware_path.exists():
            if status_callback:
                status_callback(f"Firmware not found: {firmware_path}", False)
            return False

        if port is None and self._parent and hasattr(self._parent, "serial"):
            port = self._parent.serial.serialport
        if baud is None:
            parent_serial = getattr(self._parent, "serial", None)
            baud = getattr(parent_serial, "baudrate", None) or STREAMING_BAUD

        if not port:
            if status_callback:
                status_callback("No serial port specified", False)
            return False

        firmware_data = firmware_path.read_bytes()
        if not firmware_data:
            if status_callback:
                status_callback("Firmware file is empty", False)
            return False

        firmware_size = len(firmware_data)
        crc32 = zlib.crc32(firmware_data) & 0xFFFFFFFF
        num_chunks = (firmware_size + CHUNK_SIZE - 1) // CHUNK_SIZE

        if status_callback:
            status_callback(
                f"Firmware: {firmware_size} bytes, {num_chunks} chunks, "
                f"CRC32: 0x{crc32:08X}", True)

        upload_thread = threading.Thread(
            target=self._streaming_upload_worker,
            args=(can_id, port, baud, firmware_data, firmware_size,
                  crc32, num_chunks, progress_callback, status_callback)
        )
        upload_thread.daemon = True
        # Reset any previous cancellation before starting the new upload
        self._cancel_event.clear()
        upload_thread.start()

        return upload_thread

    def start_can_streaming_ota_blocking(self, can_id: int, firmware_path: str,
                                          progress_callback=None, status_callback=None,
                                          port: str = None, baud: int = None):
        """Blocking variant of :meth:`start_can_streaming_ota`."""
        thread = self.start_can_streaming_ota(
            can_id, firmware_path, progress_callback, status_callback, port, baud
        )
        if isinstance(thread, threading.Thread):
            thread.join()
            return getattr(thread, 'result', False)
        return False

    def _streaming_upload_worker(self, can_id, port, baud, firmware_data, firmware_size,
                                  crc32, num_chunks,
                                  progress_callback, status_callback):
        """Worker thread for the ``/ota_start`` streaming upload."""
        ser = None
        parent_serial_was_open = False
        restore_baud = baud
        # True once the master itself ended the session (ready-phase error,
        # error during streaming, or the final success/error). Then it is back
        # in JSON mode and the parent link can be re-attached without the
        # DTR/RTS reset. After a host-side timeout/cancel/exception the master
        # may still be in binary receive mode (it swallows JSON for 30 s), so
        # the reset stays the recovery path.
        master_idle = False
        result = False

        try:
            # Step 1: Close parent's serial connection temporarily so we can
            # take exclusive control of the port.
            if self._parent and hasattr(self._parent, "serial"):
                parent_serial = self._parent.serial
                if parent_serial.serialdevice and parent_serial.serialdevice.isOpen():
                    parent_serial_was_open = True
                    restore_baud = parent_serial.baudrate or baud
                    if status_callback:
                        status_callback("Closing parent serial connection...", True)
                    parent_serial.closeSerial()
                    time.sleep(1.0)

            # Step 2: Open raw serial connection.
            if status_callback:
                status_callback(
                    f"Opening streaming connection on {port} at {baud} baud...", True)
            if hasattr(serial, "tools") and hasattr(serial.tools, "list_ports_common") \
                    and isinstance(port, serial.tools.list_ports_common.ListPortInfo):
                port = port.device
            ser = serial.Serial(port, baud, timeout=0.05)
            time.sleep(0.5)
            ser.reset_input_buffer()

            # Step 3: Send the JSON preamble and wait for ``ready``.
            cmd = json.dumps({
                "task": "/ota_start",
                "ota": {
                    "nodeId": can_id,
                    "size": firmware_size,
                    "crc32": f"0x{crc32:08X}",
                },
            })
            if status_callback:
                status_callback(f"Sending /ota_start for node {can_id}...", True)
            print(f"  TX: {cmd}")
            ser.write((cmd + "\n").encode())
            ser.flush()

            ready = self._wait_for_status(
                ser, time.time() + READY_TIMEOUT_S, key_values=("ready",),
                status_callback=status_callback)
            if not ready or ready.get("ota_status") != "ready":
                master_idle = ready is not None  # it answered with an error
                if status_callback:
                    status_callback(f"Master did not become ready: {ready}", False)
                return
            if status_callback:
                status_callback(f"Master ready: {ready}", True)

            # Step 4: Stream raw firmware bytes — strictly ACK-paced.
            if status_callback:
                status_callback(
                    f"Uploading {firmware_size} bytes "
                    f"(ACK-paced, {CHUNK_SIZE} B chunks)...", True)

            start_time = time.time()
            sent = 0
            last_ack = 0
            ack_buf = bytearray()
            chunk_no = 0

            while sent < firmware_size:
                # Honour cancellation requests between chunks
                if self._cancel_event.is_set():
                    if status_callback:
                        status_callback("Upload cancelled by user", False)
                    return

                end = min(sent + CHUNK_SIZE, firmware_size)
                payload = firmware_data[sent:end]
                chunk_no += 1
                t_send = time.time()
                ser.write(payload)
                ser.flush()
                sent = end

                # Block until the master ACKs at least ``sent`` bytes.
                deadline = time.time() + ACK_TIMEOUT_S
                while last_ack < sent:
                    # Check for cancellation inside the ACK wait loop as well
                    if self._cancel_event.is_set():
                        if status_callback:
                            status_callback("Upload cancelled by user", False)
                        return
                    last_ack, err = self._drain_acks(ser, ack_buf, last_ack)
                    if err is not None:
                        master_idle = True  # the master cleaned up before reporting
                        if status_callback:
                            status_callback(
                                f"Master reported error at chunk #{chunk_no}: {err}",
                                False)
                        time.sleep(0.3)
                        self._drain_acks(ser, ack_buf, last_ack)
                        return
                    if last_ack >= sent:
                        break
                    if time.time() > deadline:
                        if status_callback:
                            status_callback(
                                f"Timeout waiting for ACK at chunk #{chunk_no} "
                                f"(sent={sent}, last_ack={last_ack})", False)
                        time.sleep(0.3)
                        self._drain_acks(ser, ack_buf, last_ack)
                        return
                    time.sleep(0.002)

                if progress_callback:
                    elapsed = time.time() - start_time
                    speed = sent / elapsed / 1024 if elapsed > 0 else 0
                    progress_callback(chunk_no, num_chunks, sent, speed)

                if INTER_CHUNK_DELAY_S > 0:
                    time.sleep(INTER_CHUNK_DELAY_S)

            elapsed = time.time() - start_time
            if elapsed > 0 and status_callback:
                status_callback(
                    f"Transfer: {elapsed:.1f}s "
                    f"({firmware_size / elapsed / 1024:.1f} KB/s)", True)

            # Step 5: Wait for the flashing -> success/error transition.
            if status_callback:
                status_callback(
                    "Waiting for slave flash result (may take minutes)...", True)
            final = self._wait_for_status(
                ser, time.time() + FLASH_TIMEOUT_S,
                key_values=("success", "error"),
                status_callback=status_callback)
            if final is None:
                if status_callback:
                    status_callback("Timed out waiting for OTA result", False)
                return
            master_idle = True
            if final.get("ota_status") == "success":
                if status_callback:
                    status_callback(
                        "OTA flash successful — slave will reboot.", True)
                result = True
            else:
                if status_callback:
                    status_callback(f"OTA flash failed: {final}", False)

        except Exception as e:
            if status_callback:
                status_callback(f"Error: {str(e)}", False)

        finally:
            if ser and ser.isOpen():
                ser.close()

            if parent_serial_was_open and self._parent and hasattr(self._parent, "serial"):
                if status_callback:
                    status_callback("Restoring serial connection...", True)
                time.sleep(1.0)
                try:
                    self._parent.serial.openDevice(port, restore_baud, reset=not master_idle)
                except Exception as e:
                    if status_callback:
                        status_callback(
                            f"Warning: Could not restore serial: {e}", False)

        threading.current_thread().result = result

    # ========================================================================
    # Streaming protocol helpers (mirror canopen_ota_serial.py)
    # ========================================================================

    @staticmethod
    def _try_extract_json_status(buf: bytes):
        """Return the first JSON object on ``buf`` containing ``ota_status``
        or ``ota_rx``, else None."""
        for match in _JSON_LINE_RE.findall(buf):
            try:
                obj = json.loads(match.decode(errors="ignore"))
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and ("ota_status" in obj or "ota_rx" in obj):
                return obj
        return None

    def _wait_for_status(self, ser, deadline, key_values=None,
                          status_callback=None):
        """Read until ``key_values`` matches ``ota_status`` or deadline elapses."""
        buf = bytearray()
        while time.time() < deadline:
            chunk = ser.read(ser.in_waiting or 1)
            # debug print of chunks 
            # self._parent.logger.debug(f"Received chunk: {chunk}")
            if chunk:
                buf.extend(chunk)
                obj = self._try_extract_json_status(bytes(buf))
                if obj is not None:
                    if key_values is None:
                        return obj
                    status = obj.get("ota_status")
                    if status in key_values:
                        return obj
                    if status == "error":
                        return obj
                    idx = bytes(buf).rfind(b"}")
                    if idx > 0:
                        del buf[: idx + 1]
            else:
                time.sleep(0.005)
        return None

    def _drain_acks(self, ser, ack_buf: bytearray, last_ack: int):
        """Read pending bytes, return (latest_ack, error_obj_or_None)."""
        latest = last_ack
        err = None
        if ser.in_waiting:
            ack_buf.extend(ser.read(ser.in_waiting))
        for match in _JSON_LINE_RE.findall(bytes(ack_buf)):
            try:
                obj = json.loads(match.decode(errors="ignore"))
            except json.JSONDecodeError:
                continue
            if "ota_rx" in obj:
                try:
                    latest = max(latest, int(obj["ota_rx"]))
                except (TypeError, ValueError):
                    pass
            elif obj.get("ota_status") == "error":
                err = obj
        # Drop processed lines so we don't re-match them forever.
        nl = ack_buf.rfind(b"\n")
        if nl >= 0:
            del ack_buf[: nl + 1]
        return latest, err