"""UC2-REST for asyncio programs: every call runs in a thread, so the event loop goes on, and the
events of the board come as an async iterator. Needs Python 3.9 or later and is not imported by
uc2rest itself.

    from uc2rest.aio import AsyncUC2Client

    async with await AsyncUC2Client.create(serialport="/dev/ttyUSB0", baudrate=921600) as client:
        await client.move_axis("X", 1000)
        async for event in client.events():
            if event["event"] == "estop": ...
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Callable, Optional

from .motor import Move
from .UC2Client import UC2Client

# What the board tells unasked (DOCS/SERIAL_PROTOCOL.md of uc2-esp32)
EVENTS = ("start", "position", "estop", "gpio", "message", "ptz", "laser", "led", "axis")


class AsyncUC2Client:
    """The wrapped client is ``.sync``; ``await client.call(client.sync.fan.get_fan)`` runs any of its
    functions. Errors are those of UC2Client."""

    def __init__(self, client: UC2Client, events: tuple = EVENTS):
        self._client = client
        self._loop = asyncio.get_running_loop()
        self._queues: list[asyncio.Queue] = []
        for name in events:
            client.serial.register_callback(self._publish, name)

    @classmethod
    async def create(cls, events: tuple = EVENTS, **kwargs: Any) -> "AsyncUC2Client":
        """Connects, with the arguments of UC2Client."""
        return cls(await asyncio.to_thread(lambda: UC2Client(**kwargs)), events)

    # -- plumbing -----------------------------------------------------------

    @property
    def sync(self) -> UC2Client:
        """The wrapped synchronous client (full uc2rest API surface)."""
        return self._client

    @property
    def is_connected(self) -> bool:
        """Whether the serial link is currently alive."""
        return self._client.is_connected

    async def call(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Run any blocking callable (e.g. ``client.sync.motor.state``) off-loop."""
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def aclose(self) -> None:
        """Close the serial connection."""
        await asyncio.to_thread(self._client.close)

    async def __aenter__(self) -> "AsyncUC2Client":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    # -- events ---------------------------------------------------------------

    def _publish(self, event: dict) -> None:
        try:
            self._loop.call_soon_threadsafe(self._publish_on_loop, event)
        except RuntimeError:
            pass  # loop already closed during shutdown

    def _publish_on_loop(self, event: dict) -> None:
        for queue in self._queues:
            if queue.full():
                queue.get_nowait()  # drop oldest
            queue.put_nowait(event)

    async def events(self, queue_size: int = 1024) -> AsyncIterator[dict]:
        """Yield the events of the board as they arrive, e.g.
        ``{"event": "position", "steppers": [{"stepperid": 1, "position": 4200, "moving": 0}]}`` (in steps).

        Multiple consumers may iterate concurrently; each gets its own queue.
        The oldest events are dropped if a consumer falls behind.
        """
        queue: asyncio.Queue = asyncio.Queue(maxsize=queue_size)
        self._queues.append(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._queues.remove(queue)

    # -- motor ----------------------------------------------------------------

    async def move_axis(self, axis: str = "X", steps: float = 0, speed: int = 20000,
                        acceleration: Optional[int] = None, is_absolute: bool = False,
                        is_blocking: bool = True, timeout: Optional[float] = None) -> Move:
        """Move an axis by/to ``steps``, in the units of ``Motor.setup_motor``.

        With ``is_blocking=True`` this returns when the motion is over; ``.end`` of the result says
        how. On cancellation the axis is stopped before CancelledError propagates.
        """
        return await self._motion(axis, self._client.motor.move, {axis: steps}, speed=speed,
                                  acceleration=acceleration, absolute=is_absolute, wait=is_blocking, timeout=timeout)

    async def home_axis(self, axis: str = "X", speed: int = 15000, direction: int = -1,
                        is_blocking: bool = True, **kwargs: Any) -> Move:
        """Home an axis, see ``Motor.home``. Like ``move_axis`` otherwise."""
        return await self._motion(axis, self._client.motor.home, axis, speed=speed, direction=direction,
                                  wait=is_blocking, **kwargs)

    async def _motion(self, axis: str, fn: Callable[..., Move], *args: Any, **kwargs: Any) -> Move:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except asyncio.CancelledError:
            await asyncio.shield(self.stop(axis))
            raise

    async def stop(self, axis: Optional[str] = None) -> None:
        """Stop one axis (or all axes when ``axis`` is None)."""
        await asyncio.to_thread(self._client.motor.stop, axis)

    async def get_positions(self) -> dict:
        """Ask the board where all axes are: {stepperid: position}."""
        state = await asyncio.to_thread(self._client.motor.state)
        return {axis: s.position for axis, s in state.items()}

    # -- illumination -----------------------------------------------------------

    async def set_laser(self, channel: int = 1, value: int = 0) -> Any:
        """Set a laser/LED PWM channel value."""
        return await asyncio.to_thread(self._client.laser.set_laser, channel, value, is_blocking=True)

    async def led_fill(self, r: int = 255, g: int = 255, b: int = 255) -> Any:
        """Fill the full LED matrix with one colour."""
        return await asyncio.to_thread(
            self._client.led.send_LEDMatrix_full, (r, g, b)
        )

    async def led_off(self) -> Any:
        """Turn the whole LED matrix off."""
        return await asyncio.to_thread(self._client.led.send_LEDMatrix_full, (0, 0, 0))

    # -- objective changer --------------------------------------------------------

    async def objective_move(self, slot: int = 1, is_blocking: bool = True) -> Any:
        """Move the objective slider to a slot (1-based)."""
        return await asyncio.to_thread(
            lambda: self._client.objective.move(slot=slot, isBlocking=is_blocking)
        )

    async def objective_home(self, is_blocking: bool = True) -> Any:
        """Home the objective slider."""
        return await asyncio.to_thread(
            lambda: self._client.objective.home(isBlocking=is_blocking)
        )

    async def objective_calibrate(self, is_blocking: bool = True) -> Any:
        """Calibrate the objective slider end positions."""
        return await asyncio.to_thread(
            lambda: self._client.objective.calibrate(isBlocking=is_blocking)
        )

    async def objective_status(self) -> Any:
        """Read the objective slider status."""
        return await asyncio.to_thread(self._client.objective.getstatus)

    # -- CAN fleet ----------------------------------------------------------------

    async def can_scan(self) -> Any:
        """The boards on the CAN bus, see ``CAN.scan``."""
        return await asyncio.to_thread(self._client.can.scan)

    # -- galvo -------------------------------------------------------------------

    async def galvo_goto(self, x: int, y: int) -> Any:
        """Move the galvo to an absolute XY position (DAC counts)."""
        return await asyncio.to_thread(self._client.galvo.set_position, x, y)

    async def galvo_scan(self, **kwargs: Any) -> Any:
        """Configure and start a galvo scan (see ``Galvo.set_galvo_scan`` kwargs)."""
        return await asyncio.to_thread(lambda: self._client.galvo.set_galvo_scan(**kwargs))

    async def galvo_circle(self, **kwargs: Any) -> Any:
        """Start a circle (ring) scan (see ``Galvo.set_circle`` kwargs)."""
        return await asyncio.to_thread(lambda: self._client.galvo.set_circle(**kwargs))

    async def galvo_stop(self) -> Any:
        """Stop any active galvo scan."""
        return await asyncio.to_thread(self._client.galvo.stop_galvo_scan)

    async def galvo_status(self) -> Any:
        """Read the galvo status."""
        return await asyncio.to_thread(self._client.galvo.get_galvo_status)

    # -- system --------------------------------------------------------------------

    async def get_firmware_info(self) -> dict:
        """What the board says about itself, see ``State.get_state``."""
        return await asyncio.to_thread(self._client.state.get_state)

    async def ping(self, timeout: float = 0.5) -> bool:
        """Check link liveness."""
        return await asyncio.to_thread(self._client.serial.ping, timeout)
