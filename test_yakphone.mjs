// All UI requests are intercepted, including test pushes. No real device or secrets.
import assert from "node:assert/strict";
import { chromium } from "playwright-core";

const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(3500);
  const errors = [],
    changes = [];
  const state = {
    cards: ["CN", "UK", "HK"].map((name) => ({
      name,
      settings: { notify: true },
      channels: { bark: true },
      info: {},
    })),
    tasks: [],
    revision: [0, 0],
    history: [],
    yakphone: { bound: false, cards: [] },
  };
  const shot = async (name) => {
    if (process.env.SHOTS)
      await page.screenshot({ path: process.env.SHOTS + "/" + name + ".png" });
    assert.ok(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
  };
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("dialog", (d) => d.accept());
  await page.route("**/*", async (r) => {
    const req = r.request(),
      url = new URL(req.url());
    if (url.hostname !== "localhost") return r.abort();
    if (url.pathname === "/api/state") return r.fulfill({ json: state });
    if (url.pathname === "/api/yakphone") {
      const cfg = req.postDataJSON();
      changes.push(cfg);
      state.yakphone =
        req.method() === "DELETE"
          ? { bound: false, cards: [] }
          : { bound: true, cards: cfg.cards };
      return r.fulfill({ json: { ok: true } });
    }
    const path =
      url.pathname === "/" ? "static/index.html" : url.pathname.slice(1);
    if (!/^static\/[\w.-]+$/.test(path)) return r.abort();
    return r.fulfill({ path });
  });
  await page.goto("http://localhost/#notify");
  await page.getByRole("button", { name: "绑定 iPhone" }).waitFor();
  await shot("yak-notify");
  await page.getByRole("button", { name: "绑定 iPhone" }).click();
  await shot("yak-import");
  const json = JSON.stringify({
    alert_token: "ab".repeat(32),
    push_secret: "secret-test-only",
  });
  await page.locator('input[name="export"]').fill(json);
  await page.getByLabel("接收 HK 短信").uncheck();
  await page.getByRole("button", { name: "保存绑定" }).click();
  await page.getByLabel("CN YakPhone 短信").waitFor();
  assert.deepEqual(changes[0], { cards: ["CN", "UK"], export: json });
  await page.locator('input[name="export"]').waitFor({ state: "detached" });
  assert.equal(await page.getByLabel("HK YakPhone 短信").isChecked(), false);
  await Promise.all([
    page.waitForResponse((r) => r.url().endsWith("/api/yakphone")),
    page.getByLabel("HK YakPhone 短信").click(),
  ]);
  await page.waitForFunction(
    () => document.querySelector('[aria-label="HK YakPhone 短信"]').checked,
  );
  assert.deepEqual(changes[1], { cards: ["CN", "UK", "HK"] });
  assert.equal(await page.getByText("Bark", { exact: true }).count(), 1);
  await shot("yak-bound");
  await page.setViewportSize({ width: 1360, height: 875 });
  await shot("yak-desktop");
  await page.getByRole("button", { name: "管理绑定" }).click();
  await page.getByRole("button", { name: "解除绑定" }).click();
  await page.getByRole("button", { name: "绑定 iPhone" }).waitFor();
  assert.equal(changes.length, 3);
  await page.getByRole("button", { name: "绑定 iPhone" }).click();
  await page.setInputFiles("#yakFile", {
    name: "yakphone.json",
    mimeType: "application/json",
    buffer: Buffer.from(json),
  });
  await page.waitForFunction(
    () => document.querySelector('#popup input[name="export"]').value,
  );
  await page.getByRole("button", { name: "保存绑定" }).click();
  await page.getByRole("button", { name: "管理绑定" }).click();
  assert.deepEqual(changes[3], { cards: ["CN", "UK", "HK"], export: json });
  await page.getByRole("button", { name: "重新导入配置" }).click();
  await page.getByRole("button", { name: "分项填写" }).click();
  await page.locator('input[name="alertToken"]').fill("cd".repeat(32));
  await page.locator('input[name="pushSecret"]').fill("only-for-mock");
  await page.getByRole("button", { name: "保存绑定" }).click();
  await page.locator('input[name="pushSecret"]').waitFor({ state: "detached" });
  assert.deepEqual(changes[4], {
    cards: ["CN", "UK", "HK"],
    export: { alert_token: "cd".repeat(32), push_secret: "only-for-mock" },
  });
  assert.deepEqual(errors, []);
  console.log(
    "YakPhone mobile and desktop pairing, toggles, Bark and unpair OK",
  );
} finally {
  await browser.close();
}
