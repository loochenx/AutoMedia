import {expect,test} from "@playwright/test";
import {installMobileFixtures} from "./mobileFixtures";

test("同一弹窗先处理 A，自动切到另一订阅的 B 后换源得到 C；C 应返回 B",async({page})=>{
  const first={taskId:"task-a",subscriptionId:"sub-a",title:"第一订阅",season:1,episode:3};
  const second={taskId:"task-b",subscriptionId:"sub-b",title:"第二订阅",season:2,episode:1};
  await installMobileFixtures(page);
  const requests:string[]=[];
  await page.route("**/api/v1/subscriptions/sub-a",r=>r.fulfill({json:{id:"sub-a",title:"第一订阅",kind:"tv",season:1,enabled:true,
    episodes:[{...first,status:requests.length?"pending_organize":"failed",canConfirmFile:!requests.length}]}}));
  await page.route("**/api/v1/tasks/*/transfer-files",r=>{
    const a=r.request().url().includes("/task-a/");
    return r.fulfill({json:{files:a?[{fileId:"a",name:"A.mkv",size:10}]:[{fileId:"wrong",name:"other.mkv",size:10}],
      recovery:{taskId:a?"task-a":"task-b",taskVersion:"revision",transferVersion:"version",transferId:"same",status:a?"ready":"blocked",reason:a?"本集文件":"不含本集",reasonCode:a?undefined:"no_matching_file",canReplaceSource:!a,confirmableFileIds:a?["a"]:[]},
      relatedFileTasks:a?[first,second]:[second]}});});
  await page.route("**/api/v1/tasks/task-a/confirm-file", r=>{requests.push("A");return r.fulfill({json:{id:"task-a",state:"pending_organize",jobId:"media:task-a"}});});
  await page.route("**/api/v1/tasks/task-b/replace-source", r=>{requests.push("B");return r.fulfill({status:202,json:{id:"task-c",state:"pending_search",jobId:"media:task-c"}});});
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)task-[abc]$/i,r=>{
    const letter=decodeURIComponent(r.request().url()).slice(-1);
    return r.fulfill({json:{id:"media:task-"+letter,domainTaskId:"task-"+letter,kind:"media_pipeline",state:"queued",title:"复测任务"+letter,events:[],season:letter==="a"?1:2,episode:letter==="a"?3:1,subscriptionId:letter==="a"?"sub-a":"sub-b",relatedTasks:letter==="c"?[{id:"media:task-b",relation:"original_transfer",type:"media_pipeline"}]:[]}});});
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{items:[],conditions:[],unread:0}}));
  await page.goto("/subscriptions/sub-a?episode=1x3&task=task-a&action=files");
  const dialog=page.getByRole("dialog");
  await dialog.getByRole("button",{name:"确认用于本集"}).click();
  await expect(dialog).toHaveAccessibleName(/第二订阅.*S02E01/);
  await dialog.getByRole("button",{name:"换源补集"}).click();
  await expect(dialog).toHaveCount(0);
  expect(requests).toEqual(["A","B"]);
  const link=page.getByRole("link",{name:"查看任务结果"});
  await expect(link).toHaveAttribute("href","/jobs/media%3Atask-c");
  await expect(page.getByText(/S02E01 · 已排队重新找源/)).toBeVisible();
  await page.reload();
  await expect(link).toHaveAttribute("href","/jobs/media%3Atask-c"); await link.click();
  await expect(page.getByRole("heading",{name:"复测任务c"})).toBeVisible();
  await expect(page.getByRole("link",{name:"返回原任务"})).toHaveAttribute("href","/jobs/media%3Atask-b");
  await page.reload();
  await page.getByRole("link",{name:"返回原任务"}).click();
  await expect(page.getByRole("heading",{name:"复测任务b"})).toBeVisible();
  await expect(page.getByRole("link",{name:"返回订阅",exact:true})).toHaveAttribute("href","/subscriptions/sub-b?episode=2x1");
  await expect(page.getByRole("link",{name:"返回操作入口"})).toHaveAttribute("href","/subscriptions/sub-a?episode=1x3");
  expect(requests).toEqual(["A","B"]);
});
