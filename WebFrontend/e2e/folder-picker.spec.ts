import { expect, test } from "@playwright/test";

test.beforeEach(async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const url = new URL(route.request().url());
    const cid = url.searchParams.get("cid") || "0";
    const body = (() => {
      if (url.pathname === "/api/v1/auth/session") {
        return { authenticated: true, csrfToken: "test" };
      }
      if (url.pathname === "/api/v1/settings") {
        return {
          tempDir: "", targetDir: "", localMediaRoot: "/media",
          redirectBaseURL: "http://127.0.0.1:11580",
          strmMode: "incremental", resourcePrewarmScope: "subscriptions",
        };
      }
      if (url.pathname === "/api/v1/drives") {
        return [{
          id: "default-115", name: "家庭 115", kind: "pan115",
          isDefault: true, cookieConfigured: true,
        }];
      }
      if (url.pathname === "/api/v1/drives/115/folders") {
        return cid === "media" ? {
          currentCid: "media", currentPath: "/MediaVault",
          driveId: "default-115", driveName: "家庭 115",
          crumbs: [{ cid: "0", name: "根目录" }, { cid: "media", name: "MediaVault" }],
          folders: [{ cid: "temp", pid: "media", name: "临时" }],
        } : {
          currentCid: "0", currentPath: "",
          driveId: "default-115", driveName: "家庭 115",
          crumbs: [{ cid: "0", name: "根目录" }],
          folders: [{ cid: "media", pid: "0", name: "MediaVault" }],
        };
      }
      return {};
    })();
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
});

test("115 路径只能通过目录选择器设置", async ({ page }) => {
  await page.goto("/settings");
  await expect(page.getByText("未选择", { exact: true })).toHaveCount(2);
  await expect(page.getByLabel("115 临时目录")).toHaveCount(0);

  await page.getByRole("button", { name: "选择目录" }).first().click();
  await expect(page.getByRole("heading", { name: "选择115 临时目录" })).toBeVisible();
  await expect(page.getByText("家庭 115", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "选择此目录" })).toBeDisabled();

  await page.getByRole("button", { name: "MediaVault" }).click();
  await expect(page.getByText("/MediaVault", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "选择此目录" }).click();

  await expect(page.locator(".drawer")).toHaveCount(0);
  await expect(page.locator(".cloud-path-field").first()).toContainText("/MediaVault");
  expect(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)).toBe(false);
});
