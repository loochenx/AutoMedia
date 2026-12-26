import { expect, test } from "@playwright/test";

test("同一历史转存的本地记录不伪装成提交回执", async ({page}) => {
  const id = "media:test-episode";
  const writes: string[] = [];
  const job = {id, kind:"media_pipeline", module:"media", state:"failed", title:"测试短剧 S01E67",
    episode:67, season:1, subscriptionId:"show", domainTaskId:"test-episode", events:[],
    historicalTransfer:true, watchReason:"incomplete_history", transferState:"prior_result_unverified",
    error:{code:"identity_prior_acquisition_requires_reconciliation", message:"同一来源有过下载记录"}};
  const report = {id, taskId:"test-episode", entries:[
    {source:"transfer", id:"batch-one", stage:"created", at:"2026-12-19T05:33:25Z"},
    {source:"transfer", id:"batch-one", stage:"transfer_snapshot", state:"prior_result_unverified", at:"2026-12-19T05:33:25Z"},
  ]};
  await page.route("**/api/v1/**", async route => {
    const req=route.request(); const path=decodeURIComponent(new URL(req.url()).pathname);
    if(req.method()!=="GET" || req.url().includes("verify=true")) writes.push(path);
    const data=path.endsWith("/auth/session") ? {authenticated:true,csrfToken:"test"}
      : path.endsWith("/subscriptions/show") ? {id:"show",title:"测试短剧",tmdbId:90001,kind:"tv",season:1,enabled:true,episodes:[]}
      : path.endsWith("/diagnostics") ? report : path.endsWith(id) ? job : {};
    await route.fulfill({json:data});
  });
  await page.goto("/jobs/"+encodeURIComponent(id));
  for (let i=0;i<3;i++) {
    const toggleIfClosed = async (label: string) => {
      const details = page.locator("details").filter({has:page.locator("summary").filter({hasText:label})});
      await expect(details).toHaveCount(1);
      if(await details.getAttribute("open")===null) await details.locator("summary").click();
    };
    await toggleIfClosed("历史转存记录");
    await expect(page.getByText("已有下载记录，结果待核实",{exact:true})).toBeVisible();
    await toggleIfClosed("原转存核对记录");
    await expect(page.getByText("本地记录 · 已有下载记录，结果待核实",{exact:true})).toBeVisible();
    await expect(page.getByText("已提交",{exact:false})).toHaveCount(0);
    await expect(page.getByRole("link",{name:"导出脱敏诊断"})).toHaveAttribute("href",/diagnostics\?download=true$/);
    if(!i) await page.reload();
    if(i===1) {
      await page.getByRole("link",{name:"查看订阅",exact:true}).click();
      await expect(page).toHaveURL(/subscriptions\/show/);
      await page.goBack();
      await expect(page.getByRole("heading",{name:"测试短剧 S01E67"})).toBeVisible();
    }
  }
  expect(writes).toEqual([]);
});

test("新番两集的本地流程、原请求、云端和 NAS 不混淆，刷新不引发转存", async ({page}) => {
  const writes: string[] = [];
  const stamp = "2026-12-23T03:00:00Z";
  await page.route("**/api/v1/**", async route => {
    const req = route.request(), path = decodeURIComponent(new URL(req.url()).pathname);
    if (req.method() !== "GET") writes.push(path);
    const second = path.includes("test-e02"), id = second ? "media:test-e02" : "media:test-e01";
    const facts = {scope:"request", submission:"accepted",reason:"response",cloud:second?"completed":"unknown",
      lastProviderState:"pending",lastProviderAt:stamp,fileIdentity:second?"matched":"unknown",
      inventory:second?"present":"missing",inventoryCheckedAt:stamp};
    const data = path.endsWith("/auth/session") ? {authenticated:true,csrfToken:"test"}
      : path.endsWith("/transfer-facts") ? facts
      : path.endsWith(id) ? {id,kind:"media_pipeline",module:"media",title:"三体短篇集：平行之境 "+(second?"E02":"E01"),
        state:"failed",transferState:"failed",historicalTransfer:true,providerState:"pending",events:[]}
      : {};
    await route.fulfill({json:data});
  });
  for (const episode of ["01","02"]) {
    await page.goto("/jobs/media%3Atest-e"+episode);
    await page.getByText("历史转存记录", {exact:true}).click();
    const facts = page.getByRole("region",{name:"核实结果"});
    await expect(facts.getByText("115 已受理")).toBeVisible();
    await expect(facts.getByText(episode==="01"?"结果未确认":"已完成",{exact:true})).toBeVisible();
    await expect(facts.getByText(episode==="01"?/^缺集/:/^已入库/)).toBeVisible();
  }
  await page.reload();
  await page.getByText("历史转存记录",{exact:true}).click();
  await expect(page.getByRole("region",{name:"核实结果"}).getByText("已匹配")).toBeVisible();
  expect(writes).toEqual([]);
});

test("same mounted active transfer sees updated original receipt when job polls", async ({page})=>{
  const id="media:active-r1"; let facts=0, jobs=0, done=false;
  await page.route("**/api/v1/**",async r=>{
    const path=decodeURIComponent(new URL(r.request().url()).pathname);
    let data:Record<string,unknown>={};
    if(path.endsWith("auth/session")) data={authenticated:true,csrfToken:"test"};
    if(path.endsWith(id)){ jobs++; data={id,kind:"media_pipeline",module:"media",title:"临时 E01",state:"running",domainTaskId:"active-r1",pipelineState:"transferring",historicalTransfer:false,transferState:"transferring",providerState:"pending",events:[]};}
    if(path.endsWith("/transfer-facts")){facts++; data={scope:"request",submission:done?"accepted":"prepared",cloud:"unknown",reason:done?"response":"prepared",fileIdentity:"unknown",inventory:"unverified"};}
    await r.fulfill({json:data});
  });
  await page.goto("/jobs/"+encodeURIComponent(id));
  await page.locator("details.transfer-status > summary").click();
  const reg=page.getByRole("region",{name:"核实结果"});
  await expect(reg.getByText("已准备，未见受理回执")).toBeVisible();
  done=true;
  await expect.poll(()=>jobs,{timeout:25000}).toBeGreaterThan(1);
  await expect(reg.getByText("115 已受理"),"facts request count after parent refreshed "+facts).toBeVisible({timeout:2000});
});

test("斗罗大陆2 E184：核对单条状态，受理、云端完成与缺集各自独立",async({page})=>{
  const id="media:donghua-e184", key="a".repeat(64), writes:string[]=[];
  const at="2026-12-26T02:30:00Z";
  let checked=false;
  await page.route("**/api/v1/**", async r=>{
    const req=r.request(),path=decodeURIComponent(new URL(req.url()).pathname);
    let data:Record<string,unknown>={};
    if(path.endsWith("/auth/session")) data={authenticated:true,csrfToken:"test"};
    if(path.endsWith(id)) data={id,kind:"media_pipeline",module:"media",title:"斗罗大陆2：绝世唐门 E184",state:"failed",historicalTransfer:true,transferState:"failed",events:[]};
    if(path.endsWith("/transfer-facts")) data={scope:"request",submission:"accepted",reason:"response",cloud:checked?"completed":"unknown",cloudObservedAt:checked?at:null,fileIdentity:"unknown",inventory:"missing"};
    if(path.endsWith("/transfer-observations")){
      if(req.method()==="POST"){
        writes.push(path);expect(req.postDataJSON().scopeKey).toBe(key);expect(req.headers()["x-csrf-token"]).toBe("test");
        await new Promise(resolve=>setTimeout(resolve,100));checked=true;
      }
      data={availability:checked?"resolved":"available",scopeKey:checked?null:key,latest:checked?"completed":null,confirmed:checked?"completed":null,checkedAt:checked?at:null,confirmedAt:checked?at:null};
    } else if(req.method()!=="GET") writes.push("unexpected:"+path);
    await r.fulfill({json:data});
  });
  await page.goto("/jobs/"+encodeURIComponent(id));
  await page.getByText("历史转存记录",{exact:true}).click();
  const area=page.getByRole("region",{name:"核实结果"});
  const lookup=area.getByRole("button",{name:"查询本条 115 状态"});
  await expect(lookup).toBeVisible();expect(writes).toEqual([]);
  await lookup.click();await expect(area.getByText("已完成",{exact:true})).toBeVisible();
  await expect(area.getByText("缺集",{exact:true})).toBeVisible();await expect(lookup).toHaveCount(0);
  await page.reload();await page.getByText("历史转存记录",{exact:true}).click();
  await expect(area.getByText("已完成",{exact:true})).toBeVisible();
  await expect(area.getByText("归属未确认")).toBeVisible();
  expect(writes).toEqual(["/api/v1/jobs/"+id+"/transfer-observations"]);
});
