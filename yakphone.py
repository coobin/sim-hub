"""A single encrypted YakPhone destination, scoped to selected incoming SMS lines."""

import asyncio
import base64
import hmac
import json
import os
import re
import secrets
import time
import uuid
from urllib.parse import quote

import httpx
import lines

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def parse_export(value):
    # Only retain the ordinary alert token, never the VoIP token or other settings.
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            raise ValueError(
                "请粘贴 YakPhone 导出的完整 JSON，或手动填写两项凭据"
            ) from None
    if not isinstance(value, dict):
        raise ValueError("请检查 YakPhone 导出格式")
    if value.get("environment", "production") != "production":
        raise ValueError("请使用 App Store 正式版导出的 production 配置")
    token = value.get("alert_token", value.get("alertToken"))
    secret = value.get("push_secret", value.get("pushSecret"))
    if not isinstance(token, str) or not re.fullmatch(
        r"(?:[a-fA-F0-9]{2}){16,256}", token.strip()
    ):
        raise ValueError("缺少有效的 alert_token，请允许 YakPhone 通知后重新导出")
    if token.strip().lower() == str(value.get("token", "")).strip().lower():
        raise ValueError("消息令牌与来电令牌相同，请检查 alert_token")
    try:
        if (
            not isinstance(secret, str)
            or len(base64.b64decode(secret.strip(), validate=True)) != 32
        ):
            raise ValueError()
    except (ValueError, UnicodeError):
        raise ValueError("请检查同一台 iPhone 导出的 push_secret") from None
    return {"alert_token": token.strip().lower(), "push_secret": secret.strip()}


class YakPhone:
    def __init__(self, hub):
        self.hub = hub
        self.version = object()
        self.jwt = None
        self.issued = 0
        self.device = None
        self.cards = []
        self.error = ""
        self.last = ""
        saved = hub.read("yakphone")
        if saved and not hub.demo:
            try:
                sealed = base64.b64decode(saved["sealed"], validate=True)
                data = self.cipher().decrypt(sealed[:12], sealed[12:], b"yakphone-v1")
                self.device = parse_export(json.loads(data))
                self.cards = saved["cards"]
            except (ValueError, KeyError, InvalidTag, TypeError):
                self.error = "无法解密原有配置，请重新绑定手机"

    def cipher(self):
        key = os.environ.get("SESSION_SECRET", "")
        if len(key) < 32:
            raise ValueError("请先配置服务器会话密钥")
        return AESGCM(
            hmac.digest(key.encode(), b"sim-hub/yakphone/device/v1", "sha256")
        )

    def status(self):
        return dict(
            bound=bool(self.device), cards=self.cards, error=self.error, last=self.last
        )

    def configure(self, data):
        if self.hub.demo:
            raise ValueError("演示模式不保存设备凭据")
        cards = data.get("cards")
        if not isinstance(cards, list) or any(
            not isinstance(k, str) or k not in self.hub.cards for k in cards
        ):
            raise ValueError("请选择有效的 SIM 线路")
        device = parse_export(data["export"]) if "export" in data else self.device
        if not device:
            raise ValueError("请先绑定 YakPhone")
        nonce = secrets.token_bytes(12)
        sealed = nonce + self.cipher().encrypt(
            nonce, json.dumps(device).encode(), b"yakphone-v1"
        )
        selected = [k for k in self.hub.cards if k in cards]
        self.hub.save(
            "yakphone", dict(cards=selected, sealed=base64.b64encode(sealed).decode())
        )
        self.device, self.cards, self.error = device, selected, ""
        if "export" in data:
            self.version = object()
            self.last = ""

    def clear(self):
        self.hub.save("yakphone", None)
        self.version = object()
        self.device, self.cards, self.error, self.last = None, [], "", ""

    def enabled(self, card):
        return (
            not self.hub.demo
            and self.device is not None
            and card in self.cards
            and self.hub.cards[card].settings["notify"]
        )

    def prepare(self, card, peer, body):
        if not self.enabled(card):
            return None
        secondary, peer = lines.split_peer(card, peer)
        peer, body = self._apply_privacy(card, peer, body)
        return self.version, peer, body, secondary

    def _apply_privacy(self, card, peer, body):
        cfg = self.hub.cards[card].settings
        mode = cfg.get("formats", {}).get("sms", {}).get("mode")
        if cfg["private"] or mode == "private":
            peer, body = "", "请打开 SIM Hub 查看详情"
        elif mode == "compact":
            body = body.replace("\n", " ")[:100]
        return peer, body

    async def deliver(self, card, message):
        version, peer, body, secondary = message
        if version is not self.version or not self.enabled(card):
            return False
        # Re-check privacy if it changed while another destination was busy.
        peer, body = self._apply_privacy(card, peer, body)
        try:
            async with asyncio.timeout(9):
                error = await self._send(card, peer, body, secondary)
        except (httpx.HTTPError, OSError, TimeoutError):
            error = "连接 Apple 推送服务失败"
        except Exception:
            # Never echo an APNs token, URL, authorization header or SMS into diagnostics.
            error = "消息加密或推送配置异常"
        if version is self.version:
            self.last = f"{card} · " + (error or "Apple 已接受")
        return not error

    async def _send(self, card, peer, body, secondary):
        from _yakphone import send, send_message

        device = self.device
        token = device["alert_token"]
        topic = "com.yakteam.phone"
        peer = "".join(c for c in peer if c.isprintable()).strip()[:48]
        domain = card.lower() + ("-secondary" if secondary else "")
        # A synthetic domain per SIM also keeps identical short codes in different threads.
        config = dict(
            topic=topic,
            encrypt_payload=True,
            push_secret=device["push_secret"],
            caller_uri=f"sip:{quote(peer or 'sms', safe='+')}@{domain}.sms.invalid",
            caller_name=f"【{lines.label(card, secondary)}】{peer or '新短信'}",
            message_body=body or "（空短信）",
        )
        # Limit the encrypted envelope, not the database record. The expansion
        # depends on Unicode, JSON escaping and the size of the sender URI.
        original = config["message_body"]
        length = min(len(original), 4096)
        while True:
            if length < len(original):
                config["message_body"] = (
                    original[:length] + "…（完整短信请在 SIM Hub 查看）"
                )
            try:
                payload = send_message.payload(config)
                break
            except ValueError as exc:
                if length == 0 or "exceeds" not in str(exc):
                    raise
                length = length * 3 // 4
        data = json.dumps(payload, separators=(",", ":")).encode()
        now = time.monotonic()
        if not self.jwt or now - self.issued >= 45 * 60:
            self.jwt = send.jwt(
                dict(
                    environment="production",
                    key_file="",
                    key_id=send.apns_credentials.KEY_ID,
                    team_id=send.apns_credentials.TEAM_ID,
                )
            )
            self.issued = now
        headers = {
            "authorization": "bearer " + self.jwt,
            "apns-topic": topic,
            "apns-push-type": "alert",
            "apns-priority": "10",
            "apns-id": str(uuid.uuid4()),
            "content-type": "application/json",
        }
        # The URL contains the device token. Use the transport directly to avoid HTTP client URL logging.
        request = httpx.Request(
            "POST",
            send.ENDPOINTS["production"] + "/3/device/" + token,
            headers=headers,
            content=data,
        )
        async with httpx.AsyncHTTPTransport(
            http1=False,
            http2=True,
            trust_env=False,
            verify=send.apns_trust.tls_context(),
        ) as transport:
            response = await transport.handle_async_request(request)
            try:
                if response.status_code == 200:
                    return ""
                if response.status_code == 410:
                    return "设备令牌过期，请重新绑定"
                return f"Apple 拒绝推送（{response.status_code}）"
            finally:
                await response.aclose()
