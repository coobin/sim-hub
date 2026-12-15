// Run from this directory with Chrome and playwright-core. All requests stay local.
import { chromium } from "playwright-core";
import assert from "node:assert/strict";

const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(4000);
  const errors = [];
  const cards = ["CN", "UK", "HK"].map((name) => ({
    name, online: true, info: { registered: true, sip_registered: name === "CN" },
    channels: { bark: true },
    management: { mode: "usb", active: "usb", reported: "usb", capable: true,
      usb_ready: true, sip_configured: name === "CN", sip_mode: "usb", sip_capable: true,
      sip_actual: "usb", sip_reported: "usb" },
    settings: { calls: name === "CN", notify: true, modem_alert: name === "CN",
      linphone: false, phone_alert: false, rings: 3 },
  }));
  const state = {
    cards, tasks: [], revision: [0,0], history: [], stats: [], voice: true,
    phone: "offline", pbx_modem: "online", yakphone: { bound: false, cards: [] },
    words: [], blocked: [],
  };
  page.on("pageerror", err => errors.push(err.message));
  await page.route("**/*", async route => {
    const req = route.request(), url = new URL(req.url());
    if (url.hostname !== "localhost") return route.abort();
    if (url.pathname === "/api/state") return route.fulfill({json:state});
    if (url.pathname === "/api/settings/CN" && req.method() === "PUT") {
      cards[0].settings = req.postDataJSON();
      return route.fulfill({json:{ok:true}});
    }
    const path = url.pathname === "/" ? "static/index.html" : url.pathname.slice(1);
    if (!/^static\/[\w.-]+$/.test(path)) {
      errors.push(path);
      return route.abort();
    }
    await route.fulfill({ path });
  });
  const view = async (name, text) => {
    await page.goto("http://localhost/#" + name);
    await page.getByText(text, {exact:true}).first().waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (process.env.SHOTS) await page.screenshot({path: process.env.SHOTS + "/" + name + ".png", fullPage:true});
  };
  const switchCN = async (key, on) => {
    await page.locator('[data-key="'+key+'"]').click();
    await page.waitForFunction(([key,on]) =>
      document.querySelector('[data-key="'+key+'"]').checked === on, [key,on]);
    assert.equal(cards[0].settings[key],on);
  };
  await view("home","手机 SIP 直连");
  assert.equal(await page.getByText("暂不可达", {exact:true}).count(),1);
  assert.equal(await page.getByText(/有来电时可在网页接听/).count(),1);
  assert.equal(await page.getByText("Linphone 转接").count(), 0);
  await view("settings","Linphone");
  assert.equal(await page.locator('[data-key="linphone"]').count(), 1);
  await switchCN("linphone",true);
  await view("home","Linphone 转接");
  assert.equal(await page.getByText(/有来电时可在网页接听/).count(),0);
  await view("notify","手机 SIP 离线提醒");
  assert.equal(await page.getByLabel("CN 模组 SIP 离线提醒").isChecked(),true);
  await switchCN("phone_alert",true);
  assert.equal(cards[0].settings.linphone,true);
  await switchCN("phone_alert",false);
  await page.setViewportSize({width: 1360, height: 900});
  await view("settings","Linphone");
  await switchCN("linphone",false);
  assert.equal(cards[0].settings.modem_alert,true);
  assert.equal(cards[0].settings.calls,true);
  await view("rules","来电号码");
  assert.equal(await page.getByText(/Linphone/).count(),0);
  assert.deepEqual(errors,[]);
  console.log("CN Linphone switch, handset alert, modem and web independence OK");
} finally {
  await browser.close();
}
