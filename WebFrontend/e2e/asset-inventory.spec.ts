import { expect, test } from "@playwright/test";

const scan = { id: "scan-1", status: "published", reason: "", startedAt: "2026-10-16T06:30:00Z", finishedAt: "2026-10-16T06:30:02Z" };
const observation = {
  path: "电影/这是一个用于检查窄屏长路径换行的作品名称（2026） {tmdb-12345}/movie.strm",
  sha256: "abc123".repeat(10), status: "unidentified", identity: null,
};
const episodeObservation = {
  ...observation, status: "verified", identity: { kind: "tv", tmdbId: 987654, season: 2, episode: 1 },
};

for (const empty of [false, true]) {
  test(empty ? "首次登记明确确认挂载再排队" : "资产问题、版本和后台扫描在各尺寸可用", async ({ page }, testInfo) => {
    let active = false;
    let registered = false;
    const root = { id: "root-1", path: "/media", health: "healthy", reason: "", inventoryState: "unknown", counts: { present: 2956 }, quarantinedCount: 46, issueCount: 46, publishedScanId: scan.id, latestScan: scan, lastCompleteAt: scan.finishedAt, isFresh: true, schedule: { enabled: 0, intervalSeconds: 900, nextScanAt: null } };
    await page.route("**/api/v1/**", async (route) => {
      const request = route.request();
      const { pathname } = new URL(request.url());
      let body: unknown = {};
      if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
      else if (pathname === "/api/v1/system/status") body = { components: { database: { ready: true } } };
      else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
      else if (pathname === "/api/v1/assets/overview") body = {
        configuredPath: empty ? "/media" : "/other-media", activeJobs: active ? [{ id: "job-1", kind: "asset_inventory_scan", targetId: "root-1", state: "queued" }] : [], recentJobs: [],
        roots: empty ? [] : [{ ...root, id: "other-root", path: "/other-media" }, root],
      };
      else if (pathname === "/api/v1/assets/register") {
        expect(request.postDataJSON()).toEqual({ configuredPath: "/media", mountConfirmed: true });
        registered = true; body = { jobId: "register-1", state: "queued" };
      } else if (pathname.endsWith("/scan")) {
        expect(pathname).toContain("/roots/root-1/");
        active = true; body = { jobId: "job-1", state: "queued" };
      } else if (pathname.endsWith("/scans")) body = [scan];
      else if (pathname.endsWith("/issues")) body = { total: 1, items: [{ path: observation.path, reason: "identity_conflict" }] };
      else if (pathname.endsWith("/versions")) body = [{ id: "v1", createdAt: scan.finishedAt, observation: episodeObservation }];
      else if (pathname.endsWith("/assets")) body = { total: 1, items: [{
        id: "asset-1", versionId: "v1", state: "present", observation: episodeObservation,
        episodeOutput: { tmdbId: 229192, season: 1, episode: 54 },
      }] };
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
    });
    await page.goto(empty ? "/maintenance/assets" : "/library/assets?root=root-1");
    await expect(page.getByRole("heading", { name: "媒体目录", exact: true })).toBeVisible();
    if (empty) {
      await page.getByRole("button", { name: "确认并登记" }).click();
      await expect(page.getByRole("dialog")).toContainText("首次登记会写入标识文件");
      expect(registered).toBe(false);
      await page.getByRole("button", { name: "已确认挂载，登记目录" }).click();
      await expect.poll(() => registered).toBe(true);
    } else {
      await expect(page.getByRole("combobox", { name: "选择媒体目录" })).toHaveValue("root-1");
      await expect(page.getByRole("link", { name: "查看扫描异常 · 46 项" })).toHaveAttribute("href", "#inventory-scan-issues");
      await expect(page.getByText("媒体身份冲突", { exact: true })).toBeVisible();
      await expect(page.getByText("当前整理编号 S01E54 · TMDB 229192")).toBeHidden();
      await page.getByText("文件信息", {exact:true}).click();
      await expect(page.getByText("文件编号 S02E01 · TMDB 987654", {exact:true})).toBeVisible();
      await expect(page.getByText("当前整理编号 S01E54 · TMDB 229192")).toBeVisible();
      await expect(page.getByRole("link", { name: "查看媒体", exact: true })).toHaveAttribute("href", "/library/asset%3Aroot-1%3Atv%3A229192");
      await page.getByText("文件信息", {exact:true}).click();
      await page.getByRole("button", { name: "查看版本" }).click();
      await expect(page.getByRole("heading", { name: "版本记录" })).toBeVisible();
      await expect(page.locator(".asset-versions").getByText("文件编号 S02E01 · TMDB 987654", { exact: true })).toBeVisible();
      await expect(page.getByText("当前整理编号 S01E54 · TMDB 229192")).toHaveCount(1);
      await expect(page.getByText("abc123abc123", { exact: true })).toBeVisible();
      await page.getByRole("dialog").getByRole("button", { name: "关闭" }).click();
      await page.getByRole("button", { name: "扫描目录", exact: true }).click();
      await expect(page.getByRole("button", { name: "扫描目录", exact: true })).toBeDisabled();
      await expect(page.getByText(/仍显示上次完整结果/)).toBeVisible();
      await page.screenshot({ path: testInfo.outputPath("asset-inventory.png"), fullPage: true });
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  });
}
