let voiceSession;
async function callBrowser(params) {
  if (voiceSession) throw Error("已经有网页通话");
  if (!window.isSecureContext || !navigator.mediaDevices)
    throw Error("请使用 HTTPS 并允许麦克风");
  const ctx = new AudioContext();
  const session = { ctx };
  voiceSession = session;
  const close = () => {
    if (voiceSession !== session) return;
    voiceSession = null;
    session.mic?.getTracks().forEach((t) => t.stop());
    session.ws?.close();
    ctx.close();
    document.querySelector("#sound").hidden = true;
  };
  session.stop = close;
  try {
    await ctx.resume();
    session.mic = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true },
      video: false,
    });
    await ctx.audioWorklet.addModule("/static/pcm.js");
    const node = new AudioWorkletNode(ctx, "voice-pcm");
    ctx.createMediaStreamSource(session.mic).connect(node);
    node.connect(ctx.destination);
    const ws = (session.ws = new WebSocket(
      "wss://" + location.host + "/api/voice",
    ));
    ws.binaryType = "arraybuffer";
    const indicator = document.querySelector("#sound");
    indicator.hidden = false;
    indicator.textContent = "正在连接语音 · 点击结束";
    indicator.onclick = close;
    const timeout = setTimeout(() => {
      if (!session.ref) close();
    }, 12000);
    ws.onopen = () => ws.send(JSON.stringify(params));
    ws.onmessage = (event) => {
      if (typeof event.data === "string") {
        const reply = JSON.parse(event.data);
        if (reply.ref) {
          session.ref = reply.ref;
          clearTimeout(timeout);
          refresh();
        }
        if (reply.ready) {
          session.ready = true;
          indicator.textContent = "麦克风已开启 · 点击结束";
        }
      } else node.port.postMessage(event.data, [event.data]);
    };
    node.port.onmessage = (event) => {
      if (session.ready && ws.readyState === 1 && ws.bufferedAmount < 3200)
        ws.send(event.data);
    };
    ws.onclose = () => {
      if (voiceSession === session && !session.ready)
        toast("通话未接通或语音连接失败");
      close();
      refresh();
    };
  } catch (err) {
    close();
    throw err;
  }
}
function callAction(name, params) {
  if (name === "CN" && latest.voice) {
    if (params.action === "dial") {
      const line = latest.cards.find(c=>c.name===name);
      if (params.number.startsWith("125831") && /^1[.]1[.][0-4]$/.test(line.info.version))
        throw Error("和多号外呼需要更新 CN 模组脚本至 1.1.5");
      if (!/^(?:125831)?(?:1[3-9][0-9]{9}|0[1-9][0-9]{8,10}|400[0-9]{7}|[19][0-9]{4})$/.test(params.number))
        throw Error("请输入国内电话或服务号码，可加 125831 前缀");
    }
    if (["dial", "answer"].includes(params.action)) return callBrowser(params);
    if (params.action === "hangup" && voiceSession?.ref === params.token)
      return voiceSession.stop();
  }
  return api("do/" + name, params);
}
addEventListener("pagehide", () => voiceSession?.stop());
