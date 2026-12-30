import {expect,test} from "@playwright/test";
import {installMobileFixtures} from "./mobileFixtures";

test("通知与任务共用待办计数；下一项可以到未加载页，且仅执行读取", {tag:"@pr-smoke"},async({page})=>{
  await installMobileFixtures(page);
  const pageCalls:string[]=[];
  const operations:string[]=[];
  page.on("request",r=>{if(r.url().includes("/api/v1/") && ["POST","PATCH","DELETE","PUT"].includes(r.method())) operations.push(r.url());});
  await page.route("**/api/v1/jobs/summary",route=>route.fulfill({json:{decisionInbox:true,functions:{},modules:{},queue:{}}}));
  await page.route("**/api/v1/notifications",route=>route.fulfill({json:{decisionInbox:true,unread:0,items:[],conditions:[]}}));
  const row=(index:number)=>({id:"job:task-"+index,kind:"job",ownerId:"task-"+index,itemId:null,
    title:"人工决策 "+index,reason:null,updatedAt:"2026-12-17",cursor:"cursor-"+index});
  await page.route("**/api/v1/reviews/inbox?*",route=>{
    const p=new URL(route.request().url()).searchParams;
    pageCalls.push(p.toString());
    const last=Number((p.get("cursor")||"cursor-0").split("-")[1]);
    const size=Math.min(Number(p.get("limit")),41-last);
    return route.fulfill({json:{items:Array.from({length:size},(_,i)=>row(last+i+1)),
      total:41,asOf:"2026-12-17",nextCursor:last+size<41?"cursor-"+(last+size):null}});
  });
  await page.route(/\/api\/v1\/jobs\/job(?::|%3A)task-4[01]$/i,route=>{
    const id=decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1)!);
    return route.fulfill({json:{id,title:"当前决策 "+id,state:"waiting_user",source:"manual",kind:"strm_rebuild",
      module:"system",events:[],children:[],relatedTasks:[]}});
  });
  await page.goto("/jobs?state=attention");
  await expect(page.getByText("已显示 40 项 · 共 41 项")).toBeVisible();
  await expect(page.getByRole("button",{name:/待我处理\s*41/})).toBeVisible();
  await page.getByRole("button",{name:"通知",exact:true}).click();
  await page.getByRole("button",{name:"待我处理 · 全部 41 项"}).click();
  await page.getByRole("listitem").filter({hasText:"人工决策 40"}).getByRole("link",{name:"查看任务"}).click();
  await expect(page.getByRole("heading",{name:"当前决策 job:task-40"})).toBeVisible();
  await page.getByRole("button",{name:"下一项"}).click();
  await expect(page.getByRole("heading",{name:"当前决策 job:task-41"})).toBeVisible();
  await expect(page.getByRole("button",{name:"下一项"})).toHaveCount(0);
  await page.getByRole("link",{name:"返回待办"}).click();
  await expect(page).toHaveURL(/after=cursor-40/);
  const returned=page.getByRole("listitem").filter({hasText:"人工决策 41"}).getByRole("link");
  await expect(returned).toBeFocused();
  await page.getByRole("link",{name:"回到待办首页"}).click();
  await expect(page.getByText("已显示 40 项 · 共 41 项")).toBeVisible();
  expect(pageCalls).toContain("scope=all&limit=1&cursor=cursor-40");
  expect(operations).toEqual([]);
});
