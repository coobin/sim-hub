"""Line identity, raw dialing and caller presentation with synthetic events only."""

import io
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from hub import Hub, silenced
import lines
import server

DEST = "139" + "0" * 8
SUB = lines.PREFIX + DEST
TAGS = {"CN_MAIN_SUFFIX": "0123", "CN_SUB_SUFFIX": "4567"}


class Lines(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, TAGS))
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.h = Hub(self.root, False)
        self.addCleanup(self.h.db.close)
        self.c = self.h.cards["CN"]
        self.c.settings.update(calls=True, private=False, notify=True)
        self.c.port = io.BytesIO()

    def test_caller_bridge_and_history(self):
        for number, suffix in ((SUB, "4567"), (DEST, "0123")):
            self.c.event({"type": "incoming_call", "from": number, "call_id": "test"})
            key = "b" * 32
            self.c.event(dict(type="web_pickup_key", call_id="test", recording_id=key))
            self.assertEqual((self.h.bridge / ("caller-" + key)).read_text(), DEST)
            self.assertEqual((self.h.bridge / ("line-" + key)).read_text(), suffix)
            self.assertEqual(self.c.call["peer"], number)
            self.assertEqual(self.c.call["display_peer"], DEST)
            self.assertEqual(self.c.call["line"], "CN · " + suffix)
            _, title, text, _ = self.h.queue.get_nowait()
            self.assertIn(suffix, title)
            self.assertEqual(text, DEST)
            self.c.event(dict(type="call_disconnected", call_id="test"))
            self.assertFalse((self.h.bridge / ("line-" + key)).exists())
            self.assertFalse((self.h.bridge / ("caller-" + key)).exists())

    def test_silence_rules_cover_either_line_without_affecting_other_cards(self):
        self.assertTrue(silenced("CN", SUB, [DEST]))
        self.assertTrue(silenced("CN", SUB, ["+86" + DEST]))
        self.assertTrue(silenced("CN", SUB, [lines.PREFIX + "*"]))
        self.assertFalse(silenced("CN", DEST, [SUB]))
        self.assertFalse(silenced("UK", SUB, [DEST]))
        self.assertEqual(lines.describe("HK", SUB)["display_peer"], SUB)
        self.h.save("blocked", [DEST])
        self.c.event({"type": "incoming_call", "from": SUB, "call_id": "test"})
        self.assertTrue(self.c.call["quiet"])
        self.assertTrue(self.h.queue.empty())

    def test_templates_and_long_sender(self):
        self.c.settings["formats"] = {
            "call": {
                "mode": "custom",
                "title": "【CN · 0123】{{name}}通知",
                "body": "主叫 {{from}}",
            },
            "sms": {
                "mode": "custom",
                "title": "【{{line}}】{{name}}",
                "body": "来自 {{from}} · {{content}}",
            },
        }
        self.h.note("CN", "来电", SUB)
        self.assertEqual(
            self.h.queue.get_nowait()[1:3], ("【CN · 4567】来电通知", "主叫 " + DEST)
        )
        service = "106" + "7" * 11
        self.c.event(
            {
                "type": "incoming_sms",
                "from": lines.PREFIX + service,
                "content": "内容125831",
            }
        )
        self.assertEqual(
            self.h.queue.get_nowait()[1:3],
            ("【CN · 4567】新短信", "来自 " + service + " · 内容125831"),
        )
        self.c.settings["private"] = True
        self.h.note("CN", "来电", SUB)
        data = self.h.queue.get_nowait()
        self.assertNotIn(DEST, str(data))
        self.assertIn("4567", data[1])

    def test_sms_uses_original_destination(self):
        self.c.operate("sms", SUB, "test")
        self.assertIn(('"to":"' + SUB + '"').encode(), self.c.port.getvalue())
        self.assertEqual(self.c.port.getvalue().count(lines.PREFIX.encode()), 1)
        self.assertEqual(
            self.h.db.execute("select peer from history").fetchone()[0], SUB
        )

    def test_messages_separate_and_scheduled_sends(self):
        self.enterContext(patch.object(server, "Hub", lambda *_: Hub(self.root, True)))
        self.enterContext(patch.object(server, "demo", True))
        c = self.enterContext(TestClient(server.app, headers={"X-SIM-Hub": "1"}))
        for dest in (DEST, SUB):
            c.post(
                "/api/do/CN", json=dict(action="incoming", number=dest, text="test")
            ).raise_for_status()
        rows = c.get("/api/records", params=dict(kind="sms", card="CN", q=DEST)).json()[
            "items"
        ]
        self.assertEqual({r["line"] for r in rows}, {"CN · 0123", "CN · 4567"})
        self.assertEqual({r["display_peer"] for r in rows}, {DEST})
        self.assertEqual({r["peer"] for r in rows}, {DEST, SUB})
        task = dict(number=SUB, body="test", days=1)
        c.post("/api/tasks/CN", json=task).raise_for_status()
        scheduled = c.get("/api/state").json()["tasks"][0]
        self.assertEqual(scheduled["number"], SUB)
        self.assertEqual(scheduled["line"], "CN · 4567")
        for n in (lines.PREFIX, lines.PREFIX * 2 + "10086"):
            self.assertEqual(
                c.post(
                    "/api/do/CN", json=dict(action="sms", number=n, text="test")
                ).status_code,
                400,
            )
            self.assertEqual(
                c.post("/api/tasks/CN", json=dict(task, number=n)).status_code, 400
            )
