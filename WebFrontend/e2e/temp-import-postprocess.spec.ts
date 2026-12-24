import { expect, test } from "@playwright/test";

test("人工入库后处理失败可见且重试沿用原作业", async ({ page }, testInfo) => {
  let retried = false;
  const writes: string[] = [];
  const group = {
    groupId: "group-1", folder: "电影/测试作品", query: "测试作品", status: "failed",
    reason: "元数据整理失败：NFO 服务暂时不可用", fileCount: 1, revision: 1,
    candidates: [], jobId: "apply-1",
    files: [{ fileId: "file-1", source: { name: "movie.mkv", path: "/MediaTemp/人工入库/movie.mkv", size: 100 },
      status: "moved", sameEpisode: [], recycle: [],
      result: { actualPath: "/Media/电影/测试作品/movie.mkv", strmDone: true } }],
  };
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    if (pathname === "/api/v1/settings") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ tempDir: "/MediaTemp" }) });
    if (request.method() === "POST") writes.push(pathname);
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    else if (pathname === "/api/v1/system/status") body = { components: { database: { ready: true } } };
    else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    else if (pathname.endsWith("/groups/group-1/retry")) {
      retried = true;
      body = { jobId: "apply-1", state: "queued" };
    } else if (pathname.endsWith("/runs/latest") || pathname.endsWith("/runs/run-1")) {
      body = { runId: "run-1", state: "succeeded", counts: retried ? { queued: 1 } : { failed: 1 } };
    } else if (pathname.endsWith("/groups")) {
      body = { total: retried ? 0 : 1, offset: 0, items: retried ? [] : [group] };
    } else if (pathname.endsWith("/groups/group-1")) {
      body = { ...group, status: retried ? "queued" : "failed" };
    }
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/maintenance/temp-import");
  await expect(page.getByText(/失败 · 1 个视频 · 元数据整理失败/)).toBeVisible();
  await expect(page.getByRole("button", { name: "收起", exact: true })).toHaveAttribute("aria-expanded", "true");
  await expect(page.getByRole("link", { name: "查看关联入库作业" })).toHaveAttribute("href", "/jobs/apply-1");
  await expect(page.getByText(/已入库：.*STRM 已生成/)).toBeVisible();
  await expect(page.getByRole("button", { name: "本组入库" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "重试失败项" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("temp-import-failed.png"), fullPage: true });
  await page.getByRole("button", { name: "重试失败项" }).click();
  await expect(page.getByText("暂无项目。", { exact: true })).toBeVisible();
  expect(writes).toEqual(["/api/v1/temp-import/runs/run-1/groups/group-1/retry"]);
});

test("扫描前解释会自动入库的范围，成功后刷新仍打开原扫描", async ({ page }) => {
  let starts = 0;
  const scanReads: string[] = [];
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    else if (pathname === "/api/v1/system/status") body = { components: { database: { ready: true } } };
    else if (pathname === "/api/v1/settings") body = { tempDir: "/TempFixture" };
    else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    else if (pathname.endsWith("/runs/latest")) body = { runId: "previous" };
    else if (pathname.endsWith("/sources")) body = {root:"/TempFixture/人工入库",sampleFolders:1,sampleFiles:1,total:3001,partial:true,startFresh:false,scopeToken:"signed-fixture"};
    else if (pathname === "/api/v1/temp-import/runs" && request.method() === "POST") {
      expect(request.postDataJSON()).toEqual({scopeToken:"signed-fixture",startFresh:false});
      starts++;
      body = { jobId: "original" };
    } else if (pathname.endsWith("/runs/original") || pathname.endsWith("/runs/previous")) {
      scanReads.push(pathname);
      body = { runId: pathname.split("/").pop(), state: "succeeded", directories: { done: 4, total: 4 },
        counts: { imported: 1, queued: 2 } };
    } else if (pathname.endsWith("/groups")) body = { total: 0, items: [] };
    await route.fulfill({ json: body });
  });
  await page.goto("/library/import");
  await page.getByRole("button", { name: "检查入库范围", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("/TempFixture/人工入库");
  await expect(dialog).toContainText("无冲突的文件会自动入库");
  expect(starts).toBe(0);
  await expect(dialog.getByRole("button",{name:"开始扫描并入库"})).toBeDisabled();
  await dialog.getByRole("button",{name:"仅读取一级目录"}).click();
  await expect(dialog.getByText(/首批.*共 3001 项/)).toBeVisible();
  await dialog.getByRole("button", { name: "开始扫描并入库" }).click();
  await expect(page).toHaveURL(/run=original/);
  await expect(page.getByText("扫描完成", { exact: true })).toBeVisible();
  scanReads.length = 0;
  await page.reload();
  await expect(page.getByText(/已入库 1 组.*2 组入库中/)).toBeVisible();
  expect(scanReads).toContain("/api/v1/temp-import/runs/original");
  expect(scanReads).not.toContain("/api/v1/temp-import/runs/previous");
  expect(starts).toBe(1);
});
