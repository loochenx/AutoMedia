import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "../api";
import { createRequestId } from "../requestId";
import type { components } from "../generated/api";

type Group = components["schemas"]["AcquisitionGroup"];
type Ticket = components["schemas"]["AcquisitionGroupTicket"];
type Consent = components["schemas"]["AcquisitionConsent"];

export function UpgradeBatchAcquisition({run,version,disabled}:{run:string;version:number;disabled:boolean}) {
  const [open,setOpen] = useState(false);
  const [picked,setPicked] = useState("");
  const [ticket,setTicket] = useState<Ticket|null>(null);
  const [consent,setConsent] = useState<Consent|null>(null);
  const [queued,setQueued] = useState(false);
  const client = useQueryClient();
  const prefix = "/api/v1/upgrade-runs/"+encodeURIComponent(run);
  const discoveryKey = ["upgrade","acquisition-groups",run];
  const groups = useQuery({
    queryKey:discoveryKey, enabled:open && !disabled && !queued, retry:false, refetchOnWindowFocus:false,
    queryFn:()=>api<Group[]>(prefix+"/acquisition-groups"),
  });
  const preview = useMutation({
    mutationFn:(groupId:string)=>api<Ticket>(prefix+"/acquisition-group-preview",{
      method:"POST",body:JSON.stringify({groupId}),
    }),
    onSuccess:(result)=>{setTicket(result);setConsent(null);},
    retry:false,
  });
  const refresh = ()=>void client.invalidateQueries({queryKey:["upgrade","detail",run]});
  const submit = useMutation({
    mutationFn:(body:Consent)=>api<components["schemas"]["AcquisitionAccepted"]>(prefix+"/acquisition-group-confirm",{
      method:"POST",body:JSON.stringify(body),
    }),
    onSuccess:()=>{
      setTicket(null);setConsent(null);setQueued(true);refresh();
    },
    onError:refresh,
    retry:false,
  });
  const uncertain = !!consent && !!submit.error && !(submit.error instanceof ApiError && submit.error.status===409);
  const confirm = () => {
    if (!ticket) return;
    const body = consent || {version,operationId:createRequestId(),previewId:ticket.previewId,confirm:true as const};
    setConsent(body);submit.mutate(body);
  };
  return <details className="upgrade-batch-acquisition" onToggle={(event)=>setOpen(event.currentTarget.open)}>
    <summary>查找同一分享的多集文件</summary>
    <p className="muted">只合并能逐集核实的文件。整批只发一次获取请求，所有原版都保留。</p>
    {queued && <p role="status">整批获取已授权，逐集状态会在下方更新。</p>}
    {disabled && !queued && <p role="status">当前有获取任务，先等原请求核对完。</p>}
    {open && !disabled && !queued && <>
      {groups.isPending && <p role="status">正在查资源库…</p>}
      {groups.error && <p role="alert">{groups.error.message}</p>}
      {groups.data?.length===0 && <p>没有可安全合并的同分享候选。可以缩小到一季或逐集核对。</p>}
      {!ticket && !!groups.data?.length && <div className="button-row">
        <label>选择同分享候选 <select value={picked} disabled={preview.isPending} onChange={event=>{
          preview.reset();setPicked(event.target.value);
        }}>
          <option value="">请选择</option>
          {groups.data.map(group=><option key={group.id} value={group.id}>{group.title} · {group.count} 集</option>)}
        </select></label>
        <button disabled={!picked || preview.isPending} onClick={()=>preview.mutate(picked)}>核对整批文件</button>
      </div>}
      {preview.isPending && <p role="status">正在核对每集文件，没有提交获取。</p>}
      {preview.error && <p role="alert">{preview.error.message}</p>}
      {ticket && <div className="upgrade-ticket">
        <p><strong>已核对 {ticket.items.length} 个文件</strong></p>
        <details><summary>查看逐集文件</summary><ul>
          {ticket.items.map(file=><li key={file.itemId}>{file.name} · {(file.size/1024/1024).toFixed(0)} MB</li>)}
        </ul></details>
        {submit.error && <p role="alert">{uncertain
          ? "暂未收到整批授权回执。核对原授权不会再次请求。"
          : "分享、编号或计划已变化，请重新核对。"}</p>}
        {submit.isPending && <p role="status">正在确认整批授权…</p>}
        <div className="button-row">
          {(!submit.error || uncertain) && <button className="primary" disabled={submit.isPending} onClick={confirm}>
            {uncertain ? "核对整批授权" : `获取 ${ticket.items.length} 个文件，保留原版`}
          </button>}
          {!uncertain && <button disabled={submit.isPending} onClick={()=>{
            setTicket(null);setConsent(null);submit.reset();
            void client.invalidateQueries({queryKey:discoveryKey});
          }}>返回</button>}
        </div>
      </div>}
    </>}
  </details>;
}
