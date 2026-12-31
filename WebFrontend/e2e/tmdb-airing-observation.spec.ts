import { test, expect } from "@playwright/test";
import { existingSubscription, installMobileFixtures } from "./mobileFixtures";

test("TMDB 播出核对是只读观察，不把候选集挂到补集按钮", async ({page})=>{
  await installMobileFixtures(page);
  const mutations: string[]=[];
  page.on("request",r=>{if(r.method()!=="GET"&&r.url().includes("/api/"))mutations.push(r.url());});
  await page.route("**/api/v1/subscriptions/sub-1",r=>r.fulfill({json:{...existingSubscription,
    airingObservation:{state:"partial",asOf:"2026-12-30T18:00:00Z",aired:33,held:31,unmatchedHeld:1,unverifiedAiring:1,wholeWorkHeld:false,reviewRequired:false,unverified:0,unregistered:[{season:2,episode:36}]}
  }}));
  await page.goto("/subscriptions/sub-1");
  const summary=page.getByText("TMDB 播出核对 · 部分已核实");
  await expect(summary).toBeVisible();await summary.click();
  const box=page.locator("details").filter({has:summary});
  await expect(box.getByText("S02E36",{exact:true})).toBeVisible();
  await expect(box.getByText("保留历史转存保护：31 集（播出已核实）。")).toBeVisible();
  await expect(box.getByText("保留历史转存保护：1 集（播出待核实）。")).toBeVisible();
  await expect(box.getByText("播出信息待核实：1 集。")).toBeVisible();
  await expect(box.locator("button,a")).toHaveCount(0);expect(mutations).toEqual([]);
});

test("服务要求人工核实后显示暂停，不把未覆盖历史记录写成零缺集",async ({page})=>{
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/sub-1",r=>r.fulfill({json:{...existingSubscription,
    airingObservation:{state:"stale",asOf:"2026-12-30T18:00:00Z",aired:0,held:0,unmatchedHeld:32,unverifiedAiring:0,wholeWorkHeld:false,reviewRequired:true,unverified:0,unregistered:[]}
  }}));
  await page.goto("/subscriptions/sub-1");
  const summary=page.getByText("TMDB 播出核对 · 已暂停");
  await summary.click();
  const box=page.locator("details").filter({has:summary});
  await expect(box.getByText("服务要求人工核实，已暂停自动查询。")).toBeVisible();
  await expect(box.getByText("保留历史转存保护：32 集（播出待核实）。")).toBeVisible();
  await expect(box.getByText(/已播 0 集/)).toHaveCount(0);
  await expect(box.locator("button,a")).toHaveCount(0);
});
