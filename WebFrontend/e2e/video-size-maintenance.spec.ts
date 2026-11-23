import { expect, test } from "@playwright/test";

const scan = { id: "scan-1", status: "published", reason: "", startedAt: "2026-10-17T06:00:00Z", finishedAt: "2026-10-17T06:00:02Z" };
const root = {
  id: "root-1", path: "/media", health: "healthy", reason: "", inventoryState: "current",
  counts: { present: 1 }, quarantinedCount: 0, issueCount: 0, publishedScanId: scan.id,
  latestScan: scan, lastCompleteAt: scan.finishedAt, isFresh: true,
  schedule: { enabled: 0, intervalSeconds: 900, nextScanAt: null },
};

test("原视频大小维护显示真实状态、确认自动发布并可从失败重新核验", async ({ page }, testInfo) => {
  let saved = false;
  let queued = false;
  const summary = {
    enabled: true, autoPublish: false, state: "failed", coverageCount: 8, strmCount: 10, pendingCount: 2,
    observedAt: "2026-10-17T06:00:00Z", earliestExpiresAt: "2026-10-21T06:00:00Z", nextCheckAt: "2026-10-18T06:00:00Z",
    lastError: "大小保护未就绪，请查看作业", lastJob: { jobId: "size-job-1", state: "failed" },
    publication: { generation: "hidden-generation", state: "confirmed", relayConfirmedAt: "2026-10-17T06:01:00Z" },
  };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    let body: unknown = {};
    let status = 200;
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test-csrf" };
    else if (pathname === "/api/v1/system/status") body = { components: { database: { ready: true } } };
    else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    else if (pathname === "/api/v1/assets/overview") body = { configuredPath: "/media", roots: [root], activeJobs: [], recentJobs: [], videoSizeMaintenanceAvailable: true };
    else if (pathname.endsWith("/video-size-maintenance") && request.method() === "GET") body = summary;
    else if (pathname.endsWith("/video-size-maintenance") && request.method() === "PUT") {
      expect(request.headers()["x-csrf-token"]).toBe("test-csrf");
      expect(request.postDataJSON()).toEqual({ enabled: true, autoPublish: true });
      saved = true;
      body = { ...summary, autoPublish: true };
    } else if (pathname.endsWith("/video-size-maintenance/run")) {
      expect(request.headers()["x-csrf-token"]).toBe("test-csrf");
      expect(request.postDataJSON()).toEqual({ renewAll: false });
      queued = true;
      status = 202;
      body = { jobId: "size-job-2", state: "queued" };
    } else if (pathname.endsWith("/scans")) body = [scan];
    else if (pathname.endsWith("/issues")) body = { total: 0, items: [] };
    else if (pathname.endsWith("/assets")) body = { total: 0, items: [] };
    await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
  });

  await page.goto("/maintenance/assets");
  await expect(page.getByRole("heading", { name: "原视频大小维护" })).toBeVisible();
  await expect(page.getByText("核验失败", { exact: true })).toBeVisible();
  await expect(page.getByText(/已覆盖/)).toContainText("8 / 10");
  await expect(page.getByText(/大小保护未就绪，请查看作业/)).toBeVisible();
  await expect(page.getByText(/发布状态：已确认/)).toBeVisible();
  await expect(page.getByText("hidden-generation", { exact: true })).not.toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("video-size-maintenance.png"), fullPage: true });

  await page.getByRole("switch", { name: "自动向 Drivemby 更新大小元数据" }).click();
  await page.getByRole("button", { name: "保存维护策略" }).click();
  await expect(page.getByRole("dialog", { name: "启用自动发布" })).toContainText("不转存或下载视频");
  await page.screenshot({ path: testInfo.outputPath("video-size-confirmation.png"), fullPage: true });
  await page.getByRole("button", { name: "确认启用并保存" }).click();
  await expect.poll(() => saved).toBe(true);

  // 失败信息保留在页内，操作仍可重新排队，而不是把用户困在错误状态。
  await page.getByRole("button", { name: "核验并更新大小" }).click();
  await expect.poll(() => queued).toBe(true);
  await expect(page.getByText("大小核验已排队", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: /查看大小核验作业/ })).toHaveAttribute("href", "/jobs/size-job-1");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("失败大小作业重试后打开新作业，旧报告保持失败", async ({ page }) => {
  let submitted = false;
  const old = { id: "job:old-size", title: "旧大小核验", kind: "strm_video_sizes", module: "system", state: "failed", canRetry: true, events: [], error: { code: "video_size_evidence_incomplete", message: "旧大小证据不完整" } };
  const next = { id: "job:new-size", jobId: "new-size", title: "新的大小核验", kind: "strm_video_sizes", module: "system", state: "queued", canRetry: false, events: [] };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const pathname = decodeURIComponent(new URL(request.url()).pathname);
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test-csrf" };
    else if (pathname === "/api/v1/system/status") body = { components: { database: { ready: true } } };
    else if (pathname === "/api/v1/jobs/track") body = { items: [next], missingIds: [] };
    else if (pathname.endsWith("/job:old-size/retry")) {
      expect(request.method()).toBe("POST");
      expect(request.headers()["x-csrf-token"]).toBe("test-csrf");
      submitted = true;
      body = next;
    } else if (pathname.endsWith("/job:old-size")) body = old;
    else if (pathname.endsWith("/job:new-size")) body = next;
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/jobs/job%3Aold-size");
  await expect(page.getByText("旧大小证据不完整", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "重试", exact: true }).click();
  await expect.poll(() => submitted).toBe(true);
  await expect(page).toHaveURL(/\/jobs\/job(%3A|:)new-size$/);
  await expect(page.getByRole("heading", { name: "新的大小核验" })).toBeVisible();
  await expect(page.getByText("旧大小证据不完整", { exact: true })).not.toBeVisible();
});

test("切换目录时迟到的保存回执不会更新新目录的策略", async ({ page }) => {
  const roots = ["first", "second"].map(id => ({
    id, path: `/${id}`, health: "healthy", inventoryState: "current", counts: {},
    schedule: { enabled: false, intervalSeconds: 900 }, isFresh: true,
  }));
  const summary = (enabled: boolean) => ({
    enabled, autoPublish: false, state: "valid", coverageCount: 1, strmCount: 1, pendingCount: 0,
  });
  let finish!: () => void;
  const save = new Promise<void>(resolve => { finish = resolve; });
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    if (pathname === "/api/v1/auth/session") return route.fulfill({ json: { authenticated: true, csrfToken: "test" } });
    if (pathname.endsWith("/assets/overview")) return route.fulfill({
      json: { configuredPath: "/first", roots, activeJobs: [], recentJobs: [], videoSizeMaintenanceAvailable: true },
    });
    if (pathname.endsWith("/video-size-maintenance")) {
      if (request.method() === "PUT") await save;
      return route.fulfill({ json: summary(pathname.includes("/first/")) });
    }
    if (pathname.endsWith("/scans")) return route.fulfill({ json: [] });
    if (pathname.endsWith("/assets")) return route.fulfill({ json: { items: [], total: 0 } });
    return route.fulfill({ json: {} });
  });
  try {
    await page.goto("/library/assets");
    const policy = page.getByRole("switch", { name: "启用自动维护", exact: true });
    await expect(policy).toBeChecked();
    const submitted = page.waitForRequest(request => request.method() === "PUT" && request.url().includes("/first/video-size-maintenance"));
    await page.getByRole("button", { name: "保存维护策略" }).click();
    await submitted;
    await page.getByRole("combobox", { name: "选择媒体目录" }).selectOption("second");
    await expect(policy).not.toBeChecked();
    const received = page.waitForResponse(response => response.request().method() === "PUT" && response.url().includes("/first/video-size-maintenance"));
    finish();
    await received;
    await expect(page.getByRole("button", { name: "保存维护策略" })).toBeEnabled();
    await expect(policy).not.toBeChecked();
  } finally {
    finish();
  }
});
