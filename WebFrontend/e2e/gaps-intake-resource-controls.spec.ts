import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";
import { serveLanHttp } from "./lanHttp";

async function snapshot(page: Page, name: string) {
  const dir = process.env.AUTOMEDIA_CONTEXT_SCREENSHOTS;
  if (dir) await page.screenshot({path: dir + "/" + test.info().project.name + "-" + name + ".png"});
}

const gaps = "/subscriptions/gaps?subscriptionId=sub-1&season=1&episode=2&filter=review&offset=30";
test("缺集页可直接批量补集，关闭、放弃草稿、后退和受理均保留原范围", async ({page}) => {
  await installMobileFixtures(page);
  const writes: string[] = [];
  let readsAfterAcceptance=0;
  page.on("request",r=>{if(writes.includes("/api/v1/message/commit") && new URL(r.url()).pathname==="/api/v1/subscriptions/gaps") readsAfterAcceptance++;});
  const share = "https://example.test/s/sample";
  await page.route("**/api/v1/subscriptions/gaps?*", r=>r.fulfill({json:{items:[],total:31,inventoryBlocked:0,
    counts:{all:31,waiting:0,unavailable:0,review:31,processing:0,protected:0},scope:{subscriptionId:"sub-1",season:1,episode:2}}}));
  await page.route("**/api/v1/subscriptions", r=>r.fulfill({json:[{id:"sub-1",kind:"movie",title:"合成样本",missingCount:1}]}));
  await page.route("**/api/v1/message/preview", r=>r.fulfill({json:{linkCount:1,subscriptionCount:1,rows:[{url:share,transferType:"share",matches:[{
    subscriptionId:"sub-1",title:"合成样本",kind:"movie",titleAgrees:true,fills:[{taskId:"sample-task",season:1,episode:2}]}]}]}}));
  await page.route("**/api/v1/message/commit", async r=>{
    expect(r.request().postDataJSON().selections).toEqual([{url:share,action:"transfer_share",subscriptionId:"sub-1",taskIds:["sample-task"]}]);
    await r.fulfill({json:{scanJobs:[],attachedTaskCount:1,attachedTasks:[{taskId:"sample-task"}]}});
  });
  page.on("request",r=>{if(r.method()!=="GET" && r.url().includes("/api/v1/")) writes.push(new URL(r.url()).pathname)});
  await page.goto(gaps);
  const open=page.getByRole("button",{name:"从消息批量补集",exact:true});
  const dialog=page.getByRole("dialog",{name:"批量补集",exact:true});
  const original=page.url();
  await expect(page.getByRole("group",{name:"按处理进度筛选"})).toBeVisible();
  await snapshot(page,"gaps");
  await open.click();
  await expect(dialog).toBeVisible();
  expect(new URL(page.url()).pathname).toBe("/subscriptions/gaps");
  await snapshot(page,"intake");
  await page.goBack();
  await expect(dialog).toHaveCount(0);
  await expect(page).toHaveURL(original);
  await open.click();
  await dialog.getByLabel("消息原文").fill("本地样本");
  await dialog.getByRole("button",{name:"关闭"}).click();
  const discard=page.getByRole("dialog",{name:"放弃尚未保存的修改？"});
  await discard.getByRole("button",{name:"继续编辑"}).click();
  await expect(dialog.getByLabel("消息原文")).toHaveValue("本地样本");
  await dialog.getByRole("button",{name:"关闭"}).click();
  await discard.getByRole("button",{name:"放弃修改并关闭"}).click();
  await expect(dialog).toHaveCount(0);
  await expect(page).toHaveURL(original);
  await expect(open).toBeFocused();
  await open.click();
  await dialog.getByLabel("消息原文").fill(share);
  await dialog.getByRole("checkbox",{name:/合成样本/}).check();
  await dialog.getByRole("button",{name:"看看能补什么"}).click();
  const submit=dialog.getByRole("button",{name:"转存文件 · 1 项"});
  await expect(submit).toBeEnabled();
  expect(writes).toEqual(["/api/v1/message/preview"]);
  await submit.click();
  await expect(dialog.getByRole("link",{name:"查看获取任务 1"})).toHaveAttribute("href",/sample-task/);
  await dialog.getByRole("button",{name:"知道了"}).click();
  await expect(page).toHaveURL(original);
  await expect(open).toBeFocused();
  await expect.poll(()=>readsAfterAcceptance).toBeGreaterThan(0);
  expect(writes).toEqual(["/api/v1/message/preview","/api/v1/message/commit"]);
  // A bookmarked dialog has no trusted previous history entry; close locally.
  await page.goto(gaps+"&action=message");
  await page.reload();
  await dialog.getByRole("button",{name:"关闭"}).click();
  await expect(page).toHaveURL(original);
  await expect(open).toBeFocused();
});
test("资源筛选不遮挡表头，选项和取消维持正确的 URL", async({page})=>{
  await installMobileFixtures(page);
  await page.goto("/resources?query=fixture");
  const compact=(page.viewportSize()?.width ?? 1440)<768;
  const trigger=page.getByRole("button",{name:/更多筛选/});
  await trigger.click();
  const scope=compact?page.getByRole("dialog",{name:"筛选"}):page.getByRole("group",{name:"更多筛选",exact:true});
  await expect(scope).toBeVisible();
  await snapshot(page,"filters");
  if(!compact){
    const [panel,head]=await Promise.all([scope.boundingBox(),page.locator(".resource-head").boundingBox()]);
    expect(panel!.y+panel!.height).toBeLessThanOrEqual(head!.y);
  }
  const group=scope.getByRole("group",{name:"资源来源"});
  await group.getByRole("button",{name:"Telegram"}).click();
  if(compact){
    await scope.getByRole("button",{name:"关闭"}).click();
    await expect(page).not.toHaveURL(/provider=telegram/);
    await trigger.click();
    await group.getByRole("button",{name:"Telegram"}).click();
    await scope.getByRole("button",{name:"查看结果"}).click();
  } else await group.getByRole("button",{name:"Telegram"}).press("Escape");
  await expect(page).toHaveURL(/query=fixture&provider=telegram/);
  await expect(trigger).toBeFocused();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});
test("在真实非安全 HTTP 来源首次点复制直接选中可复制的地址", async({page,baseURL})=>{
  const navigate=await serveLanHttp(page,baseURL);
  await installMobileFixtures(page);
  await page.addInitScript(()=>{
    Object.defineProperty(navigator,"clipboard",{configurable:true,value:{writeText:async()=>{document.body.dataset.accidentalCopy="true";}}});
  });
  const sample="https://example.test/share/synthetic";
  await page.route("**/api/v1/resources/copy-lan", r=>r.fulfill({json:{id:"copy-lan",title:"示例",origins:[],validationEvents:[],structuredKind:"movie",transferType:"share",shareURL:sample}}));
  await navigate("/resources/copy-lan");
  const trigger=page.getByRole("button",{name:"复制链接",exact:true});
  await trigger.click();
  const dialog=page.getByRole("dialog",{name:"手动复制链接"});
  const field=dialog.getByRole("textbox",{name:"链接",exact:true});
  await expect(field).toBeFocused();
  await snapshot(page,"manual-copy");
  expect(await field.evaluate(n=>[(n as HTMLTextAreaElement).selectionStart,(n as HTMLTextAreaElement).selectionEnd])).toEqual([0,sample.length]);
  await expect(dialog).toContainText(/⌘C|Ctrl\+C/);
  await expect(page.getByText("剪贴板不可用",{exact:true})).toHaveCount(0);
  await expect(page.locator("body")).not.toHaveAttribute("data-accidental-copy","true");
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
});
