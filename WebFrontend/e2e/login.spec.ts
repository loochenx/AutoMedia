import { expect, test } from "@playwright/test";

test("未登录时显示管理端登录页且页面无横向溢出", async ({ page }) => {
  await page.route("**/api/v1/auth/session", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ authenticated: false, csrfToken: null }),
    }),
  );
  await page.goto("/library");
  await expect(page.getByRole("heading", { name: "AutoMedia" })).toBeVisible();
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(overflow).toBe(false);
});

test("退出断线会保留当前页面，确认退出后重新登录重新读取数据", async ({ page }) => {
  let failLogout = true;
  let generation = 1;
  await page.route("**/api/v1/**", async route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/v1/auth/logout") {
      if (failLogout) return route.abort("connectionfailed");
      return route.fulfill({ json: { authenticated: false } });
    }
    if (pathname === "/api/v1/auth/login") generation++;
    if (pathname.startsWith("/api/v1/auth/")) return route.fulfill({
      json: { authenticated: true, csrfToken: `session-${generation}` },
    });
    if (pathname === "/api/v1/library") return route.fulfill({
      json: { items: [{ id: "film", title: `媒体 ${generation}`, kind: "movie" }], total: 1, nextCursor: null },
    });
    return route.fulfill({ json: pathname === "/api/v1/library/options" ? [] : {} });
  });

  await page.goto("/library");
  await expect(page.getByText("媒体 1", { exact: true })).toBeVisible();
  if (page.viewportSize()!.width < 768) {
    await page.getByRole("navigation", { name: "底部导航" }).getByRole("link", { name: "系统" }).click();
  }
  const logout = page.getByRole("button", { name: "退出登录" });
  await logout.click();
  await expect(page.getByText("退出结果未确认，请重试。")).toBeVisible();
  await expect(page.getByLabel("密码", { exact: true })).toHaveCount(0);

  failLogout = false;
  await logout.click();
  await page.getByLabel("用户名", { exact: true }).fill("automedia");
  await page.getByLabel("密码", { exact: true }).fill("test-password");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  if (page.viewportSize()!.width < 768) {
    await page.getByRole("navigation", { name: "底部导航" }).getByRole("link", { name: "媒体库" }).click();
  }
  await expect(page.getByText("媒体 2", { exact: true })).toBeVisible();
});
