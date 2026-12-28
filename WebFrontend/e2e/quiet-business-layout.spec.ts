import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

const pages = [
  ["/library", "媒体库"], ["/library/media-1", "繁花"],
  ["/library/assets", "媒体目录"], ["/library/import", "人工入库"],
  ["/library/import/history/history-1", "旧预演记录"], ["/library/upgrades", "洗版"],
  ["/subscriptions", "订阅"], ["/subscriptions?status=archived", "已归档"],
  ["/subscriptions/add", "添加订阅"], ["/subscriptions/tmdb/tv/271016", "九门"],
  ["/subscriptions/sub-1", "将夜"], ["/subscriptions/gaps", "缺集管理"],
  ["/resources", "资源检索"], ["/resources/res-1", "九门"],
  ["/resources?view=files", "云端文件"], ["/resources?view=recycle", "回收"],
  ["/resources?view=transfers", "获取记录"], ["/jobs", "任务中心"],
  ["/jobs?state=done", "任务中心"], ["/jobs/job%3Amobile-1", "将夜 S01E02 检索资源"],
  ["/jobs/decisions/unknown", "任务中心"],
] as const;

async function fixtures(page: Page) {
  await installMobileFixtures(page);
  const fulfill = (pattern: string, json: unknown) => page.route(pattern, route => route.fulfill({ json }));
  await fulfill("**/api/v1/upgrade-rules", []);
  await fulfill("**/api/v1/upgrade-assets", [{id:"v", path:"九门 {tmdb-271016}/Season 1/E01.strm", identity:{kind:"tv",tmdb_id:271016,season:1,episode:1}}]);
  await fulfill("**/api/v1/storage/resources?*", {items:[], total:0});
  const scan={id:"latest",status:"published",finishedAt:"2000-01-01T08:00:00+08:00",startedAt:"2000-01-01T08:00:00+08:00"};
  await fulfill("**/api/v1/assets/overview",{configuredPath:"/media",activeJobs:[],recentJobs:[],
    roots:[{id:"fixture",path:"/media",health:"healthy",inventoryState:"current",isFresh:true,quarantinedCount:0,
      publishedScanId:scan.id,latestScan:scan,lastCompleteAt:scan.finishedAt,issueCount:0,
      counts:{present:123},schedule:{enabled:0,intervalSeconds:900,nextScanAt:null}}]});
  await fulfill("**/api/v1/assets/roots/fixture/scans?*",[scan]);
  await fulfill("**/api/v1/assets/scans/latest/issues?*",{items:[],total:0});
  await fulfill("**/api/v1/assets/roots/fixture/assets?*",{items:[],total:0});
  const run={runId:"import-clean",state:"succeeded",directories:{done:1,total:1},videos:1,counts:{imported:1}};
  await fulfill("**/api/v1/temp-import/runs/latest",run);
  await fulfill("**/api/v1/temp-import/runs/import-clean",run);
  await fulfill("**/api/v1/temp-import/runs/import-clean/groups?*",{items:[],total:0});
  await fulfill("**/api/v1/subscriptions/gaps?*", {counts:{all:0,review:0,waiting:0,processing:0,blocked:0},items:[],inventoryBlocked:0,total:0});
  await fulfill("**/api/v1/telegram/stats", {channelCount:0, channelHealth:"ok"});
  await fulfill("**/api/v1/reviews/inbox?*", {items:[], total:0});
}

test("逐页检查业务入口的首屏、嵌套卡片和移动端宽度", async ({page},info) => {
  test.setTimeout(75_000);
  await fixtures(page);
  await page.setViewportSize({width:info.project.name==="mobile"?390:1680,height:900});
  const rows: unknown[]=[];
  for (const [i,[path,heading]] of pages.entries()) {
    await page.goto(path);
    if (path.startsWith("/jobs/decisions")) await expect(page.getByRole("link",{name:"返回待办"})).toBeVisible();
    else await expect(page.getByRole("heading", {level:1,name:new RegExp(heading)})).toBeVisible({timeout:10_000});
    const main = page.getByRole("main");
    const ready={
      "/library/assets":"文件与版本", "/library/import":"扫描完成",
      "/resources":"九门（2026）· S02E01-E08", "/resources?view=recycle":"暂无符合条件的记录",
      "/jobs/decisions/unknown":"这项待办已结束或不再需要处理",
    } as Record<string,string>;
    if (ready[path]) await expect(main.getByText(ready[path],{exact:true})).toBeVisible();
    if (path==="/library/upgrades") await expect(main.getByRole("button",{name:"新建规则"})).toBeVisible();
    const stats = await main.evaluate((root)=>{
      const visible = (node: Element) => !!node.getClientRects().length && getComputedStyle(node).visibility!=="hidden";
      const nodes=(query:string)=>[...root.querySelectorAll(query)].filter(visible);
      const boxes=nodes(".panel,.subscription-confirmation,.origin-card,.detail-panel,.tab-surface,.gap-outcomes,.failure-panel,.media-overview,.share-panel,.job-next-actions");
      const depth=(node: Element):number=>node.parentElement&&node.parentElement!==root?(boxes.includes(node.parentElement)?1:0)+depth(node.parentElement):0;
      return {overflow:document.documentElement.scrollWidth-innerWidth,
        headings:nodes("h1,h2,h3").map(e=>e.textContent?.trim()),
        boxes:boxes.length,nested:boxes.filter(n=>depth(n)>0).length,
        paras:nodes("p").length,chars:nodes("p").reduce((n,e)=>n+(e.textContent?.trim().length||0),0),
        tallest:Math.max(0,...nodes("button:not(.poster-card)").map(n=>Math.round(n.getBoundingClientRect().height))),
        headingTop:Math.round(root.querySelector("h1")?.getBoundingClientRect().y||0)};
    });
    rows.push({path,...stats});
    expect(stats.overflow,path).toBeLessThanOrEqual(1);
    if (process.env.QUIET_LAYOUT_SCREENSHOTS) await page.screenshot({path: info.outputPath(`biz-${i}.png`)});
  }
  console.log(`quiet-business-metrics ${info.project.name} ${JSON.stringify(rows)}`);
});


test("默认页删除重复文字、卡片和专用编号，保留作用和风险",async({page})=>{
  test.skip(process.env.QUIET_BASELINE === "1");
  await fixtures(page);
  await page.route("**/api/v1/resources/no-raw",r=>r.fulfill({json:{
    id:"no-raw",title:"合成资源包",displayName:"合成资源包",origins:[],validationEvents:[],
    structuredKind:"tv",linkState:"permanent_invalid",canRecheckPermanent:true,
    transferType:"magnet",transferUrl:"magnet:?xt=urn:btih:synthetic-only&tr=http://fixture.invalid/PRIVATE_TRACKER_TOKEN",
  }}));
  await page.goto("/resources/res-1");
  const main=page.getByRole("main");
  const openLink=main.getByRole("link",{name:"打开链接"});
  await expect(openLink).toHaveAttribute("href", "https://115.com/s/mobile-e2e");
  await expect(openLink).toHaveAttribute("target", "_blank");
  const copyLink=main.getByRole("button",{name:"复制链接"});
  for (const action of [openLink,copyLink]) {
    await expect(action).toBeVisible();
    const box=await action.boundingBox();
    expect(box?.width).toBeGreaterThanOrEqual(44);
    expect(box?.height).toBeGreaterThanOrEqual(44);
  }
  await page.goto("/resources/no-raw");
  await expect(main.getByRole("heading",{name:"合成资源包"})).toBeVisible();
  await expect(main.getByRole("button",{name:"复制链接"})).toBeVisible();
  await expect(main.getByText("资源名称",{exact:true})).toHaveCount(0);
  await expect(main.getByText("媒体类型",{exact:true})).toHaveCount(0);
  await expect(main.getByText("PRIVATE_TRACKER_TOKEN",{exact:false})).toHaveCount(0);
  await main.getByText("技术信息",{exact:true}).click();
  await expect(main.getByText("磁力地址",{exact:true})).toBeVisible();
  await expect(main.getByText("PRIVATE_TRACKER_TOKEN",{exact:false})).toHaveCount(0);
  await main.getByRole("button",{name:"复核永久失效"}).click();
  await expect(page.getByRole("dialog")).toContainText("不会转存");
  await page.keyboard.press("Escape");
  await page.goto("/resources");
  await expect(main.getByRole("heading",{name:"资源检索"})).toBeVisible();
  await expect(main.getByText("资源统计",{exact:true})).toHaveCount(0);
  await expect(main.getByRole("searchbox")).toBeVisible();
  await page.goto("/library/upgrades");
  await main.getByRole("button",{name:"手动洗版",exact:true}).click();
  const work=main.getByLabel("作品",{exact:true});
  await expect(work).toBeVisible();
  await expect(main.getByRole("button",{name:"预览洗版"})).toHaveCount(0);
  await expect(main.getByRole("heading",{name:"选择已入库作品"})).toHaveCount(0);
  await expect(main.getByText(/手动预览只比较已获取文件/)).toHaveCount(0);
  await work.selectOption("tv-271016");
  await expect(main.getByRole("button",{name:"预览洗版"})).toBeVisible();
  await expect(main.getByLabel("目标分辨率",{exact:true})).toBeVisible();
  await page.goto("/library/import");
  await expect(main.getByText("扫描完成",{exact:true})).toBeVisible();
  await expect(main.getByText("分组统计",{exact:true})).toHaveCount(0);
  await main.getByRole("button",{name:"检查入库范围",exact:true}).click();
  await expect(page.getByRole("dialog")).toContainText("不会覆盖或回收文件");
});
