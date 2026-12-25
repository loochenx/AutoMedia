import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

const start = "2026-11-11T08:00:00Z", end = "2026-11-11T08:04:00Z", later = "2026-12-25T01:24:00Z";
const change = {id:"failure",fromState:"transferring",toState:"failed",createdAt:end};
const note = {id:"note",fromState:"failed",toState:"failed",createdAt:later};
const cases = [
  {name:"失败事件给出结束时间，忽略之后的维护记录",state:"failed",events:[change,note],until:end},
  {name:"历史失败缺少结束依据，刷新后也不提供未封闭的日志",state:"failed",events:[note],until:null},
  {name:"正在运行的任务可以查看从开始时间起的日志",state:"running",events:[],until:""},
];
for (const sample of cases) test(sample.name, async ({page}) => {
  await installMobileFixtures(page);
  const reads:Array<{since:string|null;until:string|null}> = [], writes:string[] = [];
  page.on("request", r => { if (r.url().includes("/api/v1/") && r.method()!=="GET") writes.push(r.method()); });
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)sample$/i, r=>r.fulfill({json:{
    id:"media:sample",kind:"media_pipeline",title:"示例 S01E08",state:sample.state,
    pipelineState:sample.state==="running"?"transferring":"failed",createdAt:start,startedAt:start,
    updatedAt:later,completedAt:null,events:sample.events,children:[],relatedTasks:[],
  }}));
  await page.route("**/api/v1/logs?*",r=>{
    const q=new URL(r.request().url()).searchParams;
    reads.push({since:q.get("since"),until:q.get("until")});
    return r.fulfill({json:{items:[],nextCursor:null,oldestEventAt:later,newestEventAt:later}});
  });
  await page.goto("/jobs/media%3Asample");
  await expect(page.getByRole("heading",{name:"示例 S01E08"})).toBeVisible();
  const link = page.getByRole("link",{name:"查看同期运行日志"});
  if(sample.until===null){
    await expect(link).toHaveCount(0);
    await page.reload();
    await expect(page.getByRole("heading",{name:"示例 S01E08"})).toBeVisible();
    await expect(link).toHaveCount(0);
    await page.getByText("执行记录与任务信息",{exact:false}).click();
    await expect(page.getByText("起止时间不完整，无法定位同期日志。")).toBeVisible();
    expect(reads).toHaveLength(0);
  } else {
    await link.click();
    for(let pass=0;pass<2;pass++){
      if(pass) await page.reload();
      const badge = page.getByRole("status").filter({hasText:"这段时间的全站日志"});
      await expect(badge).toBeVisible();
      if(sample.until) await expect(page.getByText("所选时段不在当前日志范围内")).toBeVisible();
      await expect.poll(()=>reads.length).toBeGreaterThan(pass);
      expect(new URL(page.url()).searchParams.get("until")).toBe(sample.until||null);
      expect(reads.every(r=>r.since===start && r.until===(sample.until||null))).toBe(true);
    }
  }
  expect(writes).toEqual([]);
});
