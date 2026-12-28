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
  await expect(page).toHaveURL(/\/resources\/files\?offset=50/);
  const details = page.getByRole("button", { name: "查看文件详情" });
  await expect(details).toHaveAccessibleDescription("当前文件.mkv");
  await expect(details).toHaveAttribute("data-slot", "button");
  await details.click();
  await expect(page.getByText("/incoming/原始文件.mkv")).toBeVisible();
  const origin = page.getByRole("link",{name:"查看原获取批次"});
  await expect(origin).toHaveAttribute("href","/resources/transfers/batch-2");
  await expect(origin).toHaveAttribute("data-slot","button");
  await expect(origin.locator("button")).toHaveCount(0);
  await page.getByRole("dialog").getByRole("button",{name:"关闭"}).click();
  await page.getByRole("link",{name:"回收",exact:true}).click();
  await expect(page.getByRole("button",{name:"保留文件"})).toBeVisible();
  await expect(page.getByRole("button",{name:"恢复旧版"})).toHaveCount(0);
  expect(requests.every(method=>method==="GET")).toBe(true);
});

test("恢复旧版：取消不发送，断线与刷新只核对原授权",async({page})=>{
  await installMobileFixtures(page);
  const entry={id:"restore-1",path:"/synthetic/原文件.mkv",asset_path:"某作品/A.strm",version:1,
    state:"protected",ownership:"system",canRestore:true,canKeep:true};
  let token="";
  let posted=0;
  await page.route("**/api/v1/storage/resources?*",route=>route.fulfill({json:{total:1,items:[posted?{
    ...entry,state:"restoring",version:2,canKeep:false,canRestore:false,
  }:entry]}}));
  await page.route("**/api/v1/recycle-entries/restore-1/restore",route=>{
    expect(route.request().method()).toBe("POST");
    expect(route.request().postDataJSON().version).toBe(1);
    token=route.request().postDataJSON().operationId;
    posted+=1;
    return route.abort("connectionreset");
  });
  await page.route("**/api/v1/recycle-entries/restore-1/operations/*?*",route=>{
    expect(route.request().method()).toBe("GET");
    expect(route.request().url()).toContain("/operations/"+token+"?decision=restore&version=1");
    return route.fulfill({json:{entry:{...entry,state:"restoring"},result:{id:"restore-run-1",version:2}}});
  });
  await page.goto("/resources?view=recycle");
  await page.getByRole("button",{name:"恢复旧版"}).click();
  await page.getByRole("dialog").getByRole("button",{name:"取消"}).click();
  expect(posted).toBe(0);
  await page.getByRole("button",{name:"恢复旧版"}).click();
  const dialog=page.getByRole("dialog");
  await expect(dialog.getByText(/某作品\/A.strm.*暂停.*不删除/)).toBeVisible();
  await dialog.getByRole("button",{name:"恢复旧版"}).click();
  const result=page.getByRole("link",{name:"查看这次恢复记录"});
  await expect(result).toHaveAttribute("href","/library/upgrades?view=upgrade-runs&run=restore-run-1");
  await page.reload();
  await expect(result).toBeVisible();
  expect(posted).toBe(1);
});

test("附带文件单独折叠，已入库和未识别的视频不会被隐藏",async({page})=>{
  await installMobileFixtures(page);
  const files=[
    ["video","/batch/合成剧.S01E06.mkv","candidate"],
    ["notes","/batch/README.nfo","candidate"],
    ["sample","/batch/Samples/preview.mkv","candidate"],
    ["kept","/batch/sample.mkv","delivered"],
    ["movie","/batch/A Sample of Life.mkv","candidate"],
  ];
  const requests:string[]=[];
  await page.route("**/api/v1/storage/resources?*",route=>{
    requests.push(route.request().method());
    return route.fulfill({json:{total:files.length,items:files.map(([id,path,state])=>({id,path,state,ownership:"system"}))}});
  });
  await page.goto("/resources?view=files");
  await expect(page.getByText("合成剧.S01E06.mkv",{exact:true})).toBeVisible();
  await expect(page.getByText("A Sample of Life.mkv",{exact:true})).toBeVisible();
  await expect(page.getByText("sample.mkv",{exact:true})).toBeVisible();
  await expect(page.getByText("README.nfo",{exact:true})).toBeHidden();
  await page.getByText("其他文件（2）").click();
  await expect(page.getByText("README.nfo",{exact:true})).toBeVisible();
  await expect(page.getByText("随附文件")).toHaveCount(2);
  expect(requests).toEqual(["GET"]);
});
