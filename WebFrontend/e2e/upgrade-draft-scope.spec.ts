import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

async function fixtures(page: Page) {
  await installMobileFixtures(page);
  const posts: {path:string; body: {scopeMode?:string; policy?:{season?:number|null; resolution?:number|null}}}[] = [];
  const data = [[14,0],[14,1],[14,2],[15,1],[16,1],[16,null]].map(([id, season], i) => ({
    id: "asset-"+i, path: "合成样例-"+i+".strm", ownership:"unknown", versionId:"v"+i, bindingVersion:1,
    identity:{kind:"tv",tmdb_id:id,season,episode:1},
  }));
  await page.route("**/api/v1/**", async r => {
    const path = new URL(r.request().url()).pathname;
    if (r.request().method() !== "GET") {
      posts.push({path,body:r.request().postDataJSON()});
      return r.fulfill({status:409,json:{detail:"仅记录本地预览范围"}});
    }
    if(path.endsWith("/upgrade-assets")) return r.fulfill({json:data});
    if(path.endsWith("/library/draft-scope")) return r.fulfill({json:{
      id:"draft-scope", title:"合成季集样例",kind:"tv",tmdbId:14,latestEpisodeSeason:2,
      episodes: [0,1,2].map(season=>({season,episode:1,status:"completed"})),
    }});
    return r.fallback();
  });
  return posts;
}

test("多季无上下文不预选；当前季、特别篇、全剧、取消和换作品均独立",async({page})=>{
  const posts=await fixtures(page);
  await page.goto("/library/upgrades?view=upgrade-assets");
  const work=page.getByLabel("作品",{exact:true}), range=page.getByRole("combobox",{name:"洗版范围"});
  const goal=page.getByLabel("目标分辨率"), preview=page.getByRole("button",{name:"预览洗版"});
  await work.selectOption("tv-14");
  await expect(range).toHaveValue(""); await expect(goal).toHaveValue("");
  await expect(page.getByText(/文件归属 ·/)).toHaveCount(0); await expect(preview).toBeDisabled();
  await range.selectOption("2"); await goal.selectOption("1080");
  await page.getByRole("radio",{name:/指定集/}).check();
  await page.getByRole("checkbox",{name:"合成样例-2.strm"}).check();
  await expect(preview).toBeEnabled();
  await range.selectOption("0"); await expect(goal).toHaveValue("");
  await expect(page.getByRole("radio",{name:/指定集 · 已选 0 集/})).not.toBeChecked();
  await expect(preview).toBeDisabled(); await page.getByLabel("动态范围").selectOption("SDR");
  await preview.click();
  await expect.poll(()=>posts.length).toBe(1);
  expect(posts[0]).toMatchObject({path:"/api/v1/upgrade-runs",body:{scopeMode:"season",policy:{season:0,resolution:null}}});
  await range.selectOption("all"); await expect(goal).toHaveValue(""); await expect(preview).toBeDisabled();
  await expect(page.getByRole("radio",{name:"全剧已入库 · 3 集"})).toBeChecked();
  await goal.selectOption("720"); await preview.click();
  await expect.poll(()=>posts.length).toBe(2);
  expect(posts[1]).toMatchObject({body:{scopeMode:"all",policy:{season:null,resolution:720}}});
  await range.selectOption(""); await expect(preview).toBeDisabled();
  await work.selectOption("tv-15"); await expect(range).toHaveValue("1"); await expect(goal).toHaveValue("");
  await range.selectOption(""); await page.reload(); await expect(range).toHaveValue("");
  await work.selectOption("tv-16"); await expect(range).toHaveValue("");
  await page.goto("/library/upgrades?work=tv-15&season=91"); await expect(range).toHaveValue(""); await expect(preview).toBeDisabled();
  expect(posts).toHaveLength(2);
});

// Release the old response from the native input event itself, not after the
// next route has committed. WebKit can deliver the response before React's
// change handler or passive unmount cleanup (the original regression).
for (const scenario of ["bound-season", "global-season", "global-work"] as const) {
  test(`旧预览响应与原生选择事件交错，保留新范围 ${scenario}`, async ({page}) => {
    const posts=await fixtures(page);
    const bound=scenario === "bound-season";
    if (bound) {
      await page.goto("/library/draft-scope");
      await expect(page.getByRole("link",{name:"洗版",exact:true})).toHaveAttribute("href","/library/draft-scope/wash?flow=manual&season=2");
      await page.getByRole("link",{name:"洗版本季"}).first().click();
    } else {
      await page.goto("/library/upgrades?view=upgrade-assets&work=tv-14&season=0");
    }
    const range=page.getByRole("combobox",{name:"洗版范围"});
    const work=page.getByRole("combobox",{name:"作品",exact:true});
    const goal=page.getByLabel("目标分辨率");
    await expect(range).toHaveValue("0");
    let finish!:()=>void; const delayed=new Promise<void>(resolve=>{finish=resolve;});
    const oldDetailReads:string[]=[];
    page.on("request", request => { if (new URL(request.url()).pathname.endsWith("/upgrade-runs/old-result")) oldDetailReads.push(request.url()); });
    await page.route("**/api/v1/upgrade-runs", async r => {
      posts.push({path:new URL(r.request().url()).pathname,body:r.request().postDataJSON()});
      if (posts.length === 1) { await delayed; await r.fulfill({json:{id:"old-result",version:1}}); }
      else await r.fulfill({json:{id:"new-result",version:1}});
    });
    await page.route("**/api/v1/upgrade-runs/new-result",r=>r.fulfill({json:{id:"new-result",state:"preview",version:1,items:[],writesEnabled:false,acquisitionEnabled:false}}));
    await goal.selectOption("1080");
    const pending=page.waitForRequest(r=>r.url().endsWith("/upgrade-runs")&&r.method()==="POST");
    await page.getByRole("button",{name:"预览洗版"}).click(); await pending;
    const settled=page.waitForResponse(r=>r.url().endsWith("/upgrade-runs")&&r.request().method()==="POST");
    await page.exposeFunction("releasePreviewAtChange",finish);
    const change=scenario === "global-work" ? work : range;
    await change.evaluate(el=>el.addEventListener("input",()=>{
      void (window as Window & {releasePreviewAtChange?:()=>Promise<void>}).releasePreviewAtChange?.();
    },{once:true,capture:true}));
    await change.selectOption(scenario === "global-work" ? "tv-15" : "2");
    await settled;
    await expect(range).toHaveValue(scenario === "global-work" ? "1" : "2");
    if (scenario === "global-work") await expect(work).toHaveValue("tv-15");
    await expect(goal).toHaveValue("");
    await expect(page).not.toHaveURL(/run=old-result/);
    await expect(page.getByRole("button",{name:"预览洗版"})).toBeDisabled();
    await goal.selectOption("720");
    await page.getByRole("button",{name:"预览洗版"}).click();
    await expect(page).toHaveURL(/run=new-result/);
    await expect(page.getByText("当前仅可核对候选，替换已暂停。")).toBeVisible();
    expect(oldDetailReads).toEqual([]);
    expect(posts).toMatchObject([
      {path:"/api/v1/upgrade-runs",body:{scopeMode:"season",policy:{season:0,resolution:1080,tmdbId:14,autoAcquire:false,autoReplace:false}}},
      {path:"/api/v1/upgrade-runs",body:{scopeMode:"season",policy:{season:scenario === "global-work" ? 1 : 2,resolution:720,tmdbId:scenario === "global-work" ? 15 : 14,autoAcquire:false,autoReplace:false}}},
    ]);
  });
}

test("离开旧预览后迟到的响应不劫持浏览器后退",async({page})=>{
  await fixtures(page);
  await page.goto("/library/draft-scope");
  await page.getByRole("link",{name:"洗版",exact:true}).click();
  await page.getByLabel("目标分辨率").selectOption("1080");
  let finish!:()=>void; const delayed=new Promise<void>(resolve=>{finish=resolve;});
  await page.route("**/api/v1/upgrade-runs",async r=>{await delayed; await r.fulfill({json:{id:"abandoned-preview",version:1}});});
  const pending=page.waitForRequest(r=>r.url().endsWith("/upgrade-runs")&&r.method()==="POST");
  await page.getByRole("button",{name:"预览洗版"}).click(); await pending;
  const settled=page.waitForResponse(r=>r.url().endsWith("/upgrade-runs")&&r.request().method()==="POST");
  await page.exposeFunction("releasePreviewAtPop",finish);
  await page.evaluate(()=>window.addEventListener("popstate",()=>{
    void (window as Window & {releasePreviewAtPop?:()=>Promise<void>}).releasePreviewAtPop?.();
  },{once:true,capture:true}));
  await page.goBack(); await settled;
  await expect(page).toHaveURL(/\/library\/draft-scope$/);
  await expect(page.getByRole("heading",{name:"合成季集样例",exact:true})).toBeVisible();
  await page.getByRole("link",{name:"洗版",exact:true}).click();
  await expect(page.getByLabel("目标分辨率")).toHaveValue("");
  await expect(page).not.toHaveURL(/run=abandoned-preview/);
});

test("已暂停规则即使该季当前空库，也只更新原季规则",async({page})=>{
  await fixtures(page); const saved: unknown[]=[];
  await page.route("**/api/v1/upgrade-rules",r=>r.fulfill({json:[{
    id:"stored-season",version:7,enabled:0,state:"paused",policy:{
      kind:"tv",tmdbId:15,season:2,resolution:1080,dynamic:[],hours:24,codec:"H.265",
    },
  }]}));
  await page.route("**/api/v1/upgrade-rules/stored-season",r=>{
    saved.push([r.request().method(),r.request().postDataJSON()]);
    return r.fulfill({json:{id:"stored-season",version:8}});
  });
  await page.goto("/library/upgrades?view=upgrade-rules");
  await page.getByRole("button",{name:"编辑规则"}).click();
  const range=page.getByRole("combobox",{name:"洗版范围"});
  await expect(range).toBeDisabled(); await expect(range).toHaveValue("2");
  await page.getByLabel("检查间隔").selectOption("12");
  await page.getByRole("button",{name:"保存规则"}).click();
  await expect.poll(()=>saved.length).toBe(1);
  expect(saved[0]).toEqual(["PATCH",expect.objectContaining({version:7,enabled:false,policy:expect.objectContaining({
    season:2,tmdbId:15,hours:12,resolution:1080,codec:"H.265",autoAcquire:false,autoReplace:false,
  })})]);
  await page.goto("/library/upgrades?work=tv-15&season=2");
  await expect(range).toHaveValue(""); await expect(range.getByRole("option",{name:"第 2 季"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"预览洗版"})).toBeDisabled();
});

test("从作品直接按本季或整剧预览，保留来源、只发布明确预览请求", async ({page}, info) => {
  const posts = await fixtures(page);
  const unexpected: string[] = [];
  page.on("request", request => { if (new URL(request.url()).pathname.startsWith("/api/v1/wash/")) unexpected.push(request.url()); });
  await page.goto("/library/draft-scope?query=收藏");
  await page.getByRole("link", {name:"洗版",exact:true}).click();
  const season = page.getByRole("combobox", {name:"洗版范围"});
  const goal = page.getByLabel("目标分辨率");
  await expect(season).toHaveValue("2");
  await expect(page.getByRole("heading",{name:"合成季集样例 · 洗版"})).toBeVisible();
  await expect(page.getByRole("combobox",{name:"作品",exact:true})).toHaveCount(0);
  await expect(page.getByRole("group",{name:"洗版视图"})).toHaveCount(0);
  await goal.selectOption("1080");
  await expect(page.getByRole("button",{name:"预览洗版"})).toBeEnabled();
  await season.selectOption("all");
  await expect(goal).toHaveValue("");
  await goal.selectOption("720");
  await expect(page.getByRole("radio",{name:"全剧已入库 · 3 集"})).toBeChecked();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const shot = info.outputPath("title-wash.png");
  await page.screenshot({path:shot});
  await info.attach("按作品洗版",{path:shot,contentType:"image/png"});
  await page.route("**/api/v1/upgrade-runs", r => {
    posts.push({path:new URL(r.request().url()).pathname,body:r.request().postDataJSON()});
    return r.fulfill({json:{id:"scoped-preview",state:"preview"}});
  });
  await page.route("**/api/v1/upgrade-runs/scoped-preview", r => r.fulfill({
    json:{id:"scoped-preview",state:"preview",version:1,items:[],writesEnabled:false,acquisitionEnabled:false}}));
  await page.getByRole("button",{name:"预览洗版"}).click();
  await expect(page.getByText("当前仅可核对候选，替换已暂停。")).toBeVisible();
  const back = page.getByRole("link",{name:"返回作品详情"});
  await expect(back).toHaveAttribute("href","/library/draft-scope?query=%E6%94%B6%E8%97%8F");
  await back.click();
  await expect(page.getByRole("heading",{name:"合成季集样例",exact:true})).toBeVisible();
  expect(posts).toEqual([{path:"/api/v1/upgrade-runs",body:expect.objectContaining({scopeMode:"all",policy:expect.objectContaining({
    kind:"tv",tmdbId:14,season:null,resolution:720,autoAcquire:false,autoReplace:false})})}]);
  expect(unexpected).toEqual([]);
});

test("中心默认规则，新建和编辑未保存拦截、取消及浏览器返回",async({page})=>{
  const posts=await fixtures(page);
  await page.route("**/api/v1/upgrade-rules", r=>r.fulfill({json:[{
    id:"scope-rule",version:3,enabled:0,policy:{kind:"tv",tmdbId:14,season:2,hours:24,resolution:1080,dynamic:[]}
  }]}));
  await page.route("**/api/v1/upgrade-runs/page?**", r=>r.fulfill({json:{items:[],total:0}}));
  await page.goto("/library/upgrades");
  const rules=page.getByRole("button",{name:"长期规则",exact:true});
  const history=page.getByRole("button",{name:"执行记录",exact:true});
  await expect(rules).toHaveAttribute("aria-pressed","true");
  await history.click(); await rules.click(); // prior history entry is reachable using browser Back
  const edit=page.getByRole("button",{name:"编辑规则",exact:true});
  const interval=page.getByLabel("检查间隔");
  const guard=page.getByRole("dialog",{name:"有尚未保存的修改"});
  await edit.click();
  await interval.selectOption("12");
  await page.goBack();
  await expect(guard).toBeVisible();
  await guard.getByRole("button",{name:"继续编辑"}).click();
  await expect(interval).toHaveValue("12");
  await history.click(); await expect(guard).toBeVisible();
  await guard.getByRole("button",{name:"继续编辑"}).click();
  await page.getByRole("button",{name:"取消编辑"}).click();
  const local=page.getByRole("dialog",{name:"放弃规则修改？"});
  await expect(local).toBeVisible();
  await local.getByRole("button",{name:"取消",exact:true}).click();
  await expect(interval).toHaveValue("12");
  await interval.selectOption("24");
  await page.getByRole("button",{name:"取消编辑"}).click();
  await expect(local).toHaveCount(0);
  await page.getByRole("button",{name:"新建规则"}).click();
  await page.getByRole("combobox",{name:"作品",exact:true}).selectOption("tv-14");
  await history.click();
  await guard.getByRole("button",{name:"放弃修改并离开"}).click();
  await expect(history).toHaveAttribute("aria-pressed","true");
  await rules.click(); await expect(edit).toBeVisible();
  await expect(interval).toHaveCount(0);
  expect(posts).toEqual([]);
});

test("旧预览与绑定作品分开：伪造作品、季、运行参数不能授权或扩大预览",async({page})=>{
  const posts=await fixtures(page);
  await page.goto("/library/draft-scope/wash?flow=manual&work=tv-15&season=99&run=other");
  await expect(page.getByRole("heading",{name:"合成季集样例 · 洗版"})).toBeVisible();
  await expect(page.getByLabel("洗版范围")).toHaveValue("");
  await expect(page.getByRole("button",{name:"预览洗版"})).toBeDisabled();
  await page.route("**/api/v1/library/draft-scope",r=>r.fulfill({json:{
    id:"different-id",title:"另一部片",kind:"movie",tmdbId:99,episodes:[]}}));
  await page.reload();
  await expect(page.getByText("作品身份未核实")).toBeVisible();
  await expect(page.getByRole("button",{name:"预览洗版"})).toHaveCount(0);
  expect(posts).toEqual([]);
});

test("规则保存失败保留编辑与离开保护，成功只清除该草稿",async({page})=>{
  const commands:unknown[]=[]; const posts=await fixtures(page);
  const row={id:"test-r",version:2,enabled:0,policy:{kind:"tv",tmdbId:14,season:2,hours:24,resolution:1080,dynamic:[]}};
  await page.route("**/api/v1/upgrade-rules",r=>r.fulfill({json:[row]}));
  await page.route("**/api/v1/upgrade-rules/test-r", r=>{
    expect(r.request().method()).toBe("PATCH"); commands.push(r.request().postDataJSON());
    return commands.length===1?r.fulfill({status:409,json:{detail:"版本已变化"}}):r.fulfill({json:{id:"test-r",version:3}});
  });
  await page.goto("/library/upgrades");
  await page.getByRole("button",{name:"编辑规则"}).click();
  const interval=page.getByLabel("检查间隔"), save=page.getByRole("button",{name:"保存规则"}), history=page.getByRole("button",{name:"执行记录",exact:true});
  await interval.selectOption("12"); await save.click();
  await expect(page.getByRole("alert")).toBeVisible();
  await history.click();
  await page.getByRole("dialog",{name:"有尚未保存的修改"}).getByRole("button",{name:"继续编辑"}).click();
  await expect(interval).toHaveValue("12");
  await save.click(); await expect(page.getByRole("button",{name:"编辑规则"})).toBeVisible();
  await history.click(); await expect(history).toHaveAttribute("aria-pressed","true");
  await expect(page.getByRole("dialog",{name:"有尚未保存的修改"})).toHaveCount(0);
  expect(commands).toHaveLength(2); expect(posts).toEqual([]);
});
