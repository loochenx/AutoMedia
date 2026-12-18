import { useEffect, useRef, useState } from "react";
import { decisionHref,decisionOrigin,decisionPage,decisionTarget,type DecisionContext } from "../features/jobs/decisionInbox";
import { Link, useLocation, useNavigate } from "react-router-dom";

type ReviewNavigation = {jobSearch?:string;reviewTrail?:unknown;decision?:DecisionContext};

function reviewPath(value:unknown): value is string {
  if(typeof value!=="string" || value.length>1200 || !value.startsWith("/") || value.includes("\\")) return false;
  try {
    const url=new URL(value,"https://internal.invalid");
    if(url.origin!=="https://internal.invalid" || url.hash) return false;
    // These routes only load the review, never submit an action.
    return url.pathname==="/library/upgrades" || /^\/(jobs|subscriptions)\/[a-zA-Z0-9%_:-]+$/.test(url.pathname);
  } catch {
    return false;
  }
}

export function ReviewNextLink(){
  const location=useLocation();
  const state=location.state as (ReviewNavigation & {decisionReturn?:unknown;decisionReturnState?:unknown}) | null;
  const d=state?.decision;
  if(d && (d.scope==="all" || d.scope==="resources") && typeof d.cursor==="string" && d.cursor.length<=768)
    return <DecisionNext key={d.cursor} context={d} search={state?.jobSearch || ""}/>;
  if(!Array.isArray(state?.reviewTrail)) {
    if(!new URLSearchParams(location.search).has("pending"))return null;
    const b=decisionOrigin(state?.decisionReturn) || decisionOrigin(new URLSearchParams(location.search).get("returnTo"));
    return b ? <Link to={b} state={state?.decisionReturnState}>返回原页面</Link> : <Link to="/jobs?state=attention">返回待办</Link>;
  }
  const remaining=state.reviewTrail.slice(0,50).filter(reviewPath);
  const [next,...tail]=remaining;
  return next ? <Link to={next} state={{jobSearch:state.jobSearch,reviewTrail:tail}}>下一项</Link> : null;
}

function DecisionNext({context,search}:{context:DecisionContext;search:string}){
  const navigate=useNavigate();
  const [status,setStatus]=useState<"idle"|"loading"|"done"|"error">("idle");
  const request=useRef<AbortController|null>(null);
  useEffect(()=>()=>request.current?.abort(),[]);
  const backParams=new URLSearchParams(search || (context.scope==="resources"?"state=attention&scope=resources":"state=attention"));
  if(context.previousCursor) backParams.set("after",context.previousCursor);
  const back="/jobs?"+backParams.toString();
  const next=async()=>{
    if(request.current) return;
    const controller=new AbortController();
    request.current=controller;
    setStatus("loading");
    try{
      const page=await decisionPage(context.scope,context.cursor,1,controller.signal);
      if(controller.signal.aborted) return;
      const item=page.items[0];
      if(!item){setStatus("done");return;}
      // The global draft guard can keep this screen mounted if the user stays.
      setStatus("idle");
      navigate(context.canonical?decisionHref(item.id,item.updatedAt):decisionTarget(item,context.scope).href,{state:{jobSearch:search,decision:{canonical:context.canonical,scope:context.scope,cursor:item.cursor,originId:item.id,previousCursor:context.cursor,hasMore:!!page.nextCursor}}});
    }catch{if(!controller.signal.aborted) setStatus("error");}
    finally{request.current=null;}
  };
  return <div className="button-row"><Link to={back} state={{reviewFocus:context.originId}}>返回待办</Link>
    {context.hasMore && status!=="done" && <button type="button" disabled={status==="loading"} onClick={()=>void next()}>
      {status==="loading"?"正在查找…":"下一项"}</button>}
    {status==="error" && <span role="alert">未能读取下一项，可重试。</span>}
    {status==="done" && <span role="status">后面没有待办了</span>}
  </div>;
}
