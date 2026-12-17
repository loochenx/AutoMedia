import {expect,test} from "@playwright/test";

test("洗版预览与获取分开授权",async({page})=>{
  const writes:string[]=[];
  await page.route("**/api/v1/**",async route=>{
    const req=route.request();
    const path=new URL(req.url()).pathname.slice(8);
    if(req.method()==="POST" && path.startsWith("upgrade"))writes.push(path);
    const records:Record<string,unknown>={
      "auth/session":{authenticated:true,csrfToken:"test"},
      "system/status":{components:{database:{ready:true}}},
      "jobs/track":{items:[],missingIds:[]},
      "upgrade-assets":[{id:"a",identity:{kind:"movie",tmdb_id:13},path:"电影/阿甘正传.strm"}],
      "upgrade-runs":req.method()==="POST"?{id:"r"}:[],
      "upgrade-runs/r":{state:"preview",version:1,acquisitionEnabled:true,writesEnabled:false,items:[
        {id:"i",state:"search",signature:"digest",resource_id:"pack",source:"阿甘正传 2160p",path:"电影/阿甘正传.strm"}]},
    };
    await route.fulfill({json:records[path]||{}});
  });
  await page.goto("/library/upgrades?work=movie-13");
  await page.getByRole("button",{name:"预览洗版"}).click();
  await page.getByRole("button",{name:"获取资源"}).click();
  const dialog=page.getByRole("dialog");
  await expect(dialog).toContainText("替换需要单独确认");
  expect(writes).toEqual(["upgrade-runs"]);
  await dialog.getByRole("button",{name:"取消"}).click();
  await expect(dialog).not.toBeVisible();
  expect(writes).toEqual(["upgrade-runs"]);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});
