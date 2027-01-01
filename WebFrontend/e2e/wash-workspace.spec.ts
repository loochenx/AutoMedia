import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";
import type { ReadRequest, Source, WorkspaceFacts } from "../src/features/upgrades/workspace/workspaceModel";

// Fixtures are confined to E2E. The shipped page calls the real read-only API.
// The guard rejects *every* other business mutation, even if the label looks safe.
async function fixture(page: Page) {
  await installMobileFixtures(page);
  const writes: string[] = [], reads: ReadRequest[] = [];
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() !== "GET" && path !== "/api/v1/wash/workspace") {
      writes.push(path); return route.fulfill({ status: 405, json: { detail: "unexpected mutation" } });
    }
    if (path === "/api/v1/library/wash-demo") return route.fulfill({json:{
      id:"wash-demo",title:"星海纪事",kind:"tv",tmdbId:14,libraryId:"lib",status:"in_library",subscriptionScopes:[],
      episodes:[{season:1,episode:1,status:"completed"},{season:2,episode:1,status:"completed"}],
    }});
    if (path !== "/api/v1/wash/workspace") return route.fallback();
    expect(route.request().method()).toBe("POST");
    const q: ReadRequest = route.request().postDataJSON();
    reads.push(q);
    const ep = (n: number) => q.scope === "series" ? "S02E0"+n : "S" + String(q.scope === "season" ? q.season : 1).padStart(2,"0") + "E0"+n;
    const first: Source = {id:"main",name:"山海组 · 整季版",action:"acquire",evidence:"declared",episodes:[ep(1),ep(2)],additionalBytes:2e9};
    const extra: Source = {id:"extra",name:"星河组 · 已有文件",action:"reuse",evidence:"verified",episodes:[ep(3)],additionalBytes:0};
    const sources = q.goal ? [first,extra] : [];
    const groups = sources.filter(s=>q.mode === "recommended" || q.sourceIds?.includes(s.id)).map(s => ({sourceId:s.id,episodeKeys:s.episodes,additionalBytes:s.additionalBytes}));
    const keys=groups.flatMap(g=>g.episodeKeys);
    const data: WorkspaceFacts = {kind:q.kind,tmdbId:q.tmdbId,scope:q.scope,season:q.scope === "season" ? q.season : null,seasons:[1,2],
      mode:q.mode,goal:q.goal ?? null, canExecute:false,
      inventory:{present:5,missing:q.scope==="series"?null:2,unverified:1,quality:[{label:"1080p H.265 SDR",count:4},{label:"规格未验证",count:1}]},sources,
      plan:{episodeKeys:keys,retained:5-keys.length,groups,additionalBytes:groups.reduce((n,g)=>n+g.additionalBytes,0),unavailableReason:q.goal ? null : "goal_required"}};
    return route.fulfill({json:data});
  });
  return { writes, reads };
}

test("从当前季按目标预览，自选显式补充，切回或换范围不沿用；无执行请求",async({page},info)=>{
  const { writes, reads }=await fixture(page);
  await page.goto("/library/wash-demo?washPreview=1&query=收藏");
  await page.getByRole("link",{name:"洗版本季"}).first().click();
  await expect(page.getByRole("combobox",{name:"洗版范围"})).toHaveValue("1");
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveValue("");
  await expect(page.getByText("已入库5/7")).toBeVisible();
  await page.getByText("现有版本",{exact:true}).click();
  await expect(page.getByText("规格未验证 · 1集")).toHaveCount(1);
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await expect(page.getByRole("button",{name:"预览升级3集"})).toBeVisible();
  await page.getByRole("button",{name:"自选资源"}).click();
  await expect(page.getByRole("radio",{checked:true})).toHaveCount(0);
  await page.getByRole("radio",{name:/山海组/}).check();
  await expect(page.getByRole("button",{name:"预览升级2集"})).toBeVisible();
  await page.getByRole("checkbox",{name:/星河组/}).check();
  await page.getByRole("button",{name:"预览升级3集"}).click();
  const dialog=page.getByRole("dialog",{name:"换版预览"});
  await expect(dialog).toContainText("已有文件 · 规格已验证");
  await expect(dialog).toContainText("需获取 · 标注符合，未验证");
  await expect(dialog).toContainText("仅预览，未获取或换版");
  await dialog.getByRole("button",{name:"关闭"}).click();
  await page.getByRole("button",{name:"返回推荐"}).click();
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveValue("4k_hdr10_hevc");
  await page.getByRole("button",{name:"自选资源"}).click();
  await expect(page.getByRole("radio",{checked:true})).toHaveCount(0);
  await page.getByRole("combobox",{name:"洗版范围"}).selectOption("all");
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveValue("");
  await expect(page.getByText("缺集数未知")).toBeVisible();
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  const previewButton = page.getByRole("button",{name:"预览升级3集"});
  await previewButton.scrollIntoViewIfNeeded();
  const before = (await previewButton.boundingBox())!.y + await page.evaluate(()=>window.scrollY);
  await page.getByRole("button",{name:"查看资源",exact:true}).click();
  const after = (await previewButton.boundingBox())!.y + await page.evaluate(()=>window.scrollY);
  expect(Math.abs(after-before)).toBeLessThan(2); // expanded list follows the CTA; never pushes it below all episodes

  await expect(page.getByText("第2季 · 第3集")).toBeVisible();
  await expect(page.getByRole("button",{name:/确认获取|确认换用/})).toHaveCount(0);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const shot = info.outputPath("wash-recommendation.png");
  await page.screenshot({path:shot});
  await info.attach("洗版推荐-"+info.project.name,{path:shot,contentType:"image/png"});
  await page.getByRole("tab",{ name:"洗版记录" }).click();
  await expect(page.getByRole("link",{name:"查看旧版洗版记录"})).toBeVisible();
  await page.getByRole("link",{name:"返回作品详情"}).click();
  await expect(page).toHaveURL(/\/library\/wash-demo\?/);
  expect(new URL(page.url()).searchParams.get("query")).toBe("收藏");
  expect(new URL(page.url()).searchParams.get("washPreview")).toBe("1");
  expect(reads.some(r=>r.sourceIds?.join(",")==="main,extra")).toBe(true);
  expect(writes).toEqual([]);
});

test("无官方当前季时要求选择；普通入口绑定作品但不启用预览执行",async({page})=>{
  const {reads}=await fixture(page);
  await page.goto("/library/wash-demo/wash");
  await expect(page.getByRole("combobox",{name:"洗版范围"})).toHaveValue("");
  expect(reads).toHaveLength(0);
  await page.getByRole("combobox",{name:"洗版范围"}).selectOption("2");
  await expect(page.getByText("已入库5/7")).toBeVisible();
  await page.getByRole("link",{name:"返回作品详情"}).click();
  await expect(page.getByRole("link",{name:"洗版",exact:true})).toHaveAttribute("href","/library/wash-demo/wash?flow=manual");
});

test("候选过期只回到自选；不可沿用旧清单也不触发新获取",async({page})=>{
  const {writes}=await fixture(page);
  await page.route("**/api/v1/wash/workspace",async route=>{
    if(route.request().postDataJSON().mode==="custom") return route.fulfill({status:409,json:{detail:"所选资源已变化，请重新选择"}});
    return route.fallback();
  });
  await page.goto("/library/wash-demo/wash?season=2");
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await page.getByRole("button",{name:"自选资源"}).click();
  await page.getByRole("radio",{name:/山海组/}).check();
  await expect(page.getByRole("alert")).toContainText("所选资源已变化");
  await expect(page.getByRole("button",{name:/预览升级/})).toHaveCount(0);
  await page.getByRole("button",{name:"重新选择"}).click();
  await expect(page.getByRole("radio",{checked:true})).toHaveCount(0);
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveValue("4k_hdr10_hevc");
  expect(writes).toEqual([]);
});

test("库存仍在核对时保留深链接，只有当前作品响应才进入洗版工作区", async ({page})=>{
  const {writes,reads}=await fixture(page);
  let recovered=false;
  let mediaReads=0;
  await page.route("**/api/v1/library/wash-demo", async route=>{
    mediaReads++;
    if(recovered) return route.fallback();
    return route.fulfill({json:{
      id:"wash-demo",title:"星海纪事",kind:"tv",inventoryState:"previous",
      previousPresentCount:2,inventoryBlock:{reason:"identity_backfill_pending"},
    }});
  });
  await page.clock.install();
  await page.goto("/library/wash-demo/wash?season=2&washPreview=1");
  await expect(page.getByRole("heading",{name:"星海纪事"})).toBeVisible();
  await expect(page.getByRole("status")).toContainText("正在核对剧集编号");
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveCount(0);
  expect(reads).toEqual([]);
  recovered=true;
  await page.clock.runFor(16000);
  await expect(page.getByRole("combobox",{name:"洗版范围"})).toHaveValue("2");
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveValue("");
  await expect(page.getByText("已入库5/7")).toBeVisible();
  expect(mediaReads).toBeGreaterThanOrEqual(2);
  expect(reads[0]).toMatchObject({kind:"tv",tmdbId:14,scope:"season",season:2});
  expect(writes).toEqual([]);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("洗版样式 525 不挂载无样式操作页；手动刷新仍失败时停下，修复后恢复原范围",async({page})=>{
  const {writes,reads}=await fixture(page);
  const url="/library/wash-demo/wash?season=2&washPreview=1";
  let broken=true, failures=0, documents=0;
  page.on("request",r=>{if(r.resourceType()==="document" && r.isNavigationRequest())documents++;});
  await page.route(/\/assets\/washWorkspace-[\w-]+\.css$/,r=>{
    if(!broken)return r.continue();
    failures++;
    return r.fulfill({status:525,contentType:"text/plain",body:"fixture: stylesheet unavailable"});
  });
  await page.goto(url);
  const refresh=page.getByRole("button",{name:"刷新当前页"});
  await expect(page.getByText("页面样式未能加载")).toBeVisible();
  await expect(page.getByRole("button",{name:"重试加载"})).toHaveCount(0);
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveCount(0);
  expect(reads).toEqual([]);
  expect(failures).toBeGreaterThan(0);
  expect(documents).toBe(1);
  await refresh.click();
  await expect(page.getByText("页面样式未能加载")).toBeVisible();
  expect(documents).toBe(2);
  expect(new URL(page.url()).pathname+new URL(page.url()).search).toBe(url);
  broken=false;
  await refresh.click();
  await expect(page.getByRole("combobox",{name:"洗版范围"})).toHaveValue("2");
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveValue("");
  expect(documents).toBe(3);
  expect(new URL(page.url()).pathname+new URL(page.url()).search).toBe(url);
  expect(writes).toEqual([]);
});

test("共享洗版样式请求未结束时返回任务决策页，不让第二个模块跳过 CSS",async({page})=>{
  const {writes,reads}=await fixture(page);
  const url="/library/wash-demo/wash?season=2&washPreview=1";
  const decision="/jobs/decisions/style-race";
  let started=0, decisionScripts=0, documents=0;
  let release!:()=>void;
  const hold=new Promise<void>(resolve=>{release=resolve;});
  await page.addInitScript(({url,decision})=>{
    // Two same-document entries, so native Back exercises the real Router
    // while the previous lazy route's CSS request is still in flight.
    if(location.pathname!==new URL(url,location.origin).pathname)return;
    history.replaceState({idx:0},"",decision);
    history.pushState({idx:1},"",url);
  },{url,decision});
  page.on("request",r=>{
    if(r.resourceType()==="document" && r.isNavigationRequest())documents++;
    if(/\/assets\/DecisionPage-[\w-]+\.js$/.test(r.url()))decisionScripts++;
  });
  await page.route(/\/assets\/washWorkspace-[\w-]+\.css$/,async r=>{
    started++;
    await hold;
    await r.fulfill({status:525,contentType:"text/plain",body:"fixture: pending stylesheet failed"});
  });
  try {
    await page.goto(url,{waitUntil:"domcontentloaded"});
    await expect.poll(()=>started).toBe(1);
    await page.goBack({waitUntil:"commit"});
    await page.waitForURL("**"+decision);
    await expect(page.getByText("正在加载页面…")).toBeVisible();
    expect(decisionScripts).toBe(0);
    release();
    await expect(page.getByText("页面样式未能加载")).toBeVisible();
    await expect(page.getByRole("button",{name:"刷新当前页"})).toBeVisible();
    expect(new URL(page.url()).pathname).toBe(decision);
    expect(decisionScripts).toBe(0);
    expect(started).toBe(1);
    expect(documents).toBe(1);
    expect(reads).toEqual([]);
    expect(writes).toEqual([]);
  } finally {release();}
});
