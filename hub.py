"""SIM Hub device state and persistence. One event loop owns every card."""

import asyncio
import base64
import hashlib
import hmac
import secrets
from cellular import mac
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
import lines
from yakphone import YakPhone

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
    # Keep the original for secondary-only rules, and strip the selector once
    # for rules matching the caller regardless of which line they dialed.
    _, peer = lines.split_peer(card, raw)
    forms = {raw, peer}
    for number in tuple(forms):
        for prefix in ("+" + code, "00" + code):
            if number.startswith(prefix):
                forms.add(("0" if card == "UK" else "") + number[len(prefix) :])
        if number.isdigit() and not number.startswith("00"):
            local = number[1:] if card == "UK" and number.startswith("0") else number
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
        self.yakphone = YakPhone(self)
        self.queue = asyncio.Queue(200)
        self.bridge = self.root / "bridge"
        self.bridge.mkdir(exist_ok=True)
        self.modem_down = None
        self.usb_modem_down = None
        self.usb_healthy_since = None
        self.usb_rearmed = False
        self.next_usb_qualify = 0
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

    def note(self, card, subject, text, *, sms=None):
        cfg = self.cards[card].settings
        if not cfg["notify"] or self.demo:
            return
        kind = {"新短信": "sms", "来电": "call", "飞行模式": "flymode"}.get(subject)
        fmt = cfg.get("formats", {}).get(kind, {})
        sender, sep, content = text.partition("\n")
        secondary = False
        if kind in ("call", "sms"):
            secondary, sender = lines.split_peer(card, sender)
            text = sender + sep + content
        line = lines.label(card, secondary)
        if fmt.get("mode") == "custom" and not cfg["private"]:
            fields = {
                "line": line,
                "from": sender,
                "content": content,
                "name": subject,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }

            def render(template):
                return re.sub(
                    r"{{(from|content|timestamp|name|line)}}",
                    lambda m: fields[m[1]],
                    template,
                )

            template = fmt.get("title") or subject
            # Older CN templates contain a literal primary line suffix.
            if card == "CN" and (secondary or lines.suffix(False)):
                template = re.sub(r"^【CN\s*·\s*[0-9]{4}】", "【{{line}}】", template)
            subject = render(template)
            text = render(fmt.get("body") or text)
        if fmt.get("mode") == "compact":
            text = text.replace("\n", " ")[:100]
        if cfg["private"] or fmt.get("mode") == "private":
            text = "请打开 SIM Hub 查看详情"
        if kind in ("call", "sms") and line != card and line not in subject:
            subject = f"【{line}】" + subject.removeprefix(f"【{card}】")
        try:
            yak = self.yakphone.prepare(card, *sms) if sms is not None else None
            self.queue.put_nowait((card, subject, text, yak))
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
            delivery = await self.queue.get()
            await self.dispatch(*delivery)

    async def dispatch(self, card, title, text, yak=None):
        active = [kind for kind, on in channels.available(self, card).items() if on]
        jobs = [channels.deliver(self, card, k, title, text) for k in active]
        if yak is not None:
            jobs.append(self.yakphone.deliver(card, yak))
        results = await asyncio.gather(*jobs, return_exceptions=True)
        self.delivery = (
            f"{card} · {sum(x is True for x in results)}/{len(jobs)} 个渠道成功"
            if jobs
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
        active = all(cfg[k] for k in ("calls", "notify", "phone_alert"))
        if not active or self.phone == "online":
            if self.read("phone_alert_sent"):
                self.save("phone_alert_sent", False)
            self.retry = 0
        if self.phone != "offline" or not active:
            self.offline = None
            return False
        if self.offline is None:
            self.offline = now
        return (
            now - self.offline >= 120
            and now >= self.retry
            and not self.read("phone_alert_sent")
        )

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
                and (not c.available() or not c.fresh())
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
            self.modem_down = self.usb_modem_down = None
            self.usb_healthy_since = None
            self.usb_rearmed = False
            return
        self.pbx_modem = self.contact("modem-status")
        fresh = c.fresh(now, 24) and c.verified
        local_down = fresh and c.info.get("sip_registered") is False
        server_down = self.pbx_modem == "offline"
        usb_only = c.info.get("sip_path") == "usb"
        missing_adapter = usb_only and c.info.get("sip_usb_ip") is False
        # A working control port does not imply a working USB network adapter.
        # Require independent confirmation from the PBX throughout the outage.
        paired_usb = (
            usb_only
            and fresh
            and c.info.get("registered")
            and c.radio_key
            and c.usb_ready
            and c.remote is None
            and c.usb_mode in ("auto", "usb")
            and c.mode == c.usb_mode
            and c.sip_path in (None, "usb")
        )
        if (
            paired_usb
            and self.pbx_modem == "online"
            and c.info.get("sip_registered") is True
            and c.info.get("sip_usb_ip") is True
            and c.info.get("sip_active") == "usb"
        ):
            if self.usb_healthy_since is None:
                self.usb_healthy_since = now
            elif now - self.usb_healthy_since >= 120:
                self.usb_rearmed = True
        else:
            self.usb_healthy_since = None

        lost_usb = paired_usb and missing_adapter and local_down
        if (
            lost_usb
            and self.pbx_modem == "online"
            and now >= self.next_usb_qualify
            and os.getenv("CN_SIP_RECOVERY") == "1"
        ):
            # The PBX may still be displaying the previous OPTIONS result.
            # Ask its local status collector for an expedited reachability check.
            self.next_usb_qualify = now + 45
            try:
                from voice import atomic

                atomic(self.bridge / "usb-qualify", "1")
            except OSError:
                log.warning("CN 无法请求 SIP 可达性检查")
        if lost_usb and server_down:
            if self.usb_modem_down is None:
                self.usb_modem_down = now
        else:
            self.usb_modem_down = None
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
        if (
            server_down
            and not missing_adapter
            and fresh
            and not c.call
            and ((c.remote and c.remote.lite) or (not c.remote and c.usb_ready))
            and now - self.modem_down >= 15
            and now >= c.next_sip_refresh
        ):
            c.next_sip_refresh = now + 120
            try:
                c.send("refresh_sip")
            except (OSError, RuntimeError):
                pass
        alarm_due = now - self.modem_down >= 120
        if alarm_due and not self.modem_notified:
            log.warning(
                "CN 模组 SIP 持续离线，USB 语音网卡未就绪"
                if missing_adapter
                else "CN 模组 SIP 持续离线"
            )
            if c.settings["modem_alert"] and c.settings["notify"]:
                self.note(
                    "CN",
                    "模组 SIP 离线",
                    (
                        "模组报告 USB 语音网卡未就绪"
                        if missing_adapter
                        else (
                            "Asterisk 连续检测到 601 不可达"
                            if server_down
                            else "模组报告 SIP 未注册"
                        )
                    )
                    + "，线路已异常两分钟，来电可能无法转接。",
                )
            self.modem_notified = True
        if (
            not local_down
            or not c.info.get("registered")
            or self.pbx_modem == "online"
            or (not usb_only and not alarm_due)
            or (
                usb_only
                and (self.usb_modem_down is None or now - self.usb_modem_down < 30)
            )
            or (self.voice and self.voice.active)
            or os.getenv("CN_SIP_RECOVERY") != "1"
            or c.call
            or not c.available()
            or now - c.activity < 90
        ):
            return
        # A separate USB outage after sustained recovery may need a new
        # stack reset in the same hour. Never accelerate a failed recovery.
        cooldown = 900 if usb_only and self.usb_rearmed else 3600
        if time.time() - self.read("modem_reset", 0) < cooldown:
            return
        if self.db.execute(
            "SELECT 1 FROM history WHERE card='CN' AND kind='发出' AND moment>? AND state='待确认'",
            (time.time() - 180,),
        ).fetchone():
            return
        if self.db.execute(
            "SELECT 1 FROM tasks WHERE card='CN' AND enabled=1 AND due<=? LIMIT 1",
            (time.time() + 60,),
        ).fetchone():
            return
        self.save("modem_reset", time.time())
        self.usb_rearmed = False
        action = "reset_stack" if usb_only else "reboot_mcu"
        try:
            c.send(action)
            log.warning("CN 模组 SIP 自动恢复，已请求 %s", action)
        except (OSError, RuntimeError):
            log.warning("CN 模组 SIP 自动恢复命令失败 %s", action)

    async def monitor(self):
        while True:
            now = time.monotonic()
            self.check_modem(now)
            if self.check_phone(now) and not self.demo:
                self.retry = now + 300
                if await self.dispatch(
                    "CN",
                    "手机 SIP 暂不可达",
                    "手机直连分机已连续 2 分钟不可达。请检查手机的 SIP 注册和网络。"
                    "此提醒仅监测直连分机，与短信推送无关。",
                ):
                    self.save("phone_alert_sent", True)
            await asyncio.sleep(5)

    def linphone_declined(self, call):
        # A parallel browser or another handset may have answered in the
        # meantime. Check again before every attempt, including retries.
        key = call.get("pickup")
        if (
            not self.cards["CN"].settings["linphone"]
            or call["state"] != "来电"
            or call.get("answered")
            or call["quiet"]
            or not key
            or (self.bridge / ("pickup-" + key)).exists()
        ):
            return False
        path = self.bridge / "linphone-declined"
        changed = path.stat().st_mtime
        return (
            changed >= call["started"]
            and 0 <= time.time() - changed < 10
            and path.read_text().strip() == key
        )

    def stop_handset(self, now):
        card = self.cards["CN"]
        call = card.call
        if not call or call["origin"] not in ("sip", "in"):
            return
        tries = call.get("hangup_attempts", 0)
        if tries >= 3 or now < call.get("hangup_after", 0):
            return
        try:
            if call["origin"] == "in":
                if not self.linphone_declined(call):
                    return
                call.pop("auto_at", None)
            elif not tries:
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
            self.stop_handset(time.monotonic())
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
            await asyncio.sleep(0.2)


class Card:
    def __init__(self, hub, name):
        self.hub, self.name = hub, name
        self.remote = self.radio_key = None
        self.wireless_only = False
        self.usb_last = self.poll_at = self.next_sip_refresh = 0
        self.usb_nonce = self.usb_mode = None
        self.preference = hub.read("management:" + name)
        self.sip_path = hub.read("sip_path:" + name)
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
            phone_alert=False,
            linphone=False,
        )
        self.settings.update(hub.read(name, {}))
        # A previous client-specific warning is not an opt-in to direct SIP alerts.
        self.settings.pop("alert", None)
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

    def fresh(self, now=None, limit=30):
        if self.remote and self.remote.lite:
            limit = 60
        if now is None:
            now = time.monotonic()
        return bool(self.last and now - self.last < limit)

    @property
    def mode(self):
        if not self.radio_key and not self.hub.demo:
            return "usb"
        return self.preference or ("4g" if self.name == "CN" else "usb")

    @property
    def usb_ready(self):
        return self.hub.demo or bool(
            self.port and self.usb_last and time.monotonic() - self.usb_last < 14
        )

    def management(self):
        demo = self.hub.demo
        online = demo or (self.fresh() and self.verified)
        actual = "4g" if self.remote or (demo and self.mode == "4g") else "usb"
        reported = (
            self.mode
            if demo
            else (self.usb_mode if self.usb_ready else self.info.get("link_mode"))
        )
        capable = demo or bool(self.radio_key and reported in ("usb", "auto", "4g"))
        sip = json.loads(os.getenv("SIP_" + self.name) or "{}")
        configured = all(
            sip.get(k)
            for k in (
                "sip_username",
                "sip_password",
                "sip_server_addr",
                "remote_sip_uri",
            )
        )
        if demo:
            configured = self.name == "CN"
        reported_sip = (self.sip_path or "usb") if demo else self.info.get("sip_path")
        usb_sip = bool(
            configured and self.name == "CN" and reported_sip in ("usb", "4g", "auto")
        )
        actual_sip = None
        if configured and online and self.info.get("sip_registered"):
            reported_active = self.info.get("sip_active")
            if reported_active in ("usb", "4g"):
                actual_sip = reported_active
        return dict(
            mode=self.mode,
            active=actual if online else None,
            reported=reported,
            usb_ready=self.usb_ready,
            capable=capable,
            sip_configured=configured,
            sip_capable=usb_sip,
            sip_mode=(self.sip_path or reported_sip) if usb_sip else None,
            sip_reported=reported_sip if usb_sip and online else None,
            sip_actual=actual_sip,
            sip_switchable=bool(
                usb_sip and online and not self.asleep and not self.call
            ),
            sip_usb_ready=bool(
                self.usb_ready and (demo or self.info.get("sip_usb_ip"))
            ),
            switchable=bool(
                capable
                and (online or self.usb_ready)
                and not self.call
                and not self.asleep
            ),
        )

    def available(self):
        return self.remote is not None or bool(self.port)

    def provision(self):
        raw = os.getenv("SIP_" + self.name)
        if not raw or not self.verified or not self.last or self.call:
            return None
        cfg = json.loads(raw)
        # Never send extra account keys to legacy firmware (it reboots on changes).
        if (
            self.name == "CN"
            and self.sip_path in ("usb", "4g", "auto")
            and self.info.get("sip_path") in ("usb", "4g", "auto")
        ):
            cfg["sip_path"] = self.sip_path
        if not self.settings["calls"]:
            cfg.update(sip_username="", sip_password="", remote_sip_uri="")
        return cfg

    def send(self, action, **fields):
        if self.hub.demo:
            return
        if not self.verified and action != "get_status":
            raise RuntimeError("卡片身份未核实")
        if self.remote is not None:
            if not self.fresh():
                raise RuntimeError("4G 线路未就绪")
            return self.remote.send(action, **fields)
        if not self.port:
            raise RuntimeError("设备未连接")
        if (
            self.info.get("link_mode")
            and action != "get_status"
            and (not self.fresh() or not self.usb_ready or self.usb_mode == "4g")
        ):
            raise RuntimeError("管理通道切换中，请稍后重试")
        packet = encode(action, **fields)
        if self.port.write(packet) != len(packet):
            raise RuntimeError("串口写入不完整")

    def configure(self):
        self.send("set_call_config", **self.call_config())

    def call_config(self):
        return dict(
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
        if action in ("fly", "resume") and (
            self.remote is not None or self.mode != "usb"
        ):
            raise RuntimeError("4G 管理依赖蜂窝网络，无法远程开启飞行模式")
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
        if self.remote and action in ("dial", "answer"):
            raise RuntimeError("4G 接听和拨号需要启用 SIP 语音桥接")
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
            **lines.describe(self.name, peer),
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
                caller = self.call["display_peer"]
                if re.fullmatch(r"[+]?[0-9]{3,15}", caller):
                    line = (
                        lines.suffix(self.call["secondary"]) if self.name == "CN" else ""
                    )
                    if line:
                        atomic(self.hub.bridge / ("line-" + key), line)
                    # The PBX waits on caller-*, so publish it last.
                    atomic(self.hub.bridge / ("caller-" + key), caller)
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
                    "sip_path": data.get("sip_path"),
                    "sip_active": data.get("sip_active"),
                    "sip_usb_ip": data.get("sip_usb_ip"),
                    "sip_usb_test": data.get("sip_usb_test"),
                    "mobile_up": data.get("mobile_up"),
                    "mobile_down": data.get("mobile_down"),
                    "registered": bool(mobile.get("is_registered")),
                    "active": "4g" if self.remote else "usb",
                    "mode": data.get("link_mode"),
                },
            )
            self.info = {
                k: data.get(k)
                for k in (
                    "version",
                    "sip_registered",
                    "link_mode",
                    "sip_path",
                    "sip_active",
                    "sip_usb_ip",
                    "mobile_up",
                    "mobile_down",
                )
            }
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
            eid = str(data.get("eid", ""))
            if eid and not re.fullmatch("[0-9a-f]{32}", eid):
                return
            if (
                eid
                and self.hub.db.execute(
                    "SELECT 1 FROM history WHERE card=? AND kind='收到' AND ref=?",
                    (self.name, eid),
                ).fetchone()
            ):
                self.send("event_ack", eid=eid)
                return
            text = str(data.get("content", ""))
            muted = any(
                w.casefold() in text.casefold() for w in self.hub.read("words", [])
            )
            self.add(
                "收到",
                peer,
                text,
                "已过滤" if muted else "已接收",
                eid or uuid.uuid4().hex,
                muted,
            )
            if not muted:
                self.hub.note(self.name, "新短信", peer + "\n" + text, sms=(peer, text))
            if eid:
                self.send("event_ack", eid=eid)
        elif kind == "sms_send_result":
            self.hub.db.execute(
                "UPDATE history SET state=? WHERE card=? AND kind='发出' AND ref=?",
                (
                    "已发送" if data.get("success") else "发送失败",
                    self.name,
                    str(data.get("request_id", "")),
                ),
            )
            eid = str(data.get("eid", ""))
            if re.fullmatch("[0-9a-f]{32}", eid):
                self.send("event_ack", eid=eid)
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
                    for prefix in ("ring-", "caller-", "line-", "pickup-"):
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

    def poll_usb(self):
        fields = {"server_epoch": int(time.time())}
        # Keep a physical presence check even if WSS owns the command stream.
        # Never forward account credentials to a standby or unverified port.
        if self.radio_key:
            self.usb_nonce = secrets.token_hex(12)
            target = "" if self.call or self.asleep else self.mode
            fields.update(
                probe=self.usb_nonce,
                management=target,
                proof=mac(self.radio_key, "usb:" + self.usb_nonce + ":" + target),
            )
        if not self.remote and self.fresh() and self.verified:
            cfg = self.provision()
            if cfg and (not self.info.get("link_mode") or self.usb_ready):
                fields["sip"] = cfg
        packet = encode("get_status", **fields)
        if self.port.write(packet) != len(packet):
            raise RuntimeError("USB 状态请求失败")
        if (
            not self.remote
            and self.verified
            and self.fresh()
            and self.name != "HK"
            and (
                not self.info.get("link_mode")
                or (self.usb_ready and self.usb_mode != "4g")
            )
        ):
            self.configure()

    def usb_packet(self, packet):
        if packet.get("type") == "usb_ready":
            tag = packet.get("proof")
            mode = packet.get("link_mode")
            if (
                self.usb_nonce
                and mode in ("usb", "4g", "auto")
                and isinstance(tag, str)
                and re.fullmatch("[0-9a-f]{64}", tag)
                and hmac.compare_digest(
                    tag, mac(self.radio_key, "ok:" + self.usb_nonce + ":" + mode)
                )
            ):
                self.usb_mode = mode
                self.usb_last = time.monotonic()
                self.usb_nonce = None
            return
        if not self.remote:
            self.event(packet)

    async def connect(self, path):
        while True:
            if not os.path.exists(path):
                await asyncio.sleep(1)
                continue
            try:
                with serial.Serial(
                    path, 115200, timeout=0, write_timeout=0.5, exclusive=True
                ) as port:
                    if not self.remote:
                        self.verified = not self.pin
                    self.port = port
                    parser = Reader()
                    self.poll_at = 0
                    while True:
                        if time.monotonic() >= self.poll_at:
                            self.poll_usb()
                            self.poll_at = time.monotonic() + 5
                        for packet in parser.feed(port.read(16384)):
                            self.usb_packet(packet)
                        await asyncio.sleep(0.05)
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
                serial.SerialException,
            ):
                log.warning("%s USB 设备通信异常，稍后重连", self.name)
            finally:
                self.port = self.usb_nonce = None
                self.usb_last = 0
                if not self.remote:
                    self.last = 0
                    self.verified = not self.pin
                    self.close_audio()
            await asyncio.sleep(2)
