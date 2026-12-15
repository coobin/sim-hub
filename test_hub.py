import asyncio
import base64
import json
import os
import pty
import tempfile
import unittest
import wave
from unittest.mock import patch
from hub import Hub, Reader, encode
from fastapi.testclient import TestClient
import server


class TestHub(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.h = Hub(t.name, False)
        self.addCleanup(self.h.db.close)
        self.c = self.h.cards["CN"]
        self.c.settings.update(calls=True, notify=True, phone_alert=True)

    def test_reader(self):
        src = "短信:CMD_END"
        packet = encode("send_sms", content=src)
        self.assertEqual(packet.count(b":CMD_END"), 1)
        self.assertEqual(json.loads(packet[10:-10])["content"], src)
        reader = Reader()
        self.assertEqual(list(reader.feed(b"noiseSMS_STA")), [])
        self.assertEqual(
            list(reader.feed(b'RT:{"id":1}:SMS_END\r\nSMS_START:x:SMS_END\n')),
            [{"id": 1}],
        )

    def test_filter(self):
        self.h.save("words", ["sale", "优惠"])
        for text in ["SALE!", "优惠", "正常"]:
            self.c.event(dict(type="incoming_sms", content=text))
        self.assertEqual(self.h.queue.qsize(), 1)
        self.assertEqual(
            self.h.db.execute("select count(*) from history").fetchone()[0], 3
        )

    def test_phone(self):
        path = self.h.bridge / "phone-status"
        path.write_text("offline")
        self.assertFalse(self.h.check_phone(1))
        self.assertFalse(self.h.check_phone(120))
        self.assertTrue(self.h.check_phone(121))
        self.h.save("phone_alert_sent", True)
        self.assertFalse(self.h.check_phone(300))
        path.write_text("online")
        self.assertFalse(self.h.check_phone(301))
        self.assertFalse(self.h.read("phone_alert_sent"))
        os.utime(path, (1, 1))
        self.h.check_phone(302)
        self.assertEqual(self.h.phone, "unknown")

    def test_direct_sip_reminder_is_separate_from_legacy_and_modem(self):
        self.h.save("CN", dict(calls=True, notify=True, alert=True, modem_alert=True))
        self.h.save("sent", True)
        restored = Hub(self.h.root, False)
        self.addCleanup(restored.db.close)
        cfg = restored.cards["CN"].settings
        self.assertNotIn("alert", cfg)
        self.assertFalse(cfg["phone_alert"])
        self.assertTrue(cfg["modem_alert"])
        (restored.bridge / "phone-status").write_text("offline")
        self.assertFalse(restored.check_phone(100))
        self.assertFalse(restored.check_phone(221))
        cfg.update(phone_alert=True)
        self.assertFalse(restored.check_phone(222))
        self.assertTrue(restored.check_phone(342))
        cfg.update(phone_alert=False)
        self.assertFalse(restored.check_phone(343))
        cfg.update(phone_alert=True)
        self.assertFalse(restored.check_phone(344))
        self.assertTrue(cfg["modem_alert"])

    def test_record(self):
        self.c.settings["record"] = True
        for typ in [
            "incoming_call",
            "call_connected",
            "call_record_start",
            "call_record_chunk",
            "call_disconnected",
        ]:
            self.c.event(
                dict(
                    type=typ,
                    call_id="../ref",
                    seq=1,
                    data=base64.b64encode(b"ab").decode(),
                )
            )
        with wave.open(str(self.c.recording("../ref"))) as f:
            self.assertEqual(f.readframes(1), b"ab")

    def test_handset_end_retries_are_scoped(self):
        c = self.c
        c.start("first", "10000", "sip", "拨号中")
        path = self.h.bridge / "phone-ended"
        path.write_text("first")
        with patch.object(c, "send") as send:
            for t in (0, 0.2, 0.8, 1.6, 2.5):
                self.h.stop_handset(t)
            self.assertEqual(send.call_count, 3)
            send.assert_called_with("hangup_call", call_id="first")
            c.event(dict(type="call_disconnected", call_id="first"))
            c.start("second", "10000", "sip", "拨号中")
            self.h.stop_handset(4)
            self.assertEqual(send.call_count, 3)
            c.event(dict(type="call_disconnected", call_id="second"))
            c.start("first", "10000", "in", "来电")
            self.h.stop_handset(5)
            self.assertEqual(send.call_count, 3)

    def test_linphone_decline_hangs_up_only_matching_ringing_call(self):
        c = self.c
        key = "bd" * 16
        path = self.h.bridge / "linphone-declined"
        c.event(dict(type="incoming_call", call_id="first"))
        path.write_text(key)
        with patch.object(c, "send") as send:
            self.h.stop_handset(0)
            send.assert_not_called()
            c.event(dict(type="web_pickup_key", call_id="first", recording_id=key))
            os.utime(path, (1, 1))
            self.h.stop_handset(1)
            send.assert_not_called()
            path.write_text(key)
            self.h.stop_handset(1.5)
            send.assert_not_called()
            c.settings["linphone"] = True
            for t in (2, 2.2, 2.8, 3.6, 4.5):
                self.h.stop_handset(t)
            self.assertEqual(send.call_count, 3)
            send.assert_called_with("hangup_call", call_id="first")
            c.event(dict(type="call_disconnected", call_id="first"))
            c.event(dict(type="incoming_call", call_id="second"))
            c.event(
                dict(type="web_pickup_key", call_id="second", recording_id="c" * 32)
            )
            self.h.stop_handset(5)
            self.assertEqual(send.call_count, 3)

    def test_decline_skips_blocked_web_and_answered_calls(self):
        key = "a" * 32
        path = self.h.bridge / "linphone-declined"
        pickup = self.h.bridge / ("pickup-" + key)
        c = self.c
        c.settings["linphone"] = True
        c.start("ref", "10000", "in", "来电")
        c.event(dict(type="web_pickup_key", call_id="ref", recording_id=key))
        path.write_text(key)
        with patch.object(c, "send") as send:
            c.call["quiet"] = True
            self.h.stop_handset(0)
            c.call["quiet"] = False
            pickup.write_text("web")
            self.h.stop_handset(1)
            send.assert_not_called()
            pickup.unlink()
            self.h.stop_handset(2)
            send.assert_called_once_with("hangup_call", call_id="ref")
            c.event(dict(type="call_connected", call_id="ref"))
            self.h.stop_handset(3)
            self.assertEqual(send.call_count, 1)

    async def test_port(self):
        master, slave = pty.openpty()
        os.set_blocking(master, False)
        task = asyncio.create_task(self.c.connect(os.ttyname(slave)))
        guard = asyncio.create_task(self.h.guard())
        try:
            await asyncio.sleep(0.1)
            self.assertIn(b"get_status", os.read(master, 4096))
            os.write(
                master,
                b'SMS_START:{"type":"outgoing_call","call_id":"new"}:SMS_END\r\n',
            )
            (self.h.bridge / "phone-ended").write_text("old")
            await asyncio.sleep(0.25)
            with self.assertRaises(BlockingIOError):
                os.read(master, 4096)
            self.c.event(dict(type="call_disconnected", call_id="old"))
            self.assertEqual(self.c.call["id"], "new")
            (self.h.bridge / "phone-ended").write_text("new")
            await asyncio.sleep(0.28)
            self.assertIn(b"hangup_call", os.read(master, 4096))
            self.c.operate("sms", "12345", "hello")
            self.assertIn(b"hello", os.read(master, 4096))
        finally:
            task.cancel()
            guard.cancel()
            await asyncio.gather(task, guard, return_exceptions=True)
            self.assertIsNone(self.c.port)
            os.close(master)
            os.close(slave)


class TestAPI(unittest.TestCase):
    def test_linphone_is_cn_only_and_default_off(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            server, "Hub", lambda path, demo: Hub(tmp, True)
        ), patch.object(server, "demo", True), TestClient(
            server.app, headers={"X-SIM-Hub": "1"}
        ) as client:

            def config():
                return client.get("/api/state").json()["cards"][0]["settings"]

            cfg = config()
            self.assertFalse(cfg["linphone"])
            flag = server.hub.bridge / "linphone-enabled"
            server.hub.voice = True
            try:
                cfg.update(calls=True, linphone=True)
                url = "/api/settings/"
                for unsupported in ("UK", "HK"):
                    self.assertEqual(
                        client.put(url + unsupported, json=cfg).status_code, 400
                    )
                client.put(url + "CN", json=cfg).raise_for_status()
                self.assertTrue(config()["linphone"])
                self.assertTrue(flag.exists())
                self.assertFalse((flag.parent / "calls-disabled").exists())
                old = {k: v for k, v in cfg.items() if k != "linphone"}
                client.put(url + "CN", json=old).raise_for_status()
                self.assertTrue(flag.exists())
                server.hub.cards["CN"].call = {"state": "来电"}
                self.assertEqual(
                    client.put(url + "CN", json=dict(cfg, linphone=False)).status_code,
                    409,
                )
                self.assertTrue(flag.exists())
                server.hub.cards["CN"].call = None
                client.put(url + "CN", json=dict(cfg, calls=False)).raise_for_status()
                self.assertFalse(flag.exists())
                self.assertTrue((flag.parent / "calls-disabled").exists())
                client.put(url + "CN", json=cfg).raise_for_status()
                self.assertTrue(flag.exists())
                client.put(
                    url + "CN", json=dict(cfg, linphone=False)
                ).raise_for_status()
                self.assertFalse(flag.exists())
                self.assertFalse((flag.parent / "calls-disabled").exists())
                self.assertFalse(config()["linphone"])
                self.assertTrue(config()["calls"])
                self.assertTrue(config()["modem_alert"])
            finally:
                server.hub.voice = None

    def test_api(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            server, "Hub", lambda path, demo: Hub(tmp, True)
        ), patch.object(server, "demo", True), TestClient(server.app) as client:
            self.assertEqual(client.get("/").status_code, 200)
            headers = {"X-SIM-Hub": "1"}
            cfg = client.get("/api/state").json()["cards"][0]["settings"]
            cfg["calls"] = True
            self.assertEqual(client.put("/api/settings/CN", json=cfg).status_code, 403)
            self.assertEqual(
                client.put("/api/settings/CN", json=cfg, headers=headers).status_code,
                200,
            )
            self.assertEqual(
                client.put("/api/settings/HK", json=cfg, headers=headers).status_code,
                400,
            )
            self.assertEqual(
                client.post(
                    "/api/do/UK",
                    json={"action": "dial", "number": "123"},
                    headers=headers,
                ).status_code,
                409,
            )
            self.assertEqual(
                client.post(
                    "/api/do/CN",
                    json={"action": "dial", "number": "123"},
                    headers=headers,
                ).status_code,
                200,
            )
            self.assertFalse(
                client.get("/api/state").json()["cards"][1]["settings"]["calls"]
            )


class Extra(unittest.TestCase):
    def test_repeat(self):
        with tempfile.TemporaryDirectory() as root:
            h = Hub(root, True)
            h.db.execute(
                "insert into tasks(id,card,number,body,days,due) values('id','UK','123','sample',3,100)"
            )
            h.run_tasks(99)
            h.run_tasks(100)
            h.run_tasks(100)
            self.assertEqual(
                [r["card"] for r in h.db.execute("select * from history")], ["UK"]
            )
            h.db.close()

    def test_snapshot(self):
        import sqlite3
        from pathlib import Path
        from migrate import import_rows

        with tempfile.TemporaryDirectory() as root:
            h = Hub(root, True)
            p = Path(root) / "source.db"
            old = sqlite3.connect(p)
            old.executescript(
                """create table text_messages(id,"from","to",type,content,status,created_at);
            insert into text_messages values(21,'123',null,'incoming','abc','received',1700000000000);"""
            )
            old.close()
            self.assertEqual(import_rows(h, "HK", p), 1)
            self.assertEqual(import_rows(h, "HK", p), 0)
            self.assertTrue(h.queue.empty())
            h.db.close()

    def test_login_required(self):
        with tempfile.TemporaryDirectory() as root, patch.object(
            server, "Hub", lambda *_: Hub(root, True)
        ), patch.object(server, "demo", False), patch.dict(
            os.environ,
            {
                "PORT_CN": "/missing",
                "PORT_UK": "",
                "PORT_HK": "",
                "OIDC_SUB": "example",
            },
        ), TestClient(
            server.app
        ) as api:
            self.assertEqual(api.get("/api/state").status_code, 401)
            self.assertEqual(api.get("/api/audio/1").status_code, 401)
            self.assertEqual(
                api.post(
                    "/api/do/CN",
                    json={"action": "dial", "number": "123"},
                    headers={"X-SIM-Hub": "1"},
                ).status_code,
                401,
            )

    def test_bark_privacy(self):
        with tempfile.TemporaryDirectory() as root:
            h = Hub(root, False)
            self.addCleanup(h.db.close)
            h.cards["UK"].settings["notify"] = True
            h.note("UK", "来电", "private number")
            self.assertNotIn("private number", h.queue.get_nowait()[2])


class ModemWatch(unittest.TestCase):
    def test_recover_only_idle(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"SIP_CN": "{}", "CN_SIP_RECOVERY": "1"}
        ):
            h = Hub(root, False)
            self.addCleanup(h.db.close)
            c = h.cards["CN"]
            c.settings.update(calls=True, notify=True, phone_alert=True)
            c.info.update(registered=True, sip_registered=False)
            c.activity = 0
            c.port = True
            sent = []
            c.send = sent.append

            def tick(t):
                c.last = t
                h.check_modem(t)

            tick(200)
            tick(319)
            self.assertFalse(sent)
            c.call = {"id": "test"}
            tick(321)
            self.assertFalse(sent)
            c.call = None
            tick(322)
            tick(323)
            self.assertEqual(sent, ["reboot_mcu"])
            self.assertEqual(h.queue.qsize(), 1)
            c.info["sip_registered"] = True
            tick(330)
            self.assertIsNone(h.modem_down)

    def test_pbx_loss_with_healthy_modem(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"SIP_CN": "{}", "CN_SIP_RECOVERY": "1"}
        ):
            h = Hub(root, False)
            self.addCleanup(h.db.close)
            c = h.cards["CN"]
            c.settings.update(
                calls=True, notify=True, phone_alert=False, modem_alert=True
            )
            c.info.update(registered=True, sip_registered=True)
            c.activity = 0
            c.port = True
            c.send = lambda *_: self.fail("unexpected reset")
            path = h.bridge / "modem-status"
            path.write_text("offline")
            for t in (300, 420, 500):
                c.last = t
                h.check_modem(t)
            self.assertEqual(h.queue.qsize(), 1)
            path.write_text("online")
            h.check_modem(501)
            self.assertFalse(h.modem_notified)
            os.utime(path, (1, 1))
            h.check_modem(502)
            self.assertEqual(h.pbx_modem, "unknown")


class FilterRegression(unittest.TestCase):
    def test_allow_marker_and_no_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = Hub(tmp, False)
            self.addCleanup(h.db.close)
            c = h.cards["CN"]
            c.settings.update(calls=True, notify=True, auto=True)
            h.save("blocked", ["400*", "10010"])
            for n, quiet in [
                ("+864000123", True),
                ("008610010", True),
                ("10011", False),
            ]:
                key = "d" * 32
                c.event({"type": "incoming_call", "from": n, "call_id": n})
                c.event(dict(type="web_pickup_key", call_id=n, recording_id=key))
                self.assertEqual(h.queue.empty(), quiet)
                self.assertEqual(c.call["quiet"], quiet)
                marker = h.bridge / ("ring-" + key)
                self.assertEqual(marker.exists(), not quiet)
                self.assertEqual((h.bridge / ("caller-" + key)).read_text(), n)
                with patch.object(c, "send") as send:
                    c.operate("answer", token=n)
                    send.assert_called_once_with("answer_call", call_id=n)
                c.event(dict(type="call_connected", call_id=n))
                c.event(dict(type="call_disconnected", call_id=n))
                self.assertFalse(marker.exists())
                self.assertIsNone(c.call)
            c.event({"type": "outgoing_call", "from": "10010", "call_id": "out"})
            self.assertFalse(c.call["quiet"])
            self.assertEqual(
                h.db.execute(
                    "select count(*) from history where hidden=1 and answered>0"
                ).fetchone()[0],
                2,
            )

    def test_routes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            server, "Hub", lambda path, demo: Hub(tmp, True)
        ), patch.object(server, "demo", True), TestClient(
            server.app, headers={"X-SIM-Hub": "1"}
        ) as client:

            def state():
                return client.get("/api/state").json()

            self.assertEqual(client.put("/api/blocked", json=["*"]).status_code, 400)
            client.put(
                "/api/blocked", json=["400*", "400*", "10010"]
            ).raise_for_status()
            self.assertEqual(state()["blocked"], ["400*", "10010"])
            cfg = state()["cards"][0]["settings"]
            cfg.update(calls=True)
            client.put("/api/settings/CN", json=cfg).raise_for_status()
            client.post(
                "/api/do/CN", json={"action": "ring", "number": "400123"}
            ).raise_for_status()
            call = state()["cards"][0]["call"]
            self.assertTrue(call["quiet"])
            for action in ("answer", "hangup"):
                client.post(
                    "/api/do/CN", json={"action": action, "token": call["id"]}
                ).raise_for_status()
            path = "/api/records?kind=calls&filtered=true"
            records = client.get(path).json()["items"]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["state"], "已结束")
            client.delete("/api/records/" + str(records[0]["id"])).raise_for_status()
            self.assertFalse(client.get(path).json()["items"])
            self.assertEqual(
                len(
                    client.get("/api/records?kind=sms&card=CN&peer=10086").json()[
                        "items"
                    ]
                ),
                2,
            )
            t = dict(number="123", body="abc", days=2)
            client.post("/api/tasks/CN", json=t).raise_for_status()
            key = state()["tasks"][0]["id"]
            client.put(
                "/api/tasks/CN/" + key, json=dict(t, enabled=False)
            ).raise_for_status()
            self.assertFalse(state()["tasks"][0]["enabled"])
            client.delete("/api/tasks/CN/" + key).raise_for_status()
            self.assertFalse(state()["tasks"])

    def test_pbx_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = Hub(tmp, True)
            self.addCleanup(h.db.close)
            h.voice = True
            h.cards["CN"].settings.update(auto=True, calls=True)
            with patch.object(server, "hub", h, create=True):
                server.sync_pbx()
                self.assertEqual((h.bridge / "auto-delay").read_text(), "15")
                for rules in (["400*"], []):
                    asyncio.run(server.block(rules))
                    self.assertEqual((h.bridge / "filter-active").exists(), bool(rules))
