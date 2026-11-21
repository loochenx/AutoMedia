import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("添加订阅选季后只提交一次，并可从进度继续查看", async ({ page }) => {
  const state = await installMobileFixtures(page);
  await page.goto("/subscriptions/add");
  await expect(page.getByText("搜索想订阅的内容")).toBeVisible();
  expect(state.discoveryRequests).toHaveLength(0);
  await page.getByRole("searchbox", { name: "搜索片名或原名" }).fill("九门");
  await page.getByRole("button", { name: /九门/ }).click();
  await page.getByLabel("订阅季", { exact: true }).selectOption("2");
  await page.getByLabel("起始集数", { exact: true }).fill("3");
  await page.getByRole("button", { name: "订阅本季" }).click();
  await expect(page).toHaveURL(/\/subscriptions\/sub-created/);
  await expect(page.getByRole("heading", { level: 1, name: "九门" })).toBeVisible();
  expect(state.subscriptionBodies).toHaveLength(1);
  expect(state.subscriptionBodies[0]).toMatchObject({ season: 2, startEpisode: 3 });
});

test("订阅创建失败时保留所选季与起始集", async ({ page }) => {
  const state = await installMobileFixtures(page); state.failNextSubscription = true;
  await page.goto("/subscriptions/tmdb/tv/271016?discover=1&q=九门&kind=tv");
  await page.getByLabel("订阅季", { exact: true }).selectOption("2");
  await page.getByLabel("起始集数", { exact: true }).fill("3");
  await page.getByRole("button", { name: "订阅本季" }).click();
  await expect(page.getByRole("status")).toContainText("订阅创建失败");
  await expect(page.getByLabel("订阅季", { exact: true })).toHaveValue("2");
  await expect(page.getByLabel("起始集数", { exact: true })).toHaveValue("3");
});

test("前进后退与旧发现地址保留搜索条件", async ({ page }) => {
  await installMobileFixtures(page);
  await page.goto("/discover?q=九门&kind=tv");
  await expect(page).toHaveURL(/\/subscriptions\/add\?q=/);
  await page.getByRole("button", { name: /九门/ }).click();
  await page.goBack();
  await expect(page.getByRole("searchbox")).toHaveValue("九门");
  await page.goForward();
  await expect(page.getByRole("heading", { level: 1, name: "九门" })).toBeVisible();
  await page.goto("/subscriptions?discover=1&q=九门&kind=tv");
  await expect(page).toHaveURL(/\/subscriptions\/add\?q=/);
});

test("服务查询失败仍可进入配置，修改未保存时可选择继续或放弃", async ({ page }) => {
  const state = await installMobileFixtures(page); state.failSystemStatus = true;
  await page.goto("/manage");
  await page.getByRole("link", { name: /配置中心/ }).last().click();
  await page.getByRole("link", { name: "网络与代理", exact: true }).click();
  await page.getByLabel("HTTP 代理", { exact: true }).fill("http://127.0.0.1:7890");
  const nav = page.viewportSize()!.width < 768 ? page.getByRole("navigation", { name: "底部导航" }) : page.getByRole("navigation", { name: "主导航" });
  await nav.getByRole("link", { name: "订阅", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "有尚未保存的修改" })).toBeVisible();
  await page.getByRole("button", { name: "继续编辑" }).click();
  await expect(page.getByLabel("HTTP 代理", { exact: true })).toHaveValue("http://127.0.0.1:7890");
  await nav.getByRole("link", { name: "订阅", exact: true }).click();
  await page.getByRole("button", { name: "放弃修改并离开" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "订阅", exact: true })).toBeVisible();
});

test("任务默认收起，顶栏通知可直接打开", async ({ page }) => {
  await installMobileFixtures(page);
  await page.goto("/dashboard");
  await expect(page.locator(".job-float")).toHaveClass(/collapsed/);
  await expect(page.locator(".job-float-body")).toHaveCount(0);
  await page.getByRole("button", { name: /通知，1 条未读/ }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await page.goto("/jobs");
  await expect(page.locator(".job-float")).toHaveCount(0);
});

test("通知面板适配窄屏，清空后即时更新列表和未读数", async ({ page }) => {
  const mobile = page.viewportSize()!.width < 768;
  if (mobile) await page.setViewportSize({ width: 320, height: 640 });
  await installMobileFixtures(page);
  let cleared = false;
  let reconcileReads = 0;
  let finishRead!: () => void;
  const waitForRead = new Promise<void>((resolve) => { finishRead = resolve; });
  await page.route("**/api/v1/notifications", async (route) => {
    if (!cleared) return route.fallback();
    reconcileReads += 1;
    await waitForRead;
    return route.fulfill({ json: { unread: 0, items: [], conditions: [] } });
  });
  await page.route("**/api/v1/notifications/clear", (route) => {
    cleared = true;
    return route.fulfill({ json: { unread: 0, readBefore: "2026-10-24T08:00:00+08:00" } });
  });

  try {
    await page.goto("/dashboard");
    const bell = page.getByRole("button", { name: "通知，1 条未读" });
    await bell.focus();
    await bell.click();
    const panel = page.getByRole("dialog", { name: "通知" });
    await expect(panel.getByText("资源检索失败")).toBeVisible();
    const bounds = (await panel.boundingBox())!;
    const title = (await panel.getByRole("heading", { name: "通知" }).boundingBox())!;
    expect(title.height).toBeLessThan(30);
    expect(await panel.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
    if (mobile) {
      expect(bounds.width).toBe(320);
      expect(bounds.y + bounds.height).toBeCloseTo(640);
    } else {
      expect(bounds.width).toBeLessThanOrEqual(448);
      expect(bounds.x + bounds.width).toBeGreaterThan(page.viewportSize()!.width - 48);
    }

    await panel.getByRole("button", { name: "清空通知" }).click();
    await expect(panel.getByText("暂无通知")).toBeVisible();
    await expect(page.locator(".notify-bell")).toHaveAccessibleName("通知");
    await expect.poll(() => reconcileReads).toBe(1);
    await panel.getByRole("button", { name: "关闭" }).click();
    await expect(page.getByRole("button", { name: "通知", exact: true })).toBeFocused();
  } finally {
    finishRead();
  }
});

test("手机筛选先编辑再应用，重置取消不改变当前列表", async ({ page }) => {
  test.skip(page.viewportSize()!.width >= 768, "手机筛选面板场景");
  await installMobileFixtures(page);
  await page.goto("/resources");
  await page.getByRole("button", { name: /更多筛选/ }).click();
  const sheet = page.getByRole("dialog", { name: "筛选", exact: true });
  await sheet.getByLabel("资源来源", { exact: true }).selectOption("telegram");
  await sheet.getByLabel("网盘类型", { exact: true }).selectOption("115");
  expect(new URL(page.url()).searchParams.get("provider")).toBeNull();
  await sheet.getByRole("button", { name: "查看结果" }).click();
  await expect(page).toHaveURL(/provider=telegram/);
  expect(new URL(page.url()).searchParams.get("cloudType")).toBe("115");
  await page.getByRole("button", { name: /更多筛选/ }).click();
  await page.getByRole("button", { name: "重置", exact: true }).click();
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await expect(page).toHaveURL(/provider=telegram/);
});

test("返回订阅列表恢复筛选、已加载内容和滚动位置", async ({ page }) => {
  const state = await installMobileFixtures(page); state.manySubscriptions = true;
  await page.goto("/subscriptions?q=将夜");
  await expect(page.locator(".poster-card")).toHaveCount(40);
  const card = page.locator(".poster-card").nth(20);
  await card.scrollIntoViewIfNeeded();
  const previous = await page.evaluate(() => window.scrollY);
  expect(previous).toBeGreaterThan(300);
  await card.click();
  await expect(page.getByRole("region", { name: "订阅概况" })).toBeVisible();
  await page.getByRole("link", { name: "返回我的订阅", exact: true }).click();
  await expect(page.getByRole("searchbox")).toHaveValue("将夜");
  await expect(page.locator(".poster-card")).toHaveCount(40);
  await expect(card).toBeFocused();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(previous - 10);
});
