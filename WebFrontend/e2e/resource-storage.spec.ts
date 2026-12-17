import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("旧云端文件链接保留分页并跳到资源模块，浏览只读",async({page})=>{
  await installMobileFixtures(page);
  const requests:string[]=[];
  await page.route("**/api/v1/storage/resources?*",route=>{
    requests.push(route.request().method());
    const view=new URL(route.request().url()).searchParams.get("view");
    return route.fulfill({json:{total:view==="files"?55:1,items:[view==="files" ? {
      id:"file-7",path:"/library/剧集/当前文件.mkv",original_path:"/incoming/原始文件.mkv",
      state:"delivered",ownership:"system",transfer_id:"batch-2",references_count:1,
    } : {id:"keep-1",path:"/archive/旧版.mkv",state:"protected",ownership:"user",version:1,canKeep:true,canRestore:false}]}});
  });
  await page.route("**/api/v1/cloud-files/file-7",route=>{
    requests.push(route.request().method());
    return route.fulfill({json:{history:[]}});
  });
  await page.goto("/library/upgrades?view=cloud-files&offset=50");
  await expect(page).toHaveURL(/resources\?view=files&offset=50/);
  await page.getByText("查看文件详情").click();
  await expect(page.getByText("/incoming/原始文件.mkv")).toBeVisible();
  await expect(page.getByRole("link",{name:"查看原获取批次"})).toHaveAttribute("href","/resources?view=transfers&batch=batch-2");
  await page.getByRole("link",{name:"回收",exact:true}).click();
  await expect(page.getByRole("button",{name:"保留文件"})).toBeVisible();
  await expect(page.getByRole("button",{name:"恢复旧版"})).toHaveCount(0);
  expect(requests.every(method=>method==="GET")).toBe(true);
});
