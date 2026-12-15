"use strict";
const $ = (q) => document.querySelector(q),
  esc = (x) =>
    String(x ?? "").replace(
      /[&<>"']/g,
      (c) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[c],
    );
const icon = (k) =>
  k
    ? `<svg viewBox="0 0 24 24" aria-hidden="true">${icons[k] || ""}</svg>`
    : "";
const btn = (act, label, i = "", value = "", cls = "", title = label) =>
  `<button type="button" class="${cls}" data-act="${act}" data-value="${esc(value)}" title="${esc(title)}" aria-label="${esc(title)}">${icon(i)}${esc(label)}</button>`;
const tool = (act, title, i, val) => btn(act, "", i, val, "flat", title);
const empty = (msg) => `<div class="empty">${icon("inbox")}${msg}</div>`;
const tag = (k, label = k) => `<b class="tag ${esc(k)}">${esc(label)}</b>`;
const contact = (r) => r.display_peer ?? r.peer ?? r.number ?? "";
const lineTag = (r) => tag(r.card, r.line || r.card);
const head = (title, action = "") =>
  `<div class="row split"><h2>${title}</h2>${action}</div>`;
const time = (s, full = false) => {
  if (!s) return "—";
  const d = new Date(s * 1000);
  return (
    (full || new Date().toDateString() !== d.toDateString()
      ? d.toLocaleDateString("zh-CN", {
          month: "2-digit",
          day: "2-digit",
          ...(full ? { year: "numeric" } : {}),
        }) + " "
      : "") + d.toTimeString().slice(0, 5)
  );
};
const duration = (s) =>
  [Math.floor(s / 60), s % 60].map((n) => String(n).padStart(2, "0")).join(":");
const routes = {
  home: ["概览", "layout-dashboard"],
  sms: ["短信", "messages-square"],
  calls: ["通话", "phone"],
  tasks: ["定时短信", "calendar-clock"],
  rules: ["屏蔽规则", "shield-ban"],
  devices: ["设备", "cpu"],
  notify: ["通知", "bell"],
  settings: ["设置", "settings"],
};
const names = {
  bark: "Bark",
  telegram: "Telegram",
  webhook: "Webhook",
  wecom: "企业微信",
  dingtalk: "钉钉",
  feishu: "飞书",
  email: "电子邮件",
};
let latest,
  route = "",
  stamp = "",
  filter = {},
  jump,
  thread,
  offset = 0,
  threadOffset = 0,
  listRequest,
  chatRequest,
  searchTimer,
  items = [],
  messages = [],
  timer,
  busy = false,
  loading = false,
  pending = false,
  submitModal;
const card = (k) => latest.cards.find((c) => c.name === k);
const dialog = $("dialog");
function toast(msg) {
  clearTimeout(timer);
  let el = dialog.open ? $("#error") : $("output");
  el.textContent = msg;
  el.hidden = false;
  timer = setTimeout(() => (el.hidden = true), 3600);
}
async function api(
  path,
  body,
  method = body === undefined ? "GET" : "POST",
  signal,
) {
  const r = await fetch("/api/" + path, {
    method,
    signal,
    headers: { "X-SIM-Hub": "1", "Content-Type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  if (r.status === 401) {
    location.reload();
    throw Error("请重新登录");
  }
  const data = await r.json();
  if (!r.ok)
    throw Error(
      typeof data.detail === "string" ? data.detail : "请检查填写的内容",
    );
  return data;
}
function set(selector, html) {
  const el = $(selector);
  if (el && el._html !== html) {
    el.innerHTML = html;
    el._html = html;
  }
}
function status(c) {
  return c.info.mismatch
    ? "卡片不匹配"
    : !c.online
      ? "离线"
      : c.asleep
        ? "飞行模式"
        : c.info.registered
          ? "已驻网"
          : "未驻网";
}
function dot(label, good) {
  return `<span class="status ${good ? "ok" : ""}">${label}</span>`;
}
function calls() {
  const incoming = latest.cards.find((c) => c.call?.state === "来电");
  if (incoming && dialog.open && !$("#callNotice")) {
    const el = document.createElement("div");
    el.id = "callNotice";
    el.className = "row";
    el.append(
      document.createTextNode((incoming.call.line || incoming.name) + " · 来电 " + contact(incoming.call)),
    );
    el.insertAdjacentHTML("beforeend", btn("close", "查看来电", "phone"));
    $("#popup").prepend(el);
  }
  if (!incoming) $("#callNotice")?.remove();
  set(
    "#live",
    latest.cards
      .filter((c) => c.call)
      .map(
        ({ name: k, call: a }) =>
          `<section class="live row">${tag(k, a.line || k)}<div class="grow"><b>${esc(contact(a)) || "未知号码"} · ${esc(a.state)}</b>${a.quiet ? "<small>已屏蔽 · 仅网页</small>" : ""}</div>${a.state === "来电" ? btn("answer", "接听", "phone", k, "primary") : ""}${btn("hangup", "挂断", "phone-off", k, "danger")}</section>`,
      )
      .join(""),
  );
}
async function refresh(force = false) {
  if (loading) {
    pending = true;
    return;
  }
  loading = true;
  try {
    const old = latest;
    latest = await api("state");
    set(
      "#sync",
      dot(
        (latest.demo ? "演示 · " : "") +
          "已同步 " +
          new Date().toTimeString().slice(0, 5),
        true,
      ),
    );
    if (!old) {
      set(
        "#account",
        latest.demo
          ? "本地演示 · 数据模拟"
          : btn("logout", "退出登录", "log-out"),
      );
    }
    calls();
    const key = JSON.stringify([
      latest.revision,
      latest.history.slice(0, 4),
      latest.cards.map((c) => [
        c.name,
        c.settings,
        c.channels,
        c.management,
        c.info.sip_registered,
        c.asleep,
        c.online,
      ]),
      latest.tasks,
      latest.words,
      latest.blocked,
    ]);
    const changed = stamp !== key;
    stamp = key;
    if (!old) navigate();
    else if (force || changed || ["home", "devices", "notify"].includes(route)) {
      render();
    }
  } catch (e) {
    set("#sync", dot("连接中断", false));
    if (!latest) set("#page", empty("无法连接，请刷新重试"));
  } finally {
    loading = false;
    if (pending) {
      pending = false;
      refresh(true);
    }
  }
}
function navigate() {
  document.body.classList.remove("open");
  if (!latest) return;
  if (dialog.open) dialog.close();
  const id = location.hash.slice(1);
  route = Object.hasOwn(routes, id) ? id : "home";
  document.title = routes[route][0] + " · SIM Hub";
  $("h1").textContent = routes[route][0];
  set(
    "nav",
    Object.entries(routes)
      .map(
        ([k, [t, i]], idx) =>
          ([0, 5].includes(idx)
            ? `<small>${idx ? "管理" : "工作台"}</small>`
            : "") +
          `<a href="#${k}" ${k === route ? 'aria-current="page"' : ""}>${icon(i)}${t}</a>`,
      )
      .join(""),
  );
  filter = { card: "", q: "", filtered: false };
  thread = route === "sms" ? jump : null;
  if (jump && route === "calls") filter.q = jump.peer;
  jump = null;
  offset = threadOffset = 0;
  clearTimeout(searchTimer);
  listRequest?.abort();
  chatRequest?.abort();
  items = [];
  messages = [];
  $("#page")._html = null;
  $("#page").replaceChildren();
  render();
  scrollTo(0, 0);
}
function render() {
  if (["sms", "calls"].includes(route)) {
    if (!$("#records")) buildRecords();
    loadRecords();
    if (route === "sms") showThread();
    return;
  }
  set("#page", { home, devices, tasks, rules, notify, settings }[route]());
}
const towers = {
  CN: "M0 88h12V69h9v19h5V57h7v31h6l9-28a8 8 0 1 1 6 0l9 28h7V45h7V29h11V88h6V18l15-8 4 78h8V34l15-13v67h7V59h10v29h11 M51 4v40m-5 7h10m-5 10v27M98 23l8-4v9l-7 3Z M80 34v50m4-50v50m40-44 8-8m-8 17 8-8",
  UK: "M1 88h24V65h23v23h11V52l6-9 5 9v36h5V38l3-7 6-22 6 22 3 7v50h7V60l4-10 5 10v28h50 M74 38h20m-20 18h20m-14 4v24m5-24v24m4-24v24M31 70v12m6-12v12m6-12v12 M84 2v10m0 30a5 5 0 1 0 .1 0m0 2v3l3 1 M109 76a25 25 0 1 1 50 0m-36 12 11-19 12 19m-12-44v25m-18-17 34 34m1-34-34 34m-8-17h50",
  HK: "M0 88h13V63h8v25h6V51h10v37h5V38l16-12v62h7V57h10v31h8V19l14 13v56h6V49h8v39h9V35q8-32 16 0v53h7V55h10v33h8 M83 19V9m7 16V11m-7 22 14 15-14 15 14 15m0-45-14 15 14 15-14 15m41-46v51m7-51v51M45 42h9m-9 6h9m-9 6h9m-9 6h9",
};
function home() {
  const cn = card("CN")?.settings;
  const linphone = cn?.linphone && cn.calls;
  const webFallback = cn?.calls && !linphone && latest.phone === "offline" && latest.voice;
  const count = (types) =>
    latest.stats.reduce((n, r) => n + (types.includes(r.kind) ? r.n : 0), 0);
  const line = (i, t, v) =>
    `<div class="row metric">${icon(i)}<span class="grow">${t}</span>${v}</div>`;
  const sip = (v) =>
    dot({ online: "在线", offline: "离线" }[v] || "未知", v === "online");
  return `<div class="tiles">${latest.cards
    .map((c) => {
      let k = c.name;
      return `<section class="tile ${k}"><svg class="city" viewBox="0 0 164 100" aria-hidden="true"><path d="${towers[k]} M0 92h164m-144 5h38m22 0h22m16 0h38"/></svg>
<div class="row split">${tag(k)}${dot(status(c), status(c) === "已驻网")}</div>
<h3>${esc(c.settings.alias || c.info.number) || "号码未设置"}</h3>
<small class="row">${icon(c.asleep ? "plane" : "signal")}${c.info.signal ? esc(c.info.signal) + " dBm" : "—"} · ${connection(c)}</small>
<div class="row quick">${btn("compose", "写短信", "square-pen", k)}${c.settings.calls ? btn("dial", "拨号", "phone", k) : ""}${tool("details", "线路详情", "ellipsis", k)}</div></section>`;
    })
    .join("")}</div>
<div class="columns"><section>${head("最近动态", '<a href="#sms">收件箱 ' + icon("arrow-right") + "</a>")}<div class="feed">${
    latest.history
      .slice(0, 8)
      .map((r) => {
        let sms = ["收到", "发出"].includes(r.kind);
        return `<button data-act="open" data-value="${r.id}" class="entry"><span class="bubble ${sms ? "" : "violet"}">${icon(sms ? "message-square" : r.kind === "呼出" ? "phone-outgoing" : "phone-incoming")}</span><span class="grow"><strong>${esc(contact(r)) || "未知号码"} ${lineTag(r)}</strong><small class="clip">${r.hidden ? "已屏蔽 · " : ""}${sms ? esc(r.body) : esc(r.kind + " · " + r.state)}</small></span><time>${time(r.moment)}</time></button>`;
      })
      .join("") || empty("还没有通信记录")
  }</div></section>
<div class="stack"><section>${head("语音连接", '<a href="#devices">设备 ' + icon("chevron-right") + "</a>")}
${line("radio-tower", "CN 模组 SIP", sip(latest.pbx_modem))}
${line("smartphone", "手机 SIP 直连", dot({ online: "可达", offline: "暂不可达" }[latest.phone] || "未知", latest.phone === "online"))}
${linphone ? line("phone-incoming", "Linphone 转接", dot("已开启", true)) : ""}
${line("headphones", "网页语音", dot(latest.voice ? "可用" : "未启用", latest.voice))}
<small>${webFallback ? "手机 SIP 暂不可达，有来电时可在网页接听。" : "直连状态只反映手机 SIP 分机能否响应，与 YakPhone 短信推送无关。"}</small></section>
<section>${head("通信统计")}${line("mail", "短信", count(["收到", "发出"]))}${line("phone", "通话", count(["呼入", "呼出"]))}${line(
    "shield-ban",
    "已屏蔽",
    latest.stats.reduce((n, r) => n + r.filtered, 0),
  )}</section></div></div>`;
}

function buildRecords() {
  let sms = route === "sms";
  set(
    "#page",
    `<div class="row wrap toolbar"><label class="search row">${icon("search")}<input id="search" type="search" placeholder="${sms ? "搜索号码或短信内容" : "搜索号码"}"></label><select aria-label="线路" id="line"><option value="">全部线路</option><option>CN</option><option>UK</option>${sms ? "<option>HK</option>" : ""}</select><label class="row"><input type="checkbox" id="filtered">仅已屏蔽</label><span class="grow"></span>${sms ? btn("compose", "写短信", "plus", "", "primary") + tool("clear", "清空当前卡短信", "trash-2") : ""}</div>
<div id="split" class="${sms ? "inbox" : "columns reverse"}">${sms ? "" : dialpad()}<section id="records"></section>${sms ? '<section id="thread"></section>' : ""}</div>`,
  );
  if (!sms) updateLineChoice($("#dialform"));
  $("#search").value = filter.q;
  $("#search").oninput = (e) => {
    filter.q = e.target.value.trim();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(search, 260);
  };
  $("#line").onchange = (e) => {
    filter.card = e.target.value;
    search();
  };
  $("#filtered").onchange = (e) => {
    filter.filtered = e.target.checked;
    search();
  };
}
function search() {
  clearTimeout(searchTimer);
  thread = null;
  threadOffset = offset = 0;
  items = [];
  render();
}
function dialpad() {
  return `<section class="pad">${head("拨号盘")}<form id="dialform"><select name="card" aria-label="拨号线路">${latest.cards
    .filter((c) => c.name !== "HK")
    .map(
      (c) =>
        `<option value="${c.name}" ${c.settings.calls ? "" : "disabled"}>${c.name} ${c.settings.calls ? "" : "· 通话已关闭"}</option>`,
    )
    .join(
      "",
    )}</select>${lineChoice()}<div class="row"><input name="number" type="tel" id="digits" required pattern="[+]?[0-9]{3,18}" placeholder="输入号码">${tool("erase", "退格", "delete")}</div><div class="keys">${"123456789+0"
    .split("")
    .map((k) => btn("digit", k, "", k))
    .join(
      "",
    )}${tool("eraseAll", "清空", "x")}</div>${latest.cards.some((c) => c.settings.calls) ? '<button class="primary">' + icon("phone") + "拨打电话</button>" : '<a href="#settings">前往设置开启通话 →</a>'}</form></section>`;
}
const pager = (p, more, prefix = "") =>
  !more && !p
    ? ""
    : `<div class="row pages">${p ? btn(prefix + "prev", "较新", "chevron-left") : ""}${more ? btn(prefix + "next", "更早", "chevron-right") : ""}</div>`;
// List and conversation have separate lifetimes. A click must never wait for the list.
function requestRecords(params, onData, onError) {
  const controller = new AbortController();
  const { signal } = controller;
  api("records?" + new URLSearchParams(params), undefined, "GET", signal)
    .then((data) => {
      if (!signal.aborted) onData(data);
    })
    .catch((error) => {
      if (!signal.aborted) {
        onError();
        toast(error.message);
      }
    });
  return controller;
}
function loadRecords() {
  listRequest?.abort();
  if (!items.length) set("#records", empty("正在加载…"));
  listRequest = requestRecords(
    { kind: route, offset, ...filter },
    renderRecords,
    () => {
      if (!items.length) set("#records", empty("加载失败，请刷新重试"));
    },
  );
}
function renderRecords(data) {
  items = data.items;
  if (route === "calls") {
    set(
      "#records",
      head("通话记录") +
        (items
          .map(
            (r) =>
              `<article><div class="row wrap">${icon(r.kind === "呼出" ? "phone-outgoing" : r.state.startsWith("未接") ? "phone-missed" : "phone-incoming")}<div class="grow"><strong>${esc(contact(r)) || "未知号码"}</strong> ${lineTag(r)}<small>${time(r.moment, true)} · ${esc(r.kind)} · ${r.hidden ? "已屏蔽 · " : ""}${esc(r.state)} ${r.duration ? duration(r.duration) : ""}</small></div><div class="row mini">${btn("redial", "回拨", "phone", r.id)}${latest.blocked.includes(r.peer) ? btn("unblock", "取消屏蔽", "shield-off", r.peer) : btn("block", "屏蔽", "ban", r.id)}${tool("delete", "删除通话记录", "trash-2", r.id)}</div></div>${r.audio ? `<div class="row player"><audio controls preload="none" src="/api/audio/${r.id}"></audio><a download="${r.card}-${r.id}.wav" href="/api/audio/${r.id}" aria-label="下载录音">${icon("download")}</a></div>` : ""}</article>`,
          )
          .join("") || empty("没有匹配的通话")) +
        pager(offset, data.more),
    );
    return;
  }
  set(
    "#records",
    (items
      .map(
        (r) =>
          `<button class="entry" data-act="thread" data-value="${r.id}"><span class="grow"><strong>${esc(contact(r)) || "未知号码"} ${lineTag(r)}</strong><small class="clip">${r.hidden ? "已屏蔽 · " : ""}${esc(r.body)}</small></span><time>${time(r.moment)}<small>${r.total} 条</small></time></button>`,
      )
      .join("") || empty("没有匹配的短信")) + pager(offset, data.more),
  );
  markThread();
}
const sameThread = (r) => r.card === thread.card && r.peer === thread.peer;
function markThread() {
  const active = thread && items.find(sameThread);
  const prev = $("#records .selected");
  const next = active && $(`#records .entry[data-value="${active.id}"]`);
  if (prev === next) return;
  prev?.classList.remove("selected");
  prev?.removeAttribute("aria-current");
  next?.classList.add("selected");
  next?.setAttribute("aria-current", "true");
}
function showThread() {
  chatRequest?.abort();
  markThread();
  $("#split").classList.toggle("chosen", !!thread);
  if (!thread) {
    messages = [];
    set("#thread", empty("选择会话查看短信"));
    return;
  }
  const { card: k, peer } = thread;
  const opened = !$("#chat") || $("#thread")._key !== k + peer;
  if (opened) {
    $("#thread")._key = k + peer;
    set(
      "#thread",
      `<div class="row">${tool("back", "返回会话列表", "arrow-left")}${lineTag(thread)}<strong class="grow">${esc(contact(thread))}</strong>${tool("removeThread", "删除会话", "trash-2")}</div><div id="chat"></div><form id="reply" class="row"><textarea name="text" required maxlength="500" rows="2" placeholder="用 ${esc(thread.line || k)} 回复"></textarea><button class="primary">${icon("send")}发送</button></form>`,
    );
  }
  if (opened && thread.secondary && !/^[0-9]{3,18}$/.test(peer)) {
    const info = document.createElement("small");
    info.textContent = "此服务号码加上和多号前缀后超过发送长度限制，仅可查看。";
    $("#reply").replaceWith(info);
  }
  const chat = $("#chat");
  if (opened) {
    // A filtered count only covers matches. Fetch the whole conversation in that case.
    if (thread.total === 1 && !filter.q && !filter.filtered) {
      renderMessages([thread], false);
      return;
    }
    const recent = latest.history.filter(
      (m) => ["收到", "发出"].includes(m.kind) && sameThread(m),
    );
    const known = recent.some((m) => m.id === thread.id);
    renderMessages(known ? recent : [thread], false);
  } else if (chat._offset !== threadOffset) {
    messages = [];
    set("#chat", empty("正在加载…"));
  }
  chat.setAttribute("aria-busy", "true");
  chatRequest = requestRecords(
    { kind: "sms", card: k, peer, offset: threadOffset },
    (data) => {
      chat.removeAttribute("aria-busy");
      renderMessages(data.items, data.more);
    },
    () => {
      chat.removeAttribute("aria-busy");
      if (!messages.length) set("#chat", empty("加载失败，请刷新重试"));
    },
  );
}
function renderMessages(rows, more) {
  messages = rows.slice().reverse();
  const chat = $("#chat"),
    previous = chat._html;
  chat._offset = threadOffset;
  set(
    "#chat",
    pager(threadOffset, more, "chat") +
      messages
        .map(
          (m) =>
            `<div class="msg ${m.kind === "发出" ? "sent" : ""}"><p>${esc(m.body)}</p><small>${time(m.moment, true)} · ${m.hidden ? "已屏蔽" : esc(m.state)} ${tool("copy", "复制", "copy", m.id)}${tool("delete", "删除短信", "trash-2", m.id)}</small></div>`,
        )
        .join(""),
  );
  if (previous !== chat._html) chat.scrollTop = chat.scrollHeight;
}
function tasks() {
  return `<section>${head("循环发送", btn("task", "新建任务", "plus", "", "primary"))}${latest.tasks.map((t) => `<article><div class="row wrap">${lineTag(t)}<div class="grow"><strong>${esc(t.name || contact(t))}</strong>${t.name ? " · " + esc(contact(t)) : ""}<small>每 ${t.days} 天 · ${t.enabled ? "下次 " + time(t.due, true) : "暂停中"}${t.last ? " · 上次 " + time(t.last, true) + " " + esc(t.result || "") : ""}</small></div><div class="row wrap mini">${btn("toggleTask", t.enabled ? "暂停" : "启动", t.enabled ? "pause" : "play", t.id)}${btn("run", "立即发送", "send", t.id)}${tool("task", "编辑", "pencil", t.id)}${tool("drop", "删除", "trash-2", t.id)}</div></div><p>${esc(t.body)}</p></article>`).join("") || empty("还没有定时短信")}</section>`;
}
function rules() {
  return (
    '<div class="duo">' +
    ["blocked", "words"]
      .map(
        (
          key,
          i,
        ) => `<section>${head(icon(i ? "mail" : "phone") + " " + (i ? "短信关键词" : "来电号码"), `<small>${latest[key].length} 条</small>`)}
<p>${i ? "短信正文包含任一关键词时不推送，仍可在收件箱查看。" : "命中后不推送，也不转接到手机。网页仍可接听，保留通话记录。"}</p>
<form id="${key}"><textarea name="list" rows="3" required placeholder="${i ? "每行一个关键词" : "每行一个号码，前缀加 *，如 400*"}"></textarea><div class="row split"><small>所有线路生效</small><button class="primary">${icon("plus")}添加</button></div></form><div class="chips">${latest[key].map((x) => btn(i ? "unword" : "unblock", x, "x", x, "chip", "移除 " + x)).join("")}</div></section>`,
      )
      .join("") +
    "</div>"
  );
}
const matrix = (title, rows, help = "") =>
  `<section class="matrix">${head(title)}<div class="grid"><span>线路</span>${latest.cards.map((c) => tag(c.name)).join("")}${rows.map(([label, fn]) => `<strong>${label}</strong>${latest.cards.map((c) => fn(c, c.name)).join("")}`).join("")}</div>${help ? `<div class="link-help">${help}</div>` : ""}</section>`;
const toggle = (key, label) => [
  label,
  (c, k) =>
    (["calls", "record", "auto"].includes(key) && k === "HK") ||
    (["phone_alert", "modem_alert", "linphone"].includes(key) && k !== "CN")
      ? "<span>—</span>"
      : `<input type="checkbox" class="switch" aria-label="${k} ${label}" data-key="${key}" data-card="${k}" ${c.settings[key] ? "checked" : ""} ${(["record", "auto"].includes(key) && !c.settings.calls) ||
          (key === "linphone" && (!c.settings.calls || !(latest.demo || latest.voice))) ||
          (["phone_alert", "modem_alert"].includes(key) && !(c.settings.calls && c.settings.notify))
            ? "disabled" : ""}>`,
];
function connection(c) {
  return c.management.active === "4g" ? "4G 管理" :
    c.management.active === "usb" ? "USB 管理" : "管理离线";
}

function managementPanel() {
  const modes = { usb: "USB", "4g": "4G", auto: "自动" };
  return matrix("连接管理", [
    ["管理方式", ({management:m}, k) =>
      `<select class="link-mode" aria-label="${k} 管理方式" data-mode="${k}" ${m.switchable ? "" : "disabled"}>
      ${Object.entries(modes).map(([v,label]) => `<option value="${v}" ${m.mode===v?"selected":""} ${v==="usb" && !m.usb_ready?"disabled":""}>${label}</option>`).join("")}</select>`],
    ["当前通道", ({management:m}) =>
      `<span class="link-state ${m.active?"connected":""}">${m.active ? modes[m.active] : "离线"}</span>`],
    ["设备状态", ({management:m, online}) => {
      if (!m.capable) return online ? "<span>待升级</span>" : "<span>未连接</span>";
      if (m.mode !== m.reported) return "<span>同步中</span>";
      return `<span>${m.usb_ready ? "USB 已接" : m.active ? "已生效" : "待连接"}</span>`;
    }],
    ["SIP 桥接", (c,k) => {
      if (k==="HK") return "<span>不支持</span>";
      if (!c.management.sip_configured) return "<span>未配分机</span>";
      return toggle("calls","SIP 桥接")[1](c,k);
    }],
    ["SIP 网络", ({management:m}, k) => {
      if (!m.sip_configured) return "<span>—</span>";
      if (!m.sip_capable) return "<span>未支持切换</span>";
      return `<select class="link-mode" aria-label="${k} SIP 网络" data-sip-path="${k}" ${m.sip_switchable ? "" : "disabled"}>
        ${Object.entries(modes).map(([v,label]) => `<option value="${v}" ${m.sip_mode===v?"selected":""} ${v==="usb" && !m.sip_usb_ready?"disabled":""}>${label}</option>`).join("")}</select>`;
    }],
    ["SIP 状态", ({management:m,online,settings,info}) => {
      if (!m.sip_configured) return "<span>—</span>";
      if (!online) return "<span>未知</span>";
      if (m.sip_capable && m.sip_mode!==m.sip_reported) return "<span>同步中</span>";
      if (!info.sip_registered) return settings.calls ? "<span>未注册</span>" : "<span>已关闭</span>";
      return `<span class="link-state connected">${m.sip_actual ? modes[m.sip_actual]+" · " : ""}已注册</span>`;
    }],
  ]).replace("</section>", `<div class="link-help">
    <p>管理方式用于短信和设备控制，SIP 网络用于通话。两项可分别设置。</p>
    <p>SIP 选 USB 时，断线会暂停远程通话。选自动时优先 USB，失联后可使用 4G 流量。切换网络会短暂重新注册。</p>
    <p>管理切换需要 1.3.0 及以上脚本。USB 语音还需要配套脚本和服务器 USB 网卡。</p></div></section>`);
}

function settings() {
  const local = latest.cards.some(c => c.name !== "HK" && !c.management.sip_configured);
  const callPanel = matrix("通话", [
    ...(local ? [["本地通话", (c,k) => c.management.sip_configured ? "<span>随 SIP</span>" : toggle("calls","本地通话")[1](c,k)]] : []),
    toggle("linphone", "Linphone"),
    toggle("record", "通话录音"),
    toggle("auto", "自动接听"),
    ["接听等待", (c, k) => (k === "HK" ? "<span>—</span>" : btn("advanced", c.settings.rings + " 声", "", k))],
  ], "Linphone 同时控制 CN 来电转接和专用分机外呼。关闭时保留配置，手机 SIP 直连和网页通话不受影响。");
  return `<div class="stack">${managementPanel()}${callPanel}${matrix(
    "线路偏好",
    [
      ["显示号码", (c, k) => btn("advanced", "修改", "", k)],
      [
        "空闲自动飞行",
        (c, k) =>
          c.cellular ? "<span>4G 常在线</span>" : btn(
            "advanced",
            c.settings.idle ? c.settings.idle + " h" : "关闭",
            "",
            k,
          ),
      ],
    ],
  )}<a href="#notify">通知渠道与离线提醒 ${icon("arrow-right")}</a></div>`;
}
function yakLines(selected, setup = false) {
  return `<div class="yak-lines">${
    latest.cards.map(({name: k, settings}) => {
      const checked = selected.includes(k);
      const hint = !settings.notify ? "总开关已关" :
        settings.private || settings.formats?.sms?.mode === "private" ? "隐藏正文" : "";
      return `<label class="yak-line ${k}">
          ${tag(k)}
          <input type="checkbox" ${setup ? `name="yak-${k}"` : `class="switch" data-yak="${k}"`}
            aria-label="${setup ? `接收 ${k} 短信` : `${k} YakPhone 短信`}" ${checked ? "checked" : ""}>
          ${hint ? `<small>${hint}</small>` : ""}
        </label>`;
    }).join("")
  }</div>`;
}
function yakPanel() {
  const y = latest.yakphone;
  if (!y) return "";
  const msg = y.error || (latest.demo ? "演示模式不绑定真实设备" : y.bound ?
    y.last || "已绑定 iPhone · 加密推送" :
    "一次绑定，三张卡可独立开关。");
  return `<section class="matrix yak-panel">
    <div class="row">
      <span class="yak-phone">${icon("smartphone")}</span>
      <div class="grow"><h2>YakPhone 短信</h2><small>${esc(msg)}</small></div>
      ${latest.demo ? "" : y.bound ? btn("yakManage", "管理绑定", "settings-2") : btn("yakBind", "绑定 iPhone", "link", "", "primary")}
    </div>
    ${y.bound ? yakLines(y.cards) : ""}
  </section>`;
}
function bindYakPhone(manual = false) {
  const y = latest.yakphone;
  const selected = y.bound ? y.cards : latest.cards.filter(c => c.settings.notify).map(c => c.name);
  const attr = 'required autocomplete="off" spellcheck="false" autocapitalize="off"';
  const input = manual
    ? field("消息令牌 · alert_token", "alertToken", "", "password", attr + ' maxlength="512"') +
      field("设备密钥 · push_secret", "pushSecret", "", "password", attr + ' maxlength="128"')
    : field("粘贴导出的配置", "export", "", "password", attr + ' maxlength="12000" placeholder="粘贴完整 JSON"');
  modal(y.bound ? "更换 YakPhone 绑定" : "绑定 YakPhone",
    `<div class="yak-guide">在 YakPhone 打开「设置 → 消息推送 → 自建推送」，启用后导出配置。请使用同一台 iPhone 的消息令牌和设备密钥。</div>
     ${input}
     <div class="row split yak-method">
       ${manual ? "" : '<label class="yak-file">' + icon("download") + '从文件导入<input id="yakFile" type="file" accept=".json,.txt,application/json,text/plain"></label>'}
       ${btn("yakMethod", manual ? "粘贴完整配置" : "分项填写", "", manual ? "paste" : "manual", "flat")}
     </div>
     <div>接收线路${yakLines(selected, true)}</div>
     <small>${icon("shield-check")} 仅推送未屏蔽的新短信。配置加密保存，绑定时不发送测试通知。</small>`,
    (d) => {
      const cards = latest.cards.map(c => c.name).filter(k => d["yak-"+k]);
      const credentials = manual ?
        { alert_token: d.alertToken.trim(), push_secret: d.pushSecret.trim() } : d.export.trim();
      return api("yakphone", { cards, export: credentials }, "PUT");
    }, "保存绑定");
}
function manageYakPhone() {
  const first = latest.cards.find(c=>latest.yakphone.cards.includes(c.name) && c.settings.notify);
  modal("管理 YakPhone 绑定",
    `<small>${icon("shield-check")} 已加密保存。更换设备会同时替换三张卡的接收手机。</small>
      ${first ? btn("yakTest","发送测试通知","send",first.name) : ""}
      ${btn("yakBind","重新导入配置","refresh-cw")}
      ${btn("yakRemove","解除绑定","unplug","","danger")}`);
}

function notify() {
  const preferences = matrix("通知偏好", [
    toggle("notify", "允许推送"),
    toggle("private", "隐藏正文"),
    toggle("phone_alert", "手机 SIP 离线提醒"),
    toggle("modem_alert", "模组 SIP 离线提醒"),
    ["消息格式", (c, k) => btn("format", "编辑", "", k)],
  ], "手机提醒只监测 SIP 直连分机，应用在后台暂停响应也可能触发。模组提醒单独监测 CN 语音线路。两项均在连续 2 分钟不可达后通知。");
  return `<div class="stack">${yakPanel()}${preferences}${matrix(
    "推送渠道",
    Object.entries(names).map(([key, label]) => [
      label,
      (c, k) =>
        btn(
          "channel",
          c.channels[key] === undefined
            ? "配置"
            : c.channels[key]
              ? "已启用"
              : "已停用",
          "",
          k + ":" + key,
          c.channels[key] ? "tint" : "",
        ),
    ]),
  )}<small>最近推送 · ${esc(latest.delivery)}</small></div>`;
}
function simTraffic(bytes) {
  if (bytes < 1000) return bytes + " B";
  return bytes < 1000000 ? (bytes / 1000).toFixed(1) + " KB" : (bytes / 1000000).toFixed(2) + " MB";
}
function devices() {
  return `<div class="tiles">${latest.cards
    .map((c) => {
      const k = c.name,
        i = c.info;
      return `<section>${head(tag(k), dot(status(c), status(c) === "已驻网"))}<h3>${esc(c.settings.alias || i.number) || "未读取号码"}</h3>${Object.entries(
        {
          连接方式: c.port,
          固件: i.version,
          漫游: i.roaming == null ? null : i.roaming ? "是" : "否",
          "模组 SIP":
            i.sip_registered == null
              ? null
              : i.sip_registered
                ? ({usb:"USB · 已注册", "4g":"4G · 已注册"}[c.management.sip_actual] || "已注册")
                : "未注册",
          ...(Number.isFinite(i.mobile_up) && Number.isFinite(i.mobile_down)
            ? {"开机流量（含 USB）": simTraffic(i.mobile_up + i.mobile_down)} : {}),
          RSRP: i.signal,
          RSRQ: i.rsrq,
          RSSI: i.rssi,
          CSQ: i.csq,
          "运行时间 (s)": i.uptime,
          "内存 (KB)": i.mem,
        },
      )
        .map(
          ([t, v]) =>
            `<div class="row split metric">${t}<strong>${esc(v ?? "—")}</strong></div>`,
        )
        .join(
          "",
        )}<div class="row wrap">${btn("details", "详情", "info", k)}${c.cellular?"":btn(c.asleep ? "resume" : "fly", c.asleep ? "恢复网络" : "飞行模式", "plane", k)}${btn("reset", "重置网络", "rotate-cw", k)}${btn("reboot", "重启", "power", k)}</div></section>`;
    })
    .join("")}</div>`;
}

const field = (title, name, value = "", type = "text", attrs = "") =>
  `<label>${title}<input name="${name}" type="${type}" value="${esc(value)}" ${attrs}></label>`;
const area = (title, key, text = "") =>
  `<label>${title}<textarea name="${key}" rows="4" maxlength="500" required>${esc(text)}</textarea></label>`;
function lineChoice(fixedCard = "") {
  const labels = latest.cn_lines;
  if (!labels) return "";
  const choice = (prefix, title) =>
    `<button type="button" data-prefix="${esc(prefix)}">${esc(title)}</button>`;
  return `<div class="line-choice" data-fixed="${esc(fixedCard)}" role="group" aria-label="主副号" hidden>
    ${choice("", labels.main.replace(/^CN/, "主号"))}
    ${choice(labels.prefix, labels.sub === "CN · 副号" ? "和多号" : labels.sub.replace(/^CN/, "副号"))}
  </div>`;
}
function updateLineChoice(form) {
  const group = form?.querySelector(".line-choice");
  if (!group) return;
  const {card, number} = form.elements;
  group.hidden = (card?.value || group.dataset.fixed) !== "CN";
  const prefix = latest.cn_lines.prefix;
  const active = number.value.startsWith(prefix) ? prefix : "";
  for (const b of group.querySelectorAll("[data-prefix]"))
    b.setAttribute("aria-pressed", String(b.dataset.prefix === active));
}
function switchLine(button) {
  const form = button.form, number = form.elements.number;
  const prefix = latest.cn_lines.prefix;
  if (button.dataset.prefix && !number.value.startsWith(prefix)) {
    if (number.value.startsWith("+")) return toast("请先输入不带国家区号的国内号码");
    number.value = prefix + number.value;
  } else if (!button.dataset.prefix && number.value.startsWith(prefix)) {
    number.value = number.value.slice(prefix.length);
  }
  updateLineChoice(form);
  number.focus();
}
const numberField = (v, fixedCard) =>
  lineChoice(fixedCard) +
  field(
    "对方号码",
    "number",
    v,
    "tel",
    'required pattern="[+]?[0-9]{3,18}"',
  );
const selectCard = (k, voice = false) =>
  `<label>使用线路<select name="card">${latest.cards
    .filter((c) => !voice || c.settings.calls)
    .map((c) => `<option ${c.name === k ? "selected" : ""}>${c.name}</option>`)
    .join("")}</select></label>`;
function modal(title, fields, callback, label = "保存") {
  $("#popup").innerHTML =
    head(title, tool("close", "关闭", "x")) +
    fields +
    '<p id="error" hidden></p>' +
    (callback ? `<button class="primary">${label}</button>` : "");
  updateLineChoice($("#popup"));
  submitModal = callback;
  if (!dialog.open) dialog.showModal();
}
function compose(k, a, number = "") {
  let voice = ["dial", "ring"].includes(a),
    title = {
      sms: "发送短信",
      dial: "拨打电话",
      incoming: "模拟收信",
      ring: "模拟来电",
    }[a];
  if (voice && !latest.cards.some((c) => c.settings.calls))
    throw Error("请先在设置中开启通话");
  modal(
    title,
    selectCard(k, voice) +
      numberField(number) +
      (voice ? "" : area("短信内容", "text")),
    ({ card, ...data }) => callAction(card, { action: a, ...data }),
    title,
  );
}
const save = (k, patch) =>
  api("settings/" + k, { ...card(k).settings, ...patch }, "PUT");
function format(k) {
  let list = { sms: "短信", call: "来电", flymode: "飞行模式" };
  modal(
    k + " · 消息格式",
    "<small>可用变量 {{line}}、{{name}}、{{from}}、{{content}}、{{timestamp}}。隐藏正文时停用自定义模板。</small>" +
      Object.entries(list)
        .map(([key, label]) => {
          let f = card(k).settings.formats?.[key] || {};
          return `<label>${label}<select name="${key}">${Object.entries({
            default: "默认",
            compact: "精简",
            private: "隐藏正文",
            custom: "自定义",
          })
            .map(
              ([v, t]) =>
                `<option value="${v}" ${v === f.mode ? "selected" : ""}>${t}</option>`,
            )
            .join(
              "",
            )}</select></label><div class="custom">${field("标题", key + "title", f.title)}<label>正文<textarea maxlength="2000" name="${key}body">${esc(f.body)}</textarea></label></div>`;
        })
        .join(""),
    (d) =>
      save(k, {
        formats: Object.fromEntries(
          Object.keys(list).map((x) => [
            x,
            { mode: d[x], title: d[x + "title"], body: d[x + "body"] },
          ]),
        ),
      }),
  );
}
function channel(value) {
  const [k, key] = value.split(":"),
    on = card(k).channels[key],
    email = key === "email",
    tg = key === "telegram",
    path = "channels/" + k + "/" + key;
  modal(
    k + " · " + names[key],
    (on !== undefined
      ? `<div class="row">${btn("enable", on ? "停用" : "启用", "power", value)}${on ? btn("test", "测试通知", "send", value) : ""}</div><small>填写下面的内容会替换原配置。</small>`
      : "") +
      (tg
        ? ""
        : field(
            email
              ? "SMTP 主机 · SSL 465"
              : key === "bark"
                ? "Bark 服务地址（支持自定义域名）"
                : "Webhook 地址",
            "url",
            "",
            email ? "text" : "url",
            "required",
          )) +
      (email ? field("发件邮箱", "user", "", "email", "required") : "") +
      (tg || email || key === "bark"
        ? field(
            email ? "授权码" : tg ? "Bot Token" : "设备 Key",
            "key",
            "",
            "password",
            'required autocomplete="new-password"',
          )
        : "") +
      (tg || email
        ? field(
            tg ? "Chat ID" : "收件邮箱",
            "target",
            "",
            tg ? "text" : "email",
            "required",
          )
        : ""),
    (d) => api(path, d, "PUT"),
    latest.demo ? "演示提交（不保存）" : "保存并启用",
  );
}
function task(t) {
  modal(
    t ? "编辑任务" : "新建定时短信",
    (t ? tag(t.card) : selectCard("CN")) +
      field("任务名", "name", t?.name) +
      numberField(t?.number, t?.card) +
      area("短信内容", "body", t?.body) +
      field(
        "发送间隔（天）",
        "days",
        t?.days || 30,
        "number",
        'min="1" max="365" required',
      ) +
      "<small>首次发送在一个周期后，修改间隔后重新计时。</small>",
    ({ card, ...d }) =>
      api(
        t ? "tasks/" + t.card + "/" + t.id : "tasks/" + card,
        { ...d, enabled: t ? !!t.enabled : true },
        t ? "PUT" : "POST",
      ),
    "保存定时短信",
  );
}
function details(k) {
  const c = card(k),
    i = c.info;
  modal(
    k + " · 线路详情",
    `<p>${esc(i.number) || "未读取号码"} · ${status(c)}</p><small>ICCID</small>${esc(i.iccid) || "—"}<small>IMSI</small>${esc(i.imsi) || "—"}<small>连接方式</small>${esc(c.port)}<div class="row wrap">${btn("advanced", "线路偏好", "settings", k)}${latest.demo ? btn("incoming", "模拟收信", "mail", k) + (c.settings.calls ? btn("ring", "模拟来电", "phone", k) : "") : ""}</div>`,
  );
}
const rulesSave = (key, values) =>
  api(key === "words" ? "filter" : "blocked", values, "PUT");
async function click(a, v) {
  const k = v,
    t = latest.tasks.find((x) => x.id === v),
    r = items.find((x) => x.id == v);
  switch (a) {
    case "menu":
      document.body.classList.toggle("open");
      return;
    case "reload":
      await refresh(true);
      return toast("已请求刷新");
    case "logout":
      await api("logout", {});
      location.reload();
      return;
    case "close":
      return dialog.close();
    case "details":
      return details(k);
    case "compose":
      return compose(k || filter.card, "sms");
    case "incoming":
    case "ring":
    case "dial":
      return compose(k, a);
    case "answer":
    case "hangup":
      await callAction(k, { action: a, token: card(k).call.id });
      break;
    case "open": {
      const h = latest.history.find((x) => x.id == v);
      jump = h;
      location.hash = ["发出", "收到"].includes(h.kind) ? "sms" : "calls";
      return;
    }
    case "thread":
      thread = r;
      threadOffset = 0;
      return showThread();
    case "back":
      thread = null;
      threadOffset = 0;
      return showThread();
    case "copy":
      await navigator.clipboard.writeText(messages.find((x) => x.id == v).body);
      return toast("已复制");
    case "next":
    case "prev":
      offset += a === "next" ? 80 : -80;
      thread = null;
      items = [];
      scrollTo(0, 0);
      return render();
    case "chatnext":
    case "chatprev":
      threadOffset += a === "chatnext" ? 80 : -80;
      return showThread();
    case "digit":
    case "erase":
    case "eraseAll": {
      const input = $("#digits");
      input.value =
        a === "eraseAll"
          ? ""
          : a === "erase"
            ? input.value.slice(0, -1)
            : input.value + v;
      updateLineChoice(input.form);
      return;
    }
    case "redial":
      return compose(r.card, "dial", r.peer);
    case "block":
      if (!confirm("屏蔽 " + contact(r) + (r.secondary ? " 打给副号的来电？" : " 的来电？") + "仅保留网页接听和记录。"))
        return;
      await rulesSave("blocked", [...latest.blocked, r.peer]);
      break;
    case "unword":
    case "unblock": {
      let key = a === "unword" ? "words" : "blocked";
      await rulesSave(
        key,
        latest[key].filter((x) => x !== v),
      );
      break;
    }
    case "delete":
      if (!confirm("确定永久删除此条记录和关联录音？")) return;
      await api("records/" + v, undefined, "DELETE");
      break;
    case "clear":
    case "removeThread": {
      if (a === "clear" && !filter.card) throw Error("请先选择要清空的线路");
      const all = a === "clear",
        name = all ? filter.card : thread.card;
      if (
        !confirm(
          "永久删除 " +
            name +
            " " +
            (all
              ? "全部短信（包括未显示的短信）"
              : (thread.line || thread.card) + " 与 " + contact(thread) + " 的全部短信") +
            "？",
        )
      )
        return;
      await api(
        "messages/" +
          name +
          (all ? "" : "?peer=" + encodeURIComponent(thread.peer)),
        undefined,
        "DELETE",
      );
      thread = null;
      offset = 0;
      break;
    }
    case "format":
      return format(k);
    case "yakBind":
      return bindYakPhone();
    case "yakMethod":
      return bindYakPhone(v === "manual");
    case "yakManage":
      return manageYakPhone();
    case "yakTest":
      if (!confirm("向绑定的 iPhone 发送一条 " + k + " 测试通知？不包含真实短信。")) return;
      await api("yakphone/test/" + k, {});
      dialog.close();
      await refresh(true);
      return toast("Apple 已接受，请在 YakPhone 查看");
    case "yakRemove":
      if (!confirm("解除手机绑定并停用所有线路的 YakPhone 推送？Bark 不受影响。")) return;
      await api("yakphone", undefined, "DELETE");
      dialog.close();
      break;
    case "channel":
      return channel(v);
    case "enable":
    case "test": {
      let [name, key] = v.split(":"),
        path = "channels/" + name + "/" + key;
      if (a === "enable")
        await api(path, { enabled: !card(name).channels[key] }, "PUT");
      else {
        if (!confirm("向 " + name + " 的 " + names[key] + " 发送测试通知？"))
          return;
        await api(path + "/test", {});
      }
      dialog.close();
      break;
    }
    case "advanced": {
      let cfg = card(k).settings;
      return modal(
        k + " · 线路偏好",
        field(
          "显示号码（留空自动读取）",
          "alias",
          cfg.alias,
          "text",
          'maxlength="32"',
        ) +
          (card(k).cellular ? "<small>4G 管理需要持续联网，已停用自动飞行。</small>" : field(
            "空闲几小时后进入飞行模式（0 关闭）",
            "idle",
            cfg.idle,
            "number",
            'required min="0" max="720"',
          )) +
          (k === "HK"
            ? ""
            : field(
                "自动接听等待响铃次数（每声约 5 秒）",
                "rings",
                cfg.rings,
                "number",
                'required min="1" max="10"',
              )),
        (d) => save(k, d),
      );
    }
    case "task":
      return task(t);
    case "toggleTask":
      await api(
        "tasks/" + t.card + "/" + v,
        { ...t, enabled: !t.enabled },
        "PUT",
      );
      break;
    case "run":
    case "drop":
      if (
        !confirm(
          a === "run"
            ? "立即使用 " + (t.line || t.card) + " 向 " + contact(t) + " 发送此短信？"
            : "确定删除任务？",
        )
      )
        return;
      await api(
        "tasks/" + t.card + "/" + v + (a === "run" ? "/run" : ""),
        a === "run" ? {} : undefined,
        a === "run" ? "POST" : "DELETE",
      );
      break;
    case "fly":
    case "resume":
    case "reset":
    case "reboot":
      if (
        !confirm(
          k +
            " · 确认" +
            {
              fly: "开启飞行模式",
              resume: "恢复网络",
              reset: "重置网络",
              reboot: "重启模组",
            }[a] +
            "？",
        )
      )
        return;
      await api("do/" + k, { action: a });
      break;
    default:
      return;
  }
  await refresh(true);
  toast("操作已提交");
}
async function submit(f) {
  const d = Object.fromEntries(new FormData(f));
  if (f.id === "popup") {
    if (!submitModal) return;
    await submitModal(d);
    f.reset();
    dialog.close();
  }
  if (f.id === "dialform") {
    if (!d.card) throw Error("请启用通话");
    await callAction(d.card, { action: "dial", number: d.number });
  }
  if (f.id === "reply") {
    await api("do/" + thread.card, {
      action: "sms",
      number: thread.peer,
      text: d.text,
    });
    f.reset();
    threadOffset = 0;
  }
  if (["words", "blocked"].includes(f.id)) {
    await rulesSave(f.id, [...latest[f.id], ...d.list.split(/\r?\n/)]);
    f.reset();
  }
  await refresh(true);
  toast("已提交");
}
async function run(fn) {
  if (busy) return;
  busy = true;
  try {
    await fn();
  } catch (e) {
    toast(e.message);
    await refresh(true);
  } finally {
    busy = false;
  }
}
document.addEventListener("click", (e) => {
  const line = e.target.closest("button[data-prefix]");
  if (line) return switchLine(line);
  const b = e.target.closest("[data-act]");
  if (!e.target.closest("aside,#menu") || e.target.closest("nav a"))
    document.body.classList.remove("open");
  if (b) run(() => click(b.dataset.act, b.dataset.value));
});
document.addEventListener("input", (e) => {
  if (e.target.name === "number") updateLineChoice(e.target.form);
});
document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.name === "card") updateLineChoice(el.form);
  if (el.id === "yakFile") {
    const file = el.files[0];
    if (!file) return;
    const input = $('#popup input[name="export"]');
    if (file.size > 12000) return toast("文件过大，请选择自建推送配置");
    file.text().then(text => {
      if (input.isConnected) input.value = text.trim();
    }).catch(() => toast("文件读取失败，请粘贴配置"));
    return;
  }
  if (el.dataset.yak) {
    const k = el.dataset.yak, checked = el.checked;
    if (busy) { el.checked = !checked; return; }
    run(async () => {
      const cards = latest.cards.map(c=>c.name).filter(
        name => name === k ? checked : latest.yakphone.cards.includes(name)
      );
      try {
        await api("yakphone", { cards }, "PUT");
      } catch (error) {
        el.checked = !checked;
        throw error;
      }
      await refresh(true);
      toast(k + (checked ? " 已选择 YakPhone" : " 已停用 YakPhone"));
    });
    return;
  }
  if (el.dataset.sipPath) {
    const k = el.dataset.sipPath, mode = el.value;
    el.value = card(k).management.sip_mode;
    if (mode === el.value) return;
    if (mode !== "usb" && !confirm(k + " 的 SIP 注册和通话将允许使用移动数据，确认切换？")) return;
    run(async () => {
      await api("sip-path/" + k, { mode }, "PUT");
      await refresh(true);
      toast(k + " SIP 网络已保存，请查看注册状态");
    });
    return;
  }
  if (el.dataset.mode) {
    const k = el.dataset.mode, mode = el.value;
    el.value = card(k).management.mode;
    if (mode === el.value) return;
    const roaming = k !== "CN" && mode !== "usb";
    if (roaming && !confirm(k + " 将允许使用移动数据，包括自动切换后的后台连接，可能产生漫游费用。确认启用？")) return;
    run(async () => {
      await api("management/" + k, { mode, confirm_roaming: roaming }, "PUT");
      await refresh(true);
      toast(k + " 管理方式已保存，请查看当前通道");
    });
    return;
  }
  if (el.dataset.key) {
    const checked = el.checked;
    el.checked = !checked;
    if (el.dataset.key === "calls" && card(el.dataset.card).management.sip_configured &&
      !confirm(el.dataset.card + (checked ? (card(el.dataset.card).management.sip_mode==="usb" ? " 将启用 USB 通话。" : " 将启用 SIP，可能产生移动数据费用。") : " 将停用 SIP 和远程通话。") + "模组将短暂重启，确认继续？")) return;
    run(async () => {
      await save(el.dataset.card, { [el.dataset.key]: checked });
      await refresh(true);
      toast("设置已保存");
    });
  }
});
dialog.addEventListener("close", () => {
  if (dialog.open) return;
  $("#popup").replaceChildren();
  submitModal = undefined;
});
document.addEventListener("submit", (e) => {
  e.preventDefault();
  run(() => submit(e.target));
});
$("#menu").innerHTML = icon("menu");
$("#refresh").innerHTML = icon("refresh-cw");
addEventListener("hashchange", navigate);
refresh();
setInterval(() => refresh(), 2500);
