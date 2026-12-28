import { expect, test } from "@playwright/test";

for (const mode of ["resume", "timeout", "adopt"] as const) {
  const timeout = mode === "timeout";
  const adoption = mode === "adopt";
  test(timeout ? "超时原目录核对不触发转存写入" : adoption ? "已有原文件按核对的资产版本收编" : "恢复原文件携带已审阅的任务和转存版本", async ({ page }) => {
    let confirms = 0;
    let adoptions = 0;
    let checks = 0;
    let resumed = false;
    await page.route("**/api/v1/**", async route => {
      const url = new URL(route.request().url());
      let body: unknown = {};
      if (url.pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test", fileReviewScope: "a".repeat(64) };
      if (decodeURIComponent(url.pathname).endsWith("/jobs/media:task-recovery")) body = {id:"media:task-recovery",domainTaskId:"task-recovery",kind:"media_pipeline",subscriptionId:"sub-recovery",season:1,episode:3,relatedTasks:[]};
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
            status: timeout ? "reconcile" : adoption ? "adopt_existing" : "ready", reason: "复核原文件", suggestedFileId: "file-original",
            ...(adoption ? { localAssetId: "asset-original", localAssetVersionId: "asset-v1" } : {}) },
          remoteCheck: timeout ? { reason: "原远端提交结果仍需核实", directoryCount: 2, fileCount: 3, providerSubmissionConfirmed: false } : null,
        };
      }
      if (url.pathname.endsWith("/confirm-file")) {
        confirms += 1;
        expect(route.request().postDataJSON()).toEqual({ fileId: "file-original", taskVersion: "task-v1", transferVersion: "transfer-v1" });
        resumed = true;
        body = { state: "pending_organize", jobId: "media:task-recovery" };
      }
      if (url.pathname.endsWith("/adopt-existing")) {
        adoptions += 1;
        expect(route.request().postDataJSON()).toEqual({ fileId: "file-original", taskVersion: "task-v1",
          transferVersion: "transfer-v1", assetId: "asset-original", assetVersionId: "asset-v1" });
        resumed = true;
        body = { state: "adopted", jobId: "media:task-recovery" };
      }
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
    });
    await page.goto(`/subscriptions/sub-recovery?episode=1x3&task=task-recovery&action=${timeout ? "check-transfer" : "files"}`);
    if (timeout) {
      expect(checks).toBe(0);
      await page.getByRole("button",{name:"查询 115 目录"}).click();
      await expect(page.getByRole("dialog")).toContainText("原远端提交结果仍需核实");
      await expect(page.getByRole("button", { name: "确认用于本集" })).toHaveCount(0);
      expect(confirms).toBe(0);
    } else if (adoption) {
      await page.getByRole("button", { name: "核验并使用已有文件", exact: true }).click();
      await expect(page.getByText("已核验并使用已有文件")).toBeVisible();
      expect(adoptions).toBe(1);
      expect(confirms).toBe(0);
    } else {
      await expect(page.getByRole("dialog")).toContainText("与本集匹配");
      await page.getByRole("button", { name: "确认用于本集" }).click();
      await expect(page.getByText("文件已确认，整理中")).toBeVisible();
      expect(confirms).toBe(1);
    }
    expect(checks).toBe(1);
  });
}

for (const mode of ["normal", "changed", "recheck"] as const) {
  const changed = mode === "changed";
  const recheck = mode === "recheck";
  test(changed ? "下一集的原转存变化时停止指认" : recheck ? "同一原转存复用补齐的清单并逐集确认" : "同一原转存的分集在弹窗内逐集确认", async ({ page }) => {
    const first = { taskId: "task-a", subscriptionId: "sub-a", title: "主订阅", season: 1, episode: 3 };
    const second = { taskId: "task-b", subscriptionId: "sub-b", title: "另一订阅", season: 2, episode: 1,
      episodeOutput: { tmdbId: 90001, season: 1, episode: 4 } };
    const confirmed: string[] = [];
    let rechecked = !recheck;
    let rechecks = 0;
    const version = () => rechecked && recheck ? "transfer-rechecked" : `transfer-${confirmed.length}`;
    await page.route("**/api/v1/**", async route => {
      const request = route.request();
      const { pathname, search } = new URL(request.url());
      let body: unknown = {};
      if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test", fileReviewScope: "a".repeat(64) };
      if (decodeURIComponent(pathname).includes("/jobs/media:task-")) { const id=decodeURIComponent(pathname).split("media:")[1]; const row=id === first.taskId?first:second; body={id:"media:"+id,domainTaskId:id,kind:"media_pipeline",subscriptionId:row.subscriptionId,season:row.season,episode:row.episode,relatedTasks:[]}; }
      if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
      if (pathname === "/api/v1/subscriptions/sub-a") body = {
        id: "sub-a", title: "主订阅", tmdbId: 90001, kind: "tv", season: 1, enabled: true,
        episodes: [{ ...first, status: confirmed.includes("task-a") ? "pending_organize" : "failed",
          canConfirmFile: !confirmed.includes("task-a") }],
      };
      if (pathname.endsWith("/transfer-files")) {
        expect(search).toBe("");
        const taskId = pathname.split("/")[4];
        const fileId = taskId === "task-a" ? "file-a" : "file-b";
        body = {
          files: rechecked ? [{ fileId, name: `${fileId}.mkv`, size: 1000 }] : [],
          recovery: { taskId, taskVersion: `${taskId}-version`, transferVersion: version(),
            transferId: taskId === "task-b" && changed ? "different-transfer" : "original",
            status: rechecked ? "ready" : "choose_file",
            reason: rechecked ? "复核原文件" : "原转存文件清单不完整，请核对原下载",
            suggestedFileId: rechecked ? fileId : undefined, canRecheckFiles: !rechecked },
          relatedFileTasks: [first, second].filter(item => !confirmed.includes(item.taskId)),
        };
      }
      if (pathname.endsWith("/recheck-transfer-files")) {
        expect(request.method()).toBe("POST");
        expect(request.postDataJSON()).toEqual({ taskVersion: "task-a-version", transferVersion: "transfer-0" });
        rechecked = true;
        rechecks += 1;
        return route.fulfill({ status: 204 });
      }
      if (request.method() === "POST") {
        expect(pathname).toMatch(/^\/api\/v1\/tasks\/task-[ab]\/confirm-file$/);
        const taskId = pathname.split("/")[4];
        expect(request.postDataJSON()).toEqual({
          fileId: taskId === "task-a" ? "file-a" : "file-b",
          taskVersion: `${taskId}-version`, transferVersion: version(),
        });
        confirmed.push(taskId);
        body = { id: taskId, state: "pending_organize", jobId: `media:${taskId}` };
      }
      await route.fulfill({ json: body });
    });

    await page.goto("/subscriptions/sub-a?episode=1x3&task=task-a&action=files");
    const dialog = page.getByRole("dialog");
    const group = dialog.getByRole("combobox", { name: "本次转存的相关分集" });
    await expect(group).toHaveValue("task-a");
    await expect(group.getByRole("option")).toHaveText(["主订阅 · S01E03", "另一订阅 · S02E01"]);
    if (recheck) {
      await dialog.getByRole("button", { name: "从 115 核对文件" }).click();
      await expect(dialog).toContainText("file-a.mkv");
      await expect(dialog.getByRole("button", { name: "从 115 核对文件" })).toHaveCount(0);
      expect(confirmed).toEqual([]);
    }
    if (!changed) {
      await group.selectOption("task-b");
      await expect(dialog).toContainText("file-b.mkv");
      await group.selectOption("task-a");
      await expect(dialog).toContainText("file-a.mkv");
      expect(confirmed).toEqual([]);
    }
    await dialog.getByRole("button", { name: "确认用于本集" }).click();
    await expect(dialog).toHaveAccessibleName("另一订阅 · S02E01 · 原转存文件");
    expect(confirmed).toEqual(["task-a"]);
    if (changed) {
      await expect(dialog).toContainText("本集的原转存已变化");
      await expect(dialog.getByRole("button", { name: "确认用于本集" })).toHaveCount(0);
      expect(confirmed).toEqual(["task-a"]);
    } else {
      await expect(dialog).toContainText("整理编号 S01E04");
      await expect(dialog).toContainText("file-b.mkv");
      await dialog.getByRole("button", { name: "确认用于本集" }).click();
      await expect(dialog).toHaveCount(0);
      expect(confirmed).toEqual(["task-a", "task-b"]);
    }
    expect(rechecks).toBe(recheck ? 1 : 0);
  });
}

test("旧交付暂停时核对错集，只允许逐集换源", async ({ page }) => {
  const writes: string[] = [];
  let replaced = false;
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test", fileReviewScope: "a".repeat(64) };
    if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    if (["/api/v1/jobs/media:original","/api/v1/jobs/media:new"].includes(decodeURIComponent(pathname))) {const id=decodeURIComponent(pathname).split("media:")[1];body={id:"media:"+id,domainTaskId:id,kind:"media_pipeline",subscriptionId:"held",season:1,episode:195,relatedTasks:id==="new"?[{id:"media:original",relation:"original_transfer",type:"media_pipeline"}]:[]};}
    if (pathname.endsWith("/subscriptions/held")) body = {
      id: "held", title: "历史交付", kind: "tv", tmdbId: 901, season: 1, enabled: true,
      episodes: [{ season: 1, episode: 195, taskId: replaced ? "new" : "original",
        status: replaced ? "pending_search" : "transferring", deliveryHeld: !replaced, canConfirmFile: !replaced,
        deliveryHoldReason: "目录绑定已变，待核对" }],
    };
    if (pathname.endsWith("/transfer-files")) body = {
      files: [{ fileId: "old", name: "历史交付.S01E194.mkv", size: 100 }],
      recovery: { status: "blocked", reasonCode: "held_transfer_missing", reason: "原转存清单不含本集",
        taskVersion: "old-task", transferVersion: "old-transfer", canReplaceSource: true },
    };
    if (request.method() === "POST" && pathname.includes("/tasks/")) {
      writes.push(pathname);
      expect(request.postDataJSON()).toEqual({ taskVersion: "old-task", transferVersion: "old-transfer" });
      replaced = true;
      body = { id: "new", jobId: "media:new", state: "pending_search" };
    }
    await route.fulfill({ json: body });
  });
  await page.goto("/subscriptions/held?episode=1x195&task=original&action=files");
  await expect(page.getByText("原转存文件不含本集")).toBeVisible();
  await page.getByText("查看原文件（1）").click();
  await expect(page.getByText(/历史交付.S01E194.mkv/)).toBeVisible();
  await expect(page.getByRole("button", { name: "确认用于本集" })).toHaveCount(0);
  expect(writes).toEqual([]);
  await page.getByRole("button", { name: "换源补集" }).click();
  await expect(page.getByText("已排队重新找源")).toBeVisible();
  expect(writes).toEqual(["/api/v1/tasks/original/replace-source"]);
});

test("原下载未确认时即时展示已保存的核查结论，只读取不再提交", async ({ page }) => {
  let checked = false;
  const writes: string[] = [];
  await page.route("**/api/v1/**", route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    if (request.method() === "POST") writes.push(pathname);
    if (pathname === "/api/v1/auth/session") return route.fulfill({ json: { authenticated: true, csrfToken: "test", fileReviewScope: "a".repeat(64) } });
    if (pathname === "/api/v1/subscriptions/sub-review") return route.fulfill({ json: {
      id: "sub-review", title: "核查验收", tmdbId: 90002, kind: "tv", season: 1, enabled: true,
      episodes: [{ season: 1, episode: 47, taskId: "task-review", status: "failed", canConfirmFile: true }],
    } });
    if (pathname.endsWith("/recheck-transfer-files")) {
      checked = true;
      return route.fulfill({ status: 409, json: { detail: "原下载未确认" } });
    }
    if (pathname.endsWith("/transfer-files")) return route.fulfill({ json: { files: [], recovery: {
      status: "blocked", reasonCode: "manifest_truncated", taskVersion: "task-v1", transferVersion: "transfer-v1",
      reason: "原转存文件清单不完整", canRecheckFiles: true,
      ...(checked ? { fileCheckOutcome: { status: "unknown", finished: true, attempts: 1,
        checkedAt: "2026-12-15T13:00:00Z", reason: "115 没有返回唯一的原下载记录" } } : {}),
    } } });
    return route.fulfill({ json: {} });
  });
  await page.goto("/subscriptions/sub-review?episode=1x47&task=task-review&action=files");
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "从 115 核对文件" }).click();
  await expect(dialog.getByText("自动核查已停止，可手动重查。115 没有返回唯一的原下载记录", { exact: false })).toBeVisible();
  await expect(dialog.getByText("未能确认原下载文件")).toBeVisible();
  await expect(dialog.getByText("已保存原下载清单")).toHaveCount(0);
  expect(writes).toEqual(["/api/v1/tasks/task-review/recheck-transfer-files"]);
});
