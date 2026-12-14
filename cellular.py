"""Authenticated device transport. Only enabled for explicitly paired cards."""

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from starlette.websockets import WebSocketDisconnect

log = logging.getLogger("uvicorn.error")


def mac(key, data):
    return hmac.digest(key, data.encode(), "sha256").hex()


class Session:
    """Fresh nonces, direction-specific keys, authenticated ordered frames."""

    def __init__(self, key, context, client=False):
        self.master = bytes.fromhex(mac(key, context))
        self.tx, self.rx = ("up", "down") if client else ("down", "up")
        self.sent = self.received = 0

    def key(self, name):
        return bytes.fromhex(mac(self.master, name))

    def seal(self, message):
        self.sent += 1
        iv = secrets.token_bytes(16)
        enc = Cipher(
            algorithms.AES(self.key(self.tx + "-aes")[:16]), modes.CBC(iv)
        ).encryptor()
        pad = padding.PKCS7(128).padder()
        block = pad.update(message) + pad.finalize()
        body = f"{self.sent}:{iv.hex()}:{(enc.update(block)+enc.finalize()).hex()}"
        return body + ":" + mac(self.key(self.tx + "-mac"), body)

    # No application data in a pulse. Authenticate the implied sequence
    # using the same ordered stream as SMS, with a distinct MAC prefix.
    def pulse(self):
        self.sent += 1
        return "!" + mac(self.key(self.tx + "-mac"), f"pulse:{self.sent}")[:32]

    def verify_pulse(self, frame):
        tag = mac(self.key(self.rx + "-mac"), f"pulse:{self.received+1}")[:32]
        if not hmac.compare_digest(frame, "!" + tag):
            raise ValueError()
        self.received += 1

    def open(self, frame):
        if len(frame) > 32768 or not frame.isascii():
            raise ValueError()
        body, tag = frame.rsplit(":", 1)
        if not hmac.compare_digest(mac(self.key(self.rx + "-mac"), body), tag):
            raise ValueError()
        seq, iv, ct = body.split(":")
        if seq != str(self.received + 1):
            raise ValueError()
        dec = Cipher(
            algorithms.AES(self.key(self.rx + "-aes")[:16]),
            modes.CBC(bytes.fromhex(iv)),
        ).decryptor()
        raw = dec.update(bytes.fromhex(ct)) + dec.finalize()
        pad = padding.PKCS7(128).unpadder()
        self.received += 1
        return pad.update(raw) + pad.finalize()


def encode_json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


class Link:
    def __init__(self, ws, card, session):
        self.ws, self.card, self.session = ws, card, session
        self.commands = asyncio.Queue(32)
        self.provision = None
        self.config = None
        self.lite = False

    def send(self, action, **kwargs):
        try:
            self.commands.put_nowait((time.monotonic(), dict(action=action, **kwargs)))
        except asyncio.QueueFull:
            raise RuntimeError("4G 队列已满，稍后重试") from None

    async def writer(self):
        while self.card.remote is self:
            stamp, cmd = await self.commands.get()
            if time.monotonic() - stamp > 8 or self.card.remote is not self:
                raise TimeoutError()
            if cmd["action"] == "_pulse":
                await asyncio.wait_for(self.ws.send_text(self.session.pulse()), 5)
                continue
            raw = encode_json(cmd)
            for i in range(0, len(raw), 360):
                chunk = (b"+" if i + 360 < len(raw) else b".") + raw[i : i + 360]
                await asyncio.wait_for(self.ws.send_text(self.session.seal(chunk)), 5)

    async def read(self, timeout):
        frame = await asyncio.wait_for(self.ws.receive_text(), timeout)
        if self.lite and frame.startswith("!"):
            self.session.verify_pulse(frame)
            return None
        data = json.loads(self.session.open(frame))
        if not isinstance(data, dict):
            raise ValueError()
        return data

    def verify(self, data):
        mobile = data.get("mobile")
        if data.get("type") != "status_response" or not isinstance(mobile, dict):
            raise ValueError()
        pin = hashlib.sha256(str(mobile.get("iccid", "")).encode()).hexdigest()
        if not hmac.compare_digest(pin, self.card.pin):
            raise ValueError()

    def sync(self):
        c = self.card
        # Only a live, authenticated USB probe may retire the last 4G path.
        if (
            not c.call
            and c.radio_key
            and c.info.get("link_mode")
            and c.mode != c.info["link_mode"]
            and c.mode != "usb"
            and getattr(self, "requested", None) != c.mode
        ):
            self.send("get_status", management=c.mode)
            self.requested = c.mode
        sip = c.provision()
        if not c.call and self.provision != sip:
            self.provision = sip
            if sip:
                self.send("get_status", server_epoch=int(time.time()), sip=sip)
        if c.name != "HK":
            cfg = c.call_config()
            if cfg != self.config:
                self.send("set_call_config", **cfg)
                self.config = cfg

    async def reader(self):
        c = self.card
        while c.remote is self:
            data = await self.read(60 if self.lite else 48)
            if c.remote is not self:
                return
            if data is None:
                c.last = time.monotonic()
                self.send("_pulse")
                self.sync()
                continue
            kind = data.get("type")
            if kind == "status_response":
                self.verify(data)
            if kind not in (
                "incoming_sms",
                "sms_send_result",
                "status_response",
                "cmd_response",
                "incoming_call",
                "outgoing_call",
                "web_pickup_key",
                "call_connected",
                "call_auto_answered",
                "call_disconnected",
                "sim_event",
                "heartbeat",
                "system_ready",
            ):
                continue
            if kind in (
                "incoming_call",
                "outgoing_call",
                "web_pickup_key",
                "call_connected",
                "call_disconnected",
                "call_auto_answered",
            ) and not re.fullmatch(
                r"[A-Za-z0-9_-]{1,64}", str(data.get("call_id", ""))
            ):
                raise ValueError()
            if c.name == "HK" and kind.endswith("_call"):
                continue
            c.event(data)
            if kind == "status_response":
                self.send("ping")
                self.reconcile(data)
                self.sync()

    def reconcile(self, data):
        c = self.card
        if (
            c.call
            and data.get("active_id") == ""
            and time.time() - c.call["started"] > 15
        ):
            c.event(dict(type="call_disconnected", call_id=c.call["id"]))

    async def run(self, first):
        self.verify(first)
        self.lite = first.get("pulse_v1") is True
        c = self.card
        old = c.remote
        c.remote = self
        c.asleep = False
        jobs = []
        try:
            c.event(first)
            self.reconcile(first)
            self.send("get_status", server_epoch=int(time.time()), pulse_v1=self.lite)
            self.sync()
            if old:
                await old.ws.close(code=1000)
            log.info("%s 4G 已绑定", c.name)
            jobs = [asyncio.create_task(f()) for f in (self.reader, self.writer)]
            done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            if c.remote is self:
                c.remote = None
                c.poll_at = 0
                c.last = 0
                c.verified = False
                log.info("%s 4G 已断开", c.name)
            for t in jobs:
                t.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)


async def serve(ws, card, key):
    if not card or not card.pin or not key or ws.headers.get("origin"):
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        hello = await asyncio.wait_for(ws.receive_text(), 8)
        if not re.fullmatch("[a-f0-9]{32}", hello):
            raise ValueError()
        nonce = secrets.token_hex(16)
        context = f"hub1:{card.name}:{hello}:{nonce}"
        await ws.send_text(nonce + ":" + mac(key, "server:" + context))
        link = Link(ws, card, Session(key, context))
        await link.run(await link.read(10))
    except (
        ValueError,
        TypeError,
        TimeoutError,
        WebSocketDisconnect,
        KeyError,
        OSError,
        RuntimeError,
        RecursionError,
        AttributeError,
    ):
        pass
    finally:
        try:
            await ws.close(code=1008)
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass
