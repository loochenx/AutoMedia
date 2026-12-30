import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("补搜完成不是入库；仅有新交付数量才显示入库，任务总数不依赖功能明细", async ({ page }) => {
  await installMobileFixtures(page);
  await page.addInitScript(() => {
    class FixtureSource extends EventTarget {
      constructor() {super(); Object.assign(window,{emitAutoMediaEvent: (name:string,payload:unknown) => this.dispatchEvent(new MessageEvent(name,{data:JSON.stringify({payload})}))});}
      close() {}
    }
    Object.assign(window,{EventSource:FixtureSource});
  });
  await page.route("**/api/v1/jobs/summary",r=>r.fulfill({json:{
    decisionInbox:true,decisionDeepLinks:true,counts:{queued:1,running:2,succeeded:104,failed:1,cancelled:0}
  }}));
  await page.goto("/jobs/queue?state=done&history=failed");
  await expect(page.getByRole("button",{name:/处理记录\s*105/})).toBeVisible();
  const send=async(type:string,payload:object)=>page.evaluate(([e,p])=>{
    (window as unknown as {emitAutoMediaEvent: (e:string,p:unknown)=>void}).emitAutoMediaEvent(String(e),p);
  },[type,payload] as const);
  // Old servers previously used this event name for a read-only prewarm.
  await send("express.ready",{source:"prewarm",job_id:"job-1",count:16,delivered_count:0});
  await expect(page.getByText("补搜完成",{exact:true})).toBeVisible();
  await expect(page.getByText("已可播放",{exact:true})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"查看作业",exact:true})).toBeVisible();
  await send("express.completed",{source:"manual",job_id:"job-2",delivered_count:0});
  await expect(page.getByText("作业已完成",{exact:true})).toBeVisible();
  await send("express.ready",{transfer_id:"transfer-1",delivered_count:1});
  await expect(page.getByText("本次入库 1 集",{exact:true})).toBeVisible();
  await expect(page.getByRole("button",{name:"查看媒体库",exact:true})).toBeVisible();
});
