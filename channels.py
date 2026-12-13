"""Server-only notification destinations. Never return credentials to the UI."""

import asyncio
import ipaddress
import os
import socket
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlsplit

import httpx

KINDS = ("bark", "telegram", "webhook", "wecom", "dingtalk", "feishu", "email")


def config(hub, card, kind):
    override = hub.read("dest:" + card + ":" + kind)
    if override is not None:
        return override
    if kind == "bark":
        return dict(
            url=os.getenv("BARK_URL_" + card, os.getenv("BARK_URL", "")).rstrip("/"),
            key=os.getenv("BARK_KEY_" + card, os.getenv("BARK_KEY", "")),
            enabled=True,
        )
    return {}


def available(hub, card):
    result = {}
    for kind in KINDS:
        cfg = config(hub, card, kind)
        if cfg.get("url") and (kind != "bark" or cfg.get("key")):
            result[kind] = bool(cfg.get("enabled"))
    return result


async def validate(address, mail=False):
    url = urlsplit(("https://" if mail else "") + address)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.fragment
    ):
        raise ValueError()
    if mail and (url.path or url.query or url.port):
        raise ValueError()
    answers = await asyncio.wait_for(
        asyncio.to_thread(socket.getaddrinfo, url.hostname, url.port or 443), 6
    )
    if not answers or any(not ipaddress.ip_address(a[4][0]).is_global for a in answers):
        raise ValueError()


def mail(cfg, title, text):
    message = EmailMessage()
    message["From"] = cfg["user"]
    message["To"] = cfg["target"]
    message["Subject"] = title.replace("\n", " ").replace("\r", " ")
    message.set_content(text)
    with smtplib.SMTP_SSL(
        cfg["url"], 465, timeout=10, context=ssl.create_default_context()
    ) as smtp:
        smtp.login(cfg["user"], cfg["key"])
        smtp.send_message(message)


async def deliver(hub, card, kind, title, text):
    if hub.demo:
        return False
    if kind == "bark":
        return await hub.push(card, title, text)
    cfg = config(hub, card, kind)
    if not cfg.get("enabled"):
        return False
    try:
        url = cfg["url"]
        await validate(url, kind == "email")
        title = f"【{card}】{title}" if not title.startswith("【" + card) else title
        msg = title + "\n" + text
        if kind == "email":
            await asyncio.to_thread(mail, cfg, title, text)
            return True
        if kind == "telegram":
            url = "https://api.telegram.org/bot" + cfg["key"] + "/sendMessage"
            body = {"chat_id": cfg["target"], "text": msg}
        elif kind in ("wecom", "dingtalk"):
            body = {"msgtype": "text", "text": {"content": msg}}
        elif kind == "feishu":
            body = {"msg_type": "text", "content": {"text": msg}}
        else:
            body = {"card": card, "title": title, "body": text}
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            r = await client.post(url, json=body)
            if not r.is_success:
                return False
            if kind == "webhook":
                return True
            data = r.json()
            if kind == "telegram":
                return data.get("ok") == True
            return data.get("errcode", data.get("code")) == 0
    except Exception:
        return False
