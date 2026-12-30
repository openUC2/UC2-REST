"""The asyncio client. No hardware.

Run: python -m unittest tests.test_aio  (from the repo root)
"""
import asyncio
import unittest

from uc2rest import Refused
from uc2rest.aio import AsyncUC2Client
from uc2rest.simulated import SimulatedBoard


class AioTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.board = SimulatedBoard()
        self.client = await AsyncUC2Client.create(serialport=self.board)
        self.addAsyncCleanup(self.client.aclose)

    async def test_motion(self):
        self.assertTrue(self.client.is_connected)
        self.assertEqual((await self.client.move_axis("X", 1000)).end, "reached")
        self.assertEqual((await self.client.move_axis("X", -200)).positions["X"], 800)
        self.assertEqual((await self.client.get_positions())[1], 800)
        self.assertEqual((await self.client.home_axis("X", speed=100000)).end, "reached")
        self.board.estop = True
        with self.assertRaises(Refused):
            await self.client.move_axis("X", 1000)

    async def test_cancelled_move_stops(self):
        task = asyncio.create_task(self.client.move_axis("X", 1000000))
        await asyncio.sleep(0.1)
        self.assertTrue(self.client.sync.motor.moving["X"])
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse((await self.client.call(self.client.sync.motor.state))["X"].moving)

    async def test_events(self):
        async def first(count):
            seen = []
            async for event in self.client.events():
                seen.append(event)
                if len(seen) == count:
                    return seen
        both = [asyncio.create_task(first(2)) for _ in range(2)]
        await asyncio.sleep(0.01)
        self.board.drive(1, 4200)
        self.board.event("estop", active=1)
        for seen in await asyncio.wait_for(asyncio.gather(*both), 1):
            self.assertEqual(seen, [{"event": "position", "steppers": [{"stepperid": 1, "position": 4200, "moving": 0}]},
                                    {"event": "estop", "active": 1}])

    async def test_the_rest(self):
        self.assertEqual((await self.client.get_firmware_info())["role"], "master")
        self.assertEqual((await self.client.can_scan())["count"], 6)
        self.assertTrue(await self.client.ping())
        await self.client.set_laser(1, 100)
        await self.client.led_fill(1, 2, 3)
        await self.client.led_off()
        await self.client.galvo_goto(1, 2)
        await self.client.stop()


if __name__ == "__main__":
    unittest.main()
