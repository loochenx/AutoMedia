import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("剪贴板两种方式均被拒绝，只有明确打开才显示不含追踪器的手动复制地址",async({page})=>{
  await installMobileFixtures(page);
  const hash="0123456789abcdef".repeat(2)+"01234567";
  const magnet="magnet:?xt=urn:btih:"+hash+"&xt=urn:btmh:1220"+"8a".repeat(32);
  const token="SYNTHETIC_TRACKER_26";
  const writes:string[]=[];
  page.on("request",r=>{if(r.method()!=="GET" && r.url().includes("/api/v1/")) writes.push(r.method());});
  await page.addInitScript(()=>{
    Object.defineProperty(navigator,"clipboard",{configurable:true,value:{writeText:async()=>{
      document.body.dataset.clipboardApi="denied";
      throw new DOMException("blocked","NotAllowedError");
    }}});
    document.execCommand=()=>{
      document.body.dataset.legacyClipboard="denied";
      return false;
    };
  });
  await page.route("**/api/v1/resources/clipboard-test",r=>r.fulfill({json:{
    id:"clipboard-test",title:"合成片",displayName:"合成片",origins:[],validationEvents:[],
    structuredKind:"movie",linkState:"unchecked",transferType:"magnet",
    transferUrl:magnet+"&xt=urn:invalid:"+token+"&tr="+encodeURIComponent("https://track.invalid/"+token),
  }}));
  await page.goto("/resources/clipboard-test");
  await expect(page.locator("main")).not.toContainText(hash);
  await page.getByRole("button",{name:"复制链接",exact:true}).click();
  await expect(page.locator("body")).toHaveAttribute("data-clipboard-api","denied");
  await expect(page.locator("body")).toHaveAttribute("data-legacy-clipboard","denied");
  await expect(page.getByText("剪贴板不可用",{exact:true})).toBeVisible();
  await expect(page.getByRole("textbox",{name:"链接",exact:true})).toHaveCount(0);
  const manual=page.getByRole("button",{name:"手动复制链接",exact:true});
  await manual.focus();
  await manual.press("Enter");
  const dialog=page.getByRole("dialog",{name:"手动复制链接"});
  await expect(dialog.getByRole("textbox",{name:"链接",exact:true})).toHaveValue(magnet);
  await expect(dialog).toContainText("不含追踪器参数");
  expect(await page.content()).not.toContain(token);
  const persisted = await page.evaluate(() => JSON.stringify({
    local: Object.entries(localStorage), session: Object.entries(sessionStorage), cookie: document.cookie,
  }));
  expect(persisted).not.toContain(token);
  expect(persisted).not.toContain(hash);
  await dialog.getByRole("button",{name:"关闭"}).click();
  await expect(dialog).toHaveCount(0);
  await expect(manual).toBeFocused();
  await expect(page.getByRole("textbox",{name:"链接",exact:true})).toHaveCount(0);
  expect(writes).toEqual([]);
});

test("库存待核对时，查看库存仍是舒适且唯一的下一步",async({page})=>{
  await installMobileFixtures(page);
  await page.setViewportSize({width:320,height:640});
  await page.route("**/api/v1/subscriptions/gaps?*",r=>r.fulfill({json:{
    total:0,searchable:0,inventoryBlocked:2,items:[],outcomes:[],
    counts:{all:0,review:0,waiting:0,processing:0,unavailable:0},
  }}));
  await page.goto("/subscriptions/gaps");
  const notice=page.getByRole("status").filter({hasText:"暂未计入缺集"});
  const next=notice.getByRole("link",{name:"查看库存",exact:true});
  await expect(next).toHaveAttribute("href","/library/assets");
  await expect(notice.getByRole("link")).toHaveCount(1);
  const box=await next.boundingBox();
  expect(box?.height).toBeGreaterThanOrEqual(44);
  expect(box?.width).toBeGreaterThanOrEqual(44);
});

for (const width of [320,390]) test(`${width}px：长简介不遮住首屏缺集操作`,async({page})=>{
  await installMobileFixtures(page);
  await page.setViewportSize({width,height:640});
  const overview="这是一段很长的中文简介用来确认缺集操作不会被说明挤出首屏。".repeat(15).slice(0,288);
  await page.route("**/api/v1/library/long-overview",r=>r.fulfill({json:{
    id:"long-overview",title:"有一段长简介的测试剧",kind:"tv",productionYear:2000,overview,
    episodes:[{season:1,episode:1,title:"第1集",airState:"due",aired:true,status:"not_in_library"}],
    gapScopes:[{subscriptionId:"exact-scope",title:"有一段长简介的测试剧",season:1,startEpisode:1}],
  }}));
  await page.goto("/library/long-overview");
  const action=page.getByRole("link",{name:"查看订阅缺集",exact:true});
  await expect(action).toHaveAttribute("href","/subscriptions/gaps?subscriptionId=exact-scope&season=1");
  const rect=await action.boundingBox();
  expect(rect?.y).toBeGreaterThan(0);
  expect((rect?.y ?? Infinity)+(rect?.height ?? 0)).toBeLessThan(510);
  await expect(page.getByText(overview)).toBeHidden();
  const follows=await action.evaluate(node=>!!(node.compareDocumentPosition(document.querySelector("main details.secondary-details")!)&Node.DOCUMENT_POSITION_FOLLOWING));
  expect(follows).toBe(true);
  await page.getByText("简介",{exact:true}).click();
  await expect(page.getByText(overview)).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});

test("健康库存不生成零数和无问题区，展开可查、确有异常不能消失",async({page})=>{
  await installMobileFixtures(page);
  const scan={id:"one",status:"published",startedAt:"2000-01-01",finishedAt:"2000-01-01"};
  let issue=false;
  await page.route("**/api/v1/assets/overview",r=>r.fulfill({json:{
    roots:[{id:"ok",path:"/media",health:"healthy",inventoryState:"current",isFresh:true,
      owned:true,quarantinedCount:issue?1:0,issueCount:issue?1:0,lastCompleteAt:scan.finishedAt,
      counts:{present:25,missingCandidate:issue?1:0,missingConfirmed:0},
      publishedScanId:scan.id,latestScan:scan,schedule:{enabled:0,intervalSeconds:900}}],
    activeJobs:[],recentJobs:[],configuredPath:"/media",
  }}));
  await page.route("**/api/v1/assets/roots/ok/scans?*",r=>r.fulfill({json:[scan]}));
  await page.route("**/api/v1/assets/roots/ok/assets?*",r=>r.fulfill({json:{items:[],total:0}}));
  await page.route("**/api/v1/assets/scans/one/issues?*",r=>r.fulfill({json:issue
    ? {items:[{path:"/media/需要核对.strm",reason:"local_mutation_conflict"}],total:1} : {items:[],total:0}}));
  await page.goto("/library/assets");
  const history=page.getByRole("button",{name:"扫描历史",exact:true});
  await expect(page.getByText("暂无文件记录")).toBeVisible();
  await expect(page.locator(".asset-counts span")).toHaveCount(1);
  await expect(page.getByText("本轮未发现文件问题")).toHaveCount(0);
  await expect(page.getByRole("heading",{name:"扫描问题",exact:true})).toHaveCount(0);
  await expect(history).toHaveAttribute("aria-expanded","false");
  await history.click();
  await expect(page.getByRole("combobox",{name:"选择扫描记录"})).toBeVisible();
  await expect(page.getByText("本轮未发现文件问题")).toBeVisible();
  await history.click();
  await expect(page.getByRole("combobox",{name:"选择扫描记录"})).toHaveCount(0);
  issue=true;
  await page.reload();
  await expect(page.getByRole("heading",{name:"扫描问题",exact:true})).toBeVisible();
  await expect(page.getByText("/media/需要核对.strm",{exact:true})).toBeVisible();
  await expect(page.locator(".asset-counts span")).toHaveCount(3);
});

for (const width of [320,390]) test(`${width}px：订阅详情的缺集核对在简介之前`,async({page})=>{
  await installMobileFixtures(page);
  await page.setViewportSize({width,height:640});
  const overview="暂不展开详细简介。".repeat(40).slice(0,288);
  await page.route("**/api/v1/subscriptions/short",r=>r.fulfill({json:{
    id:"short",title:"长简介剧集",kind:"tv",enabled:true,season:1,startEpisode:6,overview,
    episodes:[],tasks:[],inventoryState:"current",presentCount:1,missingCount:0,expectedCount:1,
  }}));
  await page.goto("/subscriptions/short");
  const reconcile=page.getByRole("button",{name:"缺集核对",exact:true});
  await expect(reconcile).toBeEnabled();
  const rect=await reconcile.boundingBox();
  expect((rect?.y ?? Infinity)+(rect?.height ?? 0)).toBeLessThan(510);
  await expect(page.getByText(overview)).toBeHidden();
  await page.getByText("简介",{exact:true}).click();
  await expect(page.getByText(overview)).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});

test("来源访问码可查看和复制，不保存在浏览器存储", async ({ page }) => {
  await installMobileFixtures(page);
  const accessCode = "SYNTHETIC_SOURCE_ACCESS_1626";
  const shareURL = `https://share.example.test/s/fixture?pwd=${accessCode}`;
  await page.addInitScript(expected => {
    Object.defineProperty(navigator, "clipboard", {configurable:true, value:{
      writeText: async (text: string) => { document.body.dataset.copyCheck = text === expected ? "matched" : "wrong"; },
    }});
  }, shareURL);
  await page.route("**/api/v1/resources/access-test", route => route.fulfill({json:{
    id:"access-test", title:"测试分享", displayName:"测试分享", structuredKind:"movie", transferType:"share",
    shareURL, linkState:"unchecked", validationEvents:[], origins:[
      {id:"origin", sourceName:"示例来源", title:"测试分享", transferType:"share", shareURL, accessCode},
    ],
  }}));
  await page.goto("/resources/access-test");
  await page.getByRole("tab", {name:"全部来源 1"}).click();
  const origin = page.getByRole("article").filter({hasText:"示例来源"});
  await expect(origin.getByText(new RegExp(accessCode))).toBeVisible();
  await origin.getByRole("button", {name:"复制链接"}).click();
  await expect(page.locator("body")).toHaveAttribute("data-copy-check", "matched");
  await expect(page.getByText("已复制", {exact:true})).toBeVisible();
  const persisted = await page.evaluate(() => JSON.stringify({
    local:Object.entries(localStorage), session:Object.entries(sessionStorage), cookie:document.cookie,
  }));
  expect(persisted).not.toContain(accessCode);
  expect(persisted).not.toContain(shareURL);
});

test("电驴链接保留文件名空格，手动复制隐藏附加字段，拒绝控制字符", async ({page}) => {
  await installMobileFixtures(page);
  const base = "ed2k://|file|183 4K.mp4|2519122504|91D140E4951068404770151D9E7EFCCD|";
  const full = base + "h=ABC123|/";
  let link = full;
  await page.route("**/api/v1/resources/ed2k-test", route => route.fulfill({json: {
    id: "ed2k-test", title: "测试片", origins: [], validationEvents: [],
    structuredKind: "movie", transferType: "ed2k", transferUrl: link,
  }}));
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {value: {writeText: async (value: string) => {
      if (document.body.dataset.copied) throw new Error("denied");
      document.body.dataset.copied = value;
    }}});
    document.execCommand = () => false;
  });
  await page.goto("/resources/ed2k-test");
  const copy = page.getByRole("button", {name: "复制链接", exact: true});
  await copy.click();
  await expect(page.locator("body")).toHaveAttribute("data-copied", full);
  await copy.click();
  await page.getByRole("button", {name: "手动复制链接"}).click();
  await expect(page.getByRole("textbox", {name: "链接"})).toHaveValue(base + "/");
  link = full.replace(" ", "\n");
  await page.reload();
  await copy.click();
  await expect(page.getByText("链接格式不受支持，未复制")).toBeVisible();
  await expect(page.locator("body")).not.toHaveAttribute("data-copied");
});
