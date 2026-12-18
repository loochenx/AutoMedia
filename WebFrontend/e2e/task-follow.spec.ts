import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("跟进任务在导航提示，不占正文；重试确认与解除跟进分开", async ({ page }, testInfo) => {
  if (testInfo.project.name === "mobile") await page.setViewportSize({width:320,height:640});
  await installMobileFixtures(page);
  const mutations: string[] = [];
  page.on("request", req => {
    if (new URL(req.url()).pathname.startsWith("/api/v1/") && req.method() !== "GET") mutations.push(req.method());
  });
  await page.route("**/api/v1/jobs/track?*", route => route.fulfill({json:{items:[{
    id:"job:mobile-1", title:"跟进失败示例", kind:"demo", state:"failed", canRetry:true, canResubmit:true,
    error:{message:"raw-private-error fixture"},
  }], missingIds:[]}}));
  await page.goto("/config?tab=paths");
  const main = page.getByRole("main");
  await expect(main.getByRole("heading",{name:"配置中心"})).toBeVisible();
  const nav = page.getByRole("navigation", {name:page.viewportSize()!.width<768 ? "底部导航":"主导航"});
  const tasks = nav.getByRole("link",{name:"任务",exact:true});
  await expect(tasks.locator(".task-follow-count")).toHaveText("1");
  await expect(tasks).toHaveAttribute("href","/jobs");
  await expect(tasks).toHaveAccessibleDescription(/1 项待处理/);
  await expect(page.locator(".job-float")).toHaveCount(0);
  await expect(main.getByText("跟进失败示例")).toHaveCount(0);
  await tasks.click();
  await expect(main.getByRole("heading",{name:"任务中心"})).toBeVisible();
  await main.getByRole("link",{name:"查看跟进任务"}).click();
  const tracked = main.getByRole("region",{name:"我触发的任务"});
  await expect(tracked.getByText("跟进失败示例")).toBeVisible();
  await expect(main.getByText(/raw-private-error/)).toHaveCount(0);
  const retry = main.getByRole("button",{name:"重新提交转存"});
  await retry.click();
  const guard = page.getByRole("dialog",{name:"重新提交转存"});
  await expect(guard.getByText(/确认无任务和文件后提交一次/)).toBeVisible();
  await guard.getByRole("button",{name:"取消"}).click();
  await expect(retry).toBeFocused();
  await tracked.getByRole("button",{name:"不再跟进：跟进失败示例"}).click();
  await expect(tasks.locator(".task-follow-count")).toHaveCount(0);
  await expect(tasks).not.toHaveAttribute("aria-describedby");
  await expect(main.getByText("暂无跟进任务")).toBeVisible();
  await main.getByRole("link",{name:"查看全部任务"}).click();
  await expect(main.getByRole("link",{name:"查看跟进任务"})).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(mutations).toEqual([]);
});
