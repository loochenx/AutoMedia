import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

const A="media:task-a",B="media:task-b";
const uncertainCases = ["unknown","html","timeout","gateway-409","legacy-409","wrong-task","wrong-op","old-click","failed-missing","failed-other","failed-self"] as const;
async function fixture(page:Page, mode:"ok"|"reject"|typeof uncertainCases[number]) {
  await installMobileFixtures(page);
  const flags={decisionInbox:true,decisionDeepLinks:true};
  let accepted=false;
  const writes:string[]=[];
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{...flags,items:[],conditions:[],unread:0}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>{
    const row={id:A,ownerId:"task-a",subscriptionId:"sub-a",kind:"media",title:"本集 S01E03",
      season:1,episode:3,reason:"original_file",fileEvidence:"excludes_episode",cursor:"c",updatedAt:"v1"};
    return r.fulfill({json:{items:accepted?[]:[row],total:accepted?0:1,nextCursor:null}});
  });
  await page.route("**/api/v1/tasks/task-a/transfer-files",r=>r.fulfill({json:{
    files:[{fileId:"one",name:"unrelated.mkv",size:100}],recovery:{status:"blocked",reason:"不含本集",reasonCode:"no_matching_file",
    taskVersion:"v1",transferVersion:"t1",confirmableFileIds:[],canReplaceSource:true}}}));
  await page.route("**/api/v1/tasks/task-a/replace-source",async r=>{
    writes.push(r.request().method());
    if(mode==="html")return r.fulfill({status:200,contentType:"text/html",body:"<html>请登录</html>"});
    if(mode==="timeout")return r.fulfill({status:408,json:{detail:"网关请求超时"}});
    if(mode==="unknown")return r.abort("failed");
    if(mode==="gateway-409")return r.fulfill({status:409,contentType:"text/html",body:"<html>Gateway error</html>"});
    if(mode==="legacy-409")return r.fulfill({status:409,json:{detail:"旧协议，没有本次请求凭据"}});
    if(mode.startsWith("failed-"))return r.fulfill({status:200,json:{state:"failed",
      ...(mode==="failed-other"?{id:"other",jobId:"media:other"}:mode==="failed-self"?{id:"task-a",jobId:A}:{})}});
    if(["reject","wrong-task","wrong-op","old-click"].includes(mode)){
      const proof={outcome:"not_submitted",taskId:mode==="wrong-task"?"task-z":"task-a",
        operation:mode==="wrong-op"?"adopt-existing":"replace-source",
        requestId:mode==="old-click"?"old-click":r.request().headers()["x-automedia-review-request"]};
      expect(proof.requestId).toBeTruthy();
      return r.fulfill({status:409,json:{detail:"原任务已变化，未创建新任务",reviewRejection:proof}});
    }
    accepted=true;
    return r.fulfill({status:202,json:{jobId:B,id:"task-b",state:"pending_search"}});
  });
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)task-[ab]$/i,r=>{
    const before=decodeURIComponent(r.request().url()).endsWith(A);
    return r.fulfill({json:{id:before?A:B,domainTaskId:before?"task-a":"task-b",kind:"media_pipeline",
      state:before?"failed":"queued",title:before?"原任务 A":"新任务 B",season:1,episode:3,subscriptionId:"sub-a",events:[]}});
  });
  await page.goto("/jobs/decisions/media%3Atask-a?returnTo=%2Fsubscriptions%2Fsub-a%3Fepisode%3D1x3");
  await expect(page.getByRole("button",{name:"换源补集"})).toBeVisible();
  return writes;
}

test("排队回执跨刷新仍打开 B，返回 A 后可回到原集",async({page})=>{
  const writes=await fixture(page,"ok");
  await page.getByRole("button",{name:"换源补集"}).dblclick();
  await expect(page.getByText("已排队重新找源")).toBeVisible();
  await page.reload();
  const link=page.getByRole("link",{name:"查看任务结果"});
  await expect(link).toHaveAttribute("href","/jobs/media%3Atask-b");
  await link.click();await expect(page.getByRole("heading",{name:"新任务 B"})).toBeVisible();
  await page.reload();
  await page.getByRole("link",{name:"返回原任务"}).click();
  await expect(page.getByRole("heading",{name:"原任务 A"})).toBeVisible();
  await expect(page.getByRole("link",{name:"返回订阅"})).toHaveAttribute("href","/subscriptions/sub-a?episode=1x3");
  expect(writes).toEqual(["POST"]);
});
test("409 明确拒绝，不显示排队回执",async({page})=>{
  const writes=await fixture(page,"reject");
  await page.getByRole("button",{name:"换源补集"}).click();
  await expect(page.getByText("原任务已变化，未创建新任务")).toBeVisible();
  await expect(page.getByRole("link",{name:"查看任务结果"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"换源补集"})).toBeEnabled();
  expect(writes).toEqual(["POST"]);
});
for (const mode of uncertainCases) test("提交回执不确定（"+mode+"），刷新仍只能查原任务，不会重发",async({page})=>{
  const writes=await fixture(page,mode);
  await page.getByRole("button",{name:"换源补集"}).click();
  await expect(page.getByText(/未收到提交结果/)).toBeVisible();
  await page.reload();await expect(page.getByRole("link",{name:"查看原任务"})).toBeVisible();
  await expect(page.getByRole("button",{name:"换源补集"})).toHaveCount(0);
  expect(writes).toEqual(["POST"]);
});

test("已移出待办的历史旧文件，旧书签与订阅均只读；无原账号或清单不符不查云盘",async({page})=>{
  await installMobileFixtures(page);
  const unsafe:string[]=[];
  page.on("request",r=>{if(r.url().includes("/api/")&&(r.method()!=="GET"||/transfer-files|115\./.test(r.url())))unsafe.push(r.url());});
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{decisionDeepLinks:true,items:[],conditions:[],unread:0}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>r.fulfill({status:404,json:{detail:"待办不存在"}}));
  const code="identity_prior_acquisition_requires_reconciliation";
  const episodes=[42,43,67].map(n=>({season:1,episode:n,status:"failed",taskId:"t"+n,watchReason:n===67?"incomplete_history":"record",
    canRetry:false,canSelectCandidate:false,failure:{code}}));
  await page.route("**/api/v1/subscriptions/season",r=>r.fulfill({json:{id:"season",kind:"tv",season:1,title:"测试订阅",episodes}}));
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)t(42|43|67)$/i,r=>{
    const id=decodeURIComponent(r.request().url()).split("/").pop()!;
    return r.fulfill({json:{id,domainTaskId:id.slice(6),kind:"media_pipeline",state:"failed",subscriptionId:"season",
      title:"历史任务",season:1,episode:Number(id.slice(7)),watchReason:id.endsWith("67")?"incomplete_history":"record",error:{code},events:[]}});
  });
  await page.route("**/api/v1/tasks/*/prior-file-preflight",r=>{
    const found=!r.request().url().includes("t67");
    return r.fulfill({json:{canImport:false,localCandidate:found,reasonCode:found?"original_account_unproven":"no_local_candidate",reason:"只读"}});
  });
  await page.goto("/jobs/decisions/media%3At42");
  await page.getByRole("link",{name:"查看任务记录"}).click();
  await page.getByRole("button",{name:"查看旧文件记录"}).click();
  await expect(page.getByText(/无法确认原下载账号/)).toBeVisible();
  await page.goto("/subscriptions/season?episode=1x43&action=check-transfer&task=t43");
  await expect(page.getByText(/无法确认原下载账号/)).toBeVisible();
  await expect(page.getByRole("button",{name:/确认用于本集|确认复用|查询 115/})).toHaveCount(0);
  await page.goto("/subscriptions/season?episode=1x67&action=check-transfer&task=t67");
  await expect(page.getByText(/本地没有能对应本集的旧文件记录/)).toBeVisible();
  await page.reload();
  await expect(page.getByText(/本地没有能对应本集的旧文件记录/)).toBeVisible();
  await expect(page.getByRole("button",{name:/换源补集|确认用于本集|确认复用|查询 115/})).toHaveCount(0);
  expect(unsafe).toEqual([]);
});
