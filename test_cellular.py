import asyncio
import time
import hashlib
import json
import secrets
import tempfile
import unittest
from unittest.mock import Mock
from cellular import serve, Session, encode_json, mac
from hub import Hub


class Device:
    headers = {}

    def __init__(self):
        self.up = asyncio.Queue()
        self.down = asyncio.Queue()
        self.closed = False

    async def accept(self):
        pass

    async def close(self, code):
        self.closed = True

    async def receive_text(self):
        return await self.up.get()

    async def send_text(self, msg):
        await self.down.put(msg)

    async def get(self):
        return await asyncio.wait_for(self.down.get(), 1)

    async def start(self, key, iccid="test", lite=False):
        x = secrets.token_hex(16)
        await self.up.put(x)
        nonce, proof = (await self.get()).split(":")
        ctx = "hub1:CN:" + x + ":" + nonce
        assert proof == mac(key, "server:" + ctx)
        self.session = Session(key, ctx, True)
        await self.send(
            dict(
                type="status_response",
                mobile=dict(iccid=iccid, is_registered=True),
                sip_registered=True,
                pulse_v1=lite,
            )
        )

    async def send(self, data):
        await self.up.put(self.session.seal(encode_json(data)))

    async def command(self):
        msg = b""
        while True:
            chunk = self.session.open(await self.get())
            msg += chunk[1:]
            if chunk[:1] == b".":
                return json.loads(msg)


class WirelessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.h = Hub(root.name, False)
        self.addCleanup(self.h.db.close)
        self.c = self.h.cards["CN"]
        self.c.pin = hashlib.sha256(b"test").hexdigest()
        self.c.verified = False
        self.c.settings.update(notify=True, calls=True)
        self.key = secrets.token_hex(32).encode()
        self.dev = Device()

    def test_replay_and_tamper(self):
        a = Session(self.key, "x")
        b = Session(self.key, "x", True)
        msg = a.seal(b"hello")
        for bad in (msg[:-3] + "zzz", msg[1:]):
            with self.assertRaises(ValueError):
                b.open(bad)
        self.assertEqual(b.open(msg), b"hello")
        for other in (a, b, Session(self.key, "y", True)):
            with self.assertRaises(ValueError):
                other.open(msg)

    async def start(self, sim="test", lite=False):
        task = asyncio.create_task(serve(self.dev, self.c, self.key))
        self.addAsyncCleanup(self.stop, task)
        await self.dev.start(self.key, sim, lite)
        return task

    async def stop(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_sim_mismatch(self):
        await asyncio.wait_for(await self.start("other"), 1)
        self.assertIsNone(self.c.remote)
        self.assertTrue(self.dev.closed)
        self.assertFalse(self.c.last)

    async def connect(self):
        task = await self.start()
        self.assertEqual((await self.dev.command())["action"], "get_status")
        self.assertEqual((await self.dev.command())["action"], "set_call_config")
        return task

    async def test_dual_delivery_and_result(self):
        task = await self.connect()
        self.c.port = Mock()
        data = {
            "type": "incoming_sms",
            "eid": "b" * 32,
            "content": "测试",
            "from": "12345",
        }
        for _ in range(2):
            await self.dev.send(data)
            self.assertEqual((await self.dev.command())["eid"], data["eid"])
        self.assertEqual(self.h.queue.qsize(), 1)
        self.assertEqual(
            self.h.db.execute("select count(*) from history").fetchone()[0], 1
        )
        text = "长消息" * 150
        ref = self.c.operate("sms", "12345", text)
        self.assertEqual((await self.dev.command())["content"], text)
        self.c.port.write.assert_not_called()
        await self.dev.send(
            dict(type="sms_send_result", request_id=ref, eid="a" * 32, success=True)
        )
        self.assertEqual((await self.dev.command())["action"], "event_ack")
        self.assertEqual(
            self.h.db.execute(
                "select state from history where ref=?", (ref,)
            ).fetchone()[0],
            "已发送",
        )
        await self.stop(task)
        self.assertIsNone(self.c.remote)
        self.assertFalse(self.c.last)
        self.c.port = None
        with self.assertRaises(RuntimeError):
            self.c.operate("reset")

    async def test_control_and_call(self):
        await self.connect()
        with self.assertRaises(RuntimeError):
            self.c.operate("fly")
        self.c.operate("reset")
        self.assertEqual((await self.dev.command())["action"], "reset_stack")
        await self.dev.send(
            {"type": "incoming_call", "from": "12345", "call_id": "abc_123"}
        )
        await self.dev.send(
            dict(type="web_pickup_key", recording_id="a" * 32, call_id="abc_123")
        )
        await asyncio.wait_for(self.h.queue.get(), 1)
        await asyncio.sleep(0.04)
        self.assertEqual(self.c.call["pickup"], "a" * 32)
        self.c.operate("hangup", token="abc_123")
        self.assertEqual((await self.dev.command())["call_id"], "abc_123")

    async def test_reconnect_replaces_session(self):
        old = await self.connect()
        first = self.dev
        self.dev = Device()
        await self.connect()
        self.assertTrue(first.closed)
        await self.stop(old)
        self.assertTrue(self.c.available())
        self.c.operate("reboot")
        self.assertEqual((await self.dev.command())["action"], "reboot_mcu")
        with self.assertRaises(RuntimeError):
            self.c.operate("dial", number="12345")
        self.assertIsNone(self.c.call)

    def test_pulse_order_and_direction(self):
        a = Session(self.key, "a")
        b = Session(self.key, "a", True)
        p = a.pulse()
        self.assertEqual(len(p), 33)
        for wrong in (a, Session(self.key, "b", True)):
            with self.assertRaises(ValueError):
                wrong.verify_pulse(p)
        b.verify_pulse(p)
        with self.assertRaises(ValueError):
            b.verify_pulse(p)
        self.assertEqual(b.open(a.seal(b"normal")), b"normal")

    async def test_lite_heartbeat_then_sms_and_call(self):
        task = await self.start(lite=True)
        self.assertTrue((await self.dev.command())["pulse_v1"])
        await self.dev.command()
        self.c.last = time.monotonic() - 42
        self.assertTrue(self.c.fresh())
        self.c.last -= 20
        self.assertFalse(self.c.fresh())
        p = self.dev.session.pulse()
        await self.dev.up.put(p)
        self.dev.session.verify_pulse(await self.dev.get())
        self.assertTrue(self.c.fresh())
        self.assertTrue(self.c.info["sip_registered"])
        await self.dev.send(dict(type="incoming_sms", content="now", eid="a" * 32))
        self.assertEqual((await self.dev.command())["action"], "event_ack")
        await self.dev.send(
            dict(type="incoming_call", call_id="test1", **{"from": "12345"})
        )
        await asyncio.wait_for(self.h.queue.get(), 1)
        await asyncio.wait_for(self.h.queue.get(), 1)
        self.assertEqual(self.c.call["id"], "test1")
        await self.dev.up.put(p)
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.c.fresh())

    async def test_lite_qualify_failure_requests_registration_only_while_idle(self):
        from unittest.mock import patch

        await self.start(lite=True)
        await self.dev.command()
        await self.dev.command()
        self.c.settings["calls"] = True
        t = time.monotonic()
        with patch.dict("os.environ", SIP_CN="{}"), patch.object(
            self.h, "contact", return_value="offline"
        ):
            self.c.call = {"id": "busy"}
            self.h.check_modem(t)
            self.h.check_modem(t + 16)
            self.assertTrue(self.c.remote.commands.empty())
            self.c.call = None
            self.h.check_modem(t + 17)
            self.assertEqual((await self.dev.command())["action"], "refresh_sip")
            self.h.check_modem(t + 18)
            self.assertTrue(self.c.remote.commands.empty())


class ManagementTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.h = Hub(root.name, False)
        self.h.voice = None
        self.addCleanup(self.h.db.close)
        self.c = self.h.cards["CN"]
        for c in self.h.cards.values():
            c.radio_key = secrets.token_hex(32).encode()
            c.last = time.monotonic()
            c.info["link_mode"] = c.mode
            c.verified = True
            c.port = Mock()
            c.port.write.side_effect = len

    def test_probe_on_standby_and_stale_reply(self):
        c = self.c
        c.remote = Mock(lite=True)
        c.provision = Mock(side_effect=AssertionError("No credentials on standby"))
        c.poll_usb()
        body = json.loads(
            c.port.write.call_args.args[0].split(b"CMD_START:")[1].split(b":CMD_END")[0]
        )
        self.assertEqual(
            body["proof"], mac(c.radio_key, "usb:" + body["probe"] + ":4g")
        )
        self.assertNotIn("sip", body)
        tag = mac(c.radio_key, "ok:" + body["probe"] + ":4g")
        c.usb_packet(dict(type="usb_ready", proof=tag, link_mode="usb"))
        self.assertFalse(c.usb_ready)
        c.usb_packet(dict(type="usb_ready", proof=tag, link_mode="4g"))
        self.assertTrue(c.usb_ready)
        c.usb_last -= 20
        c.usb_packet(dict(type="usb_ready", proof=tag, link_mode="4g"))
        self.assertFalse(c.usb_ready)
        self.assertEqual(c.management()["active"], "4g")

    def test_modes_independent_and_persistent(self):
        import server
        from unittest.mock import patch
        from fastapi import HTTPException

        def change(card, mode, confirm=False):
            return asyncio.run(
                server.management(
                    card, server.Management(mode=mode, confirm_roaming=confirm)
                )
            )

        c = self.c
        c.settings["calls"] = True
        with patch.object(server, "hub", self.h, create=True):
            with self.assertRaises(HTTPException):
                change("CN", "usb")
            c.usb_last = time.monotonic()
            c.usb_mode = "4g"
            change("CN", "usb")
            self.assertEqual(self.h.read("management:CN"), "usb")
            self.assertTrue(c.settings["calls"])
            for k in ["UK", "HK"]:
                self.assertEqual(self.h.cards[k].mode, "usb")
                with self.assertRaises(HTTPException):
                    change(k, "auto")
                change(k, "auto", True)
                self.assertEqual(self.h.cards[k].mode, "auto")
                self.assertFalse(self.h.cards[k].settings["calls"])
            self.assertEqual(c.mode, "usb")
            c.call = {"id": "1"}
            with self.assertRaises(HTTPException):
                change("CN", "4g")
            c.call = None
            c.usb_last = 0
            c.info = {}
            with self.assertRaises(HTTPException):
                change("CN", "4g")

    def test_sip_network_is_independent_and_requires_voice_firmware(self):
        import os
        import server
        from fastapi import HTTPException
        from unittest.mock import patch

        def change(mode, card="CN"):
            return asyncio.run(server.sip_path(card, server.Management(mode=mode)))

        c = self.c
        c.settings["calls"] = True
        c.preference = "usb"
        cfg = dict(
            sip_username="user",
            sip_password="example",
            sip_server_addr="example.invalid",
            remote_sip_uri="sip:example",
        )
        with patch.object(server, "hub", self.h, create=True), patch.dict(
            os.environ, {"SIP_CN": json.dumps(cfg)}
        ):
            with self.assertRaises(HTTPException):
                change("usb")
            with self.assertRaises(HTTPException):
                change("auto", "UK")
            c.info.update(sip_path="usb", sip_active="usb", sip_registered=True)
            self.assertEqual(c.management()["sip_actual"], "usb")
            with self.assertRaises(HTTPException):
                change("usb")
            c.usb_last = time.monotonic()
            with self.assertRaises(HTTPException):
                change("usb")
            c.info["sip_usb_ip"] = True
            for mode in ("4g", "auto", "usb"):
                state = change(mode)
                self.assertEqual(state["sip_mode"], mode)
                self.assertEqual(state["sip_actual"], "usb")
                self.assertEqual(c.mode, "usb")
                self.assertEqual(c.provision(), dict(cfg, sip_path=mode))
                self.assertEqual(self.h.read("sip_path:CN"), mode)
                self.assertTrue(c.settings["calls"])
            c.call = {"id": "busy"}
            with self.assertRaises(HTTPException):
                change("4g")
            c.call = None
            self.h.voice = Mock(active=True)
            with self.assertRaises(HTTPException):
                change("4g")
            self.h.voice = None
            c.last -= 1000
            self.assertIsNone(c.management()["sip_actual"])
            with self.assertRaises(HTTPException):
                change("auto")
            c.info = {"link_mode": "usb"}
            self.assertEqual(c.provision(), cfg)
            self.assertFalse(c.management()["sip_capable"])

    def test_usb_only_outage_leaves_modem_powered(self):
        import os
        from unittest.mock import patch

        c = self.c
        c.settings.update(calls=True, notify=False)
        c.info.update(registered=True, sip_registered=False, sip_path="usb")
        c.activity = 0
        c.send = Mock()
        with patch.dict(os.environ, {"SIP_CN": "{}", "CN_SIP_RECOVERY": "1"}):
            with patch.object(self.h, "contact", return_value="offline"):
                for now in (200, 360):
                    c.last = now
                    self.h.check_modem(now)
        self.assertTrue(self.h.modem_notified)
        self.assertNotIn("reboot_mcu", [x.args[0] for x in c.send.call_args_list])

    def test_second_usb_outage_after_recovery_is_not_blocked_for_an_hour(self):
        import os
        from unittest.mock import patch

        c = self.c
        c.activity = 0
        c.settings.update(calls=True, notify=False)
        c.preference = c.usb_mode = "usb"
        c.info.update(link_mode="usb", registered=True, sip_path="usb")
        c.send = Mock()
        start = time.monotonic()
        with patch.dict(
            os.environ, {"SIP_CN": "{}", "CN_SIP_RECOVERY": "1"}
        ), patch.object(self.h, "contact") as status, patch("hub.time.time") as clock:

            def tick(sec, online=False):
                clock.return_value = 1000000 + sec
                c.usb_last = c.last = start + sec
                c.info.update(
                    sip_registered=online,
                    sip_usb_ip=online,
                    sip_active="usb" if online else "off",
                )
                status.return_value = "online" if online else "offline"
                self.h.check_modem(c.last)

            tick(0)
            tick(120)
            c.send.assert_called_once_with("reset_stack")
            tick(1220)
            tick(1230, True)
            tick(1240)
            tick(1370)
            self.assertEqual(c.send.call_count, 1)
            for t in range(1380, 1590, 5):
                tick(t, True)
            tick(1600)
            tick(1720)
            self.assertEqual(c.send.call_count, 2)
            tick(3100)
            self.assertEqual(c.send.call_count, 2)
            self.assertTrue(
                all(args.args == ("reset_stack",) for args in c.send.call_args_list)
            )

    def test_paired_usb_recovery_keeps_minimum_interval(self):
        import os
        from unittest.mock import patch

        c = self.c
        c.activity = 0
        c.settings.update(calls=True, notify=False)
        c.preference = c.usb_mode = "usb"
        c.info.update(
            link_mode="usb",
            registered=True,
            sip_path="usb",
            sip_registered=False,
            sip_active="off",
            sip_usb_ip=False,
        )
        c.send = Mock()
        self.h.save("modem_reset", 1000000)
        self.h.usb_rearmed = True
        start = time.monotonic()
        with patch.dict(
            os.environ, {"SIP_CN": "{}", "CN_SIP_RECOVERY": "1"}
        ), patch.object(self.h, "contact", return_value="offline"), patch(
            "hub.time.time"
        ) as clock:
            for sec in (850, 899, 900):
                clock.return_value = 1000000 + sec
                c.usb_last = c.last = start + sec
                self.h.check_modem(c.last)
                self.assertEqual(c.send.call_count, int(sec == 900))
            self.assertFalse(self.h.usb_rearmed)

    def test_usb_request_active_check_then_recover_before_alarm(self):
        import os
        from unittest.mock import patch

        c = self.c
        c.activity = 0
        c.settings.update(calls=True, notify=False)
        c.preference = c.usb_mode = "usb"
        c.info.update(
            link_mode="usb",
            registered=True,
            sip_path="usb",
            sip_registered=False,
            sip_active="off",
            sip_usb_ip=False,
        )
        c.send = Mock()
        start = time.monotonic()
        request = self.h.bridge / "usb-qualify"
        with patch.dict(
            os.environ, {"SIP_CN": "{}", "CN_SIP_RECOVERY": "1"}
        ), patch.object(self.h, "contact", return_value="online") as status:

            def tick(sec):
                c.usb_last = c.last = start + sec
                self.h.check_modem(c.last)

            tick(0)
            self.assertTrue(request.is_file())
            request.unlink()
            tick(5)
            self.assertFalse(request.exists())
            status.return_value = "offline"
            tick(10)
            tick(39)
            c.send.assert_not_called()
            tick(40)
            c.send.assert_called_once_with("reset_stack")
            self.assertFalse(self.h.modem_notified)
            tick(120)
            self.assertTrue(self.h.modem_notified)
            c.send.assert_called_once()

    def test_usb_adapter_loss_recovers_only_the_network(self):
        import os
        from unittest.mock import patch

        c = self.c
        c.activity = 0
        c.settings.update(calls=True, notify=False)
        c.preference = c.usb_mode = "usb"
        c.usb_last = time.monotonic()
        c.event(
            dict(
                type="status_response",
                version="1.4.1",
                link_mode="usb",
                mobile={"is_registered": True},
                sip_path="usb",
                sip_active="off",
                sip_usb_ip=False,
                sip_registered=False,
            )
        )
        start = c.last
        with patch.dict(
            os.environ, {"SIP_CN": "{}", "CN_SIP_RECOVERY": "1"}
        ), patch.object(self.h, "contact", return_value="offline"):

            def tick(seconds):
                c.last = start + seconds
                self.h.check_modem(c.last)

            tick(0)
            tick(29)
            c.port.write.assert_not_called()
            tick(30)
            tick(140)
            c.port.write.assert_called_once()
            self.assertIn(b'"action":"reset_stack"', c.port.write.call_args.args[0])
            self.assertEqual(c.mode, "usb")
            self.assertEqual(c.info["sip_path"], "usb")
            self.assertTrue(self.h.read("modem_reset"))
            c.info.update(sip_registered=True, sip_usb_ip=True)
            self.h.contact.return_value = "online"
            tick(145)
            self.assertIsNone(self.h.modem_down)
            self.assertFalse(self.h.modem_notified)

    def test_usb_recovery_requires_continuous_confirmed_failure_and_idle_line(self):
        import os
        from unittest.mock import patch

        c = self.c
        c.activity = 0
        c.settings.update(calls=True, notify=False)
        c.preference = c.usb_mode = "usb"
        c.info.update(
            link_mode="usb",
            registered=True,
            sip_path="usb",
            sip_registered=False,
            sip_active="off",
            sip_usb_ip=False,
        )
        c.send = Mock()
        start = time.monotonic()
        c.usb_last = start
        with patch.dict(
            os.environ, {"SIP_CN": "{}", "CN_SIP_RECOVERY": "1"}
        ), patch.object(self.h, "contact", return_value="offline"):

            def tick(seconds):
                c.last = start + seconds
                self.h.check_modem(c.last)

            tick(0)
            self.h.contact.return_value = "unknown"
            tick(120)
            self.h.contact.return_value = "offline"
            tick(130)
            c.usb_last = 0
            tick(251)
            c.usb_last = start
            tick(260)
            tick(289)
            c.call = {"id": "busy"}
            tick(291)
            c.call = None
            self.h.voice = Mock(active=True)
            tick(292)
            self.h.voice = None
            c.add("发出", "10000", "", "待确认", "pending")
            tick(294)
            c.change("pending", "已发送")
            self.h.db.execute(
                "INSERT INTO tasks(card,due) VALUES('CN',?)", (int(time.time()) + 10,)
            )
            tick(295)
            self.h.db.execute("DELETE FROM tasks")
            c.send.assert_not_called()
            tick(296)
            c.send.assert_called_once_with("reset_stack")
