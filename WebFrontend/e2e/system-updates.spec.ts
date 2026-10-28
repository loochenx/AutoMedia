import { expect, test } from "@playwright/test";

test("一键更新只提交一次，刷新页面后继续显示控制器交接进度", async ({ page }, testInfo) => {
  let posts = 0;
  let phase: string | null = null;
  const id = "10000000-0000-0000-0000-000000000001";
  await page.route("**/api/v1/**", async route => {
    const { pathname } = new URL(route.request().url());
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    else if (pathname === "/api/v1/system/updates/run") {
      posts++;
      expect(route.request().headers()["x-csrf-token"]).toBe("test");
      expect(route.request().postDataJSON()).toEqual({ services: ["mediaauto", "pansou", "drivemby-agent", "drivemby-size-relay", "update-controller"] });
      phase = "handing_over";
      await route.fulfill({ status: 202, json: { requestId: id } });
      return;
    } else if (pathname === "/api/v1/system/updates") body = {
      available: true, automatic: true, intervalHours: 24,
      suiteVersion: "v4.0.0", targetVersion: "v4.0.1",
      components: [
        { id: "mediaauto", name: "MediaAuto", currentVersion: "v4.0.0", latestVersion: "v4.0.1", source: "ghcr.io/loochenx/mediaauto@sha256:" + "c".repeat(64), canUpdate: true, updateAvailable: true },
        { id: "pansou", name: "PanSou", currentVersion: "Tag latest · 构建 2026-10-08", latestVersion: "Tag latest · 构建 2026-10-10", source: "ghcr.io/fish2018/pansou-web:latest", canUpdate: true, updateAvailable: true },
        { id: "drivemby-agent", name: "Drivemby Agent", currentVersion: "v0.3.5", latestVersion: "v0.3.6", source: "official", canUpdate: true, updateAvailable: true },
        ...["drivemby-size-relay", "update-controller"].map(id => ({ id, name: id, currentVersion: "a".repeat(40), latestVersion: "b".repeat(40), source: "private immutable release", canUpdate: true, updateAvailable: true })),
      ],
      run: phase ? { id, services: ["mediaauto", "pansou", "drivemby-agent", "drivemby-size-relay", "update-controller"], phase, startedAt: "2026-10-26T12:00:00Z", message: "服务正在重启" } : null,
    };
    await route.fulfill({ json: body });
  });
  await page.goto("/manage/updates");
  await expect(page.getByText("自建套件：v4.0.0 · 最新：v4.0.1")).toBeVisible();
  await expect(page.getByText("当前：v4.0.0 · 最新：v4.0.1")).toBeVisible();
  await expect(page.getByText("当前：v0.3.5 · 最新：v0.3.6")).toBeVisible();
  await expect(page.getByText("当前：Tag latest · 构建 2026-10-08 · 最新：Tag latest · 构建 2026-10-10")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("a".repeat(40));
  await expect(page.locator("body")).not.toContainText("sha256:");
  await page.getByRole("button", { name: "一键更新" }).click();
  await expect(page.getByRole("heading", { name: "已排队" })).toBeVisible();
  await expect(page.getByRole("button", { name: "一键更新" })).toBeDisabled();
  await page.reload();
  await expect(page.getByRole("heading", { name: "交接更新控制器" })).toBeVisible();
  await expect(page.getByRole("button", { name: "一键更新" })).toBeDisabled();
  expect(posts).toBe(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("system-updates.png"), fullPage: true });
});
