import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { WashBatchHistory,WashRestoreReview,restoreEligibleCount } from "../features/upgrades/workspace/WashBatchHistory";
import type { Admission } from "../features/upgrades/workspace/useWashAdmission";
import { readCatalogSources,checkOneSource } from "../features/upgrades/workspace/WashDiscovery";
import { canDecide,verifiedDecisionReceipt,loadDecisionIntent,persistDecisionIntent,clearDecisionIntent,decisionIntentKey,type WashDecision,type DecisionReceipt } from "../features/upgrades/workspace/washDecision";
import { decisionOrigin } from "../features/jobs/decisionInbox";
import { verifiedBatch,verifiedCancelReceipt,readUndoPreview,scopedIntent,loadIntent,persistIntent,clearIntent,intentKey,type BatchReceipt,type CancelReceipt,type UndoPreview } from "../features/upgrades/workspace/washExecution";
import { allRetainedIneligible, bytesLabel, emptyWashPlanLabel, originalSpecsUnavailable, episodeLabel, readWorkspace, scopeFromLocation, washWorkspaceHref, type ReadRequest } from "../features/upgrades/workspace/workspaceModel";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
it("保留当前季，整剧须显式选择，不把非法参数放大为整剧", () => {
  expect(scopeFromLocation("tv", null, 2)).toEqual({ scope:"season", season:2 });
  expect(scopeFromLocation("tv", "0")).toEqual({ scope:"season", season:0 });
  expect(scopeFromLocation("tv", "all")).toEqual({ scope:"series" });
  for (const s of [null, "", "-1", "01", "999999", "1;2", "1,2", "all/1"]) expect(scopeFromLocation("tv", s)).toBeNull();
  expect(scopeFromLocation("movie", "all")).toEqual({ scope:"movie" });
});
it("返回仅携带已知媒体库筛选，不混入任务或执行命令", () => {
  const url = washWorkspaceHref("tv/34", 2, new URLSearchParams("query=收藏&action=delete&season=99&washPreview=1"));
  expect(new URL(url, "https://local.invalid").pathname).toBe("/library/tv%2F34/wash");
  expect(Array.from(new URL(url, "https://local.invalid").searchParams)).toEqual([["query","收藏"],["washPreview","1"],["season","2"]]);
});
it("稳定作品页返回只保留已知执行路径，不混入真实操作参数", () => {
  expect(washWorkspaceHref("demo", 0, new URLSearchParams("action=acquire"), true)).toBe("/library/demo/wash?flow=manual&season=0");
  expect(decisionOrigin("/library/demo/wash?flow=manual&season=0&action=acquire")).toBe("/library/demo/wash?season=0&flow=manual");
});
it("整剧清单必须标明季；0和未知空间不同", () => {
  expect(episodeLabel("S02E01","series")).toBe("第2季 · 第1集");
  expect(episodeLabel("S02E01","season")).toBe("第1集");
  expect(episodeLabel("movie","movie")).toBe("本片");
  expect(bytesLabel(21_600_000_000)).toBe("约 21.6 GB");
  expect(bytesLabel(0)).toBe("0 GB");
  expect(bytesLabel(-1)).toBe("未知");
});
it("异步错配的目标或范围不能展示", async () => {
  const r: ReadRequest={kind:"tv",tmdbId:4,scope:"season",season:1,mode:"recommended"};
  vi.stubGlobal("fetch",vi.fn().mockResolvedValue(Response.json({...r, season:2, goal:null})));
  await expect(readWorkspace(r)).rejects.toThrow("换版范围已变化");
});
const admission:Admission={intent:null,storageBroken:false,busy:false,message:"",receipt:null,submit:vi.fn(),cancel:vi.fn(),undo:vi.fn(),lookup:vi.fn(),
  canRetry:false,retry:vi.fn(),blocked:false};
const batch:BatchReceipt={id:"run-1",kind:"tv",tmdbId:4,scope:"season",season:1,goal:"4k_hdr10_hevc",mode:"recommended",
  state:"waiting",counts:{total:3,queued:0,running:0,waiting:0,review:1,completed:1,failed:1,cancelled:0},members:[
    {episodeKey:"S01E01",state:"review",reason:"media_spec_mismatch",decisionId:"precise",canRestore:false,receiptId:null},
    {episodeKey:"S01E02",state:"failed",reason:"identity_mismatch",decisionId:null,canRestore:false,receiptId:null},
    {episodeKey:"S01E03",state:"completed",reason:null,decisionId:null,canRestore:false,receiptId:"delivery"}],
  createdAt:"2026-12-24T10:00:00+00:00",deadlineAt:"2026-12-25T10:00:00+00:00",additionalBytes:0,maxAdditionalBytes:0,protectionUntil:null,canCancel:false};
const base={receipt:null,loading:false,error:null,admission,onRefresh:vi.fn()};
it("无历史来源不同于已读取零条历史；只有真实决策进入任务中心", () => {
  const view=render(<MemoryRouter initialEntries={["/library/tv-4/wash?season=1"]}><WashBatchHistory history enabled={false} {...base}/></MemoryRouter>);
  expect(screen.getByRole("link",{name:"查看旧版洗版记录"})).toBeInTheDocument();
  expect(screen.queryByText("暂无洗版记录")).toBeNull();
  view.rerender(<MemoryRouter><WashBatchHistory history enabled batches={[]} {...base}/></MemoryRouter>);
  expect(screen.getByText("暂无洗版记录")).toBeInTheDocument();
  view.rerender(<MemoryRouter><WashBatchHistory history={false} enabled batches={[batch]} {...base}/></MemoryRouter>);
  const href=screen.getByRole("link",{name:"核对第1集"}).getAttribute("href")!;
  expect(href.startsWith("/jobs/decisions/precise?")).toBe(true);
  expect(new URL(href,"https://local.invalid").searchParams.get("returnTo")).toContain("ep=S01E01");
  expect(screen.queryByRole("link",{name:"核对第2集"})).toBeNull();
  expect(screen.queryByRole("button",{name:/撤销/})).toBeNull();
});
it("仅已授权且有独立交付回执的结果可以显示完成",()=>{
  expect(verifiedBatch(batch)).toBe(batch);
  expect(()=>verifiedBatch({...batch,members:batch.members.map(m=>({...m,receiptId:null}))})).toThrow("回执未核实");
  expect(()=>verifiedBatch({...batch,counts:{...batch.counts,completed:2}})).toThrow("回执未核实");
});
it("撤销只依据服务器资格及独立回执，不从保护期限推断",()=>{
  const candidate={...batch,protectionUntil:"2026-12-31T10:00:00Z",members:batch.members.map(m=>({...m,canRestore:m.state==="completed"}))};
  const view=render(<MemoryRouter><WashBatchHistory history enabled batches={[batch]} {...base}/></MemoryRouter>);
  expect(screen.queryByRole("button",{name:/撤销/})).toBeNull();
  view.rerender(<MemoryRouter><WashBatchHistory history enabled batches={[candidate]} {...base}/></MemoryRouter>);
  expect(restoreEligibleCount(candidate)).toBe(1);
  expect(screen.getByRole("button",{name:"撤销1集"})).toBeEnabled();
  expect(screen.getByText(/旧版保护至/)).toBeInTheDocument();
  view.rerender(<MemoryRouter><WashBatchHistory history enabled batches={[{...candidate,batchType:"undo",originBatchId:"old"}]} {...base}/></MemoryRouter>);
  expect(screen.queryByRole("button",{name:/^撤销/})).toBeNull();
});
it("回跳只保留洗版定位，不接收任意路径或命令",()=>{
  expect(decisionOrigin("/library/tv-4/wash?season=all&run=b&ep=S01E02&washPreview=1&action=delete"))
    .toBe("/library/tv-4/wash?season=all&washPreview=1&run=b&ep=S01E02");
  expect(decisionOrigin("/library/tv-4/wash/other")).toBeNull();
});
it("刷新仅保留操作键和范围，不保留签名预览、目标、来源",()=>{
  const work={kind:"tv" as const,tmdbId:4};
  localStorage.removeItem(intentKey(work));
  const scope={scope:"season" as const,season:2,sourceIds:["private"],goal:"secret"};
  const intent=scopedIntent(scope,"submit",new Date(Date.now()+60000).toISOString());
  persistIntent(work,intent);
  expect(loadIntent(work)).toEqual(intent);
  expect(localStorage.getItem(intentKey(work))).not.toContain("private");
  expect(localStorage.getItem(intentKey(work))).not.toContain("secret");
  expect(()=>persistIntent(work,intent)).toThrow("已有待核对的提交");
  clearIntent(work,intent); expect(loadIntent(work)).toBeNull();
});

const undoPreview:UndoPreview={previewId:"synthetic-token",intentHash:"c".repeat(64),expiresAt:new Date(Date.now()+600000).toISOString(),
  deadlineAt:new Date(Date.now()+3600000).toISOString(),canConfirm:true,eligible:1,total:2,
  members:[{episodeKey:"S01E03",receiptId:"delivery",eligible:true,reason:null},{episodeKey:"S01E04",receiptId:"delivery-4",eligible:false,reason:"already_replaced"}]};
it("撤销预览只列仍可恢复的精确集，未获服务端授权绝无确认按钮",()=>{
  const onConfirm=vi.fn();
  const view=render(<MemoryRouter><WashRestoreReview title="测试剧" batch={batch} preview={{...undoPreview,canConfirm:false}} onClose={vi.fn()} onConfirm={onConfirm}/></MemoryRouter>);
  expect(screen.getByText("恢复 第3集")).toBeInTheDocument();
  expect(screen.getByText("已再次换版")).toBeInTheDocument();
  expect(screen.getByText("可撤销1/2集")).toBeInTheDocument();
  expect(screen.queryByRole("button",{name:"确认撤销1集"})).toBeNull();
  view.rerender(<MemoryRouter><WashRestoreReview title="测试剧" batch={batch} preview={undoPreview} onClose={vi.fn()} onConfirm={onConfirm}/></MemoryRouter>);
  expect(screen.getByRole("button",{name:"确认撤销1集"})).toBeEnabled();
});
it("撤销冻结清单不能包含其他批次回执或扩大范围",async()=>{
  const complete={...batch,counts:{...batch.counts,total:4,completed:2},members:[...batch.members,
    {episodeKey:"S01E04",receiptId:"delivery-4",canRestore:false,state:"completed" as const,reason:null,decisionId:null}]};
  const f=vi.fn().mockResolvedValueOnce(Response.json(undoPreview)).mockResolvedValueOnce(Response.json({...undoPreview,members:[{...undoPreview.members[0],receiptId:"wrong"},undoPreview.members[1]]}));
  vi.stubGlobal("fetch",f);
  await expect(readUndoPreview(complete)).resolves.toEqual(undoPreview);
  await expect(readUndoPreview(complete)).rejects.toThrow("撤销清单已变化");
});
const decision:WashDecision={id:"wash:m1",memberId:"m1",batchId:"run-1",kind:"tv",tmdbId:4,title:"测试剧",episodeKey:"S01E01",requestedGoal:"4k_hdr10_hevc",
  originalLabel:"1080p · SDR · H.265",actualLabel:"2160p · SDR · H.265",state:"review",decisionHash:"d".repeat(64),expiresAt:new Date(Date.now()+600000).toISOString(),
  canAccept:true,canKeep:true,receiptId:null};
it("仅真实已证实的差异和有效服务端资格展示决定按钮",()=>{
  expect(canDecide(decision,"accept")).toBe(true);
  expect(canDecide({...decision,actualLabel:"未核实"},"accept")).toBe(false);
  expect(canDecide({...decision,canKeep:false},"keep")).toBe(false);
  expect(canDecide({...decision,expiresAt:"2000-01-01T00:00:00Z"},"accept")).toBe(false);
});
it("决定刷新只保留原版本和原操作键，别的操作回执不能结清",()=>{
  localStorage.removeItem(decisionIntentKey("m1"));
  const intent={memberId:"m1",batchId:"run-1",operationId:"operation-123",choice:"accept" as const,decisionHash:decision.decisionHash};
  persistDecisionIntent(intent);expect(loadDecisionIntent("m1")).toEqual(intent);
  const receipt:DecisionReceipt={memberId:intent.memberId,batchId:intent.batchId,operationId:intent.operationId,choice:"accept",recordedAt:"2026-12-24T10:00:00Z",batch};
  expect(verifiedDecisionReceipt(intent,receipt)).toBe(receipt);
  expect(()=>verifiedDecisionReceipt(intent,{...receipt,choice:"keep"})).toThrow("确认回执未核实");
  clearDecisionIntent(intent);expect(loadDecisionIntent("m1")).toBeNull();
});
it("旧版规格完全未核实不是无候选，不提示批量核实",()=>{
  const facts={kind:"movie",inventory:{present:1,unverified:1},plan:{unavailableReason:"no_eligible_source"}} as Parameters<typeof emptyWashPlanLabel>[0];
  expect(originalSpecsUnavailable(facts)).toBe(true);
  expect(emptyWashPlanLabel(facts)).toBe("原版规格未核实，暂不能比较。");
  expect(emptyWashPlanLabel({...facts,inventory:{...facts.inventory,unverified:0}})).toContain("暂无可换资源");
});
it("停止回执必须匹配本次 operationId 与批次，不能将终态当作停止成功",()=>{
  const intent=scopedIntent({scope:"season",season:1},"cancel","run-1");
  const proof:CancelReceipt={operationId:intent.operationId,batchId:"run-1",batch,stopped:0,activeRemaining:1,queuedRemaining:0,
    outcome:"nothing_to_stop",recordedAt:"2026-12-24T10:00:00Z"};
  expect(verifiedCancelReceipt(intent,proof)).toBe(proof);
  expect(()=>verifiedCancelReceipt(intent,{...proof,operationId:"different-op"})).toThrow("停止回执未核实");
  expect(()=>verifiedCancelReceipt(intent,{...proof,outcome:"stopped"})).toThrow("停止回执未核实");
  expect(()=>verifiedCancelReceipt(intent,batch as unknown as CancelReceipt)).toThrow("停止回执未核实");
});
it("目录候选是未核实句柄，显式核实时前端不接受扩大的文件范围",async()=>{
  const request:ReadRequest={kind:"tv",tmdbId:4,scope:"season",season:2,goal:"4k_hdr10_hevc",mode:"custom",sourceIds:["old-picked"]};
  const source={id:"a".repeat(64),name:"候选资源",possibleEpisodes:1,canCheck:true,disabledReason:null};
  const fetchMock=vi.fn().mockResolvedValueOnce(Response.json({items:[source],limited:false}))
    .mockResolvedValueOnce(Response.json({state:"ready",verifiedEpisodes:2,expiresAt:new Date(Date.now()+600000).toISOString()}));
  vi.stubGlobal("fetch",fetchMock);
  await expect(readCatalogSources(request)).resolves.toEqual({items:[source],limited:false});
  expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toMatchObject({mode:"recommended",sourceIds:[]});
  await expect(checkOneSource(request,source,"operation-123")).rejects.toThrow("核实结果无效");
  expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toMatchObject({sourceId:source.id,operationId:"operation-123",confirm:true});
});

it("核实资格必须服务端明确开放；不允许绕过禁用候选发请求",async()=>{
  const request:ReadRequest={kind:"tv",tmdbId:4,scope:"season",season:2,goal:"4k_hdr10_hevc",mode:"recommended"};
  const disabled={id:"d".repeat(64),name:"关闭时的候选",possibleEpisodes:1,canCheck:false,disabledReason:"execution_disabled" as const};
  const fetchMock=vi.fn().mockResolvedValueOnce(Response.json({items:[disabled],limited:false}))
    .mockResolvedValueOnce(Response.json({items:[{id:disabled.id,name:disabled.name,possibleEpisodes:1}],limited:false}));
  vi.stubGlobal("fetch",fetchMock);
  await expect(readCatalogSources(request)).resolves.toEqual({items:[disabled],limited:false});
  await expect(checkOneSource(request,disabled,"operation-never-send")).rejects.toThrow("当前暂不能核实资源");
  expect(fetchMock).toHaveBeenCalledTimes(1);
  await expect(readCatalogSources(request)).rejects.toThrow("资源清单未核实");
  expect(fetchMock).toHaveBeenCalledTimes(2);
});
it("终态原操作被保留的精确资产不是无资源或可重新核实",()=>{
  const facts:Parameters<typeof emptyWashPlanLabel>[0]={kind:"movie",tmdbId:4,scope:"movie",season:null,seasons:[],goal:"4k_hdr10_hevc",mode:"recommended",sources:[],
    inventory:{present:1,unverified:0,missing:0,quality:[]},plan:{episodeKeys:[],retained:1,retainedMembers:[
    {episodeKey:"movie",reason:"original_request_unconfirmed"}],groups:[],additionalBytes:0,missingEpisodeKeys:[],unavailableReason:"no_eligible_source"}};
  expect(allRetainedIneligible(facts)).toBe(true);
  expect(emptyWashPlanLabel(facts)).toBe("原操作结果未核实，暂不能再次换版。");
  expect(allRetainedIneligible({...facts,inventory:{...facts.inventory,present:2}})).toBe(false);
});
