"""What UC2-REST and a board agree on. The protocol is described in DOCS/SERIAL_PROTOCOL.md
of uc2-esp32."""

# The same number as UC2_PROTOCOL in main/src/serial/Protocol.h of uc2-esp32. It goes up with
# every change that an older host or an older board would get wrong.
PROTOCOL = 3


class UC2Error(Exception):
    """Something between this program and a board went wrong."""


class NoAnswer(UC2Error):
    """No board there, or it did not answer. What was asked for may have happened all the same."""


class Refused(UC2Error):
    """The board did not do it.

    error: "bad_request", "unknown_task", "busy", "limit", "unreachable" or "estop".
    reply: everything the board answered.
    """

    def __init__(self, reply):
        super().__init__(f"{reply.get('message') or 'the board refused it'} ({reply.get('error')})")
        self.error = reply.get("error")
        self.reply = reply


class FirmwareMismatch(UC2Error):
    """A UC2 board whose firmware speaks another protocol. port: where it is; info: what it says it is."""

    def __init__(self, port, info):
        number = info.get("uc2")
        speaks = f"speaks protocol {number}" if number else "is from before protocol 3"
        super().__init__(
            f"The firmware of the UC2 board on {port} {speaks}, this UC2-REST needs protocol {PROTOCOL} "
            f"(image {info.get('image') or 'unknown'}, version {info.get('firmware') or 'unknown'}). "
            "Flash the firmware that belongs to this UC2-REST: in ImSwitch, System Update, Firmware, "
            "over a USB cable; without ImSwitch, tools/flash_frame.py of uc2-esp32.")
        self.port = port
        self.info = info
