"""LED panel display: a 64 x 32 RGB LED panel on an Adafruit Matrix Portal S3, a CAN node (32)
of a UC2 microscope (firmware env UC2_canopen_slave_ledpanel, protocol in uc2-esp32
DOCS/LED_PANEL_DISPLAY.md).

It takes the status OLED's /display_act and /display_get with more keys. Through the CAN master
the command names the node, {"task":"/display_act","node":32,"display":{...}}; the master sends
the display object to the node as JSON text (at most 1000 bytes). On the panel's own USB port
the node is left out (node=None).

    panel = ESP32.display.panel()          # node 32 through the master
    panel.show_status("Well B3", title="Experiment", detail="Image 38/96", progress=40, level="run")
    panel.show_workflow(["Load", "Focus", "Scan", "Save"], step=2, title="Slide scan")
    panel.show_advert(text=["openUC2 FRAME"], url="openuc2.com")
    panel.get_state()
"""
import json

from .display import _ascii

MODES = ("off", "advert", "status", "workflow", "test")
LEVELS = ("info", "run", "ok", "warn", "error")
SCENES = ("logo", "cubes", "scope", "ticker")

# Longest strings the firmware keeps (characters, ASCII)
MAX_TITLE = 31
MAX_LINE = 63
MAX_STEP = 15
MAX_STEPS = 16
MAX_ADVERT_LINE = 47
MAX_ADVERT_LINES = 4
MAX_URL = 31
JSON_MAX = 1000      # longest display object the master forwards over CAN (bytes, compact JSON)

DEFAULT_NODE = 32


def _clamp(value, lo, hi):
    return int(max(lo, min(hi, int(value))))


def display_object(mode=None, title=None, status=None, detail=None, progress=None, level=None,
                   steps=None, step=None, brightness=None, idle=None, interleave=None, flip=None,
                   on=None, advert=None, splash=None, clear=None):
    """The "display" object of /display_act: only the keys given, cleaned up and range-checked.

    Raises ValueError for an unknown mode, level or advert scene.
    """
    d = {}
    if clear:
        d["clear"] = 1
    if mode is not None:
        if mode not in MODES:
            raise ValueError(f"mode {mode!r} is not one of {MODES}")
        d["mode"] = mode
    if title is not None:
        d["title"] = _ascii(title, MAX_TITLE)
    if status is not None:
        d["status"] = _ascii(status, MAX_LINE)
    if detail is not None:
        d["detail"] = _ascii(detail, MAX_LINE)
    if progress is not None:
        d["progress"] = -1 if progress < 0 else _clamp(progress, 0, 100)
    if level is not None:
        if level not in LEVELS:
            raise ValueError(f"level {level!r} is not one of {LEVELS}")
        d["level"] = level
    if steps is not None:
        d["steps"] = [_ascii(s, MAX_STEP) for s in list(steps)[:MAX_STEPS]]
    if step is not None:
        d["step"] = -1 if step < 0 else int(step)
    if brightness is not None:
        d["brightness"] = _clamp(brightness, 0, 255)
    if idle is not None:
        d["idle"] = _clamp(idle, 0, 65535)
    if interleave is not None:
        d["interleave"] = _clamp(interleave, 0, 65535)
    if flip is not None:
        d["flip"] = 1 if flip else 0
    if on is not None:
        d["on"] = 1 if on else 0
    if advert is not None:
        d["advert"] = advert_object(**advert) if isinstance(advert, dict) else advert
    if splash:
        d["splash"] = 1
    return d


def advert_object(text=None, url=None, scenes=None):
    """The "advert" object: up to 4 text lines, the website, the scenes in their order."""
    a = {}
    if text is not None:
        lines = [text] if isinstance(text, str) else list(text)
        a["text"] = [_ascii(t, MAX_ADVERT_LINE) for t in lines[:MAX_ADVERT_LINES]]
    if url is not None:
        a["url"] = _ascii(url, MAX_URL)
    if scenes is not None:
        unknown = [s for s in scenes if s not in SCENES]
        if unknown:
            raise ValueError(f"unknown advert scenes {unknown}; known: {SCENES}")
        a["scenes"] = list(scenes)
    return a


def compact_size(display):
    """Bytes of the display object as the master sends it (compact JSON)."""
    return len(json.dumps(display, separators=(",", ":")).encode("utf-8"))


class LedPanel(object):
    """The LED panel display on CAN node ``node`` (through the master), or, with node=None, on
    the board this client is connected to."""

    def __init__(self, display, node=DEFAULT_NODE):
        self._display = display
        self._parent = display._parent
        self.node = node
        self.last_error = None

    # ── sending ──────────────────────────────────────────────────────────────

    def send(self, display, wait=True, timeout=3):
        """/display_act with this display object.

        wait: block for the reply; returns True when the panel took the command. Through the
        master an error reply ({"node":32,"error":...,"abort":...}) gives False and sets
        ``last_error``. wait=False sends and returns None.
        """
        if self.node is not None and compact_size(display) > JSON_MAX:
            raise ValueError(f"display object is {compact_size(display)} bytes as JSON; "
                             f"the master forwards at most {JSON_MAX} (send it in parts)")
        payload = {"task": "/display_act", "display": display}
        if self.node is not None:
            payload["node"] = int(self.node)
        if not wait:
            self._parent.post_json("/display_act", payload, getReturn=False)
            return None
        r = self._parent.post_json("/display_act", payload, getReturn=True, timeout=timeout,
                                   accept=lambda f: "success" in f or "error" in f)
        reply = self._first(r, lambda f: "success" in f or "error" in f)
        if reply is None:
            self.last_error = "no reply"
            return False
        if "error" in reply:
            self.last_error = reply.get("error")
            return False
        self.last_error = None
        return reply.get("success", 0) == 1 or reply.get("success") is True

    def get_state(self, timeout=3):
        """/display_get: the panel's state (all fields on its own USB port; through the master
        the fields of its state word: present, mode, brightness, limited, idleFallback,
        lastRejected, updates). {} when nothing answered."""
        payload = {"task": "/display_get"}
        if self.node is not None:
            payload["node"] = int(self.node)
        r = self._parent.post_json("/display_get", payload, getReturn=True, timeout=timeout,
                                   accept=lambda f: "display" in f or "error" in f)
        reply = self._first(r, lambda f: "display" in f or "error" in f)
        if reply is None or "error" in reply:
            self.last_error = None if reply is None else reply.get("error")
            return {}
        state = reply.get("display")
        return state if isinstance(state, dict) else {}

    def is_present(self, timeout=3):
        """True when the node answers and its panel runs."""
        return bool(self.get_state(timeout=timeout).get("present", 0))

    # ── content ──────────────────────────────────────────────────────────────

    def show_status(self, status, title=None, detail=None, progress=None, level=None, **kw):
        """Status screen: headline, main line (scrolls), detail line, progress bar, level tag."""
        return self.send(display_object(mode="status", title=title, status=status, detail=detail,
                                        progress=progress, level=level), **kw)

    def show_workflow(self, steps, step=0, title=None, progress=None, detail=None, level=None, **kw):
        """Workflow screen: up to 16 steps as boxes, the current one named below."""
        return self.send(display_object(mode="workflow", steps=steps, step=step, title=title,
                                        progress=progress, detail=detail, level=level), **kw)

    def set_step(self, step, progress=None, detail=None, level=None, **kw):
        """Move the workflow on to step ``step`` (0-based, -1 none)."""
        return self.send(display_object(step=step, progress=progress, detail=detail, level=level), **kw)

    def show_advert(self, text=None, url=None, scenes=None, **kw):
        """Advert: logo, website, running text, cube and microscope animations. The given
        content is stored on the panel; without arguments the stored advert is shown."""
        advert = advert_object(text=text, url=url, scenes=scenes)
        return self.send(display_object(mode="advert", advert=advert or None), **kw)

    def set_mode(self, mode, **kw):
        """"advert", "status", "workflow", "test" (colour fields and the current estimate) or "off"."""
        return self.send(display_object(mode=mode), **kw)

    def clear(self, **kw):
        """Empty title, status, detail and steps; hide the bar."""
        return self.send(display_object(clear=True), **kw)

    # ── settings (stored on the panel) ──────────────────────────────────────

    def set_brightness(self, brightness=255, **kw):
        """0-255; each frame stays within the panel's current limit anyway."""
        return self.send(display_object(brightness=brightness), **kw)

    def set_idle(self, seconds=300, **kw):
        """Seconds without an update before status/workflow fall back to the advert; 0 never."""
        return self.send(display_object(idle=seconds), **kw)

    def set_interleave(self, seconds=0, **kw):
        """Alternate status/workflow and the advert, each for ``seconds``; 0 off."""
        return self.send(display_object(interleave=seconds), **kw)

    def set_flip(self, flip=True, **kw):
        return self.send(display_object(flip=flip), **kw)

    def set_on(self, on=True, **kw):
        return self.send(display_object(on=on), **kw)

    def show_splash(self, **kw):
        return self.send(display_object(splash=True), **kw)

    # ── internal ─────────────────────────────────────────────────────────────

    @staticmethod
    def _first(r, accept):
        frames = r if isinstance(r, list) else [r]
        for f in frames:
            if isinstance(f, dict) and accept(f):
                return f
        return None
