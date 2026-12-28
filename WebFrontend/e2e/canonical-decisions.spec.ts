import {expect,test} from "@playwright/test";
import {installMobileFixtures} from "./mobileFixtures";

test("同一个待办从两个范围进入；刷新不写入；过期和已解决状态不再允许提交",async({page})=>{
  await installMobileFixtures(page);
  const writes:string[]=[];
  const queries:string[]=[];
  const row={id:"media:one",kind:"media",ownerId:"one",itemId:null,title:"测试 · S01E03",
    subscriptionId:"sub-a",season:1,episode:3,reason:"source_choice",updatedAt:"revision-1",cursor:"c-1"};
  let resolved=false;
  page.on("request",r=>{if(r.url().includes("/api/v1/") && ["POST","PATCH","DELETE","PUT"].includes(r.method()))writes.push(r.url());});
  await page.route("**/api/v1/jobs/summary",r=>r.fulfill({json:{decisionInbox:true,decisionDeepLinks:true,functions:{},modules:{},queue:{}}}));
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{decisionInbox:true,decisionDeepLinks:true,unread:0,items:[],conditions:[]}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>{
    const p=new URL(r.request().url()).searchParams;
    const hit=!resolved&&(!p.has("decisionId")||p.get("decisionId")===row.id);
    queries.push(p.toString());
    return r.fulfill({json:{items:hit?[row]:[],total:hit?1:0,nextCursor:null,asOf:"now"}});
  });
  await page.route("**/api/v1/tasks/one/candidates",r=>r.fulfill({json:[{
    id:"c",title:"本集候选",transferType:"magnet",linkCheckApplicable:false,
  }]}));
  await page.goto("/jobs?view=reviews");
  await expect(page).toHaveURL(/\/jobs\/inbox\?scope=resources/);
  await expect(page.getByRole("link",{name:"资源待确认"})).toHaveCount(0);
  const link=page.locator('a[data-decision-id="media:one"]');
  await expect(link).toHaveCount(1);
  const href=await link.getAttribute("href");
  await page.getByLabel("待办范围").selectOption("all");
  await expect(link).toHaveAttribute("href",href!);
  await link.click();
  await expect(page.getByRole("heading",{name:"选择资源 · 测试 · S01E03"})).toBeVisible();
  await page.reload();
  await page.getByRole("button",{name:"选择资源",exact:true}).click();
  await expect(page.getByRole("dialog",{name:"确认获取所选资源"})).toBeVisible();
  await page.getByRole("button",{name:"取消",exact:true}).click();
  expect(writes).toEqual([]);
  row.updatedAt="revision-2";
  await page.reload();
  await expect(page.getByRole("link",{name:"查看最新待办"})).toBeVisible();
  await expect(page.getByRole("button",{name:"选择资源"})).toHaveCount(0);
  await page.getByRole("link",{name:"查看最新待办"}).click();
  await expect(page.getByRole("button",{name:"选择资源"})).toBeVisible();
  resolved=true;
  await page.reload();
  await expect(page.getByText("这项待办已结束或不再需要处理")).toBeVisible();
  expect(queries.some(q=>new URLSearchParams(q).get("decisionId")===row.id)).toBe(true);
  expect(writes).toEqual([]);
});

test("原下载旧书签先核对订阅与集；不自动访问云盘或原下载目录",async({page})=>{
  await installMobileFixtures(page);
  await page.clock.install();
  const providerReads:string[]=[];
  const row={id:"media:one",kind:"media",ownerId:"one",itemId:null,title:"测试 · S01E03",
    subscriptionId:"sub-a",season:1,episode:3,reason:"original_transfer",updatedAt:"r1",cursor:"c1"};
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{decisionInbox:true,decisionDeepLinks:true,unread:0,items:[],conditions:[]}}));
  await page.route("**/api/v1/subscriptions/sub-a",r=>r.fulfill({json:{id:"sub-a",kind:"tv",tmdbId:10,episodes:[{season:1,episode:3,taskId:"one"}]}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>r.fulfill({json:{items:[row],total:1,nextCursor:null,asOf:"now"}}));
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)one$/i,r=>r.fulfill({json:{id:row.id,
    domainTaskId:row.ownerId,subscriptionId:"sub-a",episode:3,season:1,kind:"media_pipeline",title:"测试",state:"failed",error:{code:"transfer_timeout"}}}));
  await page.route("**/api/v1/tasks/*/transfer-files*",r=>{providerReads.push(r.request().url());return r.fulfill({json:{files:[]}});});
  await page.goto("/subscriptions/sub-a?episode=1x8&action=check-transfer&task=one");
  await expect(page.getByText("这项待办已结束或无法对应到本集")).toBeVisible();
  await page.goto("/subscriptions/sub-a?episode=1x3&action=check-transfer&task=one");
  await expect(page.getByRole("button",{name:"查询 115 目录"})).toBeVisible();
  await expect(page).toHaveURL(/jobs\/decisions\//);
  await page.reload();
  await expect(page.getByRole("button",{name:"查询 115 目录"})).toBeVisible();
  expect(providerReads).toEqual([]);
  await page.getByRole("button",{name:"查询 115 目录"}).click();
  await expect(page.getByText(/本次仅核对原目录/)).toBeVisible();
  await page.clock.fastForward(17000);
  await page.evaluate(() => {
    window.dispatchEvent(new Event("offline"));
    window.dispatchEvent(new Event("online"));
    window.dispatchEvent(new Event("focus"));
  });
  await page.clock.runFor(500);
  expect(providerReads).toHaveLength(1);
  expect(providerReads[0]).toContain("verify=true");
});

test("复制原生工作台链接不能改换分组或用过期快照打开编辑器",async({page})=>{
  await installMobileFixtures(page);
  const rows=[{id:"import:run-a:g1",kind:"import",ownerId:"run-a",itemId:"g1",title:"分组一",
    reason:"needs_identification",updatedAt:"current",cursor:"cursor"}];
  const domainReads:string[]=[];
  await page.route("**/api/v1/reviews/inbox?*",r=>r.fulfill({json:{items:rows,total:rows.length,nextCursor:null,asOf:"now"}}));
  await page.route("**/api/v1/temp-import/**",r=>{domainReads.push(r.request().url());return r.fulfill({json:{}});});
  for(const [group,stamp] of [["g2","current"],["g1","old"]]){
    await page.goto("/library/import?"+new URLSearchParams({run:"run-a",group,status:"needs_identification",pending:"import:run-a:g1",decisionAt:stamp}));
    await expect(page.getByRole("link",{name:"查看最新待办"})).toBeVisible();
  }
  rows.length=0;
  await page.reload();
  await expect(page.getByText("这项待办已结束或不再需要处理")).toBeVisible();
  expect(domainReads).toEqual([]);
});

test("待办区分本地记录、115 目录和本集文件，读取记录不访问云盘", async ({ page }) => {
  await installMobileFixtures(page);
  const rows = ["record", "prior_download", "files"].map((mode, i) => ({
    id: "media:" + mode, kind: "media", itemId: null, ownerId: mode,
    title: "示例剧集 · S01E0" + (i + 1), subscriptionId: "sub", season: 1, episode: i + 1,
    reason: i === 2 ? "original_file" : "original_transfer", transferReview: i === 2 ? null : mode,
    updatedAt: "version", cursor: "cursor-" + i,
  }));
  const unexpected: string[] = [];
  page.on("request", req => {
    if (req.url().includes("/api/v1/") && (req.method() !== "GET" || req.url().includes("/transfer-files"))) {
      unexpected.push(req.url());
    }
  });
  const flags = { decisionInbox: true, decisionDeepLinks: true };
  await page.route("**/api/v1/jobs/summary", r => r.fulfill({ json: { ...flags, functions: {}, modules: {}, queue: {} } }));
  await page.route("**/api/v1/notifications", r => r.fulfill({ json: { ...flags, unread: 0, items: [], conditions: [] } }));
  await page.route("**/api/v1/reviews/inbox?*", r => {
    const key = new URL(r.request().url()).searchParams.get("decisionId");
    const items = rows.filter(row => !key || row.id === key);
    return r.fulfill({ json: { items, total: items.length, nextCursor: null, asOf: "now" } });
  });
  await page.route("**/api/v1/tasks/prior_download/prior-file-preflight", r=>r.fulfill({
    json:{localCandidate:true,canImport:false,reasonCode:"original_account_unproven",reason:"账号证据缺失"}}));
  let received = false;
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: async (value: string) => { document.body.dataset.copiedPath = value; } },
    });
  });
  const path = "/下载/示例剧集/" + "S01-".repeat(16);
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)(record|prior_download)$/i, r => {
    const prior = r.request().url().endsWith("prior_download");
    const item = rows[prior ? 1 : 0];
    return r.fulfill({ json: { ...item, kind: "media_pipeline", domainTaskId: item.ownerId, state: "failed",
      error: { code: prior ? "identity_prior_acquisition_requires_reconciliation" : "provider_unconfirmed" },
      targetDir: "/工作目录", receiveDirectory: path, transferType: "share", providerReceiveId: received ? "receipt-7" : null, events: [] } });
  });
  await page.goto("/jobs/inbox");
  const card = page.locator("li.decision-item-card").first();
  await expect(card.getByText("原请求的处理结果未确认")).toBeVisible();
  await expect(page.getByRole("link", { name: "查看文件处理方式" })).toBeVisible();
  expect(await card.evaluate(el => el.getBoundingClientRect().height)).toBeLessThan(220);
  await card.getByRole("link", { name: "查看转存记录" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText(path)).toBeVisible();
  await expect(dialog.getByText("本地暂无记录")).toBeVisible();
  await expect(dialog.getByRole("button", {name:"刷新本地记录"})).toBeVisible();
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await expect(dialog.getByRole("button", { name: "查询 115 目录" })).toHaveCount(0);
  await dialog.getByRole("button", { name: "复制目标目录" }).click();
  await expect(page.locator("body")).toHaveAttribute("data-copied-path", path);
  received = true;
  await dialog.getByRole("button", { name: "刷新本地记录" }).click();
  await expect(dialog.getByText("receipt-7")).toBeVisible();
  await dialog.getByRole("link", { name: "查看任务详情" }).click();
  await expect(page).toHaveURL(/\/jobs\/media%3Arecord$/i);
  await expect(dialog).toHaveCount(0);
  await expect(page.getByText(path)).toBeVisible();
  await page.getByRole("link", { name: "返回待办" }).click();
  await page.getByRole("link", { name: "查看旧文件记录" }).click();
  await expect(dialog.getByText(/无法确认原下载账号/)).toBeVisible();
  await expect(dialog.getByRole("button", { name: "核验历史文件" })).toHaveCount(0);
  expect(unexpected).toEqual([]);
});


test("待核实记录单独计数并可从空待办打开", async ({page}) => {
  await installMobileFixtures(page);
  const unsafe: string[] = [];
  page.on("request", req => {
    if (req.url().includes("/api/v1/") && (req.method() !== "GET" || req.url().includes("/transfer-files")))
      unsafe.push(req.url());
  });
  const flags = {decisionInbox: true, decisionDeepLinks: true};
  await page.route("**/api/v1/jobs/summary", r => r.fulfill({json: {
    ...flags, functions: {}, modules: {}, queue: {}, watchFunctions: {transfer: 1},
  }}));
  await page.route("**/api/v1/reviews/inbox?*", r => r.fulfill({json: {items: [], total: 0, nextCursor: null, asOf: "now"}}));
  const old={id:"media:old",kind:"media_pipeline",module:"media",title:"待核实剧集",state:"failed",watchReason:"record",
    error:{code:"provider_unconfirmed",message:"请核对原请求并重新提交"},events:[],historicalTransfer:true,transferState:"failed"};
  await page.route(/\/api\/v1\/jobs\/media(?:%3A|:)old$/i,r=>r.fulfill({json:old}));
  await page.route("**/api/v1/jobs/*/transfer-facts",r=>r.fulfill({json:{scope:"request",submission:"accepted",reason:"response",cloud:"unknown",fileIdentity:"unknown",inventory:"missing"}}));
  await page.route("**/api/v1/jobs/*/transfer-observations",r=>r.fulfill({json:{availability:"unbound"}}));
  await page.route("**/api/v1/jobs?*", r => {
    const watch = new URL(r.request().url()).searchParams.get("disposition") === "watch";
    return r.fulfill({json: {items: watch ? [old] : [], nextCursor: null}});
  });
  await page.goto("/jobs/inbox");
  await page.getByRole("link", {name: "查看转存记录 · 1"}).click();
  const row = page.locator("article.job-card").filter({hasText:"待核实剧集"});
  await expect(page.getByRole("button", {name:"转存记录 1",pressed:true})).toBeVisible();
  await expect(row.getByRole("button", {name:"待核实剧集 转存记录"})).toBeVisible();
  // Per-record evidence, not a generic explanation that would conflate
  // a protected transfer with an unselectable search result.
  await expect(row.getByText(old.error.message)).toHaveCount(0);
  await expect(page.getByText("查看记录不会重新下载。",{exact:true})).toBeVisible();
  await expect(page.getByRole("button", {name: "重试"})).toHaveCount(0);
  await row.getByRole("button",{name:"待核实剧集 转存记录"}).click();
  const facts=page.getByRole("region",{name:"核实结果"});await expect(facts).toBeVisible();
  for(const value of ["115 已受理","结果未确认","归属未确认","缺集"]) await expect(facts.getByText(value,{exact:true})).toBeVisible();
  await expect(page.getByText(old.error.message)).toHaveCount(0);
  await expect(page.getByRole("button",{name:"查询本条 115 状态"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"重试"})).toHaveCount(0);
  expect(unsafe).toEqual([]);
});

test("待办按实际清单分流；打开换源方案只读且保留排除证据",async({page})=>{
  await installMobileFixtures(page);
  const make=(id:string,episode:number,evidence:string)=>({id:"media:"+id,kind:"media",itemId:null,
    ownerId:id,title:"测试 · S01E"+String(episode).padStart(2,"0"),subscriptionId:"sub-a",season:1,episode,
    reason:"original_file",fileEvidence:evidence,updatedAt:"revision-1",cursor:id});
  const rows=[make("wrong",8,"excludes_episode"),make("truncated",36,"incomplete_manifest")];
  const network:string[]=[];
  const flags={decisionInbox:true,decisionDeepLinks:true};
  await page.route("**/api/v1/jobs/summary",r=>r.fulfill({json:{...flags,functions:{},modules:{},queue:{}}}));
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{...flags,unread:0,items:[],conditions:[]}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>{
    const key=new URL(r.request().url()).searchParams.get("decisionId");
    const items=rows.filter(x=>!key||x.id===key);
    return r.fulfill({json:{items,total:items.length,nextCursor:null,asOf:"now"}});
  });
  page.on("request",r=>{if(r.url().includes("/api/v1/")&&(r.method()!=="GET"||r.url().includes("verify=true")))
    network.push(r.method()+" "+r.url());});
  await page.route("**/api/v1/tasks/*/transfer-files",r=>{
    const wrong=r.request().url().includes("/wrong/");
    return r.fulfill({json:{files:wrong?[{fileId:"other",name:"测试.S01E07.mkv",size:100}]:[],
      recovery:{taskId:wrong?"wrong":"truncated",taskVersion:"revision-1",transferId:"x",transferVersion:"r2",
        status:"blocked",reason:wrong?"本批没有本集":"原下载清单不完整",reasonCode:wrong?"no_matching_file":"manifest_truncated",
        canReplaceSource:wrong,canRecheckFiles:!wrong,confirmableFileIds:[]}}});
  });
  await page.goto("/jobs/inbox");
  await expect(page.getByRole("link",{name:"查看原下载清单"})).toBeVisible();
  const origin=page.getByRole("link",{name:"查看补集方案"});
  await origin.click();
  await expect(page.getByRole("button",{name:"换源补集"})).toBeVisible();
  await expect(page.getByRole("button",{name:"确认用于本集"})).toHaveCount(0);
  await expect(page.getByText("测试.S01E07.mkv",{exact:false})).toBeHidden();
  await page.getByText("查看原文件（1）").click();
  await expect(page.getByText("测试.S01E07.mkv",{exact:false})).toBeVisible();
  await page.getByRole("link",{name:"返回待办"}).click();
  await expect(origin).toBeFocused();
  await page.getByRole("link",{name:"查看原下载清单"}).click();
  await expect(page.getByRole("button",{name:"从 115 核对文件"})).toBeVisible();
  await expect(page.getByRole("button",{name:"换源补集"})).toHaveCount(0);
  expect(network).toEqual([]);
});
