import { api, timedApi } from "../../../api";
import { createRequestId } from "../../../requestId";
import type { components } from "../../../generated/api";
import type { ReadRequest, Scope, Work, WorkspaceFacts } from "./workspaceModel";

type Schemas=components["schemas"];
export type FrozenPreview=Schemas["WashPreview"];
export type BatchMember= Schemas["WashBatchMember"];
export type BatchReceipt=Schemas["WashBatchReceipt"];
export type CancelReceipt=Schemas["WashCancelReceipt"];
export type UndoPreview=Schemas["WashUndoPreview"];
type Intent = { operationId:string; action:"submit"; scope:Scope; expiresAt:string } |
  { operationId:string; action:"cancel"; scope:Scope; batchId:string } |
  { operationId:string; action:"undo"; scope:Scope; batchId:string; expiresAt:string };
type Command = { intent: Extract<Intent,{action:"submit"|"undo"}>; previewId:string; intentHash:string } |
  { intent:Extract<Intent,{action:"cancel"}> };
export type { Intent, Command };

export function readPlanHash(facts: WorkspaceFacts): string | null {
  const value = facts.planHash;
  return typeof value === "string" && /^[a-f\d]{64}$/i.test(value) ? value : null;
}
export function matchesScope(work: Work & Scope, batch: BatchReceipt) {
  return batch.kind === work.kind && batch.tmdbId === work.tmdbId && batch.scope === work.scope &&
    batch.season === (work.scope === "season" ? work.season : null);
}
const freezeComparable = (facts: WorkspaceFacts) => JSON.stringify([
  facts.kind, facts.tmdbId, facts.scope, facts.season ?? null, facts.goal ?? null, facts.mode,
  facts.plan.episodeKeys, facts.plan.additionalBytes, facts.plan.retained, facts.plan.groups,
  facts.plan.retainedMembers??null, facts.plan.missingEpisodeKeys??null,
  facts.sources.map(s => [s.id,s.name,s.action,s.evidence,s.episodes,s.additionalBytes]),
  facts.inventory, facts.plan.unavailableReason,
]);
const root = "/api/v1/wash";
function validPlan(facts:WorkspaceFacts){
  const groups=facts.plan.groups,keys=facts.plan.episodeKeys;
  if(!Array.isArray(groups)||!Array.isArray(keys)||keys.length===0||new Set(keys).size!==keys.length||groups.length===0)return false;
  const retained=facts.plan.retainedMembers,missing=facts.plan.missingEpisodeKeys;
  // New projections carry exact installed/absent members. Reject a frozen
  // plan that counts the same member in multiple categories.
  if(retained!==undefined){
    if(!Array.isArray(retained)||retained.length!==facts.plan.retained||
      new Set(retained.map(r=>r.episodeKey)).size!==retained.length||retained.some(r=>keys.includes(r.episodeKey)))return false;
  }
  if(missing!=null&&(!Array.isArray(missing)||new Set(missing).size!==missing.length||
      missing.some(k=>keys.includes(k)||retained?.some(r=>r.episodeKey===k))))return false;
  const grouped=groups.flatMap(g=>g.episodeKeys);
  return grouped.length===keys.length && new Set(grouped).size===keys.length && grouped.every(k=>keys.includes(k)) &&
    groups.every(group=>{
      const source=facts.sources.find(s=>s.id===group.sourceId);
      return !!source&&["reuse","acquire"].includes(source.action)&&["verified","declared"].includes(source.evidence)&&
        Number.isSafeInteger(group.additionalBytes)&&group.additionalBytes>=0&&group.episodeKeys.length>0&&
        group.episodeKeys.every(k=>source.episodes.includes(k));
    });
}
export async function freezePreview(request: ReadRequest, facts: WorkspaceFacts, signal?: AbortSignal): Promise<FrozenPreview> {
  const expectedPlanHash=readPlanHash(facts);
  if (!expectedPlanHash || !request.goal || facts.plan.unavailableReason || !validPlan(facts) ||
      !Number.isSafeInteger(facts.plan.additionalBytes) || facts.plan.additionalBytes < 0)
    throw new Error("换版清单需重新核对");
  const body:Schemas["WashPreviewRequest"]={workspace:request,expectedPlanHash,maxAdditionalBytes:facts.plan.additionalBytes,deadlineHours:24};
  const result = await timedApi<FrozenPreview>(root+"/preview",{
    method:"POST",body:JSON.stringify(body),signal
  });
  if (!result?.workspace || !validPlan(result.workspace) || readPlanHash(result.workspace)!==expectedPlanHash ||
    freezeComparable(facts)!==freezeComparable(result.workspace) || result.maxAdditionalBytes !== facts.plan.additionalBytes ||
    typeof result.canConfirm!=="boolean" || typeof result.previewId !== "string" || !result.previewId ||
    typeof result.intentHash !== "string" || !/^[a-f\d]{64}$/i.test(result.intentHash)) {
    throw new Error("换版清单已变化，请重新预览");
  }
  return result;
}
const memberStates=["queued","running","waiting","review","completed","failed","cancelled"] as const;
export function verifiedBatch(batch:BatchReceipt):BatchReceipt {
  if(!batch || typeof batch.id!=="string" || !batch.id || !Array.isArray(batch.members) ||
    (batch.batchType==="undo"&&(!batch.originBatchId||batch.originBatchId===batch.id)) ||
    !batch.counts || batch.counts.total!==batch.members.length || batch.members.length===0 ||
    new Set(batch.members.map(m=>m.episodeKey)).size!==batch.members.length ||
    batch.members.some(m=>!memberStates.includes(m.state) || (m.state==="completed" && !m.receiptId)) ||
    memberStates.some(state=>batch.counts[state]!==batch.members.filter(m=>m.state===state).length))
    throw new Error("换版回执未核实，请刷新");
  return batch;
}
export function batchIntersects(scope:Scope,batch:BatchReceipt){
  if(scope.scope==="movie")return batch.scope==="movie";
  if(scope.scope==="series")return batch.kind==="tv";
  if(batch.scope==="season")return batch.season===scope.season;
  const prefix="S"+String(scope.season).padStart(2,"0")+"E";
  return batch.scope==="series"&&batch.members.some(m=>m.episodeKey.startsWith(prefix));
}
export function readBatches(work: Work, signal?: AbortSignal) {
  const params = new URLSearchParams({kind:work.kind,tmdbId:String(work.tmdbId),limit:"100"});
  return api<Schemas["WashBatchPage"]>(root+"/batches?"+params,{signal}).then(result=>{
    if(!Array.isArray(result.items)) throw new Error("洗版记录暂不可用");
    // Read the full work batch without narrowing it to unrelated season coordinates.
    if(result.items.some(batch=>batch.kind!==work.kind || batch.tmdbId!==work.tmdbId))
      throw new Error("洗版记录已变化，请刷新");
    return result.items.map(verifiedBatch);
  });
}
export function readBatch(id:string, signal?:AbortSignal) {
  return timedApi<BatchReceipt>(root+"/batches/"+encodeURIComponent(id),{signal}).then(verifiedBatch);
}
export function readOperation(id:string, signal?:AbortSignal) {
  return timedApi<BatchReceipt>(root+"/batches/operations/"+encodeURIComponent(id),{signal}).then(verifiedBatch);
}
export function verifiedCancelReceipt(intent:Extract<Intent,{action:"cancel"}>, result:CancelReceipt):CancelReceipt {
  if(!result||result.batchId!==intent.batchId||result.operationId!==intent.operationId||
      result.batch?.id!==intent.batchId||!Number.isFinite(Date.parse(result.recordedAt))||
      [result.stopped,result.activeRemaining,result.queuedRemaining].some(n=>!Number.isSafeInteger(n)||n<0)||
      result.outcome!==(result.stopped>0?"stopped":"nothing_to_stop")||
      result.stopped>result.batch.counts?.total||result.activeRemaining>result.batch.counts?.total||
      result.queuedRemaining>result.batch.counts?.total) throw new Error("停止回执未核实");
  verifiedBatch(result.batch);
  return result;
}
export function readCancelOperation(intent:Extract<Intent,{action:"cancel"}>,signal?:AbortSignal){
  return timedApi<CancelReceipt>(root+"/batches/"+encodeURIComponent(intent.batchId)+"/cancel-operations/"+encodeURIComponent(intent.operationId),{signal})
    .then(result=>verifiedCancelReceipt(intent,result));
}
export function executeSubmit(command:Extract<Command,{previewId:string}>){
  const body:Schemas["WashConsent"]={previewId:command.previewId,intentHash:command.intentHash,operationId:command.intent.operationId,confirm:true};
  const path=command.intent.action==="undo"?root+"/batches/"+encodeURIComponent(command.intent.batchId)+"/undo":root+"/batches";
  return timedApi<BatchReceipt>(path,{method:"POST",body:JSON.stringify(body)},12000).then(verifiedBatch);
}
export function executeCancel(intent:Extract<Intent,{action:"cancel"}>){
  const body:Schemas["WashCancel"]={operationId:intent.operationId,confirm:true};
  return timedApi<BatchReceipt>(root+"/batches/"+encodeURIComponent(intent.batchId)+"/cancel",{method:"POST",body:JSON.stringify(body)},12000).then(verifiedBatch);
}
export function scopedIntent(scope: Scope, command:"submit", expiresAt:string):Extract<Intent,{action:"submit"}>;
export function scopedIntent(scope: Scope, command:"cancel", batchId: string):Extract<Intent,{action:"cancel"}>;
export function scopedIntent(scope: Scope, command:"undo", expiresAt:string, batchId:string):Extract<Intent,{action:"undo"}>;
export function scopedIntent(scope: Scope, command:Intent["action"], value:string, batchId?:string):Intent {
  // Fail closed if the browser cannot generate a secure operation key.
  const operationId=createRequestId();
  const exact:Scope=scope.scope==="season"?{scope:"season",season:scope.season}:scope.scope==="series"?{scope:"series"}:{scope:"movie"};
  if(command==="submit") return {operationId,action:command,scope:exact,expiresAt:value};
  if(command==="undo") return {operationId,action:command,scope:exact,expiresAt:value,batchId:batchId!};
  return {operationId,action:command,scope:exact,batchId:value};
}
export function intentKey(work: Work) { return "automedia:wash-pending:"+work.kind+":"+work.tmdbId; }
export function loadIntent(work:Work):Intent|null {
  const raw=localStorage.getItem(intentKey(work));
  if(raw===null) return null;
  const value=JSON.parse(raw);
  const scope:Scope=value?.scope;
  if(!value || typeof value.operationId!=="string" || !/^[a-zA-Z\d_-]{8,100}$/.test(value.operationId) ||
      !scope || !["movie","series","season"].includes(scope.scope) ||
      (scope.scope==="movie") !== (work.kind==="movie") ||
      (scope.scope==="season" && (!Number.isSafeInteger(scope.season) || scope.season<0 || scope.season>9999)) ||
      !((value.action==="submit" && typeof value.expiresAt==="string" && Number.isFinite(Date.parse(value.expiresAt))) ||
        (value.action==="undo"&&typeof value.expiresAt==="string"&&Number.isFinite(Date.parse(value.expiresAt))&&typeof value.batchId==="string"&&value.batchId.length>0) ||
        (value.action==="cancel" && typeof value.batchId==="string" && value.batchId.length>0))) {
    throw new Error("本次提交记录无法读取");
  }
  return value;
}
export function persistIntent(work:Work,intent:Intent){
  // Store only the operation key for exact read-back on reload. Never persist
  // the signed preview token/hash, resource IDs, authorization or secrets.
  if(loadIntent(work)!==null) throw new Error("已有待核对的提交");
  localStorage.setItem(intentKey(work), JSON.stringify(intent));
  if(loadIntent(work)?.operationId !== intent.operationId) throw new Error("无法保存本次提交记录");
}
export function clearIntent(work:Work,intent:Intent){
  if(loadIntent(work)?.operationId===intent.operationId) localStorage.removeItem(intentKey(work));
}
export function batchMatchesIntent(work:Work,intent:Intent,batch:BatchReceipt) {
  return !!batch?.id && matchesScope({...work,...intent.scope},batch) &&
    (intent.action==="undo"?batch.batchType==="undo"&&batch.originBatchId===intent.batchId:
      intent.action==="cancel"?batch.id===intent.batchId:batch.batchType!=="undo");
}
export function isActive(batch:BatchReceipt) {
  return batch.state==="queued" || batch.state==="running" || batch.state==="waiting" || batch.counts.review>0;
}

export async function readUndoPreview(batch:BatchReceipt,signal?:AbortSignal):Promise<UndoPreview>{
  if(batch.batchType==="undo")throw new Error("撤销记录不可再次撤销");
  const result=await timedApi<UndoPreview>(root+"/batches/"+encodeURIComponent(batch.id)+"/undo-preview",{method:"POST",signal});
  const members=result?.members;
  if(!result||!Array.isArray(members)||!Number.isSafeInteger(result.total)||result.total!==members.length||
    !Number.isSafeInteger(result.eligible)||result.eligible!==members.filter(m=>m.eligible===true).length||
    new Set(members.map(m=>m.episodeKey)).size!==members.length||
    members.some(row=>!batch.members.some(m=>m.episodeKey===row.episodeKey&&m.receiptId===row.receiptId&&!!m.receiptId&&m.state==="completed"))||
    typeof result.canConfirm!=="boolean"||typeof result.previewId!=="string"||!result.previewId||
    typeof result.intentHash!=="string"||!/^[a-f0-9]{64}$/.test(result.intentHash)){
    throw new Error("撤销清单已变化，请重新预览");
  }
  return result;
}
