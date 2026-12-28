import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("添加订阅选季后只提交一次，并可从进度继续查看", async ({ page }) => {
  const state = await installMobileFixtures(page);
  await page.goto("/subscriptions/add");
  await expect(page.getByRole("searchbox", {name:"搜索片名"})).toBeVisible();
  expect(state.discoveryRequests).toHaveLength(0);
  await page.getByRole("searchbox", { name: "搜索片名" }).fill("九门");
  await page.getByRole("button", { name: /九门/ }).click();
  await page.getByLabel("订阅季", { exact: true }).selectOption("2");
  await page.getByRole("combobox", { name: "追更范围", exact: true }).selectOption("custom");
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
  await page.getByRole("combobox", { name: "追更范围", exact: true }).selectOption("custom");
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
  await page.getByRole("navigation", { name: "系统分区" }).getByRole("link", { name: "配置", exact: true }).click();
  const picker = page.getByRole("combobox", { name: "配置项" });
  const switchConfig = (tab: string, label: string) => page.viewportSize()!.width < 1024
    ? picker.selectOption(tab)
    : page.getByRole("navigation", { name: "配置分区" }).getByRole("link", { name: label, exact: true }).click();
  await switchConfig("network", "网络与代理");
  await page.getByLabel("HTTP 代理", { exact: true }).fill("http://127.0.0.1:7890");
  await switchConfig("paths", "基础路径");
  await expect(page.getByRole("dialog", { name: "有尚未保存的修改" })).toBeVisible();
  await page.getByRole("button", { name: "继续编辑" }).click();
  await expect(page.getByLabel("HTTP 代理", { exact: true })).toHaveValue("http://127.0.0.1:7890");
  if (page.viewportSize()!.width < 1024) await expect(picker).toHaveValue("network");
  await switchConfig("paths", "基础路径");
  await page.getByRole("button", { name: "放弃修改并离开" }).click();
  await expect(page).toHaveURL(/\/system\/config\/paths$/);
  await expect(page.getByText("115 网盘目录", { exact: true })).toBeVisible();
});

test("各模块从主导航进入，旧地址保留参数和锚点", async ({ page }) => {
  await installMobileFixtures(page);
  await page.goto("/dashboard?source=bookmark#recent-imported-heading");
  await expect(page).toHaveURL(/\/system\/status\?source=bookmark#recent-imported-heading$/);
  await expect(page.getByRole("heading", { name: "系统状态", exact: true })).toBeVisible();
  const navigation = page.getByRole("navigation", { name: page.viewportSize()!.width < 768 ? "底部导航" : "主导航" });
  await expect(navigation.getByRole("link", { name: "系统" })).toHaveAttribute("aria-current", "page");
  await navigation.getByRole("link", { name: "资源" }).click();
  await expect(page.getByRole("heading", { name: "资源检索" })).toBeVisible();
  await navigation.getByRole("link", { name: "任务" }).click();
  const taskNavigation = page.getByRole("navigation", { name: "任务分区" });
  await expect(taskNavigation).toBeVisible();
  await expect(taskNavigation.getByRole("link", { name: "运行日志" })).toHaveCount(0);
  await navigation.getByRole("link", { name: "系统" }).click();
  await page.getByRole("link", { name: "查看运行日志" }).click();
  await expect(page).toHaveURL(/\/system\/logs$/);
  await expect(page.getByRole("heading", { name: "运行日志", exact: true })).toBeVisible();
  await page.goto("/logs?level=WARNING&category=job_center#log-marker");
  await expect(page).toHaveURL(url => url.pathname === "/system/logs"
    && url.searchParams.get("level") === "WARNING"
    && url.searchParams.get("category") === "job_center" && url.hash === "#log-marker");
  await expect(page.getByRole("combobox", { name: "日志分类" })).toHaveValue("job_center");
  await navigation.getByRole("link", { name: "订阅" }).click();
  await page.getByRole("navigation", { name: "订阅分区" }).getByRole("link", { name: "已归档" }).click();
  await expect(page).toHaveURL(/\/subscriptions\/archived$/);
  await navigation.getByRole("link", { name: "媒体库" }).click();
  const library = page.getByRole("navigation", { name: "媒体库分区" });
  await library.getByRole("link", { name: "媒体目录" }).click();
  await expect(page.getByRole("heading", { name: "媒体目录", exact: true })).toBeVisible();
  await library.getByRole("link", { name: "人工入库" }).click();
  await expect(page).toHaveURL(/\/library\/import$/);
  await page.goto("/maintenance/temp-import/history/history-1?source=bookmark#preview");
  await expect(page).toHaveURL(/\/library\/import\/history\/history-1\?source=bookmark#preview$/);
  await expect(page.getByRole("heading", { name: "旧预演记录" })).toBeVisible();
  await library.getByRole("link", { name: "人工入库" }).click();
  await expect(page.getByRole("heading", { name: "人工入库", exact: true })).toBeVisible();
});

test("跟进只在任务导航提示，任务中心可查；顶栏通知可直接打开", async ({ page }) => {
  await installMobileFixtures(page);
  await page.goto("/dashboard");
  const navigation = page.getByRole("navigation", { name: page.viewportSize()!.width < 768 ? "底部导航" : "主导航" });
  const tasks = navigation.getByRole("link", {name:"任务", exact:true});
  await expect(tasks.locator(".task-follow-count")).toHaveText("1");
  await expect(tasks).toHaveAccessibleDescription(/本浏览器跟进 1 项任务/);
  await expect(page.locator(".job-float, .mini-job")).toHaveCount(0);
  await page.getByRole("button", { name: /通知，1 条未读/ }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await tasks.click();
  await page.getByRole("link", {name:"查看跟进任务"}).click();
  await expect(page.getByRole("heading", {name:"我触发的任务"})).toBeVisible();
  await expect(page.locator(".mini-job")).toHaveCount(1);
  await page.getByRole("link", {name:"查看全部任务"}).click();
  await expect(page.getByRole("heading", {name:"作业队列"})).toBeVisible();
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
    const confirmation = page.getByRole("dialog", { name: "清空通知？" });
    await confirmation.getByRole("button", { name: "取消" }).click();
    expect(cleared).toBe(false);
    await expect(panel.getByRole("button", { name: "清空通知" })).toBeFocused();
    await panel.getByRole("button", { name: "清空通知" }).click();
    await confirmation.getByRole("button", { name: "确认清空" }).click();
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
  await sheet.getByRole("group", { name: "资源来源" }).getByRole("button", { name: "Telegram", exact: true }).click();
  await sheet.getByRole("group", { name: "网盘类型" }).getByRole("button", { name: "115 网盘", exact: true }).click();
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
  await expect(page.locator(".poster-card")).toHaveCount(48);
  await page.getByRole("button",{name:"加载更多"}).click();
  await expect(page.locator(".poster-card")).toHaveCount(96);
  await expect(page).toHaveURL(/cursor=wall-2/);
  const card = page.locator(".poster-card").nth(70);
  await card.scrollIntoViewIfNeeded();
  const previous = await page.evaluate(() => window.scrollY);
  expect(previous).toBeGreaterThan(300);
  await card.click();
  await expect(page.getByRole("region", { name: "订阅概况" })).toBeVisible();
  await page.getByRole("link", { name: "返回我的订阅", exact: true }).click();
  await expect(page.getByRole("searchbox")).toHaveValue("将夜");
  await expect(page.locator(".poster-card")).toHaveCount(96);
  await expect(card).toBeFocused();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(previous - 10);
  await page.reload();
  await expect(page.locator(".poster-card")).toHaveCount(96);
});

test("订阅预览不写入，确认后跟踪首次核对", async ({ page }) => {
  const state = await installMobileFixtures(page);
  let inventoryCurrent = true;
  await page.route("**/api/v1/discovery/tv/271016/seasons/*/subscription-preview?*", route =>
    route.fulfill({ json: inventoryCurrent
      ? { scheduleState: "known", inventoryState: "current", airedCount: 2, presentCount: 1,
        missingCount: 1, followFromEpisode: 3 }
      : { scheduleState: "known", inventoryState: "unavailable", airedCount: 2, followFromEpisode: 3 } }));
  let receipt = "queued";
  await page.route("**/api/v1/subscriptions/sub-created", route => route.fulfill({ json: {
    id: "sub-created", title: "九门", tmdbId: 271016, kind: "tv", enabled: true, episodes: [], tasks: [],
    activeTaskCount: 0, season: 2, startEpisode: 3, initialReconcileState: receipt,
    inventoryState: "current", expectedCount: 0, presentCount: 0, missingCount: 0,
  } }));
  await page.goto("/subscriptions/tmdb/tv/271016?discover=1");
  await expect(page.getByText(/NAS 已有 1 集，缺 1 集/)).toBeVisible();
  expect(state.subscriptionBodies).toHaveLength(0);
  inventoryCurrent = false;
  await page.getByLabel("订阅季", { exact: true }).selectOption("2");
  await expect(page.getByText(/NAS 库存暂未核实/)).toBeVisible();
  await page.getByRole("combobox", { name: "追更范围", exact: true }).selectOption("future");
  await expect(page.getByText(/从第 3 集开始/)).toBeVisible();
  await page.getByRole("button", { name: "订阅本季" }).click();
  await expect(page.getByText("首次核对已排队。")).toBeVisible();
  expect(state.subscriptionBodies).toMatchObject([{ season: 2, startEpisode: 3 }]);
  receipt = "succeeded";
  await page.reload();
  await expect(page.locator(".subscription-counts")).toContainText("已播范围0 集");
  await expect(page.getByText("首次核对已排队。")).toHaveCount(0);
});
