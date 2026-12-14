"""One authenticated browser per call. Asterisk connects over host loopback."""

import asyncio
import contextlib
import os
import re
import struct
import time
import uuid
from pathlib import Path

from starlette.websockets import WebSocketDisconnect

# Must match the authenticated Asterisk route and the module policy.
DESTINATION = re.compile(
    r"(?:125831)?(?:1[3-9][0-9]{9}|0[1-9][0-9]{8,10}|400[0-9]{7}|[19][0-9]{4})"
)
KEY = re.compile(r"[0-9a-f]{32}")


def atomic(path, body):
    tmp = path.parent / ("." + uuid.uuid4().hex)
    try:
        tmp.write_text(body)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class Voice:
    def __init__(self, hub):
        self.hub = hub
        self.card = hub.cards["CN"]
        self.active = None
        self.server = None

    async def start(self, port):
        self.server = await asyncio.start_server(self.accept, "0.0.0.0", port)

    async def accept(self, reader, writer):
        try:
            hello = await asyncio.wait_for(reader.readexactly(19), 3)
            leg = self.active
            if (
                not leg
                or hello != b"\x01\x00\x10" + leg.uid.bytes
                or leg.connected.done()
            ):
                return
            leg.connected.set_result((reader, writer))
            await leg.done.wait()
        except (TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def handle(self, ws):
        await ws.accept()
        try:
            req = await asyncio.wait_for(ws.receive_json(), 10)
            if (
                self.active
                or not self.card.settings["calls"]
                or not self.card.available()
                or not self.card.verified
                or not self.card.info.get("sip_registered")
            ):
                raise ValueError("线路不可用")
            leg = Leg(self, ws)
            self.active = leg
            try:
                await leg.run(req)
            finally:
                self.active = None
                leg.finish()
        except (
            ValueError,
            RuntimeError,
            OSError,
            WebSocketDisconnect,
            asyncio.IncompleteReadError,
        ):
            pass
        finally:
            with contextlib.suppress(RuntimeError, OSError):
                await ws.close()


class Leg:
    def __init__(self, voice, ws):
        self.c = voice.card
        self.ws = ws
        self.folder = voice.hub.bridge
        self.uid = uuid.uuid4()
        self.connected = asyncio.get_running_loop().create_future()
        self.done = asyncio.Event()
        self.ref = None
        self.pick = None
        self.pending = None

    def originate(self, number):
        if self.c.call or not DESTINATION.fullmatch(number):
            raise ValueError("无效拨号")
        rid = uuid.uuid4().hex
        path = self.folder / "outgoing" / (rid + ".call")
        job = (
            f"Channel: Local/{number}@web-out/n\nMaxRetries: 0\nWaitTime: 60\n"
            f"Setvar: WEBRID={rid}\nSetvar: WEBTIME={int(time.time())}\n"
            f"Application: AudioSocket\nData: {self.uid},127.0.0.1:16289\n"
        )
        # Move a complete job into Asterisk's watched directory.
        tmp = self.folder / ("job-" + rid)
        tmp.write_text(job)
        os.replace(tmp, path)
        self.ref = rid
        self.pending = path
        self.c.start(rid, number, "web", "拨号中")

    async def run(self, req):
        if not isinstance(req, dict):
            return
        if req.get("action") == "dial":
            self.originate(str(req.get("number", "")))
        elif req.get("action") == "answer":
            call = self.c.call
            if not call or req.get("token") != call["id"] or call["state"] != "来电":
                return
            for _ in range(30):
                if self.c.call is not call or call["state"] != "来电":
                    return
                if call.get("pickup"):
                    break
                await asyncio.sleep(0.1)
            else:
                return
            self.pick = self.folder / ("pickup-" + call["pickup"])
            atomic(self.pick, str(self.uid))
            self.ref = call["id"]
        else:
            return
        await self.ws.send_json({"ref": self.ref})
        up = asyncio.create_task(self.upload())
        down = asyncio.create_task(self.download())
        watch = asyncio.create_task(self.watch())
        try:
            await asyncio.wait([up, down, watch], return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (up, down, watch):
                t.cancel()
            await asyncio.gather(up, down, watch, return_exceptions=True)

    async def watch(self):
        deadline = time.monotonic() + 65
        while self.c.call and self.c.call["id"] == self.ref:
            if not self.connected.done() and time.monotonic() > deadline:
                break
            if (
                self.pick
                and self.c.call["state"] == "通话中"
                and not self.connected.done()
            ):
                # A different endpoint may have won the simultaneous ring.
                await asyncio.sleep(2)
                if not self.connected.done():
                    break
            await asyncio.sleep(0.2)

    async def upload(self):
        while True:
            block = await self.ws.receive_bytes()
            if len(block) != 320:
                return
            if self.connected.done() and not self.connected.cancelled():
                _, writer = self.connected.result()
                writer.write(b"\x10\x01\x40" + block)
                await writer.drain()

    async def download(self):
        reader, _ = await asyncio.shield(self.connected)
        await self.ws.send_json({"ready": True})
        while True:
            kind, n = struct.unpack("!BH", await reader.readexactly(3))
            if kind in (0, 255) or n > 8192:
                return
            block = await reader.readexactly(n)
            if kind == 16:
                await self.ws.send_bytes(block)

    def finish(self):
        self.done.set()
        if self.pick:
            self.pick.unlink(missing_ok=True)
        if self.pending:
            self.pending.unlink(missing_ok=True)
        call = self.c.call
        if not self.ref or not call or call["id"] != self.ref:
            return
        if self.pick and not self.connected.done():
            return
        if self.pending and not call.get("confirmed") and call["state"] == "拨号中":
            self.c.cancelled[self.ref] = time.monotonic() + 90
            self.c.change(self.ref, "未接通")
            self.c.call = None
        else:
            with contextlib.suppress(OSError, RuntimeError):
                self.c.send("hangup_call", call_id=self.ref)
