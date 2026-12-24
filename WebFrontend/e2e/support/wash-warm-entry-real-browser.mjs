// Real auth, inventory generation and wash routes on a disposable localhost
// server. No response fixture, provider worker, subscription write or playback.
import { chromium, expect } from "@playwright/test";
import { writeFileSync, existsSync } from "node:fs";
import assert from "node:assert/strict";

const [origin, root, marker] = process.argv.slice(2);
assert.equal(new URL(origin).hostname, "127.0.0.1");
const media = "/library/asset:" + root + ":tv:987654";
const api = "/api/v1" + media;
const isDetail = url => decodeURIComponent(new URL(url).pathname) === api;
const isWash = url => url.startsWith("/api/v1/wash/");
const waitMarker = async suffix => {
  const until = Date.now() + 30000;
  while (!existsSync(marker + suffix) && Date.now() < until)
    await new Promise(r => setTimeout(r, 50));
  assert(existsSync(marker + suffix), suffix);
};
const browser = await chromium.launch();
try {
  const scenes = await Promise.all([1440, 390, 320].map(async width => {
    const context = await browser.newContext({viewport:{width,height:900}});
    await context.route("**/*", r => new URL(r.request().url()).origin === origin ? r.continue() : r.abort());
    assert.equal((await context.request.post(origin + "/api/v1/auth/login", {data:{
      username:process.env.AUTOMEDIA_ADMIN_USERNAME,password:process.env.AUTOMEDIA_ADMIN_PASSWORD
    }})).status(),200);
    const page = await context.newPage(), reqs = [];
    page.on("request", r => reqs.push({path:decodeURIComponent(new URL(r.url()).pathname),method:r.method(),body:r.postData()}));
    let hold = null;
    await page.route("**/api/v1/library/**", async route => {
      const gate = hold;
      if (!gate || !isDetail(route.request().url())) return route.fallback();
      hold = null;
      // Obtain the real server pending response but deliberately leave the
      // browser's network check in flight. It must not open the workspace.
      const response = await route.fetch({maxRedirects:0});
      gate.received(await response.json());
      await gate.release;
      await route.fulfill({response});
    });
    await page.goto(origin + media + "?washPreview=1&query=keep");
    const link = page.getByRole("link",{name:"洗版",exact:true});
    await expect(link).toBeVisible();
    return {width,page,reqs,link,context,warmedAt:Date.now(),holdNext(gate){hold=gate;}};
  }));
  writeFileSync(marker,"warmed");
  for (const n of [1,2]) {
    await waitMarker(".pending" + n);
    await Promise.all(scenes.map(async scene => {
      const {width,page,link,context,reqs,holdNext}=scene;
      // Explicit stale and still-fresh cache variants in every round. The
      // first is shared detail, the second also includes a previous wash entry.
      if(width===320) await page.waitForTimeout(Math.max(0,16100-(Date.now()-scene.warmedAt)));
      const age=Date.now()-scene.warmedAt;
      assert(width===320?age>=16000:age<15000, `unexpected cache age ${age}`);
      const latest=await(await context.request.get(origin+api)).json();
      assert.equal(latest.inventoryBlock.reason,"identity_backfill_pending");
      let notify, release;
      const received=new Promise(r=>{notify=r;});
      const resume=new Promise(r=>{release=r;});
      holdNext({received:notify,release:resume});
      scene.start=reqs.length;
      try {
        await link.click();
        const pending=await Promise.race([received,new Promise((_,reject)=>setTimeout(()=>reject(new Error("no fresh library check on wash entry")),5000))]);
        assert.equal(pending.inventoryBlock.reason,"identity_backfill_pending");
        await page.waitForTimeout(250);
        await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveCount(0);
        assert.equal(reqs.slice(scene.start).filter(r=>isWash(r.path)).length,0,"no wash while fresh media GET is in flight");
      } finally { release(); }
      await expect(page.getByRole("status")).toContainText("正在核对剧集编号");
      await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveCount(0);
      assert.equal(reqs.slice(scene.start).filter(r=>isWash(r.path)).length,0,"no wash batch/workspace reads while pending");
      console.log(JSON.stringify({width,round:n,ageMs:age,pending:true,washReads:0}));
    }));
    writeFileSync(marker+".seen"+n,"pending shown");
    await Promise.all(scenes.map(async scene => {
      const {page,reqs,width,start}=scene;
      await expect(page.getByRole("combobox",{name:"目标版本"})).toBeVisible({timeout:25000});
      await expect(page.getByText(/已入库/).first()).toBeVisible();
      const requests=reqs.slice(start).filter(r=>isWash(r.path));
      const workspace=requests.find(r=>r.path==="/api/v1/wash/workspace");
      assert(workspace,"fresh current identity must resume the real workspace");
      assert.equal(JSON.parse(workspace.body).tmdbId,229192,"must use response canonical identity, not URL alias");
      await expect(page.getByRole("button",{name:/确认获取|确认换用/})).toHaveCount(0);
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
      console.log(JSON.stringify({width,round:n,recovered:true,canonicalTmdbId:229192,workspaceReads:requests.filter(r=>r.path==="/api/v1/wash/workspace").length}));
      if(n===1){
        await page.getByRole("link",{name:"返回作品详情"}).click();
        await expect(scene.link).toBeVisible();
        assert.equal(new URL(page.url()).searchParams.get("query"),"keep");
        scene.warmedAt=Date.now();
      }
    }));
    if(n===1) writeFileSync(marker+".returned","same work history retained");
  }
  for(const {reqs} of scenes){
    const writes=reqs.filter(r=>r.path.startsWith("/api/")&&r.method!=="GET"&&r.path!=="/api/v1/wash/workspace");
    assert.deepEqual(writes,[]);
  }
} finally {await browser.close();}
