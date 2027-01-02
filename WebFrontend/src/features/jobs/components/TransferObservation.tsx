import { Button } from "@/components/ui/button";
import { useRef, useState, useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, post } from "../../../api";
import type { components } from "../../../generated/api";
import { dateTimeLabel } from "../../../uiLabels";

type View = components["schemas"]["TransferObservationView"];
const result = { checking:"正在核对…", processing:"处理中", completed:"已完成", failed:"115 已确认失败",
  unconfirmed:"本次未确认结果", protected:"账号保护中，已停止查询", unavailable:"本次查询未取得结果", changed:"原请求已变化" };

function operationId() {
  // getRandomValues also works on ordinary HTTP LAN pages.
  const b=crypto.getRandomValues(new Uint8Array(16));
  b[6]=(b[6]&15)|64; b[8]=(b[8]&63)|128;
  const hex=Array.from(b,n=>n.toString(16).padStart(2,"0")).join("");
  return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join("-");
}

export function TransferObservation({jobId, parentUpdatedAt, original, observedAt}: {jobId:string;parentUpdatedAt:number;original:string;observedAt?:string|null}) {
  const path="/api/v1/jobs/"+encodeURIComponent(jobId)+"/transfer-observations";
  const key=["transfer-observation",jobId];
  const cache=useQueryClient();
  const obs=useQuery({queryKey:key,queryFn:({signal})=>api<View>(path,{signal}),retry:false,
    staleTime:30000,refetchOnWindowFocus:false,
    refetchInterval:q=>q.state.data?.availability==="checking"?5000:false});
  const previous=useRef(parentUpdatedAt);
  const refetch=obs.refetch;
  useEffect(()=> {
    if(previous.current!==parentUpdatedAt && !document.hidden) void refetch({cancelRefetch:false});
    previous.current=parentUpdatedAt;
  },[parentUpdatedAt,refetch]);
  const [busy,setBusy]=useState(false), [error,setError]=useState("");
  const active=useRef(false), pending=useRef<{scope:string;op:string}|null>(null);
  const v=obs.data;
  const check=async()=>{
    if(active.current || v?.availability!=="available" || !v.scopeKey) return;
    active.current=true;setBusy(true);setError("");
    if(pending.current?.scope!==v.scopeKey) pending.current={scope:v.scopeKey,op:operationId()};
    try {
      await cache.cancelQueries({queryKey:key,exact:true});
      const next=await post<View>(path,{scopeKey:v.scopeKey,operationId:pending.current.op});
      cache.setQueryData(key,next); pending.current=null;
      await Promise.all(["transfer-facts","job"].map(prefix=>cache.invalidateQueries({queryKey:[prefix,jobId],exact:true})));
    } catch {
      setError("未收到核对结果，已重新读取本地记录。");
      await refetch();
    } finally {active.current=false;setBusy(false);}
  };
  const locallyConfirmed=v?.availability==="resolved" && v.confirmed==="completed" && !!v.confirmedAt && !v.checkedAt && original!=="已完成";
  const authoritative=v?.latest==="processing"||v?.latest==="completed"||v?.latest==="failed";
  return <>
    <span>{original}</span>
    {observedAt && <small> · 确认于 {dateTimeLabel(observedAt)}</small>}
    <div role="status">
      {locallyConfirmed && <span>本地交付凭据已确认 · {dateTimeLabel(v.confirmedAt)}</span>}
      {v?.latest && !authoritative ? result[v.latest] : null}
      {v?.checkedAt && !authoritative && <small> · {dateTimeLabel(v.checkedAt)}</small>}
      {v?.availability==="unbound" && "缺少原请求绑定，不能查询 115"}
      {v?.availability==="protected" && v.latest!=="protected" && "账号保护中，暂不查询"}
      {v?.availability==="cooldown" && !v.latest && "已达到本次查询限额"}
      {obs.isError && " · 核对记录暂不可读"}
      {error}
    </div>
    {v?.availability==="available" && <Button variant="outline" type="button" className="button secondary" disabled={busy} onClick={()=>void check()}>{busy?"核对中…":"查询本条 115 状态"}</Button>}
  </>;
}
