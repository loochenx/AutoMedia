import { Button } from "@/components/ui/button";
import { useEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { Dialog, ErrorState, Loading } from "../../../shared/ui";
import { decisionHref } from "../../jobs/decisionInbox";
import { futureDeadline, labelScope } from "./WashConfirmation";
import { isActive,readUndoPreview,type UndoPreview, type BatchMember, type BatchReceipt } from "./washExecution";
import { episodeLabel, washTargets } from "./workspaceModel";
import type { Admission } from "./useWashAdmission";

const memberLabels: Record<BatchMember["state"],string> = {
  queued:"等待处理",running:"处理中",waiting:"等待核实",review:"待确认",
  completed:"已换版",failed:"保留原版",cancelled:"未执行",
};
const stateLabels:Record<BatchReceipt["state"],string> = {
  queued:"等待处理",running:"处理中",waiting:"等待核实",completed:"已完成",partial:"部分完成",cancelled:"已停止",failed:"未换版",
};
// W2 returns stable reasons from the server. Unmapped technical codes never
// become a user action or a fabricated diagnosis.
const reasons:Record<string,string> = {
  identity_mismatch:"剧集不匹配",episode_identity_mismatch:"剧集不匹配",
  media_spec_mismatch:"规格不符",media_spec_unverified:"规格未验证",
  evidence_changed:"版本已变化",current_version_changed:"版本已变化",
  source_changed:"资源已变化",
  acquisition_unknown:"获取结果未确认",deadline_expired:"已到截止时间",
  cancelled:"已停止",
  protection_expired:"旧版保护失效",already_replaced:"已再次换版",
  restore_ineligible:"暂不可撤销",not_implemented:"暂不可撤销",
  original_receipt_unconfirmed:"未能核实原转存，已保留原版",
  checking_original_acquisition:"正在核实原转存",
  acquired_specs_unverified:"已获取，规格未验证",
  acquired_specs_mismatch:"规格不符，原版未换",
  acquired_identity_unconfirmed:"未能核实剧集，保留原版",
  acquired_not_an_upgrade:"未达到目标，保留原版",
  acquisition_scope_changed:"资源范围已变化，原版不变",
  acquired_verified:"规格已验证，待换版",authorization_expired:"已到截止时间",
  provider_wait:"账号需等待",inventory_wait:"等待库存核对",execution_wait:"等待继续处理",
  original_request_unknown:"原操作待核实",original_request_unconfirmed:"未能核实原操作，已停止核查",
  not_completed:"本次未换版",undo_batch:"撤销记录",protected_file_unavailable:"旧版文件不可用",
  execution_disabled:"暂不能执行恢复",kept_original:"已保留原版",accepted_actual:"已确认换用",accepted_actual_specs:"已确认换用，待换版",
  account_blocked:"账号需等待",active_batch:"本集任务未结束",decision_evidence_wait:"规格证据待核实",
};
const reasonText=(reason:string|null)=>reason?reasons[reason]||null:null;
function memberText(member:BatchMember,undo=false){
  const concrete=reasonText(member.reason);
  if(concrete)return concrete;
  return undo&&member.state==="completed"?"已恢复旧版":undo&&member.state==="failed"?"未恢复":member.state==="review"&&!member.decisionId?"待核实":memberLabels[member.state]||"待核实";
}

const unknownOutcome=(batch:BatchReceipt)=>batch.members.filter(m=>m.state==="failed"&&m.reason==="original_request_unconfirmed").length;
function batchHeadline(batch:BatchReceipt){
  const unit=batch.kind==="tv"?"集":"部";
  const {counts}=batch;
  const undo=batch.batchType==="undo";
  const output=[(undo?"已撤销":"已换")+counts.completed+"/"+counts.total+unit];
  const decisions=batch.members.filter(m=>m.state==="review"&&m.decisionId).length;
  if(decisions) output.push(decisions+unit+"待确认");
  if(counts.review>decisions)output.push((counts.review-decisions)+unit+"待核实");
  if(counts.running+counts.waiting+counts.queued>0) output.push((counts.running+counts.waiting+counts.queued)+unit+"处理中");
  const uncertain=unknownOutcome(batch);
  if(uncertain)output.push(uncertain+unit+(undo?"恢复结果未核实":"结果未核实"));
  if(counts.failed+counts.cancelled>uncertain) output.push((counts.failed+counts.cancelled-uncertain)+unit+(undo?"未恢复":"保留原版"));
  return output.join(" · ");
}
export function restoreEligibleCount(batch:BatchReceipt){
  return batch.batchType==="undo"?0:batch.members.filter(m=>m.state==="completed"&&!!m.receiptId&&m.canRestore===true).length;
}
function timeLabel(raw:string){
  const d=new Date(raw);
  return Number.isNaN(d.valueOf())?"":d.toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false});
}
export function WashBatchHistory({title="作品",batches,history,receipt,loading,error,enabled,admission,onRefresh,focusBatch,focusEpisode}:{
  title?:string;batches?:readonly BatchReceipt[];history:boolean;receipt:BatchReceipt|null;loading:boolean;error:unknown;enabled:boolean;
  admission:Admission;onRefresh:()=>void;focusBatch?:string|null;focusEpisode?:string|null;
}){
  const location=useLocation();
  const [cancel,setCancel]=useState<BatchReceipt|null>(null);
  const [undo,setUndo]=useState<BatchReceipt|null>(null);
  const [undoPlan,setUndoPlan]=useState<UndoPreview|null>(null);
  const [undoError,setUndoError]=useState<unknown>();
  const [undoBusy,setUndoBusy]=useState(false);
  const undoAbort=useRef<AbortController|null>(null);
  useEffect(()=>()=>undoAbort.current?.abort(),[]);
  const closeUndo=()=>{undoAbort.current?.abort();setUndo(null);setUndoPlan(null);setUndoError(undefined);setUndoBusy(false);};
  const previewUndo=async(batch:BatchReceipt)=>{
    if(admission.blocked)return;
    undoAbort.current?.abort();const controller=new AbortController();undoAbort.current=controller;
    setUndo(batch);setUndoPlan(null);setUndoError(undefined);setUndoBusy(true);
    try{const result=await readUndoPreview(batch,controller.signal);if(!controller.signal.aborted)setUndoPlan(result);}
    catch(err){if(!controller.signal.aborted)setUndoError(err);}
    finally{if(!controller.signal.aborted)setUndoBusy(false);}
  };
  const [expanded,setExpanded]=useState<readonly string[]>([]);
  const rows=useRef(new Map<string,HTMLElement>());
  const focused=useRef("");
  const data=[...(batches||[])];
  if(receipt && !data.some(b=>b.id===receipt.id)) data.unshift(receipt);
  const visible=history?data:data.filter(b=>isActive(b)||b.id===receipt?.id||b.id===focusBatch);
  useEffect(()=>{
    const key=location.key+"|"+focusBatch+"|"+focusEpisode;
    if(!focusBatch||focused.current===key)return;
    const node=rows.current.get(focusBatch);
    if(!node)return;
    if(focusEpisode&&!expanded.includes(focusBatch)){
      // Wait for the detail row to actually mount; do not consume the return
      // focus marker while React is still expanding the batch.
      setExpanded(prev=>prev.includes(focusBatch)?prev:[...prev,focusBatch]);
      return;
    }
    const frame=requestAnimationFrame(()=>{
      if(!node.isConnected)return;
      const target=focusEpisode?Array.from(node.querySelectorAll<HTMLElement>("[data-wash-episode]")).find(e=>e.dataset.washEpisode===focusEpisode)||node:node;
      target.focus({preventScroll:true});target.scrollIntoView({block:"center"});
      focused.current=key;
    });
    return()=>cancelAnimationFrame(frame);
  },[focusBatch,focusEpisode,visible.length,expanded,location.key]);
  const decisionUrl=(batch:BatchReceipt,member:BatchMember)=>{
    const p=new URLSearchParams(location.search);
    p.set("washPreview","1");p.set("view",history?"history":"work");p.set("run",batch.id);p.set("ep",member.episodeKey);
    return decisionHref(member.decisionId!,undefined,undefined,location.pathname+"?"+p,batch.id);
  };
  const latestCancel=cancel&&data.find(b=>b.id===cancel.id);
  if(!enabled)return history?(loading?<Loading>正在加载洗版记录…</Loading>:error?<ErrorState error={error}/>:<Link to="/library/upgrades?view=upgrade-runs">查看旧版洗版记录</Link>):null;
  return <section className="wash-batches" aria-label={history?"洗版记录":"本次结果"}>
    {loading && !visible.length && <Loading>正在加载洗版记录…</Loading>}
    {!!error && <div className="wash-toolbar"><ErrorState error={error}/><Button variant="outline" type="button" onClick={onRefresh}>重新加载</Button></div>}
    {history && !loading && !error && !visible.length && <p className="muted">暂无洗版记录</p>}
    {!history&&visible.length>0&&<h2>本次结果</h2>}
    {visible.map(batch=>{
      const unit=batch.kind==="tv"?"集":"部",eligible=restoreEligibleCount(batch),undone=batch.batchType==="undo";
      const showing=expanded.includes(batch.id);
      return <article className="wash-batch" key={batch.id} tabIndex={-1} ref={el=>{if(el)rows.current.set(batch.id,el);else rows.current.delete(batch.id);}}>
        <div className="wash-toolbar">
          <strong>{labelScope(batch)} · {undone?"撤销换版":washTargets[batch.goal]||"历史换版"}</strong>
          <small className="muted">{batch.state==="failed"&&unknownOutcome(batch)>0?"核查结束":undone&&batch.state==="failed"?"未恢复":stateLabels[batch.state]||"待核实"}</small>
        </div>
        <div className="wash-toolbar">
          <p role="status" aria-live="polite">{batchHeadline(batch)}</p><small className="muted">{timeLabel(batch.createdAt)}</small>
        </div>
        {!undone&&batch.counts.completed>0&&batch.protectionUntil&&timeLabel(batch.protectionUntil)&&<small className="muted">旧版保护至 {timeLabel(batch.protectionUntil)}</small>}
        {batch.members.filter(m=>m.state==="review"&&m.decisionId).map(m=><div className="wash-exception" key={m.episodeKey}>
          <span>{episodeLabel(m.episodeKey,batch.scope)} · {reasonText(m.reason)||"待确认"}</span>
          <Link to={decisionUrl(batch,m)}>核对{episodeLabel(m.episodeKey,batch.scope)}</Link>
        </div>)}
        <div className="wash-toolbar">
          <Button variant="ghost" type="button" aria-expanded={showing} onClick={()=>setExpanded(prev=>showing?prev.filter(id=>id!==batch.id):[...prev,batch.id])}>{showing?"收起结果":"查看结果"}</Button>
          {batch.canCancel===true&&isActive(batch)&&<Button variant="outline" type="button" disabled={admission.blocked} onClick={()=>setCancel(batch)}>停止任务</Button>}
          {eligible>0&&<Button variant="outline" type="button" disabled={admission.blocked||undoBusy} onClick={()=>void previewUndo(batch)}>撤销{eligible}{unit}</Button>}
        </div>
        {showing&&<ul className="wash-batch-members">
          {batch.members.map(m=><li key={m.episodeKey} data-wash-episode={m.episodeKey} tabIndex={-1}>
            <span>{episodeLabel(m.episodeKey,batch.scope)}</span><span>{memberText(m,undone)}</span>
            {!undone&&m.state==="completed"&&m.receiptId&&!m.canRestore&&m.restoreReason&&<small className="muted">{reasonText(m.restoreReason)||"暂不可撤销"}</small>}
          </li>)}
        </ul>}
      </article>;
    })}
    {cancel&&<Dialog title={cancel.batchType==="undo"?"停止撤销？":"停止换版？"} presentation="sheet" initialFocus="[data-wash-cancel]" className="wash-dialog" onClose={()=>setCancel(null)}>
      <strong>{labelScope(cancel)} · {cancel.batchType==="undo"?"撤销换版":washTargets[cancel.goal]}</strong><p>{cancel.batchType==="undo"?"仅停止后续恢复。已恢复的剧集保持现状。":"仅停止后续操作。已换版的剧集保持现状，已提交的获取仍需核实结果。"}</p>
      {!latestCancel?.canCancel&&<p role="alert">任务状态已变化。</p>}
      <div className="button-row dialog-footer"><Button variant="outline" type="button" data-wash-cancel onClick={()=>setCancel(null)}>返回</Button>
        <Button type="button" variant="destructive" disabled={admission.blocked||latestCancel?.canCancel!==true}
          onClick={()=>{if(latestCancel?.canCancel){admission.cancel(latestCancel);setCancel(null);}}}>确认停止</Button></div>
    </Dialog>}
    {undo&&<WashRestoreReview key={undoPlan?.previewId||undo.id} title={title} batch={undo} preview={undoPlan} loading={undoBusy} error={undoError}
      blocked={admission.blocked} onClose={()=>{closeUndo();onRefresh();}} onReload={()=>void previewUndo(undo)}
      onConfirm={p=>{if(!admission.blocked){admission.undo(undo,p);closeUndo();}}}/>}
  </section>;
}

export function WashRestoreReview({title,batch,preview,loading,error,blocked,onClose,onReload,onConfirm}:{
  title:string;batch:BatchReceipt;preview:UndoPreview|null;loading?:boolean;error?:unknown;blocked?:boolean;
  onClose:()=>void;onReload?:()=>void;onConfirm?:(preview:UndoPreview)=>void;
}){
  const submitted=useRef(false);
  const [expired,setExpired]=useState(false);
  useEffect(()=>{
    if(!preview)return;
    const end=Math.min(Date.parse(preview.expiresAt),Date.parse(preview.deadlineAt));
    if(!Number.isFinite(end))return;
    const timer=window.setTimeout(()=>setExpired(true),Math.max(0,Math.min(2**31-1,end-Date.now())));
    return()=>window.clearTimeout(timer);
  },[preview]);
  const unit=batch.kind==="tv"?"集":"部";
  const count=preview?.eligible||0;
  const rows=preview?.members||[];
  const expiredNow=!!preview&&(expired||!futureDeadline(preview.expiresAt)||!futureDeadline(preview.deadlineAt));
  const confirm=!!preview&&preview.canConfirm===true&&count>0&&!expiredNow&&!loading&&!error;
  return <Dialog title={count?"撤销"+count+unit:"撤销预览"} presentation="sheet" className="wash-dialog" initialFocus="[data-wash-cancel]" onClose={onClose}>
    <strong>{title} · {labelScope(batch)}</strong>
    {loading?<Loading>正在核对可恢复版本…</Loading>:error?<ErrorState error={error}/>:preview&&<>
      {count>0?<><p>恢复 {rows.filter(r=>r.eligible).map(r=>episodeLabel(r.episodeKey,batch.scope)).join("、")}</p>{preview.total>count&&<p className="muted">可撤销{count}/{preview.total}{unit}</p>}</>:<p>暂无可撤销版本。</p>}
      {rows.some(r=>!r.eligible)&&<ul className="wash-batch-members">{rows.filter(r=>!r.eligible).map(r=><li key={r.episodeKey}><span>{episodeLabel(r.episodeKey,batch.scope)}</span><span>{reasonText(r.reason)||"暂不可撤销"}</span></li>)}</ul>}
      {expiredNow?<p role="alert">撤销预览已过期，请重新预览。</p>:!preview.canConfirm&&count>0?<p>暂不能恢复旧版。</p>:null}
    </>}
    <div className="button-row dialog-footer">{confirm&&<p className="wash-consent-note">仅恢复所列剧集，不重新获取。</p>}
      <Button variant="outline" data-wash-cancel type="button" onClick={onClose}>{confirm?"取消":"返回"}</Button>
      {(!!error||expiredNow)&&onReload&&<Button variant="outline" type="button" onClick={onReload}>重新预览</Button>}
      {confirm&&preview&&onConfirm&&<Button type="button" disabled={blocked} onClick={()=>{
        if(!submitted.current&&futureDeadline(preview.expiresAt)&&futureDeadline(preview.deadlineAt)){submitted.current=true;onConfirm(preview);}
      }}>确认撤销{count}{unit}</Button>}
    </div>
  </Dialog>;
}
