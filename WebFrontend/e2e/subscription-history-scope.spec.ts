import { expect, test } from "@playwright/test";
import { existingSubscription, installMobileFixtures } from "./mobileFixtures";

const reason = "旧版转存结果未核实，不会重复补集";

test("缺集记录可筛选、可定位；历史日期不完整时区分已入库与已确认播出", async ({ page }) => {
  await installMobileFixtures(page);
  let writes = 0;
  page.on("request", request => {
    if (request.method() !== "GET" && new URL(request.url()).pathname.startsWith("/api/v1/")) writes++;
  });
  const gaps = Array.from({ length: 13 }, (_, i) => ({
    subscriptionId: "sub-1", title: "回归剧", season: 1, episode: 57 + i, group: "protected",
    searches: [], canSearch: false, requiresDecision: false, searchTargetId: null, taskId: null, reason,
  }));
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 13, searchable: 0, items: gaps, inventoryBlocked: 0, counts: { all: 13, protected: 13 },
  } }));
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({ json: {
    ...existingSubscription, title: "回归剧", missingCount: 13, presentCount: 56, expectedCount: 13,
    episodes: [
      ...Array.from({length:56}, (_, i) => ({ season:1, episode:i+1, status:"completed", airState:"unknown", aired:false, inventoryState:"present" })),
      ...gaps.map(({ season, episode }) => ({ season, episode, status:"missing", inventoryState:"missing", aired:true, airState:"due", watchReason:"historical_transfer", functionLabel:reason })),
    ],
  } }));
  await page.goto("/subscriptions/gaps");
  await page.getByRole("button", { name: /转存记录.*13/ }).click();
  await expect(page).toHaveURL(/filter=protected/);
  await page.getByText("回归剧 · 13 集 · 转存记录", {exact:true}).click();
  await page.getByRole("link", { name:"S01E69", exact:true }).click();
  const counts=page.locator(".subscription-counts");
  await expect(counts).toHaveText("已入库56 集缺少13 集已记录分集69 集");
  await expect(page.getByText("已确认播出 13 集，56 集暂无播出日期。")).toBeVisible();
  const card=page.locator('[data-episode="1x69"]');
  await expect(card).toBeFocused();
  await expect(card.getByText("缺集",{exact:true})).toBeVisible();
  await expect(card.getByText(reason)).toBeVisible();
  await expect(card.getByText("未知",{exact:true})).toHaveCount(0);
  await expect(card.getByRole("button")).toHaveCount(0);
  await expect(card.getByRole("link")).toHaveCount(0);
  expect(writes).toBe(0);
});

test("日期齐全时只计已播分集，不把未来一集算入已播或缺集", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({ json: {
    ...existingSubscription, inventoryState: "current", presentCount: 1, expectedCount: 2, missingCount: 1,
    episodes: [
      { season:1, episode:1, status:"completed", inventoryState:"present", airState:"due", aired:true },
      { season:1, episode:2, status:"missing", inventoryState:"missing", airState:"due", aired:true },
      { season:1, episode:3, status:"not_aired", inventoryState:"missing", airState:"scheduled", aired:false, airDate:"2999-01-01" },
    ],
  } }));
  await page.goto("/subscriptions/sub-1");
  await expect(page.locator(".subscription-counts")).toHaveText("已入库1 集缺少1 集已确认播出2 集");
  await expect(page.getByText(/暂无播出日期/)).toHaveCount(0);
  await expect(page.locator('[data-episode="1x2"]').getByText("未知",{exact:true})).toHaveCount(0);
  await expect(page.locator('[data-episode="1x2"]').getByText("缺集",{exact:true})).toBeVisible();
});

for (const filter of ["watched", "protected"]) {
  test(`历史筛选书签 ${filter} 保持范围、分页、回执和返回上下文`, async ({ page }) => {
    await installMobileFixtures(page);
    let writes = 0;
    const requests: URLSearchParams[] = [];
    page.on("request", request => {
      if (request.method() !== "GET" && new URL(request.url()).pathname.startsWith("/api/v1/")) writes++;
    });
    await page.route("**/api/v1/subscriptions/gaps?*", route => {
      const query = new URL(route.request().url()).searchParams;
      requests.push(query);
      const start = Number(query.get("offset") || "0");
      const protectedRows = Array.from({ length: Math.min(30, 32 - start) }, (_, i) => ({
        subscriptionId:"sub-1",title:"历史剧",season:1,episode:start+i+1,group:"protected",reason,
        searches:[],canSearch:false,requiresDecision:false,taskId:null,searchTargetId:null,
      }));
      // The old bug requested all. Prove that this scope never mixes in an
      // ordinary missing episode, not just that the filter button is selected.
      const ordinary = {subscriptionId:"sub-1",title:"历史剧",season:1,episode:99,group:"waiting",
        reason:"待盘搜检索并补齐",searches:[],canSearch:true,requiresDecision:false,searchTargetId:"ordinary-gap"};
      const items = query.get("filter") === "protected" ? protectedRows : [...protectedRows,ordinary];
      return route.fulfill({json:{
        total:query.get("filter")==="protected"?32:33,counts:{all:33,protected:32,waiting:1},inventoryBlocked:0,
        items,scope:{subscriptionId:"sub-1",season:1,episode:null},
      }});
    });
    await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({json:{
      ...existingSubscription,title:"历史剧",expectedCount:32,presentCount:0,missingCount:32,
      episodes:Array.from({length:32},(_,i)=>({season:1,episode:i+1,status:"missing",inventoryState:"missing",aired:true,
        airState:"due",watchReason:"historical_transfer",functionLabel:reason})),
    }}));
    await page.goto(`/subscriptions/gaps?subscriptionId=sub-1&season=1&filter=${filter}&offset=30&receipt=job%3Aold&extra=keep#mark`);
    await expect(page).toHaveURL(url=>url.searchParams.get("filter")==="protected" &&
      url.searchParams.get("subscriptionId")==="sub-1" && url.searchParams.get("season")==="1" &&
      url.searchParams.get("offset")==="30" && url.searchParams.get("receipt")==="job:old" &&
      url.searchParams.get("extra")==="keep" && url.hash==="#mark");
    await expect(page.getByRole("button",{name:/转存记录.*32/})).toHaveAttribute("aria-pressed","true");
    await expect(page.getByText("第 2 / 2 页 · 共 32 条")).toBeVisible();
    await expect(page.getByText("待盘搜检索并补齐")).toHaveCount(0);
    await expect(page.getByRole("button",{name:"补搜本页"})).toHaveCount(0);
    await page.getByText("历史剧 · 2 集 · 转存记录",{exact:true}).click();
    await page.getByRole("link",{name:"S01E32",exact:true}).click();
    await expect(page.locator('[data-episode="1x32"]')).toBeFocused();
    await page.getByRole("link",{name:"返回缺集管理"}).click();
    await expect(page).toHaveURL(url=>url.pathname==="/subscriptions/gaps" &&
      url.searchParams.get("filter")==="protected" && url.searchParams.get("subscriptionId")==="sub-1" &&
      url.searchParams.get("season")==="1" && url.searchParams.get("offset")==="30" &&
      url.searchParams.get("receipt")==="job:old");
    await expect(page.getByRole("link",{name:"S01E32",exact:true})).toBeFocused();
    await page.getByRole("button",{name:"上一页"}).click();
    await expect(page).toHaveURL(url=>url.searchParams.get("filter")==="protected" && url.searchParams.get("offset")==="0" &&
      url.searchParams.get("subscriptionId")==="sub-1" && url.searchParams.get("season")==="1");
    await expect(page.getByText("第 1 / 2 页 · 共 32 条")).toBeVisible();

    const oldOrigin = new URLSearchParams({subscriptionId:"sub-1",season:"1",filter:"watched",offset:"30",receipt:"job:old"});
    await page.goto(`/subscriptions/sub-1?episode=1x32&gapOrigin=${encodeURIComponent(oldOrigin.toString())}`);
    await page.getByRole("link",{name:"返回缺集管理"}).click();
    await expect(page).toHaveURL(url=>url.searchParams.get("filter")==="protected" && url.searchParams.get("offset")==="30");
    await expect(page.getByText("第 2 / 2 页 · 共 32 条")).toBeVisible();
    expect(requests.length).toBeGreaterThan(1);
    expect(requests.every(q=>q.get("filter")==="protected" && q.get("subscriptionId")==="sub-1" && q.get("season")==="1")).toBe(true);
    expect(writes).toBe(0);
  });
}

test("历史保护、库存待核对与真实待办分别计数，已有任务只读且纯历史无等待状态", async ({ page }) => {
  await installMobileFixtures(page);
  let writes=0;
  const readFacts:string[]=[];
  const actionRequests:string[]=[];
  page.on("request",request=>{
    const path=new URL(request.url()).pathname;
    if (request.method()!=="GET"&&path.startsWith("/api/v1/")) writes++;
    if (/\/candidates(?:\/|$)|\/decision(?:\/|$)/.test(path)) actionRequests.push(path);
  });
  const common={subscriptionId:"sub-1",title:"混合剧",season:1,searches:[],canSearch:false,searchTargetId:null,requiresDecision:false};
  const rows=[
    {...common,episode:1,group:"review",reason:"库存待核实，暂不补搜",taskId:null},
    {...common,episode:2,group:"protected",reason,watchReason:"historical_transfer",taskId:"held-job"},
    {...common,episode:3,group:"protected",reason,watchReason:"historical_transfer",taskId:null},
    {...common,episode:4,group:"review",reason:"请选择匹配资源",requiresDecision:true,taskId:"decision-job"},
  ];
  await page.route("**/api/v1/subscriptions/gaps?*",route=>{
    const filter=new URL(route.request().url()).searchParams.get("filter");
    const items=rows.filter(row=>filter==="all"||row.group===filter);
    return route.fulfill({json:{items,total:items.length,inventoryBlocked:0,counts:{all:4,protected:2,review:2}}});
  });
  await page.route("**/api/v1/subscriptions/sub-1",route=>route.fulfill({json:{
    ...existingSubscription,title:"混合剧",expectedCount:4,presentCount:0,missingCount:4,
    episodes:[
      {season:1,episode:1,airState:"due",aired:true,status:"unverified",inventoryState:"unverified"},
      {season:1,episode:2,airState:"due",aired:true,status:"waiting_user",inventoryState:"missing",taskId:"held-job",watchReason:"historical_transfer",functionLabel:reason},
      {season:1,episode:3,airState:"due",aired:true,status:"missing",inventoryState:"missing",watchReason:"historical_transfer",functionLabel:reason},
      {season:1,episode:4,airState:"due",aired:true,status:"waiting_user",inventoryState:"missing",taskId:"decision-job",canSelectCandidate:true},
    ],
  }}));
  await page.route("**/api/v1/jobs/*/transfer-facts", route=>{
    readFacts.push(decodeURIComponent(new URL(route.request().url()).pathname));
    return route.fulfill({json:{scope:"no_linked_request",submission:"unknown",cloud:"unknown",fileIdentity:"unknown",inventory:"missing"}});
  });
  await page.goto("/subscriptions/gaps");
  await expect(page.getByRole("button",{name:/待核对.*2/})).toBeVisible();
  await page.getByRole("button",{name:/转存记录.*2/}).click();
  await page.getByText("混合剧 · 2 集 · 转存记录",{exact:true}).click();
  const heldRow=page.getByRole("article",{name:"混合剧 S01E02"});
  const pureRow=page.getByRole("article",{name:"混合剧 S01E03"});
  await expect(heldRow.getByRole("link",{name:"查看任务记录"})).toHaveCount(0);
  await expect(pureRow.getByText("查看本集状态")).toHaveCount(0);
  await heldRow.getByText("查看本集状态").click();
  await expect(heldRow.getByText("本集未关联转存请求")).toBeVisible();
  await expect(heldRow.getByRole("button")).toHaveCount(0);
  await page.getByRole("link",{name:"S01E02",exact:true}).click();
  const heldCard=page.locator('[data-episode="1x2"]');
  await expect(heldCard).toBeFocused();
  await expect(heldCard.getByText(reason)).toBeVisible();
  await expect(heldCard.getByRole("link")).toHaveCount(0);
  await heldCard.getByText("查看本集状态").click();
  await expect(heldCard.getByText("本集未关联转存请求")).toBeVisible();
  await expect(heldCard.getByRole("button")).toHaveCount(0);
  await page.getByRole("button",{name:"等待中",exact:true}).click();
  await expect(page.locator('[data-episode="1x2"]')).toHaveCount(0);
  await expect(page.locator('[data-episode="1x3"]')).toHaveCount(0);
  await page.getByRole("button",{name:"需要处理",exact:true}).click();
  await expect(page.locator('[data-episode="1x4"]')).toBeVisible();
  await expect(page.locator('[data-episode="1x4"]').getByText("待处理",{exact:true})).toBeVisible();
  await expect(page.locator('[data-episode="1x2"]')).toHaveCount(0);

  await page.goto("/subscriptions/sub-1?episode=1x2&task=held-job&action=candidates");
  await expect(page.getByText(reason,{exact:true})).toBeVisible();
  await expect(page.getByRole("button",{name:"查看订阅"})).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);

  await page.goto("/subscriptions/gaps?filter=review");
  const inventoryRow=page.getByRole("article",{name:"混合剧 S01E01"});
  await expect(inventoryRow.getByText("库存待核实，暂不补搜")).toBeVisible();
  await expect(inventoryRow.getByText("待核对",{exact:true})).toBeVisible();
  await expect(inventoryRow.getByText("转存记录",{exact:true})).toHaveCount(0);
  await expect(inventoryRow.getByRole("link",{name:"处理缺集"})).toHaveCount(0);
  await expect(page.getByRole("article",{name:"混合剧 S01E04"}).getByRole("link",{name:"处理缺集"})).toBeVisible();
  expect(readFacts.length).toBeGreaterThan(0);
  expect(readFacts.every(path=>path==="/api/v1/jobs/media:held-job/transfer-facts")).toBe(true);
  expect(actionRequests).toHaveLength(0);
  expect(writes).toBe(0);
});
