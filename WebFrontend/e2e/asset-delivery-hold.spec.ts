import { expect, test } from "@playwright/test";

test("处理原因筛选直达原任务、编号和文件核对", async ({ page }) => {
  const base = { kind: "media_pipeline", module: "media", subscriptionId: "sub-review", season: 2, source: "subscription" };
  const mapping = { ...base, id: "media:mapping", title: "第一集", episode: 1, state: "waiting_user",
    deliveryHeld: true, deliveryHoldCode: "original_file_interpretation_withdrawn" };
  const transfer = { ...base, id: "media:late", title: "第二集", episode: 2, state: "waiting_user",
    deliveryHeld: true, deliveryHoldCode: "identity_original_transfer_review", events: [] };
  const files = { ...base, id: "media:files", title: "第三集", episode: 3, state: "failed",
    domainTaskId: "files", error: { code: "file_identity_unconfirmed" } };
  const items = { episode_mapping: mapping, original_transfer: transfer, original_file: files };
  let receipt = false;
  const writes: string[] = [];
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    if (request.method() !== "GET") writes.push(pathname);
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    else if (pathname === "/api/v1/jobs") {
      const key = searchParams.get("attention") as keyof typeof items;
      body = { items: key ? [items[key]] : Object.values(items) };
    } else if (decodeURIComponent(pathname) === "/api/v1/jobs/media:mapping") body = mapping;
    else if (decodeURIComponent(pathname) === "/api/v1/jobs/media:files") body = files;
    else if (decodeURIComponent(pathname) === "/api/v1/jobs/media:late") body = transfer;
    else if (pathname.endsWith("/diagnostics")) body = {
      entries: [{ id: "original-115", source: "transfer", stage: receipt ? "reservation_outcome" : "submit_authorized" }],
    };
    await route.fulfill({ json: body });
  });

  await page.goto("/jobs?state=attention");
  const filter = page.getByRole("combobox", { name: "按处理原因筛选" });
  await filter.selectOption("episode_mapping");
  await expect(page.getByText("第一集", { exact: true })).toBeVisible();
  await expect(page.getByText("第二集", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: /第一集/ }).click();
  await page.getByRole("button", { name: "核对编号" }).click();
  await expect(page).toHaveURL(/\/subscriptions\/sub-review\?episode=2x1&action=mapping$/);

  await page.goBack();
  await page.getByRole("link", { name: "返回任务中心" }).click();
  await expect(filter).toHaveValue("episode_mapping");
  await filter.selectOption("original_file");
  await page.getByRole("button", { name: /第三集/ }).click();
  await page.getByRole("button", { name: "查看文件处理方式" }).click();
  await expect(page).toHaveURL(/\/subscriptions\/sub-review\?episode=2x3&task=files&action=files$/);

  await page.goBack();
  await page.getByRole("link", { name: "返回任务中心" }).click();
  await filter.selectOption("original_transfer");
  await page.getByRole("button", { name: /第二集/ }).click();
  await expect(page).toHaveURL(/\/jobs\/media%3Alate$/);
  await expect(page.getByText("已取得提交许可")).toBeHidden();
  await page.getByText("原转存核对记录").click();
  await expect(page.getByText("已取得提交许可")).toBeVisible();
  receipt = true;
  await expect(page.getByRole("button", { name: "刷新本地记录" })).toBeVisible();
  await page.getByRole("button", { name: "刷新本地记录" }).click();
  await expect(page.getByText("本地回执")).toBeVisible();
  expect(writes).toEqual([]);
});

test("交付暂停保留原阶段，恢复被拒时继续暂停", async ({ page }, testInfo) => {
  let resumeRequests = 0;
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    let body: unknown = {};
    if (pathname.endsWith("/retry")) {
      resumeRequests += 1;
      await route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "目录绑定已变化，请先恢复原配置" }) });
      return;
    }
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    else if (pathname === "/api/v1/system/status") body = { components: { database: { ready: true } } };
    else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    else if (pathname === "/api/v1/jobs/held-delivery") body = {
      id: "held-delivery", kind: "media_pipeline", module: "media", title: "沧元图 S01E100 · 暂停恢复验收",
      state: "waiting_user", pipelineState: "transferring", completionPolicy: "asset_delivery_v1",
      assetDeliveryStatus: "not_started", deliveryHeld: true, deliveryHoldCode: "delivery_binding_changed",
      deliveryHoldReason: "媒体目录绑定已变化，请核对原挂载", canRetry: true, canCancel: false,
      canSelectCandidate: false, events: [],
    };
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/jobs/held-delivery");
  await expect(page.getByText("交付暂停", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("媒体目录绑定已变化，请核对原挂载", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "安全取消" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "选源", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "恢复交付" }).click();
  await expect(page.getByText("目录绑定已变化，请先恢复原配置", { exact: true })).toBeVisible();
  expect(resumeRequests).toBe(1);
  await expect(page.getByText("交付暂停", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("已交付", { exact: true })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("delivery-held.png"), fullPage: true });
});
