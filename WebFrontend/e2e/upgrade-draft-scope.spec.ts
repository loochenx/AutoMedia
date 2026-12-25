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
  await page.goto("/library/upgrades");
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

test("媒体详情带入真实季；旧预览响应不打断新的作品或范围",async({page})=>{
  await fixtures(page);
  await page.goto("/library/draft-scope");
  await expect(page.getByRole("link",{name:"洗版",exact:true})).toHaveAttribute("href","/library/upgrades?work=tv-14&season=2");
  await page.getByRole("link",{name:"洗版本季"}).first().click();
  await expect(page.getByRole("combobox",{name:"洗版范围"})).toHaveValue("0");
  let finish!:()=>void; const delayed=new Promise<void>(resolve=>{finish=resolve;});
  await page.route("**/api/v1/upgrade-runs",async r=>{await delayed; await r.fulfill({json:{id:"old-result",version:1}});});
  await page.getByLabel("目标分辨率").selectOption("1080");
  const pending=page.waitForRequest(r=>r.url().endsWith("/upgrade-runs")&&r.method()==="POST");
  await page.getByRole("button",{name:"预览洗版"}).click(); await pending;
  await page.getByRole("combobox",{name:"洗版范围"}).selectOption("2");
  const settled=page.waitForResponse(r=>r.url().endsWith("/upgrade-runs")&&r.request().method()==="POST");
  finish(); await settled;
  await expect(page.getByRole("combobox",{name:"洗版范围"})).toHaveValue("2");
  await expect(page.getByLabel("目标分辨率")).toHaveValue("");
  await expect(page).not.toHaveURL(/run=old-result/);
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
