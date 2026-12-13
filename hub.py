"""SIM Hub device state and persistence. One event loop owns every card."""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
import wave
from pathlib import Path

import httpx
import serial
import channels

log = logging.getLogger("uvicorn.error")
CARDS = ("CN", "UK", "HK")


def encode(action, **fields):
    body = json.dumps(
        dict(action=action, **fields), ensure_ascii=False, separators=(",", ":")
    )
    # A delimiter inside a message must remain part of its JSON string.
    return (
        b"CMD_START:"
        + body.replace(":CMD_END", r"\u003aCMD_END").encode()
        + b":CMD_END\r\n"
    )


class Reader:
    def __init__(self):
        self.buffer = b""

    def feed(self, block):
        self.buffer += block
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            payload = line.partition(b"SMS_START:")[2].rstrip()
            if payload.endswith(b":SMS_END"):
                try:
                    event = json.loads(payload[:-8])
                    if isinstance(event, dict):
                        yield event
                except (ValueError, RecursionError):
                    pass
        if len(self.buffer) > 65536:
            self.buffer = b""


def number_forms(card, number):
    raw = re.sub(r"[ ()-]", "", number)
    if not re.fullmatch(r"\+?[0-9]+", raw):
        return set()
    code = {"CN": "86", "UK": "44", "HK": "852"}[card]
    forms = {raw}
    for prefix in ("+" + code, "00" + code):
        if raw.startswith(prefix):
            forms.add(("0" if card == "UK" else "") + raw[len(prefix) :])
    if raw.isdigit() and not raw.startswith("00"):
        local = raw[1:] if card == "UK" and raw.startswith("0") else raw
        forms.update(("+" + code + local, "00" + code + local))
    return forms


def silenced(card, peer, rules):
    forms = number_forms(card, peer)
    return any(
        any(
            value.startswith(rule[:-1]) if rule.endswith("*") else value == rule
            for value in forms
        )
        for rule in rules
    )


class Hub:
    def __init__(self, root, demo):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.demo = demo
        self.voice = None
        self.db = sqlite3.connect(self.root / "hub.db", isolation_level=None)
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, card TEXT, number TEXT, body TEXT, days INTEGER, due INTEGER);
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
        CREATE TABLE IF NOT EXISTS history(
          id INTEGER PRIMARY KEY, card TEXT, moment INTEGER, kind TEXT,
          peer TEXT, body TEXT, state TEXT, ref TEXT, hidden INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS ref_index ON history(card,ref);
        """)
        for table, fields in {
            "tasks": {
                "name": "TEXT DEFAULT ''",
                "enabled": "INTEGER DEFAULT 1",
                "last": "INTEGER",
                "last_ref": "TEXT",
            },
            "history": {"answered": "INTEGER", "duration": "INTEGER"},
        }.items():
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(" + table + ")")}
            for field, definition in fields.items():
                if field not in cols:
                    self.db.execute(
                        f"ALTER TABLE {table} ADD COLUMN {field} {definition}"
                    )
        self.db.row_factory = sqlite3.Row
        self.cards = {name: Card(self, name) for name in CARDS}
        self.queue = asyncio.Queue(200)
        self.bridge = self.root / "bridge"
        self.bridge.mkdir(exist_ok=True)
        self.modem_down = None
        self.modem_notified = False
        self.offline = None
        self.retry = 0
        self.pbx_modem = "unknown"
        self.phone = "unknown"
        self.delivery = "尚未推送"

    def read(self, k, default=None):
        row = self.db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def save(self, k, v):
        self.db.execute(
            "INSERT OR REPLACE INTO settings VALUES (?,?)", (k, json.dumps(v))
        )

    def note(self, card, subject, text):
        cfg = self.cards[card].settings
        if not cfg["notify"] or self.demo:
            return
        kind = {"新短信": "sms", "来电": "call", "飞行模式": "flymode"}.get(subject)
        fmt = cfg.get("formats", {}).get(kind, {})
        if fmt.get("mode") == "custom" and not cfg["private"]:
            sender, _, content = text.partition("\n")
            fields = {
                "from": sender,
                "content": content,
                "name": subject,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }

            def render(template):
                return re.sub(
                    r"{{(from|content|timestamp|name)}}",
                    lambda m: fields[m[1]],
                    template,
                )

            subject = render(fmt.get("title") or subject)
            text = render(fmt.get("body") or text)
        if fmt.get("mode") == "compact":
            text = text.replace("\n", " ")[:100]
        if cfg["private"] or fmt.get("mode") == "private":
            text = "请打开 SIM Hub 查看详情"
        try:
            self.queue.put_nowait((card, subject, text))
        except asyncio.QueueFull:
            self.delivery = "推送队列已满"

    async def push(self, card, title, text):
        cfg = channels.config(self, card, "bark")
        if not cfg.get("enabled"):
            return False
        endpoint = cfg.get("url", "")
        key = cfg.get("key", "")
        if self.demo or not endpoint.startswith("https://") or not key:
            return False
        try:
            async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
                response = await client.post(
                    endpoint + "/push",
                    json={
                        "device_key": key,
                        "title": (
                            title
                            if title.startswith("【" + card)
                            else f"【{card}】{title}"
                        ),
                        "body": text,
                    },
                )
                ok = response.is_success and response.json().get("code") == 200
        except (httpx.HTTPError, ValueError, AttributeError):
            ok = False
        self.delivery = "Bark 已接受" if ok else "Bark 推送失败"
        return ok

    async def deliver(self):
        while True:
            card, title, text = await self.queue.get()
            await self.dispatch(card, title, text)

    async def dispatch(self, card, title, text):
        active = [kind for kind, on in channels.available(self, card).items() if on]
        results = await asyncio.gather(
            *(channels.deliver(self, card, k, title, text) for k in active),
            return_exceptions=True,
        )
        self.delivery = (
            f"{card} · {sum(x is True for x in results)}/{len(active)} 个渠道成功"
            if active
            else "尚未启用渠道"
        )

        return any(x is True for x in results)

    def contact(self, filename):
        path = self.bridge / filename
        try:
            value = (
                path.read_text().strip()
                if 0 <= time.time() - path.stat().st_mtime < 50
                else ""
            )
        except (OSError, UnicodeError):
            value = ""
        return value if value in ("offline", "online") else "unknown"

    def check_phone(self, now):
        self.phone = self.contact("phone-status")
        cfg = self.cards["CN"].settings
        if self.phone == "online":
            if self.read("sent"):
                self.save("sent", False)
            self.retry = 0
        if self.phone != "offline" or not all(
            cfg[k] for k in ("calls", "notify", "alert")
        ):
            self.offline = None
            return False
        if self.offline is None:
            self.offline = now
        return now - self.offline >= 120 and now >= self.retry and not self.read("sent")

    def fire(self, item):
        c = self.cards[item["card"]]
        ref = c.operate("sms", item["number"], item["body"])
        self.db.execute(
            "UPDATE tasks SET last=?,last_ref=? WHERE id=?",
            (int(time.time()), ref, item["id"]),
        )

    def run_tasks(self, now):
        for item in self.db.execute(
            "SELECT * FROM tasks WHERE enabled=1 AND due<=?", (now,)
        ).fetchall():
            c = self.cards[item["card"]]
            if (
                c.call
                or c.asleep
                or not self.demo
                and (not c.port or not c.last or time.monotonic() - c.last > 30)
            ):
                continue
            # Reserve the next slot before submitting to avoid duplicate paid sends.
            due = now + 86400 * item["days"]
            claimed = self.db.execute(
                "UPDATE tasks SET due=? WHERE id=? AND due=?",
                (due, item["id"], item["due"]),
            )
            if claimed.rowcount:
                try:
                    self.fire(item)
                except (OSError, RuntimeError):
                    log.warning("%s 定时短信发送失败", c.name)

    async def clock(self):
        while True:
            self.run_tasks(int(time.time()))
            for c in self.cards.values():
                timeout = c.settings["idle"]
                if (
                    timeout
                    and not c.call
                    and not c.asleep
                    and time.monotonic() - c.activity >= timeout * 3600
                ):
                    try:
                        c.operate("fly")
                    except (OSError, RuntimeError):
                        pass
            await asyncio.sleep(15)

    def check_modem(self, now):
        c = self.cards["CN"]
        if self.demo or not os.getenv("SIP_CN") or not c.settings["calls"] or c.asleep:
            self.modem_down = None
            return
        self.pbx_modem = self.contact("modem-status")
        fresh = bool(c.last and now - c.last <= 24 and c.verified)
        local_down = fresh and c.info.get("sip_registered") is False
        server_down = self.pbx_modem == "offline"
        if not local_down and not server_down:
            self.modem_down = None
            if (
                fresh
                and c.info.get("sip_registered") is True
                and self.pbx_modem == "online"
            ):
                self.modem_notified = False
            return
        if self.modem_down is None:
            self.modem_down = now
        if now - self.modem_down < 120:
            return
        if not self.modem_notified:
            log.warning("CN 模组 SIP 持续离线")
            if c.settings["modem_alert"] and c.settings["notify"]:
                self.note(
                    "CN",
                    "模组 SIP 离线",
                    (
                        "Asterisk 连续检测到 601 不可达"
                        if server_down
                        else "模组报告 SIP 未注册"
                    )
                    + "，线路已异常两分钟，来电可能无法转接。",
                )
            self.modem_notified = True
        if (
            not local_down
            or not c.info.get("registered")
            or self.pbx_modem == "online"
            or os.getenv("CN_SIP_RECOVERY") != "1"
            or c.call
            or not c.port
            or now - c.activity < 90
        ):
            return
        if time.time() - self.read("modem_reset", 0) < 3600:
            return
        if self.db.execute(
            "SELECT 1 FROM history WHERE card='CN' AND kind='发出' AND moment>? AND state='待确认'",
            (time.time() - 180,),
        ).fetchone():
            return
        self.save("modem_reset", time.time())
        try:
            c.send("reboot_mcu")
            log.warning("CN 模组 SIP 自动恢复，已请求重启")
        except (OSError, RuntimeError):
            log.warning("CN 模组重启命令失败")

    async def monitor(self):
        while True:
            now = time.monotonic()
            self.check_modem(now)
            if self.check_phone(now) and not self.demo:
                self.retry = now + 300
                if await self.dispatch(
                    "CN",
                    "afone 离线提醒",
                    "直连分机已连续离线两分钟，不代表 Linphone 离线。",
                ):
                    self.save("sent", True)
            await asyncio.sleep(5)

    def stop_handset(self, now):
        card = self.cards["CN"]
        call = card.call
        if not call or call["origin"] != "sip":
            return
        tries = call.get("hangup_attempts", 0)
        if tries >= 3 or now < call.get("hangup_after", 0):
            return
        try:
            if not tries:
                token = (self.bridge / "phone-ended").read_text().strip()
                if not token or token != call["id"]:
                    return
            # A disconnect event, not the UART write, confirms termination.
            # Retain the original ID and never reuse a retry on a new call.
            call["hangup_after"] = now + 0.75
            card.send("hangup_call", call_id=call["id"])
            call["hangup_attempts"] = tries + 1
            log.info("Handset ended, modem hangup attempt %d", tries + 1)
        except (OSError, ValueError, RuntimeError, serial.SerialException):
            return

    async def guard(self):
        while True:
            # With filters enabled, a standalone modem must defer auto pickup
            # to this process so a silent call can always be answered manually.
            for c in self.cards.values():
                call = c.call
                if (
                    call
                    and call.get("auto_at")
                    and time.monotonic() >= call["auto_at"]
                    and call["state"] == "来电"
                    and not call["quiet"]
                ):
                    call.pop("auto_at")
                    try:
                        c.operate("answer", token=call["id"])
                    except (OSError, RuntimeError):
                        log.warning("%s 自动接听失败", c.name)
            self.stop_handset(time.monotonic())
            await asyncio.sleep(0.2)


class Card:
    def __init__(self, hub, name):
        self.hub, self.name = hub, name
        self.port = self.call = self.audio = None
        self.last = 0
        self.info = {}
        self.cancelled = {}
        self.pin = os.getenv("SIM_SHA256_" + name, "") if not hub.demo else ""
        self.verified = not self.pin
        self.asleep = False
        self.activity = time.monotonic()
        self.settings = dict(
            auto=False,
            rings=3,
            alias="",
            formats={},
            idle=0,
            calls=False,
            record=False,
            notify=False,
            private=True,
            alert=False,
        )
        self.settings.update(hub.read(name, {}))
        self.settings.setdefault("modem_alert", name == "CN")

    def add(self, kind, peer, body, state, ref, hidden=False):
        self.hub.db.execute(
            "INSERT INTO history(card,moment,kind,peer,body,state,ref,hidden) VALUES(?,?,?,?,?,?,?,?)",
            (self.name, int(time.time()), kind, peer, body, state, ref, hidden),
        )

    def change(self, ref, state):
        self.hub.db.execute(
            "UPDATE history SET state=? WHERE card=? AND ref=?", (state, self.name, ref)
        )

    def send(self, action, **fields):
        if self.hub.demo:
            return
        if not self.verified and action != "get_status":
            raise RuntimeError("卡片身份未核实")
        if not self.port:
            raise RuntimeError("串口未连接")
        packet = encode(action, **fields)
        if self.port.write(packet) != len(packet):
            raise RuntimeError("串口写入不完整")

    def configure(self):
        self.send(
            "set_call_config",
            auto_answer_enabled=self.settings["calls"]
            and self.settings["auto"]
            and not self.hub.read("blocked", [])
            and not (self.name == "CN" and getattr(self.hub, "voice", None)),
            auto_answer_ring_count=self.settings["rings"],
            auto_record_enabled=self.settings["calls"] and self.settings["record"],
        )

    def operate(self, action, number="", text="", token=""):
        self.activity = time.monotonic()
        if action == "sms":
            ref = uuid.uuid4().hex
            self.add("发出", number, text, "待确认", ref)
            try:
                self.send("send_sms", to=number, content=text, request_id=ref)
            except Exception:
                self.change(ref, "提交失败")
                raise
            if self.hub.demo:
                self.change(ref, "模拟成功")
            return ref
        if action in ("reboot", "reset"):
            if self.call:
                raise RuntimeError("通话期间不可重启")
            self.send("reboot_mcu" if action == "reboot" else "reset_stack")
            return
        if action in ("fly", "resume"):
            if self.call:
                raise RuntimeError("通话期间不可切换网络")
            self.send("set_flymode", enabled=action == "fly")
            self.asleep = action == "fly"
            self.hub.note(
                self.name,
                "飞行模式",
                self.name + "\n" + ("已请求开启" if self.asleep else "已请求关闭"),
            )
            return
        if action == "hangup" and self.call and self.call["id"] == token:
            self.send("hangup_call", call_id=token)
            if self.hub.demo:
                self.event(dict(type="call_disconnected", call_id=token))
            return
        if self.name == "HK" or not self.settings["calls"]:
            raise RuntimeError("通话未启用")
        if action == "dial" and not self.call:
            ref = uuid.uuid4().hex
            self.send("dial_call", to=number, call_id=ref)
            self.start(ref, number, "web", "拨号中")
        elif (
            action == "answer"
            and self.call
            and self.call["id"] == token
            and self.call["state"] == "来电"
        ):
            self.send("answer_call", call_id=token)
            if self.hub.demo:
                self.event(dict(type="call_connected", call_id=token))
        else:
            raise RuntimeError("通话状态已改变，请刷新")

    def start(self, ref, peer, origin, state):
        quiet = origin == "in" and silenced(
            self.name, peer, self.hub.read("blocked", [])
        )
        self.call = dict(
            id=ref,
            peer=peer,
            origin=origin,
            state=state,
            quiet=quiet,
            started=int(time.time()),
        )
        self.add("呼入" if origin == "in" else "呼出", peer, "", state, ref, quiet)

    def close_audio(self):
        if self.audio:
            self.audio.close()
            self.audio = None

    def playback(self, ref):
        key = self.hub.read("recording:" + ref)
        if self.name == "CN" and key and re.fullmatch("[a-f0-9]{32}", key):
            wav = self.hub.bridge / (key + ".wav")
            if wav.is_file() and wav.stat().st_size > 44:
                return wav
        return self.recording(ref)

    def recording(self, ref):
        return self.hub.root / (
            hashlib.sha256((self.name + ":" + ref).encode()).hexdigest() + ".wav"
        )

    def event(self, data):
        kind = data.get("type")
        if kind in (
            "incoming_sms",
            "incoming_call",
            "call_disconnected",
            "outgoing_call",
        ):
            self.activity = time.monotonic()
        peer = str(data.get("from", ""))
        ref = str(data.get("call_id", ""))
        if not self.verified and kind != "status_response":
            return
        if kind == "outgoing_call":
            self.cancelled = {
                key: t for key, t in self.cancelled.items() if t > time.monotonic()
            }
            if ref in self.cancelled:
                self.send("hangup_call", call_id=ref)
                return
            if self.call and self.call["id"] == ref:
                self.call["confirmed"] = True
        if kind == "web_pickup_key" and self.call and self.call["id"] == ref:
            key = str(data.get("recording_id", ""))
            if re.fullmatch("[a-f0-9]{32}", key):
                self.call["pickup"] = key
                from voice import atomic

                if (
                    self.name == "CN"
                    and not self.call["quiet"]
                    and self.settings["calls"]
                ):
                    atomic(self.hub.bridge / ("ring-" + key), "1")
                if re.fullmatch(r"[+]?[0-9]{3,16}", self.call["peer"]):

                    atomic(self.hub.bridge / ("caller-" + key), self.call["peer"])
        if kind == "status_response":
            mobile = data.get("mobile") or {}
            if self.pin:
                self.verified = (
                    hashlib.sha256(str(mobile.get("iccid", "")).encode()).hexdigest()
                    == self.pin
                )
                if not self.verified:
                    self.last = 0
                    self.info = {"mismatch": True}
                    return
            self.last = time.monotonic()
            self.hub.save(
                "status:" + self.name,
                {
                    "ts": int(time.time()),
                    "version": data.get("version"),
                    "sip": data.get("sip_registered"),
                },
            )
            self.info = {k: data.get(k) for k in ("version", "sip_registered")}
            self.info.update(
                registered=bool(mobile.get("is_registered")),
                number=mobile.get("number") or os.getenv("NUMBER_" + self.name, ""),
                signal=mobile.get("rsrp"),
                csq=mobile.get("csq"),
                rsrq=mobile.get("rsrq"),
                rssi=mobile.get("rssi"),
                iccid=mobile.get("iccid"),
                imsi=mobile.get("imsi"),
                roaming=mobile.get("is_roaming"),
                uptime=mobile.get("uptime"),
                ready=mobile.get("sim_ready"),
                mem=data.get("mem_kb"),
            )
        elif kind == "incoming_sms":
            text = str(data.get("content", ""))
            muted = any(
                w.casefold() in text.casefold() for w in self.hub.read("words", [])
            )
            self.add(
                "收到",
                peer,
                text,
                "已过滤" if muted else "已接收",
                uuid.uuid4().hex,
                muted,
            )
            if not muted:
                self.hub.note(self.name, "新短信", peer + "\n" + text)
        elif kind == "sms_send_result":
            self.change(
                str(data.get("request_id", "")),
                "已发送" if data.get("success") else "发送失败",
            )
        elif (
            kind == "cmd_response"
            and data.get("action") == "dial_call"
            and data.get("result") == "error"
        ):
            if self.call and self.call["origin"] == "web":
                self.change(self.call["id"], "拨号失败")
                self.call = None
        elif kind in ("incoming_call", "outgoing_call") and ref and not self.call:
            inbound = kind == "incoming_call"
            self.start(
                ref, peer, "in" if inbound else "sip", "来电" if inbound else "拨号中"
            )
            if not self.settings["calls"]:
                self.send("hangup_call", call_id=ref)
            elif inbound and not self.call["quiet"]:
                if (
                    self.settings["auto"]
                    and self.hub.read("blocked", [])
                    and not (self.name == "CN" and self.hub.voice)
                ):
                    self.call["auto_at"] = time.monotonic() + 5 * self.settings["rings"]
                self.hub.note(self.name, "来电", peer)
        elif ref and self.call and self.call["id"] == ref:
            if kind in ("call_connected", "call_auto_answered"):
                self.call["state"] = "通话中"
                key = str(data.get("recording_id") or self.call.get("pickup") or ref)
                if self.name == "CN" and re.fullmatch("[a-f0-9]{32}", key):
                    self.hub.save("recording:" + ref, key)
                self.call.setdefault("answered", int(time.time()))
                self.hub.db.execute(
                    "UPDATE history SET answered=? WHERE ref=? AND card=?",
                    (self.call["answered"], ref, self.name),
                )
                self.change(ref, "通话中")
            elif kind == "call_disconnected":
                self.close_audio()
                self.hub.db.execute(
                    "UPDATE history SET duration=max(0,?-answered) WHERE ref=? AND card=?",
                    (int(time.time()), ref, self.name),
                )
                if self.call.get("pickup"):
                    for prefix in ("ring-", "caller-", "pickup-"):
                        (self.hub.bridge / (prefix + self.call["pickup"])).unlink(
                            missing_ok=True
                        )
                self.change(
                    ref,
                    (
                        "已结束"
                        if self.call.get("answered") or self.call["origin"] != "in"
                        else "未接"
                    ),
                )
                self.call = None
            elif kind == "call_record_start" and self.settings["record"]:
                self.close_audio()
                self.audio = wave.open(str(self.recording(ref)), "wb")
                self.audio.setparams(
                    (
                        1,
                        2,
                        16000 if data.get("sample_rate") == 16000 else 8000,
                        0,
                        "NONE",
                        "NONE",
                    )
                )
                self.seq = 0
            elif kind == "call_record_chunk" and self.audio:
                if data.get("seq") != self.seq + 1:
                    self.close_audio()
                    return
                self.audio.writeframes(base64.b64decode(data["data"], validate=True))
                self.seq += 1
            elif kind == "call_record_end":
                self.close_audio()

    async def connect(self, path):
        while True:
            try:
                with serial.Serial(
                    path, 115200, timeout=0, write_timeout=0.5, exclusive=True
                ) as port:
                    self.verified = not self.pin
                    self.port = port
                    parser = Reader()
                    refresh = 0
                    while True:
                        if time.monotonic() >= refresh:
                            payload = {"server_epoch": int(time.time())}
                            provision = os.getenv("SIP_" + self.name)
                            if (
                                provision
                                and self.verified
                                and self.last
                                and not self.call
                            ):
                                cfg = json.loads(provision)
                                if not self.settings["calls"]:
                                    cfg.update(
                                        sip_username="",
                                        sip_password="",
                                        remote_sip_uri="",
                                    )
                                payload["sip"] = cfg
                            self.send("get_status", **payload)
                            if self.verified and self.name != "HK":
                                self.configure()
                            refresh = time.monotonic() + 10
                        for packet in parser.feed(port.read(16384)):
                            self.event(packet)
                        await asyncio.sleep(0.02)
            except (OSError, RuntimeError, ValueError, TypeError, KeyError):
                log.warning("%s 设备通信异常，稍后重连", self.name)
            finally:
                self.port = None
                self.last = 0
                self.close_audio()
            await asyncio.sleep(4)
