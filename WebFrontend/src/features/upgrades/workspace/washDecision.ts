import { timedApi } from "../../../api";
import type { components } from "../../../generated/api";
import { verifiedBatch } from "./washExecution";

type Schemas=components["schemas"];
export type WashDecision=Schemas["WashDecision"];
export type DecisionReceipt=Schemas["WashDecisionReceipt"];
export type DecisionChoice="accept"|"keep";
export type DecisionIntent={
  batchId:string;memberId:string;operationId:string;decisionHash:string;choice:DecisionChoice;
};
export const validWashKey=(value:unknown):value is string=>typeof value==="string"&&/^[A-Za-z0-9_-]{1,100}$/.test(value);
const path=(batchId:string,memberId:string)=>"/api/v1/wash/batches/"+encodeURIComponent(batchId)+"/decisions/"+encodeURIComponent(memberId);
const validHash=(value:unknown)=>typeof value==="string"&&/^[a-f0-9]{64}$/.test(value);
export async function readWashDecision(batchId:string,memberId:string,signal?:AbortSignal){
  if(!validWashKey(batchId)||!validWashKey(memberId))throw new Error("未找到对应待办");
  const result=await timedApi<WashDecision>(path(batchId,memberId),{signal});
  if(!result||result.batchId!==batchId||result.memberId!==memberId||result.id!=="wash:"+memberId||
    !(result.kind==="movie"||result.kind==="tv")||!Number.isSafeInteger(result.tmdbId)||result.tmdbId<=0||
    typeof result.originalLabel!=="string"||typeof result.actualLabel!=="string"||
    !(result.requestedGoal==="4k_hdr10_hevc"||result.requestedGoal==="1080p_sdr_hevc")||
    !(result.kind==="movie"?result.episodeKey==="movie":/^S\d+E\d+$/.test(result.episodeKey))||
    !["review","accepted","kept","unavailable"].includes(result.state))throw new Error("待办已变化，请重新核对");
  return result;
}
export function verifiedDecisionReceipt(intent:DecisionIntent,receipt:DecisionReceipt){
  if(!receipt||receipt.operationId!==intent.operationId||receipt.batchId!==intent.batchId||receipt.memberId!==intent.memberId||
    receipt.choice!==intent.choice||receipt.batch?.id!==intent.batchId||!Number.isFinite(Date.parse(receipt.recordedAt)))throw new Error("确认回执未核实");
  verifiedBatch(receipt.batch);
  return receipt;
}
export async function submitWashDecision(intent:DecisionIntent){
  const body:Schemas["WashDecisionCommand"]={operationId:intent.operationId,decisionHash:intent.decisionHash,choice:intent.choice,confirm:true};
  return verifiedDecisionReceipt(intent,await timedApi<DecisionReceipt>(path(intent.batchId,intent.memberId),{method:"POST",body:JSON.stringify(body)},12000));
}
export async function readDecisionOperation(intent:DecisionIntent){
  return verifiedDecisionReceipt(intent,await timedApi<DecisionReceipt>(path(intent.batchId,intent.memberId)+"/operations/"+encodeURIComponent(intent.operationId)));
}
export function decisionIntentKey(memberId:string){return "automedia:wash-decision:"+memberId;}
export function loadDecisionIntent(memberId:string):DecisionIntent|null{
  const raw=localStorage.getItem(decisionIntentKey(memberId));
  if(raw===null)return null;
  const saved=JSON.parse(raw);
  if(!saved||saved.memberId!==memberId||!validWashKey(saved.batchId)||!validWashKey(saved.operationId)||saved.operationId.length<8||
    !validHash(saved.decisionHash)||!["accept","keep"].includes(saved.choice))throw new Error("本次确认记录无法读取");
  return saved;
}
export function persistDecisionIntent(intent:DecisionIntent){
  if(loadDecisionIntent(intent.memberId))throw new Error("已有待核对的确认");
  // Only the exact version hash, choice and original operation key; never
  // underlying provider data or signed file tokens. Replay is user initiated.
  localStorage.setItem(decisionIntentKey(intent.memberId),JSON.stringify(intent));
  if(loadDecisionIntent(intent.memberId)?.operationId!==intent.operationId)throw new Error("无法保留本次确认记录");
}
export function clearDecisionIntent(intent:DecisionIntent){
  if(loadDecisionIntent(intent.memberId)?.operationId===intent.operationId)localStorage.removeItem(decisionIntentKey(intent.memberId));
}
export function canDecide(decision:WashDecision,choice:DecisionChoice){
  return decision.state==="review"&&validHash(decision.decisionHash)&&!!decision.originalLabel&&!!decision.actualLabel&&
    decision.originalLabel!=="未核实"&&decision.actualLabel!=="未核实"&&decision.originalLabel!==decision.actualLabel&&
    (choice==="accept"?decision.canAccept===true:decision.canKeep===true)&&
    Number.isFinite(Date.parse(decision.expiresAt))&&Date.parse(decision.expiresAt)>Date.now();
}
