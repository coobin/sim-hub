// Run from the repo root with Chrome and playwright-core installed.
// All requests are intercepted. No SIM, server, or personal data is used.
import assert from "node:assert/strict";
import { chromium } from "playwright-core";

const sms = (id, card, peer, body, total = 1) => ({
  id, card, peer, body, total, moment: 1700000000 + id,
  kind: "收到", state: "已接收",
});
const entries = [
  sms(4, "CN", "10000", "CN latest", 2),
  sms(3, "UK", "10000", "UK latest", 2),
  sms(2, "HK", "12345", "One message"),
];
const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(4000);
  const errors = [], requests = [];
  page.on("pageerror", (e) => errors.push(e.message));
  const pending = new Map(["CN", "UK"].map((card) => [
    card, { started: Promise.withResolvers(), reply: Promise.withResolvers() },
  ]));
  await page.route("**/*", async (r) => {
    const { pathname, searchParams } = new URL(r.request().url());
    if (pathname === "/api/state") {
      return r.fulfill({ json: {
        cards: [], tasks: [], history: [], demo: true, revision: [5, 4],
      } });
    }
    if (pathname === "/api/records") {
      if (!searchParams.has("peer")) {
        requests.push("list");
        return r.fulfill({ json: { items: entries, more: false } });
      }
      const card = searchParams.get("card");
      requests.push(card);
      // Keep both responses pending while the user switches cards.
      if (pending.has(card)) {
        pending.get(card).started.resolve();
        await pending.get(card).reply.promise;
      }
      return r.fulfill({ json: {
        items: [entries.find((x) => x.card === card), sms(1, card, "10000", card + " older")],
        more: false,
      } });
    }
    const file = pathname === "/" ? "static/index.html" : pathname.slice(1);
    if (!/^static\/[\w.-]+$/.test(file)) return r.abort();
    await r.fulfill({ path: file });
  });
  await page.goto("http://localhost/#sms");
  await page.waitForSelector(".entry");
  const choose = (card) => page.evaluate((card) => {
    const entry = [...document.querySelectorAll(".entry")].find(
      (el) => el.querySelector(".tag").textContent === card,
    );
    entry.click();
    return [
      entry.isConnected && entry.classList.contains("selected"),
      document.querySelector("#thread .tag")?.textContent,
      document.querySelector("#chat p")?.textContent,
    ];
  }, card);
  for (const card of ["CN", "UK"]) {
    const seen = await choose(card);
    assert.deepEqual(seen, [true, card, card + " latest"], "selection must update before the network replies");
    await Promise.race([
      pending.get(card).started.promise,
      page.waitForTimeout(2500).then(() => assert.fail("missing detail request")),
    ]);
  }
  assert.deepEqual(requests, ["list", "CN", "UK"]);
  await page.fill("#reply textarea", "draft");
  pending.get("UK").reply.resolve();
  await page.getByText("UK older").waitFor();
  pending.get("CN").reply.resolve();
  await page.waitForLoadState("networkidle");
  assert.equal(await page.locator("#reply textarea").inputValue(), "draft");
  assert.deepEqual(await page.locator("#chat p").allTextContents(), ["UK older", "UK latest"]);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.click('[data-act="back"]');
  assert.ok(await page.isVisible("#records"));
  assert.deepEqual(await choose("HK"), [true, "HK", "One message"]);
  assert.ok(await page.isVisible("#thread"));
  assert.deepEqual(requests, ["list", "CN", "UK"]);
  assert.deepEqual(errors, []);
  console.log("Inbox selection, delayed replies, card isolation and mobile back OK");
} finally {
  await browser.close();
}
