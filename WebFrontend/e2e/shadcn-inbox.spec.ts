import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("统一待办操作保留链接语义、手机命中区和返回焦点", async ({ page }, testInfo) => {
  await installMobileFixtures(page);
  const writes: string[] = [];
  page.on("request", req => {
    if (req.url().includes("/api/v1/") && req.method() !== "GET") writes.push(req.method());
  });
  await page.route("**/api/v1/jobs/summary", route => route.fulfill({ json: {
    decisionInbox: true, functions: {}, modules: {}, queue: {},
  } }));
  await page.route("**/api/v1/reviews/inbox?*", route => route.fulfill({ json: {
    items: [{ id: "job:sample", kind: "job", ownerId: "sample", itemId: null,
      title: "剧集编号核对", reason: null, updatedAt: "2026-12-17", cursor: "sample" }],
    total: 1, asOf: "2026-12-17", nextCursor: null,
  } }));
  await page.route(/\/api\/v1\/jobs\/job(?::|%3A)sample$/i, route => route.fulfill({ json: {
    id: "job:sample", title: "剧集编号核对", state: "waiting_user", kind: "strm_rebuild",
    source: "manual", module: "system", events: [], children: [], relatedTasks: [],
  } }));
  await page.goto("/jobs?state=attention");
  const row = page.getByRole("listitem").filter({ hasText: "剧集编号核对" });
  const action = row.getByRole("link", { name: "查看任务" });
  await expect(action).toHaveAttribute("data-slot", "button");
  await expect(action).toHaveAttribute("data-variant", "default");
  await expect(row.locator('[data-slot="badge"]')).toHaveText("作业");
  await expect(row.getByText("作业", { exact: true })).toHaveCount(1);
  const width = page.viewportSize()!.width;
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  const hit = await action.boundingBox();
  expect(hit!.height).toBeGreaterThanOrEqual(width < 768 ? 44 : 32);
  const screenshot = testInfo.outputPath("decision-inbox.png");
  await page.screenshot({ path: screenshot });
  await testInfo.attach("待办列表", { path: screenshot, contentType: "image/png" });
  await action.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "剧集编号核对" })).toBeVisible();
  await page.getByRole("link", { name: "返回待办" }).click();
  await expect(action).toBeFocused();
  expect(writes).toEqual([]);
});
