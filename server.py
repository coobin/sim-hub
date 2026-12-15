import asyncio
import channels
import cellular
import lines
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from typing import Literal

from authlib.integrations.starlette_client import OAuth
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from hub import Hub, CARDS
from voice import Voice, atomic
from fastapi import WebSocket
from urllib.parse import urlsplit


def sync_pbx():
    if not hub.voice:
        return
    cfg = hub.cards["CN"].settings
    delay = hub.bridge / "auto-delay"
    if cfg.get("auto") and cfg["calls"]:
        atomic(delay, str(cfg["rings"] * 5))
    else:
        delay.unlink(missing_ok=True)
    for flag, on in (
        ("filter-active", bool(hub.read("blocked", []))),
        ("calls-disabled", not cfg["calls"]),
        ("linphone-enabled", cfg["calls"] and cfg["linphone"]),
        ("enabled", cfg["record"]),
    ):
        path = hub.bridge / flag
        if on:
            atomic(path, "1")
        else:
            path.unlink(missing_ok=True)


mode = os.getenv("MODE", "demo")
if mode not in ("demo", "live"):
    raise RuntimeError("MODE 必须为 demo 或 live")
demo = mode == "demo"
oidc = os.getenv("OIDC_DISCOVERY")
secret = secrets.token_hex(32) if demo else os.environ["SESSION_SECRET"]
if not demo and (len(secret) < 32 or not oidc or not os.environ.get("OIDC_SUB")):
    raise RuntimeError("需要配置 OIDC、允许登录的 sub 及随机会话密钥")
oauth = OAuth()
if not demo:
    if not oidc.startswith("https://") or not os.environ["OIDC_CALLBACK"].startswith(
        "https://"
    ):
        raise RuntimeError("实机模式需要 HTTPS OIDC")
    oauth.register(
        "idp",
        server_metadata_url=oidc,
        client_id=os.environ["OIDC_CLIENT_ID"],
        client_secret=os.environ["OIDC_SECRET"],
        client_kwargs={"scope": "openid profile"},
    )


@asynccontextmanager
async def lifespan(app):
    global hub
    hub = Hub("data/demo" if demo else "data/live", demo)
    hub.voice = None
    jobs = []
    if demo:
        for i, (k, n) in enumerate(
            zip(CARDS, ["138 0000 1234", "+44 •••• 0123", "+852 •••• 6789"])
        ):
            hub.cards[k].info.update(
                number=n,
                registered=True,
                signal=[-78, -97, -88][i],
                version="Demo",
                ready=True,
                roaming=k != "CN",
            )
        if not hub.db.execute("SELECT 1 FROM history").fetchone():
            for index, (key, kind, peer, body) in enumerate(
                [
                    ("CN", "收到", "10086", "本月流量提醒已开通。"),
                    ("UK", "收到", "43430", "Your monthly plan is active."),
                    ("CN", "呼出", "10000", ""),
                    ("HK", "收到", "123", "您的漫遊服務已開通。"),
                    ("CN", "呼入", "10010", ""),
                    ("UK", "收到", "43430", "Your balance has been updated."),
                    (
                        "CN",
                        "收到",
                        "10086",
                        "本月套餐剩余通用流量 12.8 GB，详情请登录客户端查看。",
                    ),
                ]
            ):
                hub.cards[key].add(
                    kind,
                    peer,
                    body,
                    {"收到": "已接收", "呼出": "已结束", "呼入": "未接听"}[kind],
                    secrets.token_hex(12),
                )
                hub.db.execute(
                    "UPDATE history SET moment=? WHERE id=last_insert_rowid()",
                    (int(time.time()) - 60 * (7 - index) ** 2,),
                )
    else:
        paths = {k: os.getenv("PORT_" + k) for k in CARDS}
        bound = [os.path.realpath(p) for p in paths.values() if p]
        for k, c in hub.cards.items():
            secret = os.getenv("DEVICE_KEY_" + k)
            if secret:
                if not re.fullmatch("[0-9a-f]{64}", secret) or not c.pin:
                    raise RuntimeError("4G 设备密钥或绑定不完整")
                c.radio_key = secret.encode()
                c.wireless_only = not paths[k]
        if (not bound and not any(c.radio_key for c in hub.cards.values())) or len(
            set(bound)
        ) != len(bound):
            raise RuntimeError("需指定串口，且串口不能重复")
        jobs = [
            asyncio.create_task(hub.cards[k].connect(p)) for k, p in paths.items() if p
        ]
        jobs.extend(
            asyncio.create_task(f()) for f in (hub.deliver, hub.monitor, hub.guard)
        )
    if not demo and os.getenv("AUDIO_SOCKET") == "1":
        hub.voice = Voice(hub)
        await hub.voice.start(16289)
        sync_pbx()
    jobs.append(asyncio.create_task(hub.clock()))
    try:
        yield
    finally:
        if hub.voice:
            hub.voice.server.close()
            await hub.voice.server.wait_closed()
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        for c in hub.cards.values():
            c.close_audio()
        hub.db.close()


app = FastAPI(lifespan=lifespan, docs_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory="static"))


@app.middleware("http")
async def auth(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        if not demo and request.session.get("user") != os.environ["OIDC_SUB"]:
            return JSONResponse({}, 401)
        if request.method != "GET" and request.headers.get("X-SIM-Hub") != "1":
            return JSONResponse({}, 403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    )
    return response


app.add_middleware(
    SessionMiddleware,
    secret_key=secret,
    https_only=not demo,
    max_age=28800,
    same_site="lax",
)


@app.get("/")
async def home(request: Request):
    if not demo and request.session.get("user") != os.environ["OIDC_SUB"]:
        return await oauth.idp.authorize_redirect(request, os.environ["OIDC_CALLBACK"])
    return FileResponse("static/index.html")


@app.get("/oidc/callback")
@app.get("/callback")
async def callback(request: Request):
    if demo:
        return RedirectResponse("/")
    token = await oauth.idp.authorize_access_token(request)
    user = token["userinfo"]["sub"]
    if user != os.environ["OIDC_SUB"]:
        raise HTTPException(403)
    request.session.clear()
    request.session["user"] = user
    return RedirectResponse("/")


@app.post("/api/logout")
async def logout(request: Request):
    request.session.clear()
    return {}


def get_card(name):
    if name not in CARDS:
        raise HTTPException(404)
    return hub.cards[name]


@app.get("/api/state")
async def state(before: int = 0):
    cards = []
    for c in hub.cards.values():
        cards.append(
            dict(
                name=c.name,
                settings=c.settings,
                info=c.info,
                asleep=c.asleep,
                port=(
                    "4G · WSS"
                    if c.remote
                    else (
                        "4G · 等待连接"
                        if c.wireless_only
                        else os.getenv(
                            "PORT_" + c.name, "模拟串口" if demo else "未配置"
                        )
                    )
                ),
                cellular=bool(c.remote or c.mode != "usb"),
                management=c.management(),
                channels=channels.available(hub, c.name),
                call=c.call,
                online=demo or c.fresh(),
            )
        )
    rows = [
        dict(r)
        for r in hub.db.execute(
            "SELECT * FROM history WHERE (?=0 OR id<?) ORDER BY moment DESC,id DESC LIMIT 60",
            (before, before),
        )
    ]
    for row in rows:
        row.update(lines.describe(row["card"], row["peer"]))
        row["audio"] = (
            row["kind"] in ("呼入", "呼出")
            and get_card(row["card"]).playback(row["ref"]).is_file()
        )
    return dict(
        voice=bool(hub.voice),
        tasks=[
            dict(r, **lines.describe(r["card"], r["number"]))
            for r in hub.db.execute(
                "SELECT t.*,h.state AS result FROM tasks t LEFT JOIN history h ON h.ref=t.last_ref AND h.card=t.card ORDER BY due"
            )
        ],
        revision=hub.db.execute(
            "SELECT count(*),coalesce(max(id),0) FROM history"
        ).fetchone()[:],
        stats=[
            dict(r)
            for r in hub.db.execute(
                "SELECT card,kind,count(*) n,sum(hidden) filtered FROM history GROUP BY card,kind"
            )
        ],
        blocked=hub.read("blocked", []),
        cards=cards,
        cn_lines=dict(
            prefix=lines.PREFIX, main=lines.label("CN", False), sub=lines.label("CN", True)
        ),
        history=rows,
        demo=demo,
        phone=hub.phone,
        pbx_modem=hub.pbx_modem,
        delivery=hub.delivery,
        yakphone=hub.yakphone.status(),
        words=hub.read("words", []),
    )


@app.get("/api/audio/{item}")
async def audio(item: int):
    row = hub.db.execute("SELECT * FROM history WHERE id=?", (item,)).fetchone()
    if row:
        path = get_card(row["card"]).playback(row["ref"])
        if path.is_file():
            return FileResponse(path, media_type="audio/wav")
    raise HTTPException(404)


class Format(BaseModel):
    mode: Literal["custom", "default", "private", "compact"] = "default"
    title: str = Field("", max_length=200)
    body: str = Field("", max_length=2000)


class Management(BaseModel):
    mode: Literal["usb", "auto", "4g"]
    confirm_roaming: bool = False


@app.put("/api/sip-path/{name}")
async def sip_path(name: str, cfg: Management):
    c = get_card(name)
    state = c.management()
    if not state["sip_capable"]:
        raise HTTPException(409, "该卡未配置分机或脚本不支持 USB 语音")
    if not state["sip_switchable"] or (hub.voice and hub.voice.active):
        raise HTTPException(409, "请在线路在线、已唤醒且没有通话时切换")
    if cfg.mode == "usb" and not state["sip_usb_ready"]:
        raise HTTPException(409, "USB 语音网卡未就绪，请检查数据线和服务器网络")
    if cfg.mode != "usb" and c.settings["idle"]:
        raise HTTPException(409, "请先关闭自动飞行")
    hub.save("sip_path:" + name, cfg.mode)
    c.sip_path = cfg.mode
    c.poll_at = 0
    if c.remote:
        c.remote.sync()
    return c.management()


@app.put("/api/management/{name}")
async def management(name: str, cfg: Management):
    c = get_card(name)
    state = c.management()
    if not state["capable"]:
        raise HTTPException(409, "需连接已配对的 1.3.0 或更高版本脚本")
    if not state["switchable"] or (name == "CN" and hub.voice and hub.voice.active):
        raise HTTPException(409, "请在线路在线、已唤醒且没有通话时切换")
    if hub.db.execute(
        "SELECT 1 FROM history WHERE card=? AND kind='发出' AND state='待确认' AND moment>?",
        (name, time.time() - 180),
    ).fetchone():
        raise HTTPException(409, "请等待短信发送完成")
    if cfg.mode == "usb" and not c.usb_ready:
        raise HTTPException(409, "请先用数据线接到服务器，等待 USB 身份验证通过")
    if cfg.mode != "usb":
        if c.settings["idle"]:
            raise HTTPException(409, "请先关闭自动飞行")
        if name != "CN" and not cfg.confirm_roaming:
            raise HTTPException(409, "启用移动数据前请确认漫游费用")
    hub.save("management:" + name, cfg.mode)
    c.preference = cfg.mode
    c.poll_at = 0
    if c.remote:
        c.remote.sync()
    return c.management()


class Settings(BaseModel):
    alias: str = Field("", max_length=32)
    auto: bool = False
    rings: int = Field(3, ge=1, le=10)
    formats: dict[Literal["sms", "call", "flymode"], Format] = Field(
        default_factory=dict
    )
    calls: bool
    record: bool
    notify: bool
    private: bool
    phone_alert: bool = False
    linphone: bool = False
    modem_alert: bool = False
    idle: int = Field(0, ge=0, le=720)


@app.put("/api/settings/{name}")
async def settings(name: str, cfg: Settings):
    c = get_card(name)
    # Older tabs may save unrelated options without these fields.
    for key in ("linphone", "phone_alert", "modem_alert"):
        if key not in cfg.model_fields_set:
            setattr(cfg, key, c.settings[key])
    if (
        name == "HK"
        and (cfg.calls or cfg.record or cfg.auto)
        or name != "CN"
        and (cfg.phone_alert or cfg.modem_alert or cfg.linphone)
    ):
        raise HTTPException(400, "该卡不支持此选项")
    if cfg.idle and (c.remote or c.mode != "usb"):
        raise HTTPException(409, "4G 管理需要保持联网，不能自动飞行")
    if cfg.linphone and not c.settings["linphone"] and not (hub.voice or hub.demo):
        raise HTTPException(409, "未连接电话服务器，无法启用 Linphone")
    if c.call and any(
        getattr(cfg, k) != c.settings[k]
        for k in ("auto", "calls", "rings", "record", "linphone")
    ):
        raise HTTPException(409, "请先结束通话")
    if (
        cfg.idle
        and hub.db.execute("SELECT 1 FROM tasks WHERE card=?", (name,)).fetchone()
    ):
        raise HTTPException(409, "请先删除该卡定时发送任务")
    c.activity = time.monotonic()
    c.settings = cfg.model_dump()
    hub.save(name, c.settings)
    if c.remote:
        c.remote.sync()
    if name == "CN":
        sync_pbx()
        hub.check_phone(time.monotonic())
    return {"ok": True}


@app.put("/api/filter")
async def filters(words: list[str]):
    if len(words) > 200 or any(len(w) > 100 for w in words):
        raise HTTPException(400, "关键词过多或过长")
    hub.save("words", list(dict.fromkeys(w.strip() for w in words if w.strip())))
    return {"ok": True}


class Operation(BaseModel):
    action: Literal[
        "sms",
        "dial",
        "answer",
        "hangup",
        "fly",
        "resume",
        "incoming",
        "ring",
        "reboot",
        "reset",
    ]
    number: str = ""
    text: str = Field("", max_length=500)
    token: str = ""


@app.post("/api/do/{name}")
async def operate(name: str, op: Operation):
    c = get_card(name)
    if op.action in ("dial", "sms", "incoming", "ring") and not lines.valid_destination(
        name, op.number
    ):
        raise HTTPException(400, "请输入有效号码")
    if op.action in ("sms", "incoming") and not op.text.strip():
        raise HTTPException(400, "请输入短信内容")
    if op.action in ("incoming", "ring"):
        if not demo:
            raise HTTPException(403)
        c.event(
            {
                "type": "incoming_sms" if op.action == "incoming" else "incoming_call",
                "from": op.number,
                "content": op.text,
                "call_id": secrets.token_hex(12),
            }
        )
    else:
        if hub.voice and name == "CN" and op.action in ("dial", "answer"):
            raise HTTPException(409, "请使用网页语音通道")
        try:
            c.operate(**op.model_dump())
        except (RuntimeError, OSError) as exc:
            raise HTTPException(
                409, "设备通信失败" if isinstance(exc, OSError) else str(exc)
            )
    return {"ok": True}


class Task(BaseModel):
    name: str = Field("", max_length=60)
    enabled: bool = True
    number: str = Field(pattern=r"^\+?[0-9]{3,18}$")
    body: str = Field(min_length=1, max_length=500)
    days: int = Field(ge=1, le=365)


@app.post("/api/tasks/{name}")
async def add_task(name: str, task: Task):
    c = get_card(name)
    if not lines.valid_destination(name, task.number):
        raise HTTPException(400, "请输入有效号码，和多号前缀只需加一次")
    if c.settings["idle"] or c.asleep:
        raise HTTPException(409, "请先恢复网络并关闭自动飞行")
    if not task.body.strip():
        raise HTTPException(400, "短信内容不能为空")
    hub.db.execute(
        "INSERT INTO tasks(id,card,number,body,days,due,name,enabled) VALUES(?,?,?,?,?,?,?,?)",
        (
            secrets.token_hex(16),
            name,
            task.number,
            task.body,
            task.days,
            int(time.time()) + 86400 * task.days,
            task.name,
            task.enabled,
        ),
    )
    return {"ok": True}


@app.delete("/api/tasks/{name}/{task_id}")
async def remove_task(name: str, task_id: str):
    get_card(name)
    hub.db.execute("DELETE FROM tasks WHERE card=? AND id=?", (name, task_id))
    return {"ok": True}


@app.websocket("/api/voice")
async def open_voice(ws: WebSocket):
    url = urlsplit(os.getenv("OIDC_CALLBACK", ""))
    if (
        not hub.voice
        or ws.session.get("user") != os.getenv("OIDC_SUB")
        or ws.headers.get("origin") != "https://" + url.netloc
    ):
        await ws.close(code=1008)
        return
    await hub.voice.handle(ws)


@app.put("/api/blocked")
async def block(rules: list[str]):
    clean = [re.sub(r"[ ()-]", "", x.strip()) for x in rules if x.strip()]
    if len(clean) > 500 or any(
        not re.fullmatch(r"\+?[0-9]{3,18}\*?", n) for n in clean
    ):
        raise HTTPException(400, "请输入 3 至 18 位号码，前缀规则请在末尾加 *")
    rules = list(dict.fromkeys(clean))
    if hub.voice and rules:
        atomic(hub.bridge / "filter-active", "1")
    hub.save("blocked", rules)
    for c in hub.cards.values():
        if c.available() and c.verified and c.name != "HK" and c.settings["auto"]:
            try:
                c.configure()
            except (OSError, RuntimeError):
                pass  # periodic sync retries automatically
    if hub.voice and not rules:
        (hub.bridge / "filter-active").unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/records")
async def records(
    kind: Literal["sms", "calls"],
    card: str = "",
    q: str = "",
    peer: str | None = None,
    filtered: bool = False,
    offset: int = 0,
):
    cond = ["kind IN ('收到','发出')" if kind == "sms" else "kind IN ('呼入','呼出')"]
    args = []
    if card:
        cond.append("card=?")
        args.append(get_card(card).name)
    if filtered:
        cond.append("hidden=1")
    if peer is not None:
        cond.append("peer=?")
        args.append(peer)
    if q:
        cond.append("(instr(lower(peer),lower(?)) OR instr(lower(body),lower(?)))")
        args.extend([q, q])
    sql = "SELECT * FROM history WHERE " + " AND ".join(cond)
    if kind == "sms" and peer is None:
        sql = (
            "SELECT * FROM (SELECT *,row_number() OVER (PARTITION BY card,peer ORDER BY moment DESC,id DESC) pos,count(*) OVER (PARTITION BY card,peer) total FROM ("
            + sql
            + ")) WHERE pos=1"
        )
    rows = [
        dict(r)
        for r in hub.db.execute(
            sql + " ORDER BY moment DESC,id DESC LIMIT 81 OFFSET ?",
            (*args, max(0, offset)),
        )
    ]
    for r in rows:
        r.update(lines.describe(r["card"], r["peer"]))
        if kind == "calls":
            r["audio"] = get_card(r["card"]).playback(r["ref"]).is_file()
    return dict(items=rows[:80], more=len(rows) > 80)


@app.delete("/api/records/{item}")
async def delete_record(item: int):
    r = hub.db.execute("select * from history where id=?", (item,)).fetchone()
    if not r:
        raise HTTPException(404)
    c = get_card(r["card"])
    if c.call and c.call["id"] == r["ref"]:
        raise HTTPException(409, "请先结束通话")
    if r["kind"] in ("呼入", "呼出"):
        for path in {c.playback(r["ref"]), c.recording(r["ref"])}:
            path.unlink(missing_ok=True)
        hub.db.execute("DELETE FROM settings WHERE k=?", ("recording:" + r["ref"],))
    hub.db.execute("DELETE FROM history WHERE id=?", (item,))
    return {"ok": True}


@app.delete("/api/messages/{card}")
async def delete_sms(card: str, peer: str | None = None):
    get_card(card)
    hub.db.execute(
        "DELETE FROM history WHERE card=? AND kind IN ('收到','发出') AND (? IS NULL OR peer=?)",
        (card, peer, peer),
    )
    return {"ok": True}


def task_for(card, key):
    get_card(card)
    row = hub.db.execute(
        "SELECT * FROM tasks WHERE id=? AND card=?", (key, card)
    ).fetchone()
    if not row:
        raise HTTPException(404, "任务不存在")
    return row


@app.put("/api/tasks/{name}/{key}")
async def edit_task(name: str, key: str, task: Task):
    old = task_for(name, key)
    if not lines.valid_destination(name, task.number):
        raise HTTPException(400, "请输入有效号码，和多号前缀只需加一次")
    if not task.body.strip():
        raise HTTPException(400, "短信不能为空")
    if task.enabled and (get_card(name).settings["idle"] or get_card(name).asleep):
        raise HTTPException(409, "请先恢复网络并关闭自动飞行")
    due = old["due"]
    if (
        task.days != old["days"]
        or task.enabled
        and not old["enabled"]
        and due <= time.time()
    ):
        due = int(time.time()) + 86400 * task.days
    hub.db.execute(
        "update tasks set number=?,body=?,days=?,due=?,name=?,enabled=? where id=?",
        (task.number, task.body, task.days, due, task.name, task.enabled, key),
    )
    return {"ok": True}


@app.post("/api/tasks/{name}/{key}/run")
async def run_task(name: str, key: str):
    row = task_for(name, key)
    c = get_card(name)
    if c.asleep or c.call:
        raise HTTPException(409, "线路忙或处于飞行模式")
    try:
        hub.fire(row)
    except (OSError, RuntimeError):
        raise HTTPException(409, "发送失败，请检查设备")
    return {"ok": True}


@app.put("/api/yakphone")
async def bind_yakphone(request: Request):
    # Avoid including rejected credentials in FastAPI validation responses.
    raw = await request.body()
    if len(raw) > 16384:
        raise HTTPException(413, "导出内容过长")
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        raise HTTPException(400, "请检查导出格式") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "请检查线路和导出格式")
    try:
        hub.yakphone.configure(data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True}


@app.delete("/api/yakphone")
async def unbind_yakphone():
    hub.yakphone.clear()
    return {"ok": True}


@app.post("/api/yakphone/test/{card}")
async def test_yakphone(card: str):
    get_card(card)
    receiver = hub.yakphone
    message = receiver.prepare(card, "SIM Hub", "这是一条 YakPhone 测试通知")
    if not message:
        raise HTTPException(400, "请先绑定手机并启用所选线路的通知")
    if not await receiver.deliver(card, message):
        raise HTTPException(502, receiver.last or "测试未送出")
    return {"ok": True}


class Destination(BaseModel):
    url: str = Field("", max_length=2048)
    key: str = Field("", max_length=512)
    user: str = Field("", max_length=255)
    target: str = Field("", max_length=255)
    enabled: bool = True


@app.put("/api/channels/{card}/{kind}")
async def destination(card: str, kind: str, body: Destination):
    get_card(card)
    if kind not in channels.KINDS:
        raise HTTPException(404)
    cfg = body.model_dump()
    if not body.url and not body.key:
        cfg = channels.config(hub, card, kind)
        if not cfg.get("url"):
            raise HTTPException(400, "请先填写渠道配置")
        cfg["enabled"] = body.enabled
    else:
        if kind == "telegram":
            cfg["url"] = "https://api.telegram.org"
        if kind == "bark":
            cfg["url"] = body.url.rstrip("/")
        if (
            kind in ("bark", "telegram", "email")
            and not body.key
            or kind in ("telegram", "email")
            and not body.target
            or kind == "email"
            and not body.user
        ):
            raise HTTPException(400, "请完整填写渠道配置")
        try:
            if not hub.demo:
                await channels.validate(cfg["url"], kind == "email")
        except (ValueError, OSError, TimeoutError):
            raise HTTPException(400, "请检查公网 HTTPS 地址或邮件服务器")
    if not hub.demo:
        hub.save("dest:" + card + ":" + kind, cfg)
    return {"ok": True}


@app.post("/api/channels/{card}/{kind}/test")
async def test_destination(card: str, kind: str):
    get_card(card)
    if not channels.available(hub, card).get(kind):
        raise HTTPException(400, "请先配置并启用该渠道")
    if not await channels.deliver(hub, card, kind, "测试通知", "SIM Hub 通知测试"):
        raise HTTPException(502, "测试失败，请检查渠道配置")
    return {"ok": True}


@app.websocket("/device/v1/{name}")
async def device(ws: WebSocket, name: str):
    c = hub.cards.get(name)
    await cellular.serve(ws, c, c.radio_key if c and not demo else None)
