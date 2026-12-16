import { expect, test } from "@playwright/test";

test("浏览器禁用本地存储时应用与任务筛选仍可使用", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      get() { throw new DOMException("Storage blocked", "SecurityError"); },
    });
  });
  await page.route("**/api/v1/**", async route => {
    const { pathname } = new URL(route.request().url());
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    if (pathname === "/api/v1/jobs") body = { items: [], nextCursor: null };
    if (pathname === "/api/v1/jobs/summary") body = { functions: {}, queue: {}, clearableCount: 0, clearableFailedCount: 0 };
    if (pathname === "/api/v1/jobs/notifications") body = { unread: 0, items: [] };
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/jobs");
  await expect(page.getByRole("heading", { name: "任务中心", exact: true })).toBeVisible();
  await page.getByRole("button", { name: /^处理记录/ }).click();
  await expect(page).toHaveURL(/state=done/);
  expect(errors).toEqual([]);
});
