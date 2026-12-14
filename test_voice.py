import asyncio
import tempfile
import unittest
import uuid
from hub import Hub
from voice import Voice, Leg


class FakeBrowser:
    def __init__(self):
        self.up = asyncio.Queue()
        self.down = asyncio.Queue()

    async def receive_bytes(self):
        return await self.up.get()

    async def send_bytes(self, data):
        await self.down.put(data)

    async def send_json(self, data):
        pass


class MediaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.h = Hub(root.name, False)
        self.addCleanup(self.h.db.close)
        (self.h.bridge / "outgoing").mkdir()
        self.v = Voice(self.h)
        self.ws = FakeBrowser()
        self.leg = Leg(self.v, self.ws)
        self.v.active = self.leg
        await self.v.start(0)
        self.addCleanup(self.v.server.close)
        self.addCleanup(self.leg.done.set)

    async def connect(self, uid):
        port = self.v.server.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"\x01\x00\x10" + uid.bytes)
        await w.drain()
        self.addCleanup(w.close)
        return r, w

    async def test_two_way_pcm(self):
        r, w = await self.connect(self.leg.uid)
        await asyncio.wait_for(self.leg.connected, 2)
        up = asyncio.create_task(self.leg.upload())
        down = asyncio.create_task(self.leg.download())
        try:
            frame = bytes(range(160)) * 2
            await self.ws.up.put(frame)
            self.assertEqual(
                await asyncio.wait_for(r.readexactly(323), 2), b"\x10\x01\x40" + frame
            )
            w.write(b"\x10\x01\x40" + frame[::-1])
            self.assertEqual(await asyncio.wait_for(self.ws.down.get(), 2), frame[::-1])
        finally:
            up.cancel()
            down.cancel()
            await asyncio.gather(up, down, return_exceptions=True)

    async def test_quiet_web_pickup(self):
        self.h.save("blocked", ["400*"])
        c = self.v.card
        c.settings.update(calls=True, notify=True, auto=True)
        c.event({"type": "incoming_call", "from": "400123", "call_id": "in"})
        key = "c" * 32
        c.event(dict(type="web_pickup_key", call_id="in", recording_id=key))
        self.assertFalse((self.h.bridge / ("ring-" + key)).exists())
        self.assertTrue(self.h.queue.empty())
        job = asyncio.create_task(self.leg.run({"action": "answer", "token": "in"}))
        try:
            await asyncio.sleep(0)
            uid = uuid.UUID((self.h.bridge / ("pickup-" + key)).read_text())
            r, w = await self.connect(uid)
            await asyncio.wait_for(self.leg.connected, 2)
            c.event(dict(type="call_connected", call_id="in"))
            frame = bytes(range(160)) * 2
            w.write(b"\x10\x01\x40" + frame)
            await w.drain()
            self.assertEqual(await asyncio.wait_for(self.ws.down.get(), 2), frame)
            c.event(dict(type="call_disconnected", call_id="in"))
            await asyncio.wait_for(job, 2)
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            self.leg.finish()

    async def test_wrong_session(self):
        r, w = await self.connect(uuid.uuid4())
        self.assertEqual(await asyncio.wait_for(r.read(1), 2), b"")
        self.assertFalse(self.leg.connected.done())

    async def test_line_selector(self):
        from voice import DESTINATION

        for dst in ("10000", "13" + "0" * 9, "010" + "0" * 9, "4001234567"):
            self.assertTrue(DESTINATION.fullmatch(dst))
            self.assertTrue(DESTINATION.fullmatch("125831" + dst))
        for dst in ("", "110", "12583110000", "001234567890", "10000#", "10000\n"):
            with self.assertRaises(ValueError):
                self.leg.originate("125831" + dst)
        self.leg.originate("12583110000")
        self.assertIn("Local/12583110000@web-out/", self.leg.pending.read_text())
        self.leg.finish()

    async def test_cancel_before_modem(self):
        self.leg.originate("10000")
        key = self.leg.ref
        self.leg.finish()
        self.assertIsNone(self.v.card.call)
        actions = []
        self.v.card.send = lambda action, **kwargs: actions.append(
            (action, kwargs["call_id"])
        )
        self.v.card.event({"type": "outgoing_call", "call_id": key})
        self.assertEqual(actions, [("hangup_call", key)])

    async def test_pin_mismatch(self):
        c = self.v.card
        c.pin = "incorrect"
        c.event({"type": "status_response", "mobile": {"iccid": "example"}})
        self.assertFalse(c.verified)
        with self.assertRaisesRegex(RuntimeError, "身份"):
            c.send("dial_call")


class StatusTests(unittest.TestCase):
    def test_usb_qualify_only_once_for_a_fresh_request(self):
        from tools import phone_status
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as root, patch.object(
            phone_status.subprocess, "run"
        ) as run:
            marker = Path(root) / "usb-qualify"
            marker.touch()
            os.utime(marker, (1, 1))
            phone_status.qualify([], Path(root), "601")
            run.assert_not_called()
            marker.write_text("not an endpoint")
            phone_status.qualify([], Path(root), "601")
            phone_status.qualify([], Path(root), "601")
            run.assert_called_once()
            self.assertEqual(
                run.call_args.args[0], ["asterisk", "-rx", "pjsip qualify 601"]
            )

    def test_account_match(self):
        from tools.phone_status import status

        report = "Contact: handset2/sip:user host Avail\nObjects found: 1"
        self.assertEqual(status(report, "handset"), "offline")
        self.assertEqual(status(report, "handset2"), "online")
        self.assertEqual(status("not running", "handset"), "unknown")
