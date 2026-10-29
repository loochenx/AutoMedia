import { expect, test } from "@playwright/test";

for (const timeout of [false, true]) {
  test(timeout ? "超时原目录核对不触发转存写入" : "恢复原文件携带已审阅的任务和转存版本", async ({ page }) => {
    let confirms = 0;
    let checks = 0;
    let resumed = false;
    await page.route("**/api/v1/**", async route => {
      const url = new URL(route.request().url());
      let body: unknown = {};
      if (url.pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
      if (url.pathname === "/api/v1/jobs/track") body = { items: [], missingIds: ["media:task-recovery"] };
      if (url.pathname === "/api/v1/subscriptions/sub-recovery") body = {
        id: "sub-recovery", title: "恢复验收", tmdbId: 90001, kind: "tv", season: 1, enabled: true,
        episodes: [{ season: 1, episode: 3, taskId: "task-recovery", status: resumed ? "pending_organize" : "failed",
          canConfirmFile: !resumed && !timeout, canRetry: false,
          failure: resumed ? null : { code: timeout ? "transfer_timeout" : "file_not_matched", message: "原文件待核对" } }],
      };
      if (url.pathname.endsWith("/transfer-files")) {
        checks += 1;
        expect(url.searchParams.get("verify")).toBe(timeout ? "true" : null);
        body = {
          files: timeout ? [] : [{ fileId: "file-original", name: "恢复验收.S01E03.mkv", size: 100000000 }],
          recovery: { taskId: "task-recovery", taskVersion: "task-v1", transferVersion: "transfer-v1",
            status: timeout ? "reconcile" : "ready", reason: "复核原文件", suggestedFileId: "file-original" },
          remoteCheck: timeout ? { reason: "原远端提交结果仍需核实", directoryCount: 2, fileCount: 3, providerSubmissionConfirmed: false } : null,
        };
      }
      if (url.pathname.endsWith("/confirm-file")) {
        confirms += 1;
        expect(route.request().postDataJSON()).toEqual({ fileId: "file-original", taskVersion: "task-v1", transferVersion: "transfer-v1" });
        resumed = true;
        body = { state: "pending_organize", jobId: "media:task-recovery" };
      }
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
    });
    await page.goto("/subscriptions/sub-recovery");
    await page.getByRole("button", { name: timeout ? "核对原文件" : "指认文件", exact: true }).click();
    if (timeout) {
      await expect(page.getByRole("dialog")).toContainText("原远端提交结果仍需核实");
      await expect(page.getByRole("button", { name: "就是这个" })).toHaveCount(0);
      expect(confirms).toBe(0);
    } else {
      await expect(page.getByRole("dialog")).toContainText("与本集匹配");
      await page.getByRole("button", { name: "就是这个" }).click();
      await expect(page.getByText("已指认文件，正在整理入库")).toBeVisible();
      expect(confirms).toBe(1);
    }
    expect(checks).toBe(1);
  });
}
