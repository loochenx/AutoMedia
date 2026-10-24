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
  await page.getByRole("button", { name: "查看", exact: true }).click();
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
