import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

const initialScan = "2026-11-20T08:15:00Z", renewedScan = "2026-11-20T09:45:00Z";

async function installSchedule(page: Page) {
  await installMobileFixtures(page);
  let enabled=true, nextScanAt: string | null = initialScan, refreshed=false;
  const writes: string[] = [], reads: string[] = [];
  const root=(id:string,path:string) => ({id,path,health:"healthy",reason:"",inventoryState:"current",
    counts:{present:2},quarantinedCount:0,issueCount:0,publishedScanId:"scan",latestScan:null,
    lastCompleteAt:"2026-11-20T08:00:00Z",isFresh:true,schedule:{enabled:id==="r1" && enabled,intervalSeconds:900,nextScanAt:id==="r1"?nextScanAt:null}});
  const asset=(id:string) => ({id,state:"present",observation:{path:`demo/${id}.strm`,sha256:"abc123abc123",
    status:"verified",identity:{kind:"tv",tmdbId:1,season:1,episode:id==="E06"?6:1}}});
  await page.route("**/api/v1/assets/**", async route => {
    const req=route.request(),path=new URL(req.url()).pathname;
    if(req.method()!=="GET") {
      writes.push(req.method()+":"+path);
      if(path!=="/api/v1/assets/roots/r1/schedule" || req.method()!=="PUT")
        throw Error("Unexpected write: "+path);
      enabled=req.postDataJSON().enabled;
      nextScanAt=enabled?renewedScan:null;
      await new Promise(resolve=>setTimeout(resolve,100));
      return route.fulfill({json:root("r1","/media").schedule});
    }
    reads.push(path);
    if(path.endsWith("/overview")) return route.fulfill({json:{configuredPath:"/other",activeJobs:[],recentJobs:[],
      roots:[root("r2","/other"),root("r1","/media")]}});
    if(path.endsWith("/scans")) return route.fulfill({json:[]});
    if(path.endsWith("/assets")) {
      await new Promise(resolve=>setTimeout(resolve,80));
      return route.fulfill({json:{total:2,items:refreshed?[asset("E06"),asset("E01")]:[asset("E01"),asset("E06")]}});
    }
    if(path.endsWith("/versions")) {
      const id=path.split("/").at(-2)!;
      return route.fulfill({json:[{id:"v"+id,createdAt:"2026-11-20T09:30:00Z",observation:asset(id).observation}]});
    }
    return route.fulfill({json:{}});
  });
  return {writes,reads,reverse(){refreshed=true;}};
}

for (const width of [1440,390,320]) {
  test(`文件行重排后打开准确版本，鼠标和键盘不修改计划 · ${width}`,async({page})=>{
    await page.setViewportSize({width,height:844});
    const f=await installSchedule(page);
    await page.goto("/library/assets?root=r1");
    const original=page.getByRole("article").filter({hasText:"E06.strm"}).getByRole("button",{name:"查看版本"});
    await original.waitFor();
    f.reverse();
    await page.getByRole("button",{name:"刷新状态"}).click();
    await expect(page.locator("article.asset-row").first()).toContainText("E06.strm");
    for(const keyboard of [false,true]) {
      if(keyboard){ await original.focus(); await original.press("Enter"); } else await original.click();
      await expect(page.getByRole("dialog",{name:"版本记录"})).toContainText("demo/E06.strm");
      await page.getByRole("dialog").getByRole("button",{name:"关闭"}).click();
    }
    // A native dialog close event is delivered asynchronously. Reopen the same
    // asset in that exact gap; a stale close must not dismiss the new instance.
    await original.click();
    await page.getByRole("dialog",{name:"版本记录"}).evaluate((node:HTMLDialogElement)=>{
      node.querySelector<HTMLButtonElement>('button[aria-label="关闭"]')!.click();
      const row=[...document.querySelectorAll("article.asset-row")].find(el=>el.querySelector("strong")?.textContent==="E06.strm")!;
      [...row.querySelectorAll("button")].find(b=>b.textContent==="查看版本")!.click();
    });
    await expect(page.getByRole("dialog",{name:"版本记录"})).toContainText("demo/E06.strm");
    await page.getByRole("dialog").getByRole("button",{name:"关闭"}).click();
    expect(f.reads.filter(x=>x.endsWith("/versions"))).toContain("/api/v1/assets/E06/versions");
    expect(f.reads).not.toContain("/api/v1/assets/E01/versions");
    expect(f.writes).toEqual([]);
  });

  test(`仅在指定目录的计划页确认一次，取消不写入、返回复位 · ${width}`,async({page})=>{
    await page.setViewportSize({width,height:844});
    const f=await installSchedule(page);
    await page.goto("/library/assets?root=r1");
    const manage=page.getByRole("link",{name:"管理扫描计划"});
    await expect(page.getByRole("switch")).toHaveCount(0);
    await manage.click();
    await expect(page).toHaveURL(/system\/maintenance\?inventoryRoot=r1$/);
    await expect(page.getByText("/other",{exact:true})).toHaveCount(0);
    const disable=page.getByRole("button",{name:"停用定时扫描",exact:true});
    await disable.focus(); await disable.press("Enter");
    const dialog=page.getByRole("dialog");
    await expect(dialog).toContainText("/media · 每 15 分钟");
    await dialog.getByRole("button",{name:"取消"}).click();
    await expect(disable).toBeFocused();
    expect(f.writes).toEqual([]);
    await disable.click();
    // A second synchronous activation (or a double click) must not submit twice.
    await dialog.getByRole("button",{name:"确认停用"}).evaluate((button:HTMLButtonElement)=>{button.click();button.click();});
    const enable=page.getByRole("button",{name:"启用定时扫描",exact:true});
    await expect(enable).toHaveAttribute("aria-disabled","false");
    await expect(enable).toBeFocused();
    expect(f.writes).toEqual(["PUT:/api/v1/assets/roots/r1/schedule"]);
    await enable.click();
    await expect(dialog).toContainText("/media · 每 15 分钟安排一次扫描（如 10:07 启用，首次排在 10:15）。");
    await dialog.press("Escape");
    expect(f.writes).toHaveLength(1);
    await enable.click(); await dialog.getByRole("button",{name:"确认启用"}).click();
    await expect(disable).toHaveAttribute("aria-disabled","false");
    const nextLabel=await page.evaluate(iso=>new Date(iso).toLocaleString("zh-CN"),renewedScan);
    const nextStatus=`每 15 分钟扫描 · 下次 ${nextLabel}`;
    await expect(page.getByText(nextStatus,{exact:true})).toBeVisible();
    expect(f.writes).toEqual(Array(2).fill("PUT:/api/v1/assets/roots/r1/schedule"));
    await page.getByRole("link",{name:"返回媒体目录"}).click();
    await expect(manage).toBeFocused();
    await expect(page.getByText(nextStatus,{exact:true})).toBeVisible();
    await expect(page).toHaveURL(/library\/assets\?root=r1$/);
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  });
}
