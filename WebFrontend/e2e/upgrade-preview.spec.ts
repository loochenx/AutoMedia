import { expect, test } from "@playwright/test";
import type { components } from "../src/generated/api";
import { requestIdV4, serveLanHttp } from "./lanHttp";
import { installMobileFixtures } from "./mobileFixtures";

test("局域网 HTTP 可预览洗版，未核验前不能替换或下载", async ({ page, baseURL }) => {
  const gotoLan = await serveLanHttp(page, baseURL);
  await installMobileFixtures(page);
  const commands: Array<{ method: string; path: string; body: unknown }> = [];
  await page.route("**/api/v1/upgrade-*/**", async route => {
    if (route.request().method() === "GET") return route.fallback();
    const req = route.request();
    commands.push({ method: req.method(), path: new URL(req.url()).pathname, body: req.postDataJSON() });
    return route.fulfill({ status: 409, json: { detail: "测试中不允许写入" } });
  });
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [{
    id: "asset-a", path: "电影/测试电影/版本.strm", ownership: "system",
    identity: { kind: "movie", tmdb_id: 13, season: null },
  }] }));
  await page.route("**/api/v1/upgrade-runs?*", route => route.fulfill({ json: [] }));
  await page.route("**/api/v1/upgrade-runs", async route => {
    const req = route.request();
    commands.push({ method: req.method(), path: new URL(req.url()).pathname, body: req.postDataJSON() });
    return route.fulfill({ json: { id: "preview-a", version: 1 } });
  });
  await page.route("**/api/v1/upgrade-runs/preview-a", route => route.fulfill({ json: {
    id: "preview-a", version: 1, writesEnabled: false, state: "preview", rule_id: null,
    items: [{ id: "item-a", path: "版本.strm", candidate: "候选.mkv", file_id: "candidate-a",
      version_id: "version-a", reason: "upgrade", state: "review", stale: 0 }],
  } }));
  await gotoLan("/library/upgrades?view=upgrade-assets");
  expect(await page.evaluate(() => typeof crypto.randomUUID)).toBe("undefined");
  await page.getByLabel("作品").selectOption("movie-13");
  await page.getByLabel("目标分辨率").selectOption("2160");
  await page.getByRole("button", { name: "预览洗版" }).click();
  await expect(page.getByText("当前仅可核对候选，替换已暂停。")).toBeVisible();
  await expect(page.getByText("候选.mkv")).toBeVisible();
  await expect(page.getByRole("button", { name: "确认洗版" })).toHaveCount(0);
  expect(commands).toEqual([{
    method: "POST", path: "/api/v1/upgrade-runs",
    body: expect.objectContaining({ version: 0, operationId: expect.stringMatching(requestIdV4),
      policy: expect.objectContaining({ tmdbId: 13, autoAcquire: false }) }),
  }]);
});

test("个人旧文件的备选版本必须单独确认才会授权洗版", async ({ page }) => {
  await installMobileFixtures(page);
  const permissions: unknown[] = [];
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [{
    id: "asset-a", path: "电影/测试电影/在库.strm", ownership: "user",
    identity: { kind: "movie", tmdb_id: 13, season: null },
  }] }));
  await page.route("**/api/v1/upgrade-runs?*", route => route.fulfill({ json: [] }));
  await page.route("**/api/v1/upgrade-runs", route => route.fulfill({ json: { id: "preview-user", version: 1 } }));
  await page.route("**/api/v1/upgrade-runs/preview-user", route => route.fulfill({ json: {
    id: "preview-user", version: 1, writesEnabled: true, state: "preview", rule_id: null,
    items: [{ id: "item-user", path: "在库.strm", candidate: "推荐.mkv", file_id: "recommended",
      version_id: "version-user", reason: "upgrade", state: "review", stale: 0,
      current: { path: "在库.strm", size: 100000000, specs: { resolution: 1080 }, ownership: "user" },
      options: [
        { fileId: "recommended", path: "推荐.mkv", size: 200000000, specs: { resolution: 2160 }, reason: "upgrade", selectable: true },
        { fileId: "alternative", path: "备选.mkv", size: 190000000, specs: { resolution: 2160 }, reason: "upgrade", selectable: true },
      ] }],
  } }));
  await page.route("**/api/v1/upgrade-runs/preview-user/items/item-user/catalog-candidates", route => {
    expect(route.request().method()).toBe("GET");
    return route.fulfill({ json: { items: [{
      title: "目录候选 2160p", source: "模拟来源", specs: { resolution: 2160 }, reason: "upgrade",
    }] } });
  });
  await page.route("**/api/v1/upgrade-runs/preview-user/confirm", route => {
    permissions.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: { id: "preview-user", version: 2 } });
  });
  await page.goto("/library/upgrades?view=upgrade-assets");
  await page.getByLabel("作品").selectOption("movie-13");
  await page.getByLabel("目标分辨率").selectOption("2160");
  await page.getByRole("button", { name: "预览洗版" }).click();
  const comparison = page.getByRole("button", { name: "对比当前版本和 2 个候选" });
  const evidence = page.getByText(/来自文件名，未核验视频轨道/).first();
  await expect(comparison).toHaveAttribute("aria-expanded", "false");
  await expect(evidence).toBeHidden();
  await comparison.click();
  await expect(comparison).toHaveAttribute("aria-expanded", "true");
  await expect(evidence).toBeVisible();
  await comparison.press("Enter");
  await expect(comparison).toHaveAttribute("aria-expanded", "false");
  await expect(evidence).toBeHidden();
  await comparison.press("Space");
  await expect(evidence).toBeVisible();
  await page.getByText("查看资源库候选").click();
  await expect(page.getByText(/目录候选 2160p · 模拟来源/)).toBeVisible();
  expect(permissions).toEqual([]);
  await page.getByLabel("选择候选版本").selectOption("alternative");
  await expect(page.getByRole("button", { name: "确认洗版", exact: true })).toHaveCount(0);
  await page.getByLabel("允许替换播放入口，保留我提供的旧文件").check();
  expect(permissions).toEqual([]);
  await page.getByRole("button", { name: "确认洗版", exact: true }).click();
  await page.getByRole("dialog", { name: "确认洗版" }).getByRole("button", { name: "确认", exact: true }).click();
  await expect.poll(() => permissions).toEqual([{
    version: 1,
    operationId: expect.stringMatching(requestIdV4),
    items: [{ id: "item-user", fileId: "alternative", versionId: "version-user", confirmOwned: true }],
  }]);
});

test("单文件获取先核对再授权，丢回执仍沿用同一授权，不会替换原版", async ({ page }) => {
  await installMobileFixtures(page);
  let state = "";
  let transferCalls = 0;
  const requests: Array<{operationId:string;previewId:string}> = [];
  let receiptReads=0;
  let runSaves = 0;
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [{
    id: "asset-copy", path: "电影/测试电影/在库.strm", ownership: "system",
    identity: { kind: "movie", tmdb_id: 13, season: null },
  }] }));
  await page.route("**/api/v1/upgrade-runs?*", route => route.fulfill({ json: [] }));
  await page.route("**/api/v1/upgrade-runs", route => {
    runSaves += 1;
    return route.fulfill({ json: { id: "preview-copy", version: 1 } });
  });
  await page.route("**/api/v1/upgrade-runs/preview-copy", route => route.fulfill({ json: {
    id: "preview-copy", version: 1, writesEnabled: true, acquisitionEnabled: true, state: "preview", rule_id: null,
    policy: { kind: "movie", tmdbId: 13, resolution: 2160, hours: 24 },
    items: [{ id: "item-copy", asset_id: "asset-copy", path: "在库.strm",
      candidate: null, file_id: null, version_id: "version-copy", reason: "no_candidate",
      state: "search", stale: 0, acquisitions: state ? [{ id: "copy-a", state }] : [] }],
  } }));
  await page.route("**/api/v1/upgrade-runs/preview-copy/items/item-copy/catalog-candidates", route => route.fulfill({ json: {
    items: [
      { title: "候选 2160p", source: "资源库", specs: { resolution: 2160 }, reason: "upgrade", resourceId: "resource-good", canCheckFile: true },
      { title: "整包来源", source: "资源库", specs: {}, reason: "unknown", resourceId: "resource-pack", canCheckFile: false },
    ],
  } }));
  await page.route("**/api/v1/upgrade-runs/preview-copy/items/item-copy/acquisition-preview", route => {
    expect(route.request().postDataJSON()).toEqual({ resourceId: "resource-good" });
    return route.fulfill({ json: {
      previewId: "11111111-1111-4111-8111-111111111111", expiresAt: "2099-01-01T00:00:00Z",
      size: 200000000, name: "测试电影.2020.2160p.mkv",
    } });
  });
  await page.route("**/api/v1/upgrade-runs/preview-copy/items/item-copy/acquisition-confirm", route => {
    requests.push(route.request().postDataJSON());
    return route.abort("failed");
  });
  await page.route("**/api/v1/upgrade-runs/preview-copy/acquisition-operations/*", route=>{
    const u=new URL(route.request().url());
    expect(route.request().method()).toBe("GET");
    expect(u.pathname.split("/").at(-1)).toBe(requests[0].operationId);
    expect(u.searchParams.get("itemId")).toBe("item-copy");
    expect(u.searchParams.get("previewId")).toBe(requests[0].previewId);
    if(++receiptReads===1)return route.fulfill({status:404,json:{detail:"暂未找到"}});
    state="observe_only";
    return route.fulfill({json:{id:"copy-a",state:"authorized"}});
  });
  await page.route("**/api/v1/upgrade-runs/preview-copy/confirm", route => {
    transferCalls += 1;
    return route.fulfill({ status: 500, json: {} });
  });
  await page.goto("/library/upgrades?view=upgrade-assets");
  await page.getByLabel("作品").selectOption("movie-13");
  await page.getByLabel("目标分辨率").selectOption("2160");
  await page.getByRole("button", { name: "预览洗版" }).click();
  await page.getByText("查看资源库候选").click();
  const selector = page.getByLabel("选择要核对的来源");
  await expect(selector.getByRole("option", { name: /整包来源/ })).toHaveCount(0);
  await selector.selectOption("resource-good");
  await page.getByRole("button", { name: "核对文件", exact: true }).click();
  await expect(page.getByText("测试电影.2020.2160p.mkv")).toBeVisible();
  expect(requests).toEqual([]);
  await page.getByRole("button", { name: "获取这个文件，保留原版" }).click();
  await expect(page.getByText(/暂未收到授权回执/)).toBeVisible();
  await expect(page.getByRole("button",{name:"获取这个文件，保留原版"})).toHaveCount(0);
  await page.reload();
  await expect(page.getByText(/正在核对原请求，不会再次提交/)).toBeVisible();
  expect(receiptReads).toBeGreaterThanOrEqual(2);
  expect(requests).toHaveLength(1);
  expect(requests[0]).toMatchObject({ confirm: true, version: 1, operationId: expect.stringMatching(requestIdV4) });
  expect(transferCalls).toBe(0);
  await expect(page.getByRole("button", { name: "确认洗版", exact: true })).toHaveCount(0);
  state = "candidate";
  await expect(page.getByText("已核对候选，原版未替换。")).toBeVisible({timeout:10000});
  await page.getByRole("button", { name: "重新预览这个版本" }).click();
  await expect.poll(() => runSaves).toBe(2);
  expect(transferCalls).toBe(0);
});

test("同一分享的多集只产生一次批次授权，不自动替换任何原版", async ({ page }) => {
  await installMobileFixtures(page);
  let accepted = false, lookedUp=0;
  const calls: Array<{operationId:string;previewId:string}|string> = [];
  await page.route("**/api/v1/upgrade-assets", route=>route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-runs?*", route=>route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-runs/batch-demo", route=>route.fulfill({json:{
    id:"batch-demo",version:1,state:"preview",rule_id:null,writesEnabled:true,acquisitionEnabled:true,
    policy:{kind:"tv",tmdbId:123,season:1,resolution:2160,hours:24},
    items:[1,2].map(n=>({id:"item"+n,asset_id:"asset"+n,path:`第 ${n} 集.strm`,
      version_id:"v"+n,state:"search",reason:"no_candidate",stale:0,options:[],
      acquisitions:accepted?[{id:"batch-demo-receipt",state:"authorized"}]:[],
    })),
  }}));
  await page.route("**/api/v1/upgrade-runs/batch-demo/acquisition-groups", route=>route.fulfill({json:[
    {id:"g".repeat(64),title:"测试剧同分享",count:2},
  ]}));
  await page.route("**/api/v1/upgrade-runs/batch-demo/acquisition-group-preview", route=>{
    expect(route.request().postDataJSON()).toEqual({groupId:"g".repeat(64)});
    return route.fulfill({json:{
      previewId:"11111111-1111-4111-8111-111111111111",expiresAt:"2099-01-01T00:00:00Z",
      items:[{itemId:"item1",name:"第一集.2160p.mkv",size:2000000},{itemId:"item2",name:"第二集.2160p.mkv",size:2100000}],
    }});
  });
  await page.route("**/api/v1/upgrade-runs/batch-demo/acquisition-group-confirm", route=>{
    calls.push(route.request().postDataJSON());
    return route.abort("connectionreset");
  });
  await page.route("**/api/v1/upgrade-runs/batch-demo/acquisition-operations/*",route=>{
    const u=new URL(route.request().url());
    const sent=calls[0]; if(typeof sent!=="object")throw Error("missing authorization");
    expect(route.request().method()).toBe("GET");
    expect(u.pathname.split("/").at(-1)).toBe(sent.operationId);
    expect(u.searchParams.get("previewId")).toBe(sent.previewId);
    expect(u.searchParams.has("itemId")).toBe(false);
    if(++lookedUp===1)return route.fulfill({status:404,json:{detail:"暂未找到"}});
    accepted=true;
    return route.fulfill({json:{id:"batch-demo-receipt",state:"authorized"}});
  });
  await page.route("**/api/v1/upgrade-runs/batch-demo/confirm", route=>{
    calls.push("不应替换");
    return route.fulfill({status:500,json:{}});
  });
  await page.goto("/library/upgrades?run=batch-demo");
  await page.getByText("查找同一分享的多集文件", {exact:true}).click();
  await page.getByLabel("选择同分享候选").selectOption("g".repeat(64));
  await page.getByRole("button",{name:"核对整批文件"}).click();
  await expect(page.getByText("已核对 2 个文件")).toBeVisible();
  await page.getByText("查看逐集文件",{exact:true}).click();
  await expect(page.getByText(/第二集.2160p.mkv/)).toBeVisible();
  expect(calls).toEqual([]);
  await page.getByRole("button",{name:"获取 2 个文件，保留原版"}).click();
  await expect(page.getByText(/暂未收到授权回执/)).toBeVisible();
  await expect(page.getByLabel("选择同分享候选")).toHaveCount(0);
  await page.getByRole("button",{name:"核对整批授权"}).click();
  await expect(page.getByText("已授权获取，等待处理。原版保留。")).toHaveCount(2);
  expect(lookedUp).toBe(2);
  expect(calls).toEqual([{
    version:1,operationId:expect.stringMatching(requestIdV4),confirm:true,
    previewId:"11111111-1111-4111-8111-111111111111",
  }]);
  await expect(page.getByRole("button",{name:"确认洗版",exact:true})).toHaveCount(0);
});

test("核验轨道只排一个读取任务，成功后重新预览，不直接替换", async ({page}) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/upgrade-assets", route=>route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-runs?*", route=>route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-runs/tracks-demo", route=>route.fulfill({json:{
    id:"tracks-demo",version:1,state:"preview",rule_id:null,writesEnabled:true,trackInspectionEnabled:true,
    policy:{kind:"movie",tmdbId:123,resolution:2160,hours:24},
    items:[{id:"tracks-item",asset_id:"film",path:"测试电影.strm",version_id:"v",state:"review",
      reason:"upgrade",stale:0,current:{path:"测试电影.strm",size:100,specs:{resolution:1080},ownership:"system"},
      options:[{fileId:"candidate-f",path:"测试候选.mkv",size:100,specs:{resolution:2160},reason:"upgrade",selectable:true}],
    }],
  }}));
  let requests = 0;
  let replacements = 0;
  await page.route("**/api/v1/upgrade-runs/tracks-demo/items/tracks-item/inspect-tracks", route=>{
    requests+=1;
    expect(route.request().postDataJSON()).toMatchObject({
      version:1, operationId:expect.stringMatching(requestIdV4), candidateFileId:"candidate-f",
    });
    return route.fulfill({status:202,json:{jobId:"job:track-demo",deduplicated:false}});
  });
  await page.route("**/api/v1/jobs/job%3Atrack-demo", route=>route.fulfill({json:{id:"job:track-demo",state:"succeeded"}}));
  await page.route("**/api/v1/upgrade-runs/tracks-demo/confirm", route=>{
    replacements+=1; return route.fulfill({status:500,json:{}});
  });
  await page.goto("/library/upgrades?run=tracks-demo");
  await page.getByText("对比当前版本和 1 个候选").click();
  await page.getByLabel("选择候选版本").selectOption("candidate-f");
  await page.getByRole("button",{name:"核验当前版与所选候选"}).click();
  await expect(page.getByText("已核验轨道，重新预览可查看新证据。")).toBeVisible();
  await expect(page.getByRole("button",{name:"用新证据重新预览"})).toBeVisible();
  expect(requests).toBe(1);
  expect(replacements).toBe(0);
});

test("长期规则需确认自动操作，排除集随规则提交", async ({ page }) => {
  await installMobileFixtures(page);
  const commands: unknown[] = [];
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [{
    id: "episode-1", path: "剧集/测试剧/S01E01.strm", ownership: "system",
    identity: { kind: "tv", tmdb_id: 13, season: 1 },
  }] }));
  await page.route("**/api/v1/upgrade-capabilities", route => route.fulfill({
    json: { automaticAcquisition: true, automaticReplacement: true },
  }));
  await page.route("**/api/v1/upgrade-rules*", route => {
    if (route.request().method() !== "POST") return route.fulfill({ json: [] });
    commands.push(route.request().postDataJSON());
    return route.fulfill({ json: { id: "rule-a", version: 1 } });
  });
  await page.goto("/library/upgrades");
  await expect(page.getByRole("button",{name:"启用长期检查"})).toHaveCount(0);
  await page.getByRole("button",{name:"长期规则",exact:true}).click();
  await page.getByRole("button",{name:"新建规则"}).click();
  await page.getByLabel("作品").selectOption("tv-13");
  await page.getByLabel("目标分辨率").selectOption("2160");
  await expect(page.getByLabel("执行方式")).toHaveValue("review");
  await page.getByLabel("执行方式").selectOption("both");
  await page.getByLabel("排除分集").fill("第一集");
  await expect(page.getByRole("button", { name: "启用长期检查" })).toBeDisabled();
  await page.getByLabel("排除分集").fill("s01e01");
  await page.getByRole("button", { name: "启用长期检查" }).click();
  const dialog = page.getByRole("dialog", { name: "启用长期自动规则" });
  await expect(dialog).toBeVisible();
  expect(commands).toEqual([]);
  await dialog.getByRole("button", { name: "取消" }).click();
  expect(commands).toEqual([]);
  await page.getByRole("button", { name: "启用长期检查" }).click();
  await dialog.getByRole("button", { name: "确认" }).click();
  await expect.poll(() => commands).toEqual([expect.objectContaining({
    enabled: true, policy: expect.objectContaining({
      autoAcquire: true, autoReplace: true, excludeEpisodes: ["S01E01"],
    }),
  })]);
});

test("长期规则目录命中只显示待核对入口", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [] }));
  await page.route("**/api/v1/upgrade-runs/scheduled-demo", route => route.fulfill({json:{
    id:"scheduled-demo",version:1,rule_id:"rule-demo",state:"preview",writesEnabled:false,items:[],
    policy:{kind:"tv",tmdbId:42,resolution:2160},
    catalogReview:{total:1,completedAt:"2026-12-17T08:00:00Z",
      needsReview:[{id:"resource-a",title:"同名结果仍需核对"}]},
  }}));
  await page.goto("/library/upgrades?run=scheduled-demo");
  const result = page.getByText("目录检索 · 1 条结果", {exact:true});
  await expect(result).toBeVisible();
  const link = page.getByRole("link",{name:"同名结果仍需核对"});
  await expect(link).toBeHidden();
  await result.click();
  await expect(link).toHaveAttribute("href","/resources/resource-a");
  await expect(page.getByRole("button",{name:"确认洗版"})).toHaveCount(0);
});

test("批次详情把 STRM 交付和待选候选分开显示", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({json:[]}));
  await page.route("**/api/v1/storage/resources?*", route => route.fulfill({json:{items:[
    {id:"batch-demo",state:"completed",path:"同分享测试批次",files:2,tasks:1},
  ],total:1}}));
  await page.route("**/api/v1/transfers/batch-demo", route=>route.fulfill({json:{
    summary:{files:2,subscriptionRequests:1,subscriptionDelivered:1,
      upgradeRequests:1,upgradeCandidates:1,upgradeReview:0,upgradeDelivered:0,truncated:false},
    items:[{id:"one",path:"批次/第1集.mkv",state:"delivered"},{id:"two",path:"批次/第2集.mkv",state:"candidate"}],
    linked:[{id:"task-a",season:1,episode:1,state:"completed",failure_code:null,delivery_receipt_id:"receipt-a"}],
    upgradeMembers:[{item_id:"item-b",run_id:"run-demo",asset_path:"第2集.strm",file_path:"第2集.mkv",
      outcome:"candidate",state:"candidate",receipt_id:null}],
  }}));
  await page.goto("/resources");
  await page.getByRole("link",{name:"获取记录",exact:true}).click();
  await page.getByRole("link",{name:"查看批次详情",exact:true}).click();
  await expect(page.getByText("第 1 季第 1 集 · 已交付，有 STRM 回执")).toBeVisible();
  await expect(page.getByText("· 候选待选，未换版",{exact:false})).toBeVisible();
  await expect(page.getByRole("link",{name:"第2集.strm"})).toHaveAttribute("href","/library/upgrades?run=run-demo&item=item-b");
  await expect(page.getByText("云端文件 2 个 · 入库回执 1 项")).toBeVisible();
  await expect(page.getByText("batch-demo",{exact:true})).toBeHidden();
  await page.getByText("批次标识",{exact:true}).click();
  await expect(page.getByText("batch-demo",{exact:true})).toBeVisible();
});

test("只有尚未执行的换版可取消，按钮确认后才发请求", async ({ page }) => {
  await installMobileFixtures(page);
  let cancelled = false;
  await page.route("**/api/v1/upgrade-assets", route=>route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-runs/cancel-demo", route=>route.fulfill({json:{
    id:"cancel-demo",version:2,state:cancelled?"cancelled":"authorized",rule_id:null,writesEnabled:true,
    policy:{kind:"movie",tmdbId:42,resolution:2160},
    items:[{id:"ready-plan",asset_id:"asset-a",path:"尚未执行.strm",version_id:"v",stale:0,
      state:cancelled?"cancelled":"authorized",reason:"upgrade",cancellablePlanVersion:cancelled?null:1}],
  }}));
  await page.route("**/api/v1/organize-plans/ready-plan/cancel", route=>{
    expect(route.request().postDataJSON()).toEqual(expect.objectContaining({version:1}));
    cancelled=true;
    return route.fulfill({json:{id:"ready-plan",version:2,state:"cancelled"}});
  });
  await page.goto("/library/upgrades?run=cancel-demo");
  await page.getByRole("button",{name:"取消换版",exact:true}).click();
  const dialog=page.getByRole("dialog",{name:"取消尚未执行的换版"});
  await expect(dialog.getByText("保留原版和候选文件。已经开始的操作不能取消。")).toBeVisible();
  expect(cancelled).toBe(false);
  await dialog.getByRole("button",{name:"取消换版",exact:true}).click();
  await expect.poll(()=>cancelled).toBe(true);
  await expect(page.getByRole("button",{name:"取消换版",exact:true})).toHaveCount(0);
});

test("历史资产须逐文件核验；恢复资格可撤销，丢回执不重复授权", async ({ page }) => {
  await installMobileFixtures(page);
  type Receipt = components["schemas"]["AssetAuthorityReceipt"];
  const scope = "restore_only" as const;
  const path = (n: number) => `剧集/第一季/E0${n}.strm`;
  const asset = (episode: number, version: number | null, state?: Receipt["state"]) => ({
    id: `asset-${episode}`, versionId: `asset-${episode}`, bindingVersion: version,
    canBind: version !== null && state !== "granted", canRevoke: state === "granted",
    ownership: "unknown", hasReceipt: episode !== 2, grantState: state, grantScope: state ? scope : undefined,
    path: path(episode), identity: {kind: "tv", tmdb_id: 11, season: 1, episode},
  });
  const files = [asset(1, 7), asset(2, 1), asset(3, null)];
  const writes: Array<{ action: string; id: string; body: unknown }> = [];
  const previews: string[] = [], receiptReads: string[] = [];
  const events = new Map<string, Receipt>();
  await page.route("**/api/v1/upgrade-capabilities", r => r.fulfill({
    json: {automaticAcquisition: false, automaticReplacement: false},
  }));
  await page.route("**/api/v1/upgrade-assets", r => r.fulfill({json: files}));
  await page.route("**/api/v1/upgrade-assets/**", async r => {
    const req = r.request();
    const [id, action, op] = new URL(req.url()).pathname.slice("/api/v1/upgrade-assets/".length).split("/");
    if (action === "binding-operations" && req.method() === "GET") {
      receiptReads.push(op);
      const receipt = events.get(op);
      return r.fulfill(receipt?.assetId === id ? {json: receipt} : {status: 404, json: {}});
    }
    expect(req.method()).toBe("POST");
    const file = files.find(a => a.id === id);
    if (!file || file.bindingVersion === null) throw Error("read-only or unselected asset: " + id);
    const body = req.postDataJSON();
    if (action === "binding-preview") {
      expect(body).toEqual({versionId: id, version: file.bindingVersion, scope});
      previews.push(id);
      const episode = file.identity.episode;
      const preview: components["schemas"]["AssetAuthorityPreview"] = {
        previewId: "preview-" + id, assetId: id, version: file.bindingVersion, scope,
        expiresAt: "2099-01-01T00:00:00Z", title: "测试剧", season: 1, episode,
        evidenceSource: file.hasReceipt ? "delivery_receipt" : "user_verified_file",
        receiptVerified: file.hasReceipt, path: file.path, remotePath: `/cloud/E0${episode}.mkv`,
      };
      return r.fulfill({json: preview});
    }
    writes.push({action, id, body});
    expect(id).toBe("asset-1");
    expect(["bind", "revoke"]).toContain(action);
    expect(body).toEqual({versionId: id, version: file.bindingVersion, scope, confirm: true,
      operationId: expect.stringMatching(requestIdV4), ...(action === "bind" ? {previewId: "preview-asset-1"} : {})});
    expect(events.has(body.operationId)).toBe(false);
    const receipt: Receipt = {id: body.operationId, assetId: id, scope, version: file.bindingVersion + 1,
      state: action === "bind" ? "granted" : "revoked", updatedAt: "2027-01-01T00:00:00Z"};
    events.set(receipt.id, receipt);
    files[0] = asset(1, receipt.version, receipt.state);
    // The committed bind response is lost. The UI must GET its original receipt, never post a new bind.
    return action === "bind" ? r.abort("connectionreset") : r.fulfill({json: receipt});
  });
  await page.goto("/library/upgrades?view=upgrade-assets");
  await page.getByLabel("作品").selectOption("tv-11");
  await page.getByText("文件归属 · 3 项未核验").click();
  const row = (episode: number) => page.locator(".upgrade-row").filter({has: page.getByText(path(episode), {exact: true})});
  const button = (episode: number, name: string) => row(episode).getByRole("button", {name, exact: true});
  // Neither an old delivery receipt nor simply opening the list grants write permission.
  await expect(row(3).getByText("有交付回执 · 归属未核验")).toBeVisible();
  await expect(row(3).getByRole("button")).toHaveCount(0);
  await expect(page.getByRole("button", {name: "确认授权", exact: true})).toHaveCount(0);
  expect(previews).toEqual([]);
  await button(2, "核验并授权").click();
  await expect(row(2).getByText("/cloud/E02.mkv")).toBeVisible();
  await expect(row(2).getByText(/已核对单个云端文件和本地签名/)).toBeVisible();
  await button(2, "取消").click();
  await expect(button(2, "确认授权")).toHaveCount(0);
  await button(1, "核验并授权").click();
  await expect(row(1).getByText("/cloud/E01.mkv")).toBeVisible();
  await expect(row(1).getByText(/已核对原交付回执.*仅授予此文件的恢复资格/)).toBeVisible();
  expect(previews).toEqual(["asset-2", "asset-1"]);
  expect(writes).toEqual([]);
  await button(1, "确认授权").click();
  await expect(row(1).getByRole("alert")).toBeVisible();
  await expect(row(1).getByText("已登记恢复资格", {exact: true})).toHaveCount(0);
  await button(1, "查询本次回执").click();
  await expect(row(1).getByText("已登记恢复资格", {exact: true})).toBeVisible();
  await expect(page.getByText("文件归属 · 2 项未核验")).toBeVisible();
  expect(writes.map(w => [w.id, w.action])).toEqual([["asset-1", "bind"]]);
  const [grant] = events.values();
  expect(receiptReads).toEqual([grant.id]);
  expect(grant).toMatchObject({assetId: "asset-1", version: 8, state: "granted", scope});
  await button(1, "撤销授权").click();
  await button(1, "取消").click();
  expect(writes).toHaveLength(1);
  await button(1, "撤销授权").click();
  await button(1, "确认撤销").click();
  await expect(row(1).getByText("授权已撤销", {exact: true})).toBeVisible();
  await expect(page.getByText("文件归属 · 3 项未核验")).toBeVisible();
  expect(writes.map(w => [w.id, w.action])).toEqual([["asset-1", "bind"], ["asset-1", "revoke"]]);
  expect(Array.from(events.values()).map(e => [e.version, e.state])).toEqual([[8, "granted"], [9, "revoked"]]);
});

test("取消最后一集不会把洗版范围扩大为全剧", async ({ page }) => {
  await installMobileFixtures(page);
  const submitted: unknown[] = [];
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [1, 2].map(episode => ({
    id: "asset-" + episode, path: "测试剧 S01E0" + episode + ".strm", ownership: "system",
    identity: { kind: "tv", tmdb_id: 42, season: 1, episode },
  })) }));
  await page.route("**/api/v1/upgrade-runs", route => {
    submitted.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: { detail: "测试仅核对请求范围" } });
  });
  await page.goto("/library/upgrades?view=upgrade-assets");
  await page.getByLabel("作品").selectOption("tv-42");
  await page.getByLabel("目标分辨率").selectOption("2160");
  await page.getByRole("radio", { name: /指定集/ }).check();
  const first = page.getByRole("checkbox", { name: "测试剧 S01E01.strm" });
  const preview = page.getByRole("button", { name: "预览洗版" });
  await first.check();
  await first.uncheck();
  await expect(page.getByRole("radio", { name: "指定集 · 已选 0 集" })).toBeChecked();
  await expect(preview).toBeDisabled();
  expect(submitted).toHaveLength(0);
  await first.check();
  await preview.click();
  await expect.poll(() => submitted.length).toBe(1);
  expect(submitted[0]).toEqual(expect.objectContaining({ scopeMode: "selected", assets: ["asset-1"] }));
});

test("从计划记录打开具体项目，刷新仍定位且不提交", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-runs/page?*", route => route.fulfill({json:{items:[{
    id:"stored-run",state:"preview",createdAt:"2026-12-17T00:00:00Z",title:"保存的计划",
    ruleId:null,kind:"movie",tmdbId:21,season:null,items:1,delivered:0,skipped:0,review:1,uncertain:0,
  }],total:1,newer:null,older:null}}));
  let writes = 0;
  await page.route("**/api/v1/upgrade-runs/stored-run", route => {
    if (route.request().method() !== "GET") writes++;
    return route.fulfill({json:{
      id:"stored-run",state:"preview",version:1,writesEnabled:false,items:[
        {id:"stored-item",path:"保留证据.strm",state:"review",reason:"upgrade",stale:0},
      ],
    }});
  });
  await page.goto("/library/upgrades?view=upgrade-runs");
  await page.getByRole("button",{name:"查看计划"}).click();
  await expect(page).toHaveURL(/run=stored-run/);
  await page.reload();
  await expect(page.getByText("保留证据.strm")).toBeVisible();
  await page.goto("/library/upgrades?run=stored-run&item=stored-item");
  await expect(page.locator("#upgrade-item-stored-item")).toBeFocused();
  expect(writes).toBe(0);
});

test("编辑长期规则复用版本，保留高级限制，不启动手动洗版",async({page})=>{
  await installMobileFixtures(page);
  const calls: Array<{method:string,body:unknown}> = [];
  await page.route("**/api/v1/upgrade-assets",route=>route.fulfill({json:[{
    id:"episode-4",path:"剧集/已有剧/S02E04.strm",ownership:"system",
    identity:{kind:"tv",tmdb_id:21,season:2},
  }]}));
  await page.route("**/api/v1/upgrade-rules",route=>route.fulfill({json:[{
    id:"rule-existing",enabled:0,version:7,state:"paused",
    policy:{kind:"tv",tmdbId:21,season:2,resolution:null,dynamic:["HDR","DV"],hours:24,
      codec:"H.265",excludeEpisodes:["S02E05"],maxBytes:100000},
  }]}));
  await page.route("**/api/v1/upgrade-rules/rule-existing",route=>{
    calls.push({method:route.request().method(),body:route.request().postDataJSON()});
    return route.fulfill({json:{id:"rule-existing",version:8}});
  });
  await page.goto("/library/upgrades?view=upgrade-rules");
  await page.getByRole("button",{name:"编辑规则"}).click();
  await expect(page.getByRole("button",{name:"预览洗版"})).toHaveCount(0);
  await page.getByLabel("检查间隔").selectOption("12");
  await page.getByRole("button",{name:"保存规则"}).click();
  await expect.poll(()=>calls).toEqual([{method:"PATCH",body:expect.objectContaining({
    version:7,enabled:false,policy:expect.objectContaining({season:2,resolution:null,dynamic:["HDR","DV"],
      hours:12,codec:"H.265",excludeEpisodes:["S02E05"],maxBytes:100000,autoAcquire:false,autoReplace:false}),
  })}]);
});

test("规则检查断线后刷新只查原回执，定位去重后的计划而非最新手动记录",async({page})=>{
  await installMobileFixtures(page);
  const submissions:string[]=[];
  await page.route("**/api/v1/upgrade-assets",route=>route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-rules",route=>route.fulfill({json:[{
    id:"rule-demo",enabled:1,version:2,policy:{kind:"tv",tmdbId:99,season:1,hours:24},
  }]}));
  await page.route("**/api/v1/upgrade-rules/rule-demo/check",route=>{
    submissions.push(route.request().postDataJSON().operationId);return route.abort("connectionreset");
  });
  await page.route("**/api/v1/upgrade-rules/rule-demo/checks/*",route=>{
    expect(route.request().method()).toBe("GET");
    expect(new URL(route.request().url()).pathname.split("/").at(-1)).toBe(submissions[0]);
    return route.fulfill({json:{state:"checked",runId:"earlier-exact-plan",executionRunId:null}});
  });
  await page.route("**/api/v1/upgrade-runs/page?*",route=>route.fulfill({json:{
    items:[],total:0,newer:null,older:null,
  }}));
  await page.route("**/api/v1/upgrade-runs/earlier-exact-plan",route=>route.fulfill({json:{
    id:"earlier-exact-plan",state:"satisfied",items:[],version:1,writesEnabled:false,rule_id:"rule-demo",
  }}));
  await page.goto("/library/upgrades?view=upgrade-rules");
  await page.getByRole("button",{name:"立即检查"}).click();
  await expect(page.getByRole("button",{name:"查看本次结果"})).toBeVisible();
  await page.reload();
  await page.getByRole("button",{name:"查看本次结果"}).click();
  await expect(page).toHaveURL(/run=earlier-exact-plan/);
  await expect(page.getByRole("heading",{name:"已达标 · 0 项"})).toBeVisible();
  expect(submissions).toHaveLength(1);
});
