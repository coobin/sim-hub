// Simulate the API and dialer locally. No real network or telephony calls.
import { chromium } from "playwright-core";
import assert from "node:assert/strict";
const browser=await chromium.launch({channel:"chrome"});
try {
  const page=await browser.newPage({viewport:{width:390,height:844}});
  page.setDefaultTimeout(4000);
  const errors=[], sends=[];
  const cn={prefix:"125831",main:"CN · 0123",sub:"CN · 4567"};
  const number="139"+"0".repeat(8);
  const raw=cn.prefix+number;
  const sms=[true,false].map((secondary,i)=>({
    id:20+i,card:"CN",peer:secondary?raw:number,display_peer:number,
    line:secondary?cn.sub:cn.main,secondary,body:"test",kind:"收到",state:"已接收",total:1,moment:1700000000,
  }));
  const service="106"+"7".repeat(11);
  sms.push({...sms[0],id:19,peer:cn.prefix+service,display_peer:service});
  const state={
    cn_lines:cn, cards:["CN","UK","HK"].map(name=>({name,settings:{calls:name==="CN"},info:{}})),
    blocked:[],words:[],tasks:[],history:sms,revision:[2,21],
  };
  page.on("pageerror",err=>errors.push(err.message));
  await page.route("**/*",async r=>{
    const req=r.request(), url=new URL(req.url());
    if(url.hostname!=="localhost") return r.abort();
    if(url.pathname==="/api/state") return r.fulfill({json:state});
    if(url.pathname==="/api/records"){
      const items=url.searchParams.get("kind")==="sms"?sms:[{...sms[0],kind:"呼入",state:"未接"}];
      return r.fulfill({json:{items,more:false}});
    }
    if(["/api/do/CN","/api/tasks/CN"].includes(url.pathname)){
      sends.push(req.postDataJSON());
      return r.fulfill({json:{ok:true}});
    }
    const path=url.pathname==="/"?"static/index.html":url.pathname.slice(1);
    if(!/^static\/[\w.-]+$/.test(path))return r.abort();
    return r.fulfill({path});
  });
  const shot=async name=>{
    if(process.env.SHOTS) await page.screenshot({path:process.env.SHOTS+"/"+name+".png"});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  };
  const choose=(section,on)=>page.locator(section+' [data-prefix="'+(on?cn.prefix:"")+'"]');
  const send=async (where)=>Promise.all([page.waitForResponse(r=>/\/api\/(do|tasks)\/CN$/.test(r.url())),page.click(where)]);
  await page.goto("http://localhost/#sms");
  await page.waitForSelector("#records .entry");
  assert.equal(await page.locator("#records").getByText(number,{exact:false}).count(),2);
  assert.ok(!(await page.innerText("#records")).includes(raw));
  await page.getByText(service,{exact:false}).click();
  await page.getByText("仅可查看",{exact:false}).waitFor();
  assert.equal(await page.locator("#reply").count(),0);
  await page.click('[data-act="back"]');
  await page.locator('#records .entry').filter({hasText:number}).filter({hasText:cn.sub}).click();
  await page.locator("#reply textarea").fill("reply");
  await shot("sub-thread");
  await send("#reply button");
  assert.equal(sends.at(-1).number,raw);
  await page.goto("http://localhost/#calls");
  await page.waitForSelector('[data-act="redial"]');
  await page.fill("#digits",raw);
  assert.equal(await choose("#dialform",true).getAttribute("aria-pressed"),"true");
  await choose("#dialform",false).click();
  assert.equal(await page.inputValue("#digits"),number);
  await choose("#dialform",true).click();
  assert.equal(await page.inputValue("#digits"),raw);
  await shot("sub-call");
  await send("#dialform button.primary");
  assert.equal(sends.at(-1).number,raw);
  await page.click('[data-act="redial"]');
  assert.equal(await page.inputValue('#popup input[name=number]'),raw);
  assert.equal(await choose("#popup",true).getAttribute("aria-pressed"),"true");
  await page.click('[data-act="close"]');
  await page.goto("http://localhost/#sms");
  await page.click('[data-act="compose"]');
  const input=page.locator('#popup input[name=number]');
  await page.selectOption("#popup select","UK");
  assert.equal(await choose("#popup",true).isVisible(),false);
  await page.selectOption("#popup select","CN");
  await input.fill(number);
  await choose("#popup",true).click();
  await page.fill("#popup textarea","hello");
  await shot("sub-sms");
  await send("#popup button.primary");
  assert.equal(sends.at(-1).number,raw);
  await page.goto("http://localhost/#tasks");
  await page.click('[data-act="task"]');
  await input.fill(raw);
  await page.fill("#popup textarea","scheduled");
  await send("#popup button.primary");
  assert.equal(sends.at(-1).number,raw);
  assert.deepEqual(errors,[]);
  console.log("Main / secondary SMS, reply, dial, redial and scheduling OK");
} finally {await browser.close();}
