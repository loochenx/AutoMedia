import { Button } from "@/components/ui/button";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback,useEffect,useRef,useState,type ReactNode } from "react";
import { Link,useLocation,useNavigate,useSearchParams } from "react-router-dom";
import { ApiError,api } from "../../../api";
import { createRequestId } from "../../../requestId";
import { DetailBackLink,Dialog,Empty,ErrorState,Loading,PageHeader } from "../../../shared/ui";
import type { LibraryDetail } from "../../../types";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import { decisionOrigin,readDecision } from "../../jobs/decisionInbox";
import { episodeLabel,washTargets } from "./workspaceModel";
import { canDecide,clearDecisionIntent,decisionIntentKey,loadDecisionIntent,persistDecisionIntent,readDecisionOperation,readWashDecision,submitWashDecision,validWashKey,type DecisionChoice,type DecisionIntent,type DecisionReceipt,type WashDecision } from "./washDecision";
import "./washWorkspace.css";

type Local={intent:DecisionIntent|null;broken:boolean};
function stored(memberId:string):Local{
  try{return {intent:loadDecisionIntent(memberId),broken:false};}catch{return {intent:null,broken:true};}
}
function useDecisionAdmission(memberId:string,batchId:string){
  const client=useQueryClient();
  const [local,setLocal]=useState(()=>stored(memberId));
  const [busy,setBusy]=useState(false);
  const [message,setMessage]=useState("");
  const [receipt,setReceipt]=useState<DecisionReceipt|null>(null);
  const latch=useRef(false);
  const refresh=useCallback(()=>{
    void Promise.all(["wash-decision","wash-batches","wash-workspace","current-decision","decision-inbox","job-summary","jobs","job","notifications"].map(key=>client.invalidateQueries({queryKey:[key]})));
  },[client]);
  const sync=useCallback(()=>setLocal(stored(memberId)),[memberId]);
  useEffect(()=>{
    const update=(event:StorageEvent)=>{if(event.key===decisionIntentKey(memberId)||event.key===null)sync();};
    window.addEventListener("storage",update);return()=>window.removeEventListener("storage",update);
  },[memberId,sync]);
  const accept=useCallback((intent:DecisionIntent,response:DecisionReceipt)=>{
    clearDecisionIntent(intent);sync();setReceipt(response);setMessage("");refresh();
  },[sync,refresh]);
  const lookup=useCallback(async()=>{
    if(latch.current)return;
    let intent:DecisionIntent|null;
    try{intent=loadDecisionIntent(memberId);}catch{sync();return;}
    if(!intent||intent.batchId!==batchId)return;
    latch.current=true;setBusy(true);setMessage("");
    try{accept(intent,await readDecisionOperation(intent));}catch{setMessage("确认结果未核实。");sync();refresh();}
    finally{latch.current=false;setBusy(false);}
  },[memberId,batchId,sync,accept,refresh]);
  const started=useRef(false);
  useEffect(()=>{if(!started.current){started.current=true;void lookup();}},[lookup]);
  const perform=async(intent:DecisionIntent,replay=false)=>{
    if(latch.current||intent.batchId!==batchId||intent.memberId!==memberId)return;
    latch.current=true;setBusy(true);setMessage("");
    let sent=false;
    try{
      if(replay){if(loadDecisionIntent(memberId)?.operationId!==intent.operationId)throw new Error("确认已有变化");}
      else persistDecisionIntent(intent);
      sync();sent=true;
      accept(intent,await submitWashDecision(intent));
    }catch(err){
      if(sent&&err instanceof ApiError&&err.status===409){
        // Exact operation may have been consumed before an ambiguous error.
        // Always inspect the original operation once before declaring stale.
        // A conflict from a replay cannot disprove admission of the prior
        // unknown request; exact lookup absence leaves that marker pending.
        try{accept(intent,await readDecisionOperation(intent));}
        catch(lookupError){
          if(!replay&&lookupError instanceof ApiError&&lookupError.status===404){
            try{clearDecisionIntent(intent);}catch{/* Fail closed if the browser cannot clear the exact marker. */}
            sync();setMessage("待办已有变化，请查看当前结果。");refresh();
          }else{setMessage("确认结果未核实。");sync();}
        }
      }else{setMessage(sent?"确认结果未核实。":"暂不能提交确认。");sync();}
    }finally{latch.current=false;setBusy(false);}
  };
  const decide=(decision:WashDecision,choice:DecisionChoice)=>{
    if(!canDecide(decision,choice)||decision.batchId!==batchId||decision.memberId!==memberId)return;
    try{void perform({batchId,memberId,operationId:createRequestId(),decisionHash:decision.decisionHash,choice});}
    catch{setMessage("暂不能提交确认。");}
  };
  return {local,busy,message,receipt,decide,lookup,retry:()=>{if(local.intent)void perform(local.intent,true);},
    blocked:busy||local.broken||!!local.intent};
}

export function WashDecisionPage({id,modal=false}:{id:string;modal?:boolean}){
  const [params,setParams]=useSearchParams();
  const location=useLocation();
  const navigate=useNavigate();
  const memberId=id.slice(5);
  const origin=decisionOrigin(location.state?.decisionReturn)||decisionOrigin(params.get("returnTo"));
  const list=useQuery({queryKey:["wash-decision-owner",id],enabled:validWashKey(memberId),
    queryFn:({signal})=>readDecision(id,signal),retry:false,staleTime:0});
  const item=list.data?.items.find(row=>row.kind==="wash"&&row.id===id&&row.itemId===memberId);
  const local=validWashKey(memberId)?stored(memberId):{intent:null,broken:true};
  const fromUrl=params.get("batch");
  const batchId=validWashKey(fromUrl)?fromUrl:item?.ownerId||local.intent?.batchId||null;
  useEffect(()=>{
    if(batchId&&!params.has("batch")&&validWashKey(batchId))
      setParams(prev=>{const next=new URLSearchParams(prev);next.set("batch",batchId);return next;},{replace:true,state:location.state});
  },[batchId,params,setParams,location.state]);
  const back=origin||"/jobs/inbox";
  const fromWash=origin&&/^\/library\/[\w%:-]+\/wash(?:\?|$)/.test(origin);
  const nav=fromWash?<DetailBackLink to={origin!}>返回洗版</DetailBackLink>:location.state?.decision?
    <ReviewNextLink inline={modal} compact={modal}/>:<DetailBackLink to={back} state={{reviewFocus:id}}>返回待办</DetailBackLink>;
  const wrap=(body:ReactNode)=><div className="wash-space">{modal?<Dialog title="核对版本" className="decision-dialog" onClose={()=>navigate(back,{replace:true})}>{body}</Dialog>:
    <>{nav}<PageHeader title="核对版本"/>{body}</>}</div>;
  if(!validWashKey(memberId))return wrap(<Empty>未找到对应待办</Empty>);
  if(!batchId&&list.isPending)return wrap(<Loading>正在核对待办…</Loading>);
  if(!batchId||!validWashKey(batchId))return wrap(list.error?<ErrorState error={list.error}/>:<Empty>这项待办已结束或不再需要处理</Empty>);
  if(item&&item.ownerId!==batchId||local.intent&&local.intent.batchId!==batchId)return wrap(<Empty>待办定位已变化</Empty>);
  return wrap(<WashDecisionBody key={batchId+"|"+memberId} {...{batchId,memberId,origin}} inboxTitle={item?.title}/>);
}
function WashDecisionBody({batchId,memberId,origin,inboxTitle}:{batchId:string;memberId:string;origin:string|null;inboxTitle?:string}){
  const admission=useDecisionAdmission(memberId,batchId);
  const query=useQuery({queryKey:["wash-decision",batchId,memberId],queryFn:({signal})=>readWashDecision(batchId,memberId,signal),
    retry:false,staleTime:0,refetchOnMount:"always"});
  const [clock,setClock]=useState(Date.now);
  const rawMediaId=origin?.match(/^\/library\/([\w%:-]+)\/wash(?:\?|$)/)?.[1];
  const mediaId=rawMediaId?(()=>{try{return decodeURIComponent(rawMediaId);}catch{return rawMediaId;}})():undefined;
  const library=useQuery({queryKey:["library-item",mediaId],enabled:!!mediaId,queryFn:({signal})=>api<LibraryDetail>("/api/v1/library/"+encodeURIComponent(mediaId!),{signal})});
  useEffect(()=>{
    const expires=query.data&&Date.parse(query.data.expiresAt);
    if(!expires||!Number.isFinite(expires)||expires<=Date.now())return;
    const timer=window.setTimeout(()=>setClock(Date.now()),Math.min(2**31-1,expires-Date.now()+20));
    return()=>window.clearTimeout(timer);
  },[query.data]);
  const d=query.data;
  const rawTitle=d&&library.data?.tmdbId===d.tmdbId&&library.data.kind===d.kind?library.data.title:inboxTitle||d?.title;
  const title=rawTitle&&d&&rawTitle.endsWith(" · "+d.episodeKey)?rawTitle.slice(0,-(" · "+d.episodeKey).length):rawTitle;
  const done=admission.receipt;
  const label=d?episodeLabel(d.episodeKey,d.kind==="movie"?"movie":"series"):null;
  return <section className="wash-decision">
    {(admission.local.intent||admission.local.broken||admission.busy||admission.message)&&<div className="wash-pending" aria-live="polite">
      <p>{admission.local.broken?"本次确认记录无法读取，暂不能处理。":admission.busy?"正在核对本次确认…":admission.message||"确认结果未核实。"}</p>
      {admission.local.intent&&!admission.busy&&<div className="button-row"><Button variant="outline" type="button" onClick={()=>void admission.lookup()}>核对结果</Button>
        <Button variant="outline" type="button" onClick={admission.retry}>重试本次确认</Button></div>}
    </div>}
    {done?<div role="status" className="wash-line"><strong>{done.choice==="keep"?"已保留原版":"已确认换用此版"}</strong>
      {done.choice==="accept"&&<p className="muted">换版结果请查看原批次。</p>}
      {origin&&/^\/library\/[\w%:-]+\/wash(?:\?|$)/.test(origin)&&<Button asChild variant="outline"><Link to={origin} replace>查看洗版结果</Link></Button>}
    </div>:query.isPending?<Loading>正在核对待办…</Loading>:query.error?<ErrorState error={query.error}/>:d&&<>
      <div className="wash-line">
        {title&&title!=="洗版"&&<p className="muted">{title}</p>}
        <h2>{label}</h2>
        {d.state==="review"&&<p>{d.requestedGoal==="4k_hdr10_hevc"&&/\bSDR\b/.test(d.actualLabel)?"目标 HDR10，实测 SDR。原版未换。":"目标 "+washTargets[d.requestedGoal]+"，实际规格不符。原版未换。"}</p>}
        <dl className="wash-version-diff">
          <div><dt>当前版本</dt><dd>{d.originalLabel||"未核实"}</dd></div>
          <div><dt>实际规格</dt><dd>{d.actualLabel||"未核实"}</dd></div>
        </dl>
        {d.state==="review"&&canDecide(d,"accept")&&clock<Date.parse(d.expiresAt)&&<p>换用此版无需再次获取。</p>}
      </div>
      {d.state==="review"&&!admission.blocked?<div className="button-row">
        {canDecide(d,"keep")&&clock<Date.parse(d.expiresAt)&&<Button variant="outline" type="button" disabled={query.isFetching} onClick={()=>admission.decide(d,"keep")}>保留原版</Button>}
        {canDecide(d,"accept")&&clock<Date.parse(d.expiresAt)&&<Button type="button" disabled={query.isFetching} onClick={()=>admission.decide(d,"accept")}>换用此版</Button>}
        {(!canDecide(d,"keep")&&!canDecide(d,"accept")||clock>=Date.parse(d.expiresAt))&&<p className="muted">这项待办已失效，原版不变。</p>}
      </div>:d.state==="kept"?<p role="status">已保留原版。</p>:d.state==="accepted"?<p role="status">已确认换用，换版结果请查看原批次。</p>:d.state==="unavailable"?<p role="status">当前没有可处理的待办。</p>:null}
    </>}
  </section>;
}
