import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

async function storageFixture(page: Page) {
  await installMobileFixtures(page);
  const reads: string[] = [];
  await page.route("**/api/v1/storage/resources?*", route => {
    expect(route.request().method()).toBe("GET");
    const params = new URL(route.request().url()).searchParams;
    reads.push(params.toString());
    return route.fulfill({ json: { total: 110, items: [{
      id: "fixture-batch", path: "/fixture/" + (params.get("query") || "全部") + "-" + params.get("offset"),
      state: "completed", ownership: "system",
    }] } });
  });
  return reads;
}

test("同一轮搜索只留下最终值；前进后退和提交后继续编辑分别保留原搜索", async ({page}) => {
  const reads = await storageFixture(page);
  await page.goto("/resources/files");
  const box = page.getByRole("searchbox", {name:"文件或目录"});
  await expect(page.getByText("全部-0", {exact:true})).toBeVisible();
  await box.focus();
  for (const value of ["S", "S01", "S01E195"]) await box.fill(value);
  await expect(page.getByText("S01E195-0",{exact:true})).toBeVisible();
  expect(reads.map(s=>new URLSearchParams(s).get("query"))).toEqual(["","S01E195"]);
  await page.goBack();
  await expect(page).toHaveURL(/\/resources\/files$/);
  await expect(box).toHaveValue("");
  await page.goForward();
  await expect(box).toHaveValue("S01E195");
  // A POP must never replace the existing history entry, even if focus never left the input.
  await box.fill("S02");
  await box.press("Enter");
  await box.fill("S03");
  await box.press("Tab");
  await box.fill("S04");
  for (const expected of ["S03", "S02", "S01E195", ""]) {
    await page.goBack();
    await expect(box).toHaveValue(expected);
  }
});

test("深链保留筛选和页码：新搜索从第一页开始，详情返回同一范围，清空可撤回", async ({page}) => {
  await storageFixture(page);
  await page.goto("/resources/transfers?query=old&state=completed&offset=50");
  const box = page.getByRole("searchbox", {name:"文件或目录"});
  await box.focus();
  await box.fill("S");
  await box.fill("S01E195");
  await expect(page.getByText("S01E195-0",{exact:true})).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(/query=old&state=completed&offset=50/);
  await page.goForward();
  await page.getByRole("button",{name:"下一页"}).click();
  await expect(page.getByText("S01E195-50",{exact:true})).toBeVisible();
  const listURL=page.url();
  await page.getByRole("link",{name:"查看批次详情"}).click();
  await expect(page.getByRole("link",{name:"返回获取记录"})).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(listURL);
  await page.getByRole("button",{name:"清空搜索"}).click();
  await expect(box).toHaveValue("");
  await page.goBack();
  await expect(page).toHaveURL(listURL);
  await page.getByRole("combobox",{name:"状态"}).selectOption("pending");
  await expect(page).toHaveURL(/state=pending/);
  await page.goBack();
  await expect(page).toHaveURL(listURL);
  await page.goBack();
  await expect(page.getByText("S01E195-0",{exact:true})).toBeVisible();
});

test("中文合成不提交拼音，结束与浏览器重复 input 只记录一次", async ({page}) => {
  const reads=await storageFixture(page);
  await page.goto("/resources/files?query=旧词");
  const box=page.getByRole("searchbox",{name:"文件或目录"});
  await expect(page.getByText("旧词-0",{exact:true})).toBeVisible();
  await box.focus();
  await box.dispatchEvent("compositionstart");
  await box.fill("zhong");
  await box.dispatchEvent("keydown",{key:"Enter",isComposing:true,keyCode:229});
  await expect(page).toHaveURL(/query=%E6%97%A7%E8%AF%8D|query=旧词/);
  await box.fill("中文");
  await box.dispatchEvent("compositionend",{data:"中文"});
  await box.dispatchEvent("input",{inputType:"insertCompositionText",data:"中文"});
  await expect(page.getByText("中文-0",{exact:true})).toBeVisible();
  expect(reads.map(s=>new URLSearchParams(s).get("query"))).toEqual(["旧词","中文"]);
  await page.goBack();
  await expect(box).toHaveValue("旧词");
});

for (const [path, field] of [
  ["/library","搜索标题"], ["/subscriptions","筛选我的订阅"], ["/subscriptions/archived","筛选归档订阅"],
  ["/subscriptions/add","搜索片名"], ["/resources","标题或分享链接"], ["/resources/recycle","文件或目录"],
]) test(path + " 的搜索和返回使用相同历史规则", async ({page}) => {
  await storageFixture(page);
  await page.goto(path);
  const box=page.getByRole("searchbox",{name:field});
  await box.focus();
  await box.fill("S");
  await box.fill("S01");
  await box.fill("S01E195");
  await expect(page).toHaveURL(/S01E195/);
  await page.goBack();
  await expect(box).toHaveValue("");
  await expect(page).toHaveURL(new RegExp(path+"$"));
  await page.goForward();
  await expect(box).toHaveValue("S01E195");
});

test("粘贴新词只新增一次，返回后保留订阅墙窗口、顺序与原行", async ({page, browserName, context, baseURL}) => {
  // Real clipboard paste is not available in the WebKit CI permission model.
  test.skip(browserName !== "chromium");
  const data=await installMobileFixtures(page);
  data.manySubscriptions=true;
  await context.grantPermissions(["clipboard-read","clipboard-write"], { origin: baseURL });
  await page.goto("/subscriptions?q=将夜&cursor=wall-2");
  const box=page.getByRole("searchbox",{name:"筛选我的订阅"});
  const posters=page.locator("[data-poster-id]");
  await expect(posters).toHaveCount(96);
  const initial=page.url();
  const originalIds=await posters.evaluateAll(nodes=>nodes.map(n=>n.getAttribute("data-poster-id")));
  await page.evaluate(()=>navigator.clipboard.writeText("将夜 1"));
  try {
    await box.focus();
    await box.press("ControlOrMeta+a");
    await box.press("ControlOrMeta+v");
    await expect(box).toHaveValue("将夜 1");
  } finally {
    await page.evaluate(()=>navigator.clipboard.writeText(""));
  }
  await expect(page).not.toHaveURL(/cursor=/);
  await page.goBack();
  await expect(page).toHaveURL(initial);
  await expect(posters).toHaveCount(96);
  expect(await posters.evaluateAll(nodes=>nodes.map(n=>n.getAttribute("data-poster-id")))).toEqual(originalIds);
  const item=page.locator('[data-poster-id="sub-80"]');
  await item.click();
  await expect(page).toHaveURL(/\/subscriptions\/sub-80\?.*cursor=wall-2/);
  await page.goBack();
  await expect(page).toHaveURL(initial);
  await expect(item).toBeFocused();
});
