"""Simulated hardware and network transports only. Never contact a real device."""

import base64
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import server
from hub import Hub

TOKEN = "ab" * 32
SECRET = base64.b64encode(bytes(range(32))).decode()
EXPORT = dict(
    environment="production", token="cc" * 32, alert_token=TOKEN, push_secret=SECRET
)
HEADERS = {"X-SIM-Hub": "1"}


class Pairing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"SESSION_SECRET": "local-test-" * 4}))
        # Demo lifespan keeps real serial devices, OIDC and background jobs off.
        self.enterContext(patch.object(server, "demo", True))
        self.enterContext(patch.object(server, "Hub", lambda *_: Hub(tmp.name, False)))
        self.client = self.enterContext(TestClient(server.app))

    def status(self):
        r = self.client.get("/api/state")
        self.assertNotIn(TOKEN, r.text)
        self.assertNotIn(SECRET, r.text)
        return r.json()["yakphone"]

    def configure(self, **fields):
        r = self.client.put("/api/yakphone", headers=HEADERS, json=fields)
        self.assertNotIn(TOKEN, r.text)
        self.assertNotIn(SECRET, r.text)
        return r

    def test_bind_once_choose_lines_then_unpair(self):
        self.assertFalse(self.status()["bound"])
        data = {"export": json.dumps(EXPORT), "cards": ["CN", "UK"]}
        self.assertEqual(self.client.put("/api/yakphone", json=data).status_code, 403)
        self.configure(**data).raise_for_status()
        self.assertTrue(self.status()["bound"])
        self.assertEqual(self.status()["cards"], ["CN", "UK"])
        self.configure(cards=["HK"]).raise_for_status()
        self.assertEqual(self.status()["cards"], ["HK"])
        self.client.delete("/api/yakphone", headers=HEADERS).raise_for_status()
        self.assertFalse(self.status()["bound"])
        self.assertEqual(self.configure(cards=["CN"]).status_code, 400)

    def test_invalid_import_does_not_replace_phone_or_leak_input(self):
        self.configure(cards=["HK"], export=EXPORT).raise_for_status()
        for bad in (
            dict(EXPORT, alert_token=None),
            dict(EXPORT, environment="development"),
            dict(EXPORT, push_secret="invalid"),
            dict(EXPORT, alert_token=EXPORT["token"]),
            SECRET,
            [TOKEN],
            {},
        ):
            self.assertEqual(self.configure(cards=["UK"], export=bad).status_code, 400)
            self.assertEqual(self.status()["cards"], ["HK"])
        for cards in (None, "CN", [[]], ["XA"]):
            self.assertEqual(self.configure(cards=cards).status_code, 400)
        self.assertEqual(self.status()["cards"], ["HK"])

    def test_encrypted_binding_restores_and_key_rotation_fails_closed(self):
        self.configure(cards=["HK"], export=EXPORT).raise_for_status()
        for key, bound in (("local-test-" * 4, True), ("a-new-key" * 5, False)):
            with patch.dict(os.environ, {"SESSION_SECRET": key}):
                restored = Hub(server.hub.root, False)
                self.addCleanup(restored.db.close)
                state = restored.yakphone.status()
                self.assertEqual(state["bound"], bound)
                self.assertEqual(state["cards"], ["HK"] if bound else [])

    def test_manual_check_only_when_explicitly_requested(self):
        import httpx

        sent = []

        async def capture(transport, request):
            sent.append(request)
            return httpx.Response(200, request=request)

        self.enterContext(
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", capture)
        )
        server.hub.cards["CN"].settings["notify"] = True
        self.configure(cards=["CN"], export=EXPORT).raise_for_status()
        self.assertEqual(
            self.client.post("/api/yakphone/test/HK", headers=HEADERS).status_code, 400
        )
        self.assertEqual(sent, [])
        self.client.post("/api/yakphone/test/CN", headers=HEADERS).raise_for_status()
        self.assertEqual(len(sent), 1)


class Delivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import httpx

        self.enterContext(patch.dict(os.environ, {"SESSION_SECRET": "local-test-" * 4}))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = Hub(tmp.name, False)
        self.addCleanup(self.h.db.close)
        self.h.yakphone.configure({"cards": ["CN", "UK"], "export": EXPORT})
        self.sent = []
        self.status = 200
        self.reason = ""
        for k, c in self.h.cards.items():
            c.settings.update(notify=True, private=False)
            self.h.save("dest:" + k + ":bark", {})

        async def capture(transport, request):
            self.sent.append(request)
            return httpx.Response(
                self.status, request=request, json={"reason": self.reason, "code": 200}
            )

        self.enterContext(
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", capture)
        )

    def decrypted(self, request):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        import hmac

        self.assertEqual(request.url.host, "api.push.apple.com")
        self.assertEqual(request.url.path, "/3/device/" + TOKEN)
        self.assertEqual(request.headers["apns-topic"], "com.yakteam.phone")
        self.assertEqual(request.headers["apns-push-type"], "alert")
        self.assertEqual(request.headers["authorization"].count("."), 2)
        self.assertLessEqual(len(request.content), 4096)
        payload = json.loads(request.content)
        self.assertEqual(payload["aps"]["mutable-content"], 1)
        self.assertEqual(payload["yak_kind"], "message")
        raw = base64.b64decode(payload["yak_encrypted"], validate=True)
        label = b"yakphone-push/aes-256-gcm/v1"
        key = hmac.digest(bytes(range(32)), label, "sha256")
        return json.loads(
            AESGCM(key).decrypt(
                raw[:12], raw[12:], label + b"|message|com.yakteam.phone"
            )
        )

    def incoming(self, card, content, peer="10086", eid=""):
        self.h.cards[card].event(
            {"type": "incoming_sms", "from": peer, "content": content, "eid": eid}
        )

    async def flush(self):
        while not self.h.queue.empty():
            await self.h.dispatch(*self.h.queue.get_nowait())

    async def test_sms_uses_encrypted_alert_and_separate_sim_threads(self):
        for k in ("CN", "UK", "HK"):
            self.incoming(k, "测试短信 example")
        await self.flush()
        self.assertEqual(len(self.sent), 2)
        cn, uk = map(self.decrypted, self.sent)
        self.assertNotIn(b"10086", self.sent[0].content)
        self.assertNotIn(b"example", self.sent[0].content)
        self.assertEqual(cn["caller_name"], "【CN】10086")
        self.assertEqual(cn["message_body"], "测试短信 example")
        self.assertEqual(uk["caller_name"], "【UK】10086")
        self.assertNotEqual(cn["caller_uri"], uk["caller_uri"])
        self.assertNotEqual(cn["nonce"], uk["nonce"])

    async def test_cn_secondary_has_own_encrypted_thread_and_clean_number(self):
        with patch.dict(
            os.environ, {"CN_MAIN_SUFFIX": "0123", "CN_SUB_SUFFIX": "4567"}
        ):
            self.incoming("CN", "first", peer="10086")
            self.incoming("CN", "second", peer="12583110086")
            await self.flush()
            main, sub = map(self.decrypted, self.sent)
            self.assertEqual(main["caller_name"], "【CN · 0123】10086")
            self.assertEqual(sub["caller_name"], "【CN · 4567】10086")
            self.assertNotEqual(main["caller_uri"], sub["caller_uri"])

    async def test_mute_duplicates_non_sms_and_bark_independence(self):
        import io

        self.h.cards["CN"].port = io.BytesIO()
        self.h.save("words", ["sale"])
        self.h.save(
            "dest:CN:bark",
            {"url": "https://bark.example.test", "key": "demo", "enabled": True},
        )
        self.incoming("CN", "SALE")
        self.incoming("CN", "这是正常短信", eid="1" * 32)
        self.incoming("CN", "这是正常短信", eid="1" * 32)
        self.h.note("CN", "来电", "1024")
        self.h.cards["UK"].settings["notify"] = False
        self.incoming("UK", "不应发送")
        await self.flush()
        self.assertEqual(sum(r.url.host == "bark.example.test" for r in self.sent), 2)
        [sms] = [r for r in self.sent if r.url.host == "api.push.apple.com"]
        self.assertEqual(self.decrypted(sms)["message_body"], "这是正常短信")
        self.h.save("dest:CN:bark", {})
        self.incoming("CN", "只有 YakPhone")
        await self.flush()
        self.assertEqual(self.decrypted(self.sent[-1])["message_body"], "只有 YakPhone")

    async def test_hide_both_sender_and_text_even_when_preference_changes(self):
        self.incoming("CN", "private code", "123456")
        self.h.cards["CN"].settings["private"] = True
        self.h.cards["UK"].settings["formats"] = {"sms": {"mode": "private"}}
        self.incoming("UK", "private text", "123456")
        await self.flush()
        self.assertEqual(len(self.sent), 2)
        for req in self.sent:
            content = self.decrypted(req)
            self.assertNotIn("123456", json.dumps(content))
            self.assertNotIn("private", json.dumps(content))
            self.assertIn("SIM Hub", content["message_body"])

    async def test_queue_must_not_forward_old_sms_to_new_phone(self):
        self.incoming("CN", "old")
        self.h.yakphone.clear()
        self.h.yakphone.configure(
            {"cards": ["CN"], "export": dict(EXPORT, alert_token="aa" * 32)}
        )
        await self.flush()
        self.assertFalse(self.sent)

    async def test_changing_one_line_does_not_drop_other_lines(self):
        self.incoming("CN", "queued")
        self.incoming("UK", "turn off")
        self.h.yakphone.configure({"cards": ["CN"]})
        await self.flush()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.decrypted(self.sent[0])["message_body"], "queued")

    async def test_long_utf8_stays_encrypted_and_fits_apple_limit(self):
        self.incoming("CN", "长短信🥳" * 1300, "abc@example.org\nX-Test: injected")
        await self.flush()
        self.assertEqual(len(self.sent), 1)
        sms = self.decrypted(self.sent[0])
        self.assertTrue(sms["message_body"].startswith("长短信🥳"))
        self.assertIn("SIM Hub", sms["message_body"])
        self.assertEqual(sms["caller_uri"].count("@"), 1)

    async def test_apple_rejection_does_not_suppress_bark_or_reveal_secrets(self):
        import httpx

        self.h.save(
            "dest:CN:bark",
            {"url": "https://bark.example.test", "key": "demo", "enabled": True},
        )

        async def reject_apple(transport, request):
            if request.url.host == "bark.example.test":
                return httpx.Response(200, request=request, json={"code": 200})
            return httpx.Response(410, request=request, json={"reason": TOKEN})

        self.enterContext(
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", reject_apple)
        )
        self.incoming("CN", "hidden")
        await self.flush()
        self.assertIn("1/2", self.h.delivery)
        self.assertIn("重新绑定", self.h.yakphone.status()["last"])
        self.assertNotIn(TOKEN, str(self.h.yakphone.status()))
