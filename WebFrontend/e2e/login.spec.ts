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
  await expect(page.getByRole("heading", { name: "MediaVault" })).toBeVisible();
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(overflow).toBe(false);
});
