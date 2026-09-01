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
          currentCid: "media", currentPath: "/MediaAuto",
          driveId: "default-115", driveName: "家庭 115",
          crumbs: [{ cid: "0", name: "根目录" }, { cid: "media", name: "MediaAuto" }],
          folders: [{ cid: "temp", pid: "media", name: "临时" }],
        } : {
          currentCid: "0", currentPath: "",
          driveId: "default-115", driveName: "家庭 115",
          crumbs: [{ cid: "0", name: "根目录" }],
          folders: [{ cid: "media", pid: "0", name: "MediaAuto" }],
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
  // 这一条要说的是「这个路径没有输入框，只能从选择器里挑」。原来写的是
  // getByLabel("115 临时目录")，而它是子串匹配——「选择目录：115 临时目录」这个
  // 按钮名一加上就把它撞红了。改成直说：没有叫这个名字的输入框。
  await expect(page.getByRole("textbox", { name: "115 临时目录" })).toHaveCount(0);

  await page.getByRole("button", { name: "选择目录：115 临时目录" }).click();
  await expect(page.getByRole("heading", { name: "选择115 临时目录" })).toBeVisible();
  await expect(page.getByText("家庭 115", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "选择此目录" })).toBeDisabled();

  await page.getByRole("button", { name: "MediaAuto" }).click();
  await expect(page.getByText("/MediaAuto", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "选择此目录" }).click();

  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator(".cloud-path-field").first()).toContainText("/MediaAuto");
  expect(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)).toBe(false);
});
