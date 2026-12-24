import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";
import type { BatchReceipt,CancelReceipt,FrozenPreview } from "../src/features/upgrades/workspace/washExecution";
import type { ReadRequest } from "../src/features/upgrades/workspace/workspaceModel";
import type { components } from "../src/generated/api";
type Schemas=components["schemas"];
const hash="a".repeat(64), intentHash="b".repeat(64), token="synthetic.signed.token.for.spec.only";
const dt=(offset:number)=>new Date(Date.now()+offset).toISOString();
function stock(q:ReadRequest,cold=false,ready=false,retention:"none"|"protected"|"mixed"="none"):Schemas["WashWorkspace"]{
  const base={kind:q.kind,tmdbId:q.tmdbId,scope:q.scope,season:q.scope==="season"?q.season:null,seasons:[1,2],goal:q.goal??null,mode:q.mode,planHash:hash,
    inventory:{present:5,missing:2,unverified:1,quality:[{label:"1080p SDR HEVC",count:4},{label:"规格未验证",count:1}]},canExecute:false as const};
  const eps=retention==="mixed"?["S02E02"]:q.scope==="series"?["S01E01","S02E01"]:["S02E01","S02E02"];
  const usable=!!q.goal&&retention!=="protected"&&(!cold||ready);
  const id=cold?"projected-source-not-catalog-handle":"existing",bytes=cold?3e9:0;
  const retainedMembers:NonNullable<Schemas["WashPlan"]["retainedMembers"]>=retention==="protected"?
    [{episodeKey:"S02E01",reason:q.goal?"original_request_unconfirmed":"goal_required"}]:
    retention==="mixed"?[
      {episodeKey:"S02E01",reason:q.goal?"original_request_unconfirmed":"goal_required"},
      ...(!usable?[{episodeKey:"S02E02",reason:(q.goal?"no_eligible_source":"goal_required") as "no_eligible_source"|"goal_required"}]:[]),
      {episodeKey:"S02E03",reason:q.goal?"no_eligible_source":"goal_required"},
      {episodeKey:"S02E04",reason:q.goal?"specs_unverified":"goal_required"},
      {episodeKey:"S02E05",reason:q.goal?"goal_met":"goal_required"}]:[];
  const inventory=retention==="protected"?{...base.inventory,present:1,unverified:0,quality:[{label:"1080p SDR HEVC",count:1}]}:base.inventory;
  return {...base,inventory,sources:usable?[{id,name:cold?"星海组 · HDR10 HEVC":"星河组 · 已有文件",action:cold?"acquire":"reuse",evidence:cold?"declared":"verified",episodes:eps,additionalBytes:bytes}]:[],
    plan:{episodeKeys:usable?eps:[],retained:retention==="none"?(usable?3:5):retainedMembers.length,
      ...(retention!=="none"?{retainedMembers,missingEpisodeKeys:["S02E06","S02E07"]}:{}),groups:usable?[{sourceId:id,episodeKeys:eps,additionalBytes:bytes}]:[],additionalBytes:usable?bytes:0,unavailableReason:!q.goal?"goal_required":usable?null:"no_eligible_source"}};

}
function batch(state:"queued"|"waiting"|"partial"|"cancelled"="queued", scope:"season"|"series"="season"):BatchReceipt{
  const first=scope==="series"?"S01E01":"S02E01",second=scope==="series"?"S02E01":"S02E02";
  const members:BatchReceipt["members"]=state==="queued"?[first,second].map(episodeKey=>({episodeKey,state:"queued",reason:null,decisionId:null,canRestore:false,receiptId:null})):
    state==="cancelled"?[first,second].map(episodeKey=>({episodeKey,state:"cancelled",reason:"cancelled",decisionId:null,canRestore:false,receiptId:null})):
    [{episodeKey:first,state:"completed",reason:null,decisionId:null,canRestore:false,receiptId:"real-fixture-receipt"},
      {episodeKey:second,state:state==="waiting"?"review":"failed",reason:state==="waiting"?"media_spec_mismatch":"identity_mismatch",
        decisionId:state==="waiting"?"upgrade:decision-two":null,canRestore:false,receiptId:null}];
  return {id:"wash-batch-1",kind:"tv",tmdbId:14,scope,season:scope==="season"?2:null,mode:"recommended",goal:"4k_hdr10_hevc",batchType:"upgrade",
    createdAt:dt(-1000),deadlineAt:dt(3600000),state,counts:{total:2,queued:state==="queued"?2:0,running:0,waiting:0,
      review:state==="waiting"?1:0,completed:["waiting","partial"].includes(state)?1:0,failed:state==="partial"?1:0,cancelled:state==="cancelled"?2:0},
    members,additionalBytes:0,maxAdditionalBytes:0,canCancel:state==="queued",protectionUntil:null};
}
async function setup(page:Page){
  await installMobileFixtures(page);
  const context={ receipt:null as BatchReceipt|null, deny:null as FrozenPreview["unavailableReason"], mismatch:false, expired:false,
    drop:false, dropCancel:false, dropAfterCancel:false, cancelReceipt:null as CancelReceipt|null, lookup:false,
    cold:false,manifestReady:false,manifestFail:false,manifestNoStart:false,catalogMode:"normal" as "normal"|"disabled"|"mixed",retention:"none" as "none"|"protected"|"mixed",mismatchRetained:false,catalogCalls:[] as unknown[],manifestCalls:[] as Schemas["WashManifestRequest"][], writes:[] as {path:string;body:Record<string,unknown>}[],reads:[] as string[],freezes:[] as Schemas["WashPreviewRequest"][] };
  await page.route("**/api/v1/**",async route=>{
    const req=route.request(),path=new URL(req.url()).pathname,method=req.method();
    if(path==="/api/v1/library/wash-demo")return route.fulfill({json:{id:"wash-demo",title:"星海纪事",kind:"tv",tmdbId:14,libraryId:"lib",status:"in_library",
      subscriptionScopes:[],episodes:[{season:1,episode:1,status:"completed"},{season:2,episode:1,status:"completed"}]}});
    if(path==="/api/v1/wash/workspace")return route.fulfill({json:stock(req.postDataJSON(),context.cold,context.manifestReady,context.retention)});
    if(path==="/api/v1/wash/catalog-sources"){
      context.catalogCalls.push(req.postDataJSON());
      return route.fulfill({json:{items:[
        {id:"d".repeat(64),name:"星海组 · HDR10 HEVC",possibleEpisodes:2,canCheck:context.catalogMode==="normal",disabledReason:context.catalogMode==="normal"?null:context.catalogMode==="mixed"?"target_unavailable":"execution_disabled"},
        {id:"e".repeat(64),name:"候选资源 2",possibleEpisodes:1,canCheck:context.catalogMode!=="disabled",disabledReason:context.catalogMode==="disabled"?"execution_disabled":null}],limited:true}});
    }
    if(path==="/api/v1/wash/source-manifest"){
      const body:Schemas["WashManifestRequest"]=req.postDataJSON();
      context.manifestCalls.push(body);
      if(context.manifestNoStart)return route.fulfill({status:409,json:{detail:"本次核实未发起，请重新查看资源"}});
      if(context.manifestFail)return route.fulfill({status:409,json:{detail:"清单未核实或账号需等待，未提交获取"}});
      context.manifestReady=true;
      return route.fulfill({json:{state:"ready",expiresAt:dt(600000),verifiedEpisodes:2} satisfies Schemas["WashManifestResult"]});
    }
    if(path==="/api/v1/wash/preview"){
      const q:Schemas["WashPreviewRequest"]=req.postDataJSON();
      context.freezes.push(q);const ws=stock(q.workspace as ReadRequest,context.cold,context.manifestReady,context.retention);
      if(context.mismatch)ws.planHash="c".repeat(64);
      if(context.mismatchRetained&&ws.plan.retainedMembers?.length)
        ws.plan.retainedMembers[0].reason="goal_met";
      return route.fulfill({json:{previewId:token,intentHash,expiresAt:dt(context.expired?-60000:180000),deadlineAt:dt(86400000),workspace:ws,
        canConfirm:!context.deny,unavailableReason:context.deny,maxAdditionalBytes:q.maxAdditionalBytes,protectionUntil:null} satisfies FrozenPreview});
    }
    if(path==="/api/v1/wash/batches"&&method==="GET")return route.fulfill({json:{items:context.receipt?[context.receipt]:[]}});
    if(path.startsWith("/api/v1/wash/batches/operations/")){
      context.reads.push(path);
      return context.lookup&&context.receipt?route.fulfill({json:context.receipt}):route.fulfill({status:404,json:{detail:"未找到本次换版记录"}});
    }
    if(path==="/api/v1/wash/batches"&&method==="POST"){
      context.writes.push({path,body:req.postDataJSON()});
      if(context.drop) {context.drop=false;return route.abort("failed");}
      context.receipt=batch("queued",context.freezes.at(-1)?.workspace.scope==="series"?"series":"season");
      return route.fulfill({status:202,json:context.receipt});
    }
    if(path.startsWith("/api/v1/wash/batches/wash-batch-1/cancel-operations/")){
      context.reads.push(path);
      return context.cancelReceipt&&path.endsWith(context.cancelReceipt.operationId)?route.fulfill({json:context.cancelReceipt}):
        route.fulfill({status:404,json:{detail:"未找到停止回执"}});
    }
    if(path==="/api/v1/wash/batches/wash-batch-1/cancel"){
      const body=req.postDataJSON();context.writes.push({path,body});
      if(context.dropCancel){context.dropCancel=false;return route.abort("failed");}
      if(context.cancelReceipt?.operationId===body.operationId)return route.fulfill({json:context.receipt});
      const stopped=context.receipt?.counts.queued||0;
      if(stopped) context.receipt=batch("cancelled",context.receipt?.scope==="series"?"series":"season");
      const current=context.receipt!;
      context.cancelReceipt={batchId:current.id,operationId:body.operationId,stopped,activeRemaining:current.counts.running+current.counts.waiting+current.counts.review,
        queuedRemaining:current.counts.queued,outcome:stopped?"stopped":"nothing_to_stop",recordedAt:dt(0),batch:current};
      if(context.dropAfterCancel){context.dropAfterCancel=false;return route.abort("failed");}
      return route.fulfill({json:context.receipt});
    }
    if(path==="/api/v1/wash/batches/wash-batch-1")return route.fulfill({json:context.receipt});
    if(method!=="GET"){context.writes.push({path,body:{unexpected:true}});return route.fulfill({status:405,json:{detail:"unexpected mutation"}});}
    return route.fallback();
  });
  return context;
}
async function open(page:Page, scope="2"){
  await page.goto("/library/wash-demo/wash?season="+scope+"&washPreview=1");
  await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveValue("");
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await page.getByRole("button",{name:"预览升级2集"}).click();
}
test("一次确认、回执投影、部分完成、待办回跳，刷新不重发",async({page},info)=>{
  const ctx=await setup(page);await open(page,"all");
  let dialog=page.getByRole("dialog",{name:"确认换版"});
  await expect(dialog).toContainText("第1季 · 第1集、第2季 · 第1集");
  await expect(dialog).toContainText("获取额度");
  await expect(dialog).toContainText("剧集或规格不符，保留原版。不发起付费操作。");
  await expect(dialog).toContainText("换版后旧版保留7天；旧版失效或再次换版后不可撤销。");
  await expect(dialog.getByText(/旧版保护至|旧版保护期限未确认/)).toHaveCount(0);
  await expect(dialog.getByRole("button",{name:"确认换用已有文件"})).toBeEnabled();
  const note=await dialog.locator(".wash-consent-note").boundingBox();
  const button=await dialog.getByRole("button",{name:"确认换用已有文件"}).boundingBox();
  expect(note!.y+note!.height).toBeLessThanOrEqual(button!.y);
  expect(note!.y).toBeGreaterThanOrEqual(0);
  expect(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth+1)).toBe(true);
  await page.screenshot({path:info.outputPath("wash-confirm.png")});
  await dialog.getByRole("button",{name:"取消",exact:true}).click();
  expect(ctx.writes).toHaveLength(0);
  await page.getByRole("button",{name:"预览升级2集"}).click();
  dialog=page.getByRole("dialog",{name:"确认换版"});
  await dialog.getByRole("button",{name:"确认换用已有文件"}).evaluate((el:HTMLButtonElement)=>{el.click();el.click();});
  await expect(page.getByText("已换0/2集 · 2集处理中")).toBeVisible();
  expect(ctx.writes).toHaveLength(1);
  expect(ctx.freezes.at(-1)).toMatchObject({workspace:{scope:"series",goal:"4k_hdr10_hevc"},maxAdditionalBytes:0,deadlineHours:24,expectedPlanHash:hash});
  expect(ctx.writes[0].body).toMatchObject({previewId:token,intentHash,confirm:true});
  ctx.receipt=batch("waiting","series");
  const decision=page.getByRole("link",{name:"核对第2季 · 第1集"});
  await expect(decision).toBeVisible({timeout:8000});
  await expect(page.getByText("已换1/2集 · 1集待确认")).toBeVisible();
  await expect(page.getByRole("button",{name:/撤销/})).toHaveCount(0);
  const returnTo=new URL(await decision.getAttribute("href")||"","http://local.invalid").searchParams.get("returnTo");
  expect(returnTo).toContain("season=all");expect(returnTo).toContain("ep=S02E01");
  await page.goto(returnTo!);
  await expect(page.getByText("已换1/2集 · 1集待确认")).toBeVisible();
  await expect(page.locator('[data-wash-episode="S02E01"]')).toBeFocused();
  ctx.receipt=batch("partial","series");
  await page.getByRole("tab",{name:"洗版记录"}).click();
  await expect(page.getByText("已换1/2集 · 1集保留原版")).toBeVisible({timeout:9000});
  await expect(page.getByRole("link",{name:/核对第/})).toHaveCount(0);
  await page.screenshot({path:info.outputPath("wash-history.png")});
  expect(ctx.writes).toHaveLength(1);
  await page.getByRole("combobox",{name:"洗版范围"}).selectOption("2");
  await expect(page.getByText("整剧 · 4K · HDR10 · HEVC")).toBeVisible();
  await expect(page.getByText("已换1/2集 · 1集保留原版")).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});
test("未开放、证据不足、过期、冻结改变都不授权",async({page})=>{
  const ctx=await setup(page);ctx.deny="execution_disabled";await open(page);
  const dialog=page.getByRole("dialog",{name:"换版预览"});
  await expect(dialog).toContainText("暂不能执行换版");
  await expect(dialog.getByRole("button",{name:/确认换用|确认获取/})).toHaveCount(0);
  await dialog.getByRole("button",{name:"关闭"}).click();
  ctx.deny=null;ctx.expired=true;
  await page.getByRole("button",{name:"预览升级2集"}).click();
  await expect(dialog).toContainText("预览已过期");
  await dialog.getByRole("button",{name:"关闭"}).click();
  ctx.expired=false;ctx.mismatch=true;
  await page.getByRole("button",{name:"预览升级2集"}).click();
  await expect(dialog.getByRole("alert")).toContainText("换版清单已变化");
  expect(ctx.writes).toHaveLength(0);
});
test("未知响应不重建意图，原 operationId 手动重试；刷新只读核对",async({page})=>{
  const ctx=await setup(page);ctx.drop=true;await open(page);
  await page.getByRole("button",{name:"确认换用已有文件"}).click();
  await expect(page.getByText("提交结果未确认，请核对结果。")).toBeVisible();
  const initial=ctx.writes[0].body.operationId;
  expect(await page.evaluate(()=>JSON.stringify(localStorage))).not.toContain(token);
  await page.getByRole("button",{name:"核对结果"}).click();
  await expect(page.getByText("提交结果未确认，请稍后核对。")).toBeVisible();
  await page.getByRole("button",{name:"重试本次提交"}).click();
  await expect(page.getByText("已换0/2集 · 2集处理中")).toBeVisible();
  expect(ctx.writes).toHaveLength(2);expect(ctx.writes[1].body.operationId).toBe(initial);
  // Simulate a response dropped after commit: local receipt not yet acknowledged.
  await page.evaluate(({op})=>localStorage.setItem("automedia:wash-pending:tv:14",JSON.stringify({operationId:op,action:"submit",scope:{scope:"season",season:2},expiresAt:new Date(Date.now()+180000).toISOString()})),{op:initial});
  ctx.lookup=true;await page.reload();
  await expect(page.getByText("已换0/2集 · 2集处理中")).toBeVisible();
  expect(ctx.writes).toHaveLength(2);
  await expect.poll(()=>ctx.reads.filter(p=>p.endsWith(String(initial))).length).toBeGreaterThanOrEqual(2);
  await expect(page.getByRole("button",{name:"重试本次提交"})).toHaveCount(0);
  expect(await page.evaluate(()=>localStorage.getItem("automedia:wash-pending:tv:14"))).toBeNull();
});
test("停止只在服务器允许时进行一次确认",async({page})=>{
  const ctx=await setup(page);ctx.receipt=batch();await page.goto("/library/wash-demo/wash?season=2");
  await page.getByRole("button",{name:"停止任务"}).click();
  const d=page.getByRole("dialog",{name:"停止换版？"});
  await expect(d).toContainText("已换版的剧集保持现状");
  await d.getByRole("button",{name:"确认停止"}).click();
  await expect(page.getByText("已换0/2集 · 2集保留原版")).toBeVisible();
  await expect(page.getByRole("button",{name:"停止任务"})).toHaveCount(0);
  expect(ctx.writes).toHaveLength(1);expect(ctx.writes[0].body.confirm).toBe(true);
  await expect(page.getByText("本次已停止2集。")).toBeVisible();
});

test("停止未送达但任务自然结束，不能当作本次停止成功",async({page})=>{
  const ctx=await setup(page);ctx.receipt=batch();ctx.dropCancel=true;
  await page.goto("/library/wash-demo/wash?season=2");
  await page.getByRole("button",{name:"停止任务"}).click();
  await page.getByRole("button",{name:"确认停止"}).click();
  await expect(page.getByText("停止结果未确认，请核对结果。")).toBeVisible();
  const original=ctx.writes[0].body.operationId;
  ctx.receipt=batch("partial"); // task independently finishes before refresh
  await page.reload();
  await expect(page.getByText("停止结果未确认。")).toBeVisible();
  await expect(page.getByText("已换1/2集 · 1集保留原版")).toBeVisible();
  expect(ctx.writes).toHaveLength(1);
  expect(ctx.reads.some(p=>p.endsWith("/cancel-operations/"+original))).toBe(true);
  expect(await page.evaluate(()=>localStorage.getItem("automedia:wash-pending:tv:14"))).toContain(String(original));
  await expect(page.getByText(/本次已停止/)).toHaveCount(0);
  await page.getByRole("button",{name:"重试本次停止"}).click();
  await expect(page.getByText("本次没有可停止的任务。")).toBeVisible();
  expect(ctx.writes).toHaveLength(2);expect(ctx.writes[1].body.operationId).toBe(original);
  await expect(page.getByText(/本次已停止/)).toHaveCount(0);
});
test("已接纳的停止回复丢失，刷新仅用真实操作回执结清",async({page})=>{
  const ctx=await setup(page);ctx.receipt=batch();ctx.dropAfterCancel=true;
  await page.goto("/library/wash-demo/wash?season=2");
  await page.getByRole("button",{name:"停止任务"}).click();
  await page.getByRole("button",{name:"确认停止"}).click();
  await expect(page.getByText("停止结果未确认，请核对结果。")).toBeVisible();
  await page.reload();
  await expect(page.getByText("本次已停止2集。")).toBeVisible();
  expect(ctx.writes).toHaveLength(1);
  await expect(page.getByRole("button",{name:"重试本次停止"})).toHaveCount(0);
  expect(await page.evaluate(()=>localStorage.getItem("automedia:wash-pending:tv:14"))).toBeNull();
});
test("冷资源仅显式本地搜索，再明确核实一项，不默认获取",async({page},info)=>{
  const ctx=await setup(page);ctx.cold=true;
  await page.goto("/library/wash-demo/wash?season=all");
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await expect(page.getByText("暂无可换资源，原版不变。")).toBeVisible();
  expect(ctx.catalogCalls).toHaveLength(0);expect(ctx.manifestCalls).toHaveLength(0);
  await page.getByRole("button",{name:"查找资源",exact:true}).evaluate((el:HTMLButtonElement)=>{el.click();el.click();});
  const list=page.getByRole("group",{name:"待核实资源"});
  await expect(list.getByRole("radio")).toHaveCount(2);
  await expect(list.getByRole("radio",{checked:true})).toHaveCount(0);
  await expect(list.getByText("可能覆盖2集")).toBeVisible();
  await expect(page.getByRole("button",{name:"核实所选资源"})).toBeDisabled();
  expect(ctx.catalogCalls).toHaveLength(1);expect(ctx.manifestCalls).toHaveLength(0);
  await expect(page.getByRole("heading",{name:"待核实资源"})).toBeFocused();
  await list.scrollIntoViewIfNeeded();
  await page.screenshot({path:info.outputPath("cold-catalog.png")});
  await list.getByRole("radio",{name:/星海组/}).check();
  await page.getByRole("button",{name:"核实所选资源"}).click();
  let dialog=page.getByRole("dialog",{name:"核实此资源？"});
  await expect(dialog).toContainText("仅检查所选资源的文件范围，不获取或换版。");
  await dialog.getByRole("button",{name:"取消"}).click();
  expect(ctx.manifestCalls).toHaveLength(0);
  await page.getByRole("button",{name:"核实所选资源"}).click();
  dialog=page.getByRole("dialog",{name:"核实此资源？"});
  await dialog.getByRole("button",{name:"确认核实"}).evaluate((el:HTMLButtonElement)=>{el.click();el.click();});
  await expect(page.getByText("已核实2集文件范围。")).toBeVisible();
  await expect(page.getByRole("button",{name:"预览升级2集"})).toBeEnabled();
  expect(ctx.manifestCalls).toHaveLength(1);
  expect(ctx.manifestCalls[0]).toMatchObject({sourceId:"d".repeat(64),confirm:true,workspace:{scope:"series",goal:"4k_hdr10_hevc",mode:"recommended",sourceIds:[]}});
  expect(ctx.writes).toHaveLength(0);
  await page.getByRole("button",{name:"自选资源"}).click();
  const actual=page.getByRole("group",{name:"选择资源"});
  await expect(actual.getByRole("radio",{checked:true})).toHaveCount(0);
  await actual.getByRole("radio",{name:/星海组/}).check();
  await page.getByRole("button",{name:"预览升级2集"}).click();
  const preview=page.getByRole("dialog",{name:"确认换版"});
  await expect(preview).toContainText("需获取 · 标注符合，未验证");
  await expect(preview).toContainText("约 3 GB");
  await expect(preview.getByRole("button",{name:"确认获取并换版"})).toBeEnabled();
  expect(ctx.freezes.at(-1)?.workspace.sourceIds).toEqual(["projected-source-not-catalog-handle"]);
  expect(ctx.writes).toHaveLength(0);
  await page.screenshot({path:info.outputPath("acquire-confirm.png")});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});
test("已发送核实结果不明，不重试，换目标/刷新保留同一操作",async({page})=>{
  const ctx=await setup(page);ctx.cold=true;ctx.manifestFail=true;
  await page.goto("/library/wash-demo/wash?season=2");
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await page.getByRole("button",{name:"查找资源",exact:true}).click();
  await page.getByRole("group",{name:"待核实资源"}).getByRole("radio",{name:/星海组/}).check();
  await page.getByRole("button",{name:"核实所选资源"}).click();
  await page.getByRole("button",{name:"确认核实"}).click();
  await expect(page.getByText("核实结果未确认。未发起获取。")).toBeVisible();
  expect(await page.evaluate(()=>JSON.parse(localStorage.getItem("automedia:wash-source-check:tv:14")!).operationId)).toBe(ctx.manifestCalls[0].operationId);
  await expect(page.getByRole("button",{name:"查看已核实资源"})).toHaveCount(0);
  expect(ctx.manifestCalls).toHaveLength(1);expect(ctx.writes).toHaveLength(0);
  await expect(page.getByRole("button",{name:"核实所选资源"})).toBeDisabled();
  await page.reload();
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("1080p_sdr_hevc");
  await expect(page.getByText("上次核实结果未确认，暂不重复核实。")).toBeVisible();
  await page.getByRole("button",{name:"刷新换版清单"}).click();
  await page.getByRole("button",{name:"查找资源",exact:true}).click();
  await expect(page.getByRole("group",{name:"待核实资源"}).getByRole("radio").first()).toBeDisabled();
  expect(ctx.manifestCalls).toHaveLength(1);expect(ctx.writes).toHaveLength(0);
});
test("原转存最终未核实是终态，不出现获取重试或人工确认",async({page})=>{
  const ctx=await setup(page);ctx.receipt=batch("partial");
  ctx.receipt.members[1].reason="original_receipt_unconfirmed";
  await page.goto("/library/wash-demo/wash?season=2&view=history");
  await page.getByRole("button",{name:"查看结果"}).click();
  await expect(page.getByText("未能核实原转存，已保留原版")).toBeVisible();
  await expect(page.getByRole("button",{name:/重试/})).toHaveCount(0);
  await expect(page.getByRole("link",{name:/核对第/})).toHaveCount(0);
  expect(ctx.writes).toHaveLength(0);
});

test("核实已关闭：只读候选显示不可核实，不创建操作或冷却记录",async({page},info)=>{
  const ctx=await setup(page);ctx.cold=true;ctx.catalogMode="disabled";
  await page.goto("/library/wash-demo/wash?season=2&washPreview=1");
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await page.getByRole("button",{name:"查找资源",exact:true}).click();
  const group=page.getByRole("group",{name:"待核实资源"});
  await expect(group.getByText("暂未开放核实")).toHaveCount(2);
  for(const radio of await group.getByRole("radio").all())await expect(radio).toBeDisabled();
  await expect(page.getByRole("button",{name:"核实所选资源"})).toHaveCount(0);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.screenshot({path:info.outputPath("dormant-no-check.png")});
  await page.reload();await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await expect(page.getByText(/上次核实结果未确认|核实结果未知/)).toHaveCount(0);
  expect(ctx.manifestCalls).toHaveLength(0);expect(ctx.writes).toHaveLength(0);
  expect(await page.evaluate(()=>localStorage.getItem("automedia:wash-source-check:tv:14"))).toBeNull();
});
test("全部原操作未核实受保护：不展示重新查找、选源和核实入口",async({page},info)=>{
  const ctx=await setup(page);ctx.retention="protected";
  await page.goto("/library/wash-demo/wash?season=2&washPreview=1");
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await expect(page.getByText("原操作结果未核实，暂不能再次换版。")).toBeVisible();
  await expect(page.getByRole("button",{name:/^查找资源$|^自选资源$|^预览升级|^核实所选资源$/})).toHaveCount(0);
  await page.getByText("查看保留原因",{exact:true}).click();
  const retained=page.getByRole("list",{name:"本次不换版原因"});
  await expect(retained.getByText("第1集")).toBeVisible();
  await expect(retained.getByText("原操作结果未核实，已停止核查")).toBeVisible();
  await expect(page.getByText("缺2集，不参与洗版。")).toBeVisible();
  await page.screenshot({path:info.outputPath("protected-no-actions.png")});
  expect(ctx.catalogCalls).toHaveLength(0);expect(ctx.manifestCalls).toHaveLength(0);expect(ctx.writes).toHaveLength(0);
});
test("混合保留原因展示确切成员，仅未被占用的剧集可确认，缺集单列",async({page},info)=>{
  const ctx=await setup(page);ctx.retention="mixed";ctx.catalogMode="mixed";
  // This active batch is for E01 only; E02 remains eligible in the server plan.
  ctx.receipt=batch("queued");ctx.receipt.members=ctx.receipt.members.slice(0,1);
  ctx.receipt.counts={...ctx.receipt.counts,total:1,queued:1};
  await page.goto("/library/wash-demo/wash?season=2&washPreview=1");
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await page.getByText("查看保留原因",{exact:true}).click();
  const retained=page.getByRole("list",{name:"本次不换版原因"});
  await expect(retained.getByText("第1集")).toBeVisible();
  await expect(retained.getByText("原操作结果未核实，已停止核查")).toBeVisible();
  await expect(retained.getByText("暂无已核实的可换资源")).toBeVisible();
  await expect(retained.getByText("原版规格未核实")).toBeVisible();
  await expect(retained.getByText("已符合目标")).toBeVisible();
  await expect(retained.getByText("第2集")).toHaveCount(0);
  await expect(page.getByText("缺2集，不参与洗版。")).toBeVisible();
  await expect(page.getByRole("button",{name:"预览升级1集"})).toBeEnabled();
  await page.getByRole("button",{name:"查找资源",exact:true}).click();
  const group=page.getByRole("group",{name:"待核实资源"});
  await expect(group.getByRole("radio",{name:/星海组/})).toBeDisabled();
  await expect(group.getByRole("radio",{name:/候选资源 2/})).toBeEnabled();
  await expect(group.getByText("当前版本暂不能换版")).toBeVisible();
  await page.getByRole("button",{name:"收起查找"}).click();
  await page.getByRole("button",{name:"预览升级1集"}).click();
  let dialog=page.getByRole("dialog",{name:"确认换版"});
  await expect(dialog.getByRole("button",{name:"确认换用已有文件"})).toBeEnabled();
  await expect(dialog.getByText("第2集",{exact:true})).toBeVisible();
  // Concrete retained detail must be accessible inside the signed preview.
  await dialog.getByText("查看保留原因",{exact:true}).click();
  await expect(dialog.getByRole("list",{name:"本次不换版原因"}).getByText("第1集")).toBeVisible();
  await page.screenshot({path:info.outputPath("mixed-retained.png")});
  await dialog.getByRole("button",{name:"取消"}).click();
  ctx.mismatchRetained=true;
  await page.getByRole("button",{name:"预览升级1集"}).click();
  dialog=page.getByRole("dialog",{name:"换版预览"});
  await expect(dialog.getByRole("alert")).toContainText("换版清单已变化");
  await expect(dialog.getByRole("button",{name:"确认换用已有文件"})).toHaveCount(0);
  expect(ctx.manifestCalls).toHaveLength(0);expect(ctx.writes).toHaveLength(0);
});
test("明确未发起核实的409：不留下未知标记或冷却，不自动重试",async({page})=>{
  const ctx=await setup(page);ctx.cold=true;ctx.manifestNoStart=true;
  await page.goto("/library/wash-demo/wash?season=2&washPreview=1");
  await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await page.getByRole("button",{name:"查找资源",exact:true}).click();
  await page.getByRole("group",{name:"待核实资源"}).getByRole("radio").first().check();
  await page.getByRole("button",{name:"核实所选资源"}).click();
  await page.getByRole("button",{name:"确认核实"}).click();
  await expect(page.getByText("本次核实未发起，请重新查看资源。")).toBeVisible();
  await expect(page.getByRole("button",{name:/刷新换版清单|查看已核实资源/})).toHaveCount(0);
  expect(ctx.manifestCalls).toHaveLength(1);
  expect(await page.evaluate(()=>localStorage.getItem("automedia:wash-source-check:tv:14"))).toBeNull();
  await page.reload();await page.getByRole("combobox",{name:"目标版本"}).selectOption("4k_hdr10_hevc");
  await expect(page.getByText(/上次核实结果未确认|核实结果未确认/)).toHaveCount(0);
  ctx.catalogMode="disabled";
  await page.getByRole("button",{name:"查找资源",exact:true}).click();
  await expect(page.getByRole("group",{name:"待核实资源"}).getByRole("radio").first()).toBeDisabled();
  expect(ctx.manifestCalls).toHaveLength(1);expect(ctx.writes).toHaveLength(0);
});
