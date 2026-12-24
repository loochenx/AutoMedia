import { expect,test,type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";
import type { components } from "../src/generated/api";
type S=components["schemas"];
type Batch=S["WashBatchReceipt"];
type Member=S["WashBatchMember"];
const dt=(offset:number)=>new Date(Date.now()+offset).toISOString();
const hash="a".repeat(64),undoHash="b".repeat(64),undoToken="undo-fixture-signed-token-only";
const reviewBatch="review-batch",memberId="review-member",oldBatch="old-batch",newUndo="undo-batch";
function fromMembers(id:string,members:Member[],batchType:"upgrade"|"undo"="upgrade"):Batch{
  const count=(state:Member["state"])=>members.filter(m=>m.state===state).length;
  const active=count("queued")+count("running")+count("waiting")+count("review"),done=count("completed");
  return {id,batchType,originBatchId:batchType==="undo"?oldBatch:null,kind:"tv",tmdbId:14,scope:"season",season:2,goal:"4k_hdr10_hevc",mode:"recommended",
    createdAt:dt(-10000),deadlineAt:dt(3600000),state:count("review")||count("waiting")?"waiting":active?"queued":done===members.length?"completed":done?"partial":count("cancelled")?"cancelled":"failed",
    counts:{total:members.length,queued:count("queued"),running:count("running"),waiting:count("waiting"),review:count("review"),completed:done,failed:count("failed"),cancelled:count("cancelled")},
    members,additionalBytes:0,maxAdditionalBytes:0,canCancel:count("queued")>0,protectionUntil:done&&batchType==="upgrade"?dt(604800000):null};
}
function reviewMember(state:Member["state"]="review"):Member{
  return {episodeKey:"S02E02",state,reason:state==="review"?"acquired_specs_mismatch":state==="cancelled"?"kept_original":state==="queued"?"accepted_actual_specs":null,
    decisionId:state==="review"?"wash:"+memberId:null,receiptId:null,canRestore:false,restoreReason:null};
}
function oldMembers():Member[]{
  return Array.from({length:5},(_,i)=>({episodeKey:"S02E0"+(i+1),state:"completed",reason:null,decisionId:null,receiptId:"old-receipt-"+(i+1),canRestore:i<4,
    restoreReason:i<4?null:"already_replaced"}));
}
function decision(state:S["WashDecision"]["state"]="review"):S["WashDecision"]{
  return {id:"wash:"+memberId,batchId:reviewBatch,memberId,kind:"tv",tmdbId:14,title:"星海纪事 · S02E02",
    episodeKey:"S02E02",requestedGoal:"4k_hdr10_hevc",originalLabel:"1080p · SDR · H.265",actualLabel:"2160p · SDR · H.265",
    canAccept:state==="review",canKeep:state==="review",state,expiresAt:dt(600000),decisionHash:hash,receiptId:null};
}
function undoPreview(variant:"normal"|"blocked"|"expired"="normal"):S["WashUndoPreview"]{
  const members=oldMembers().map((m,i)=>({episodeKey:m.episodeKey,receiptId:m.receiptId,eligible:i<4&&variant!=="blocked",
    reason:i===4?"already_replaced":variant==="blocked"?(i===0?"active_batch":"protection_expired"):null}));
  return {previewId:undoToken,intentHash:undoHash,expiresAt:dt(variant==="expired"?-60000:180000),deadlineAt:dt(3600000),
    canConfirm:variant!=="blocked",eligible:members.filter(m=>m.eligible).length,total:5,members};
}
async function fixture(page:Page,mode:"decision"|"undo"|"coarse"="decision"){
  await installMobileFixtures(page);
  const ctx={view:decision(),batches:mode==="decision"?[fromMembers(reviewBatch,[reviewMember()])]:mode==="undo"?[fromMembers(oldBatch,oldMembers())]:[],
    undoVariant:"normal" as "normal"|"blocked"|"expired",decisionReceipt:null as S["WashDecisionReceipt"]|null,undoReceipt:null as Batch|null,undoOp:"",
    dropDecision:false,loseDecisionBeforeCommit:false,replayConflict:false,dropUndo:false,writes:[] as {path:string;body:Record<string,unknown>}[],reads:[] as string[],previews:0};
  await page.route("**/api/v1/**",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname,method=req.method();
    if(path==="/api/v1/library/wash-demo")return route.fulfill({json:{id:"wash-demo",title:"星海纪事",kind:"tv",tmdbId:14,libraryId:"lib",status:"in_library",episodes:[{season:2,episode:1,status:"completed"}],subscriptionScopes:[]}});
    if(path==="/api/v1/jobs/summary")return route.fulfill({json:{modules:{media:{waitingUser:ctx.view.state==="review"?1:0}},functions:{organize:{waitingUser:ctx.view.state==="review"?1:0}},queues:[],decisionInbox:true,decisionDeepLinks:true}});
    if(path==="/api/v1/reviews/inbox"){
      const items=ctx.view.state==="review"&&ctx.view.canAccept&&mode==="decision"?[{id:ctx.view.id,kind:"wash",ownerId:reviewBatch,itemId:memberId,reason:"acquired_specs_mismatch",title:"星海纪事 · S02E02",updatedAt:dt(-10000),cursor:"r",season:2,episode:2}]:[];
      return route.fulfill({json:{items,nextCursor:null,total:items.length,asOf:dt(0)}});
    }
    if(path==="/api/v1/wash/workspace"){
      const q=req.postDataJSON();
      return route.fulfill({json:{kind:"tv",tmdbId:14,scope:q.scope,season:q.scope==="season"?q.season:null,seasons:[2],goal:q.goal??null,mode:q.mode,planHash:hash,canExecute:false,
        inventory:{present:5,unverified:mode==="coarse"?5:0,missing:0,quality:[{label:mode==="coarse"?"规格未验证":"1080p SDR",count:5}]},sources:[],
        plan:{episodeKeys:[],retained:5,groups:[],additionalBytes:0,unavailableReason:q.goal?"no_eligible_source":"goal_required"}}});
    }
    if(path==="/api/v1/wash/batches"&&method==="GET")return route.fulfill({json:{items:ctx.batches}});
    if(path==="/api/v1/wash/batches/"+reviewBatch+"/decisions/"+memberId&&method==="GET")return route.fulfill({json:ctx.view});
    if(path==="/api/v1/wash/batches/"+reviewBatch+"/decisions/"+memberId&&method==="POST"){
      const body=req.postDataJSON();ctx.writes.push({path,body});
      if(ctx.loseDecisionBeforeCommit){ctx.loseDecisionBeforeCommit=false;return route.abort("failed");}
      if(ctx.replayConflict)return route.fulfill({status:409,json:{detail:"待办变化"}});
      ctx.view=decision(body.choice==="keep"?"kept":"accepted");
      ctx.batches=[fromMembers(reviewBatch,[reviewMember(body.choice==="keep"?"cancelled":"queued")])];
      ctx.decisionReceipt={batchId:reviewBatch,memberId,operationId:body.operationId,choice:body.choice,recordedAt:dt(0),batch:ctx.batches[0]};
      if(ctx.dropDecision){ctx.dropDecision=false;return route.abort("failed");}
      return route.fulfill({json:ctx.decisionReceipt});
    }
    if(path.startsWith("/api/v1/wash/batches/"+reviewBatch+"/decisions/"+memberId+"/operations/")){
      ctx.reads.push(path);
      return ctx.decisionReceipt&&path.endsWith(ctx.decisionReceipt.operationId)?route.fulfill({json:ctx.decisionReceipt}):route.fulfill({status:404,json:{detail:"未找到本次确认"}});
    }
    if(path==="/api/v1/wash/batches/"+oldBatch+"/undo-preview"){
      ctx.previews++;
      return route.fulfill({json:undoPreview(ctx.undoVariant)});
    }
    if(path==="/api/v1/wash/batches/"+oldBatch+"/undo"){
      const body=req.postDataJSON();ctx.writes.push({path,body});
      ctx.undoOp=body.operationId;
      ctx.undoReceipt=fromMembers(newUndo,oldMembers().slice(0,4).map(m=>({...m,state:"queued",receiptId:null,canRestore:false,restoreReason:"undo_batch"})),"undo");
      ctx.batches=[ctx.undoReceipt,fromMembers(oldBatch,oldMembers().map(m=>({...m,canRestore:false,restoreReason:"active_batch"})))];
      if(ctx.dropUndo){ctx.dropUndo=false;return route.abort("failed");}
      return route.fulfill({status:202,json:ctx.undoReceipt});
    }
    if(path.startsWith("/api/v1/wash/batches/operations/")){
      ctx.reads.push(path);
      return ctx.undoReceipt&&path.endsWith(ctx.undoOp)?route.fulfill({json:ctx.undoReceipt}):route.fulfill({status:404,json:{detail:"未找到本次操作"}});
    }
    if(path.startsWith("/api/v1/wash/batches/")&&method==="GET"){
      const found=ctx.batches.find(b=>path.endsWith("/"+b.id));
      return found?route.fulfill({json:found}):route.fulfill({status:404,json:{detail:"未找到批次"}});
    }
    if(method!=="GET"&&path.startsWith("/api/v1/wash")){ctx.writes.push({path,body:{unexpected:true}});return route.fulfill({status:405,json:{detail:"unexpected"}});}
    return route.fallback();
  });
  return ctx;
}
const work="/library/wash-demo/wash?season=2&washPreview=1";
test("精确已验证规格差异进入任务中心，确认同文件后返回原集",async({page},info)=>{
  const ctx=await fixture(page);
  await page.goto(work);
  const decisionLink=page.getByRole("link",{name:"核对第2集"});
  await expect(decisionLink).toBeVisible();
  const href=await decisionLink.getAttribute("href");
  expect(href).toContain("batch="+reviewBatch);
  await decisionLink.click();
  await expect(page.getByRole("heading",{name:"核对版本"})).toBeVisible();
  await expect(page.getByRole("heading",{name:"第2季 · 第2集"})).toBeVisible();
  await expect(page.getByText("星海纪事",{exact:true})).toBeVisible();
  await expect(page.getByText("目标 HDR10，实测 SDR。原版未换。")).toBeVisible();
  await expect(page.getByText("1080p · SDR · H.265")).toBeVisible();
  await expect(page.getByText("2160p · SDR · H.265")).toBeVisible();
  await expect(page.getByText("换用此版无需再次获取。")).toBeVisible();
  await page.screenshot({path:info.outputPath("wash-decision.png")});
  await page.getByRole("button",{name:"换用此版"}).evaluate((el:HTMLButtonElement)=>{el.click();el.click();});
  await expect(page.getByText("已确认换用此版",{exact:true})).toBeVisible();
  expect(ctx.writes).toHaveLength(1);expect(ctx.writes[0].body).toMatchObject({choice:"accept",decisionHash:hash,confirm:true});
  await expect(page.getByText("已换版",{exact:true})).toHaveCount(0);
  await page.getByRole("link",{name:"查看洗版结果"}).click();
  await expect(page).toHaveURL(/season=2/);
  await expect(page.locator('[data-wash-episode="S02E02"]')).toBeFocused();
  await expect(page.getByText("已确认换用，待换版")).toBeVisible();
  expect(ctx.writes).toHaveLength(1);
});
test("任务中心保留原版，丢响应后刷新只核对同一操作",async({page})=>{
  const ctx=await fixture(page);ctx.dropDecision=true;
  await page.goto("/jobs/inbox?state=attention&scope=all");
  await page.getByRole("link",{name:"核对版本"}).click();
  await expect(page.getByText("目标 HDR10，实测 SDR。原版未换。")).toBeVisible();
  await page.getByRole("button",{name:"保留原版"}).click();
  await expect(page.getByText("确认结果未核实。")).toBeVisible();
  const op=ctx.writes[0].body.operationId;
  await page.reload();
  await expect(page.getByText("已保留原版",{exact:true})).toBeVisible();
  expect(ctx.reads.some(r=>r.endsWith("/operations/"+op))).toBe(true);
  expect(ctx.writes).toHaveLength(1);
  await expect(page.getByRole("button",{name:"重试本次确认"})).toHaveCount(0);
  await page.getByRole("link",{name:"返回待办"}).click();
  await expect(page).toHaveURL(/\/jobs\/inbox\?/);
  await expect(page.getByRole("link",{name:"核对版本"})).toHaveCount(0);
});
test("确认重放冲突和404不能证明旧确认未送达，保留同一操作编号",async({page})=>{
  const ctx=await fixture(page);ctx.loseDecisionBeforeCommit=true;
  await page.goto("/jobs/decisions/wash%3A"+memberId+"?batch="+reviewBatch);
  await page.getByRole("button",{name:"保留原版"}).click();
  await expect(page.getByText("确认结果未核实。")).toBeVisible();
  const op=ctx.writes[0].body.operationId;
  ctx.replayConflict=true;
  await page.getByRole("button",{name:"重试本次确认"}).click();
  await expect.poll(()=>ctx.writes.length).toBe(2);
  await expect(page.getByText("确认结果未核实。")).toBeVisible();
  expect(ctx.writes[1].body.operationId).toBe(op);
  await page.reload();
  await expect(page.getByText("确认结果未核实。")).toBeVisible();
  await expect(page.getByRole("button",{name:"保留原版"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"换用此版"})).toHaveCount(0);
  expect(ctx.writes).toHaveLength(2);
  expect(ctx.reads.every(path=>path.endsWith("/operations/"+op))).toBe(true);
});
test("未知身份、风险或不可操作记录没有人工确认按钮",async({page})=>{
  const ctx=await fixture(page);
  ctx.view={...decision("unavailable"),actualLabel:"未核实"};
  ctx.batches=[fromMembers(reviewBatch,[{...reviewMember("failed"),reason:"acquired_identity_unconfirmed"}])];
  await page.goto(work+"&view=history");await page.getByRole("button",{name:"查看结果"}).click();
  await expect(page.getByText("未能核实剧集，保留原版")).toBeVisible();
  await expect(page.getByRole("link",{name:/核对第/})).toHaveCount(0);
  await page.goto("/jobs/decisions/wash%3A"+memberId+"?batch="+reviewBatch);
  await expect(page.getByText("当前没有可处理的待办。")).toBeVisible();
  await expect(page.getByRole("button",{name:/保留原版|换用此版/})).toHaveCount(0);
  expect(ctx.writes).toHaveLength(0);
});
test("撤销四集只依据最新服务器资格，禁用历史旧版本及再次撤销",async({page},info)=>{
  const ctx=await fixture(page,"undo");
  await page.goto(work+"&view=history");
  await page.getByRole("button",{name:"撤销4集"}).click();
  let d=page.getByRole("dialog",{name:"撤销4集"});
  await expect(d).toContainText("恢复 第1集、第2集、第3集、第4集");
  await expect(d).toContainText("可撤销4/5集");
  await expect(d).toContainText("第5集");await expect(d).toContainText("已再次换版");
  await expect(d).toContainText("仅恢复所列剧集，不重新获取。");
  const box=await d.boundingBox(),button=await d.getByRole("button",{name:"确认撤销4集"}).boundingBox();
  // Five concise lines should never stretch into a near-full-height sheet or
  // inflate its action button. The list may still scroll for long selections.
  expect(box?.height).toBeLessThan(440);expect(button?.height).toBeLessThanOrEqual(56);expect(button?.height).toBeGreaterThanOrEqual(44);
  await page.screenshot({path:info.outputPath("wash-undo-preview.png")});
  await d.getByRole("button",{name:"取消"}).click();
  expect(ctx.writes).toHaveLength(0);
  await page.getByRole("button",{name:"撤销4集"}).click();
  d=page.getByRole("dialog",{name:"撤销4集"});
  await d.getByRole("button",{name:"确认撤销4集"}).evaluate((el:HTMLButtonElement)=>{el.click();el.click();});
  await expect(page.getByText("已撤销0/4集 · 4集处理中")).toBeVisible();
  expect(ctx.writes).toHaveLength(1);expect(ctx.writes[0].body).toMatchObject({previewId:undoToken,intentHash:undoHash,confirm:true});
  ctx.undoReceipt=fromMembers(newUndo,oldMembers().slice(0,4).map(m=>({...m,receiptId:"undo-"+m.receiptId,canRestore:false,restoreReason:"undo_batch"})),"undo");
  ctx.batches=[ctx.undoReceipt,fromMembers(oldBatch,oldMembers().map(m=>({...m,canRestore:false,restoreReason:"already_replaced"})))];
  await expect(page.getByText("已撤销4/4集")).toBeVisible({timeout:8000});
  await expect(page.getByRole("button",{name:/^撤销\d+集$/})).toHaveCount(0);
  await page.screenshot({path:info.outputPath("wash-undo-result.png")});
  expect(ctx.writes).toHaveLength(1);
});
test("恢复清单变化、过期和活跃任务不能沿用旧确认",async({page})=>{
  const ctx=await fixture(page,"undo");ctx.undoVariant="blocked";
  await page.goto(work+"&view=history");
  await page.getByRole("button",{name:"撤销4集"}).click();
  let d=page.getByRole("dialog",{name:"撤销预览"});
  await expect(d).toContainText("暂无可撤销版本");
  await expect(d).toContainText("本集任务未结束");
  await expect(d).toContainText("旧版保护失效");
  await expect(d.getByRole("button",{name:/确认撤销/})).toHaveCount(0);
  await d.getByRole("button",{name:"关闭"}).click();
  ctx.undoVariant="expired";
  await page.getByRole("button",{name:"撤销4集"}).click();
  d=page.getByRole("dialog",{name:"撤销4集"});
  await expect(d).toContainText("撤销预览已过期");
  await expect(d.getByRole("button",{name:/确认撤销/})).toHaveCount(0);
  expect(ctx.writes).toHaveLength(0);
});
test("撤销回复丢失，刷新仅找原操作回执不重发",async({page})=>{
  const ctx=await fixture(page,"undo");ctx.dropUndo=true;
  await page.goto(work+"&view=history");
  await page.getByRole("button",{name:"撤销4集"}).click();await page.getByRole("button",{name:"确认撤销4集"}).click();
  await expect(page.getByText("撤销结果未确认，请核对结果。")).toBeVisible();
  const key=ctx.undoOp;
  expect(await page.evaluate(()=>JSON.stringify(localStorage))).not.toContain(undoToken);
  await page.reload();
  await expect(page.getByText("已撤销0/4集 · 4集处理中")).toBeVisible();
  await expect.poll(()=>ctx.reads.some(r=>r.endsWith("/operations/"+key))).toBe(true);
  expect(ctx.writes).toHaveLength(1);
  await expect(page.getByRole("button",{name:"重试本次撤销"})).toHaveCount(0);
});
test("原版规格全未知不冒充无资源，不引导批量查找",async({page})=>{
  const ctx=await fixture(page,"coarse");
  await page.goto(work);
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await expect(page.getByText("原版规格未核实，暂不能比较。")).toBeVisible();
  await expect(page.getByRole("button",{name:"查找资源"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:/预览升级/})).toHaveCount(0);
  expect(ctx.writes).toHaveLength(0);
});

test("原操作最终未核实不误称已保留原版，不提供重试",async({page})=>{
  const ctx=await fixture(page);
  ctx.batches=[fromMembers(reviewBatch,[{...reviewMember("failed"),reason:"original_request_unconfirmed"}])];
  await page.goto(work+"&view=history");await page.getByRole("button",{name:"查看结果"}).click();
  await expect(page.getByText("已换0/1集 · 1集结果未核实")).toBeVisible();
  await expect(page.getByText("未能核实原操作，已停止核查")).toBeVisible();
  await expect(page.getByText("已换0/1集 · 1集保留原版")).toHaveCount(0);
  await expect(page.getByRole("button",{name:/重试/})).toHaveCount(0);
});
