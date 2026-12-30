import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("快捷入口只占一个弹层，筛到唯一结果后按回车打开", async ({page}) => {
  await installMobileFixtures(page);
  await page.goto("/library");
  const heading=page.getByRole("heading",{name:"媒体库", exact:true}); await expect(heading).toBeVisible();
  await page.keyboard.press("Control+k");
  const palette=page.getByRole("dialog", {name:"快捷命令"});
  await expect(palette).toBeVisible();
  expect(await palette.evaluate(node=>node.matches("dialog:modal"))).toBe(true);
  const input=palette.getByRole("textbox",{name:"搜索快捷入口"});
  await input.fill("不存在的入口");
  await expect(palette.getByText("没有匹配的快捷入口")).toBeVisible();
  await input.press("Escape"); await expect(palette).toHaveCount(0);
  await page.keyboard.press("Control+k");
  await input.fill("缺集"); await input.press("Enter");
  await expect(page).toHaveURL(/\/subscriptions\/gaps$/);
  await expect(palette).toHaveCount(0);
});

test("其他模态窗口打开时快捷键不抢占", async ({page}) => {
  await installMobileFixtures(page);
  await page.goto("/system/config/115");
  await page.getByRole("button",{name:"添加网盘"}).click();
  const original=page.getByRole("dialog",{name:"添加 115 网盘"});
  await expect(original).toBeVisible(); await page.keyboard.press("Control+k");
  await expect(page.getByRole("dialog",{name:"快捷命令"})).toHaveCount(0);
  await expect(original).toBeVisible();
});
