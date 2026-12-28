import { Button } from "@/components/ui/button";
import { useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useSearchParams } from "react-router-dom";
import { ApiError, timedApi } from "../../../api";
import type { components } from "../../../generated/api";
import { createRequestId } from "../../../requestId";

type Consent=components["schemas"]["AcquisitionConsent"];
type Accepted=components["schemas"]["AcquisitionAccepted"];
type Operation={run:string;item?:string;body:Consent};
const uuid=/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
const param="acquireOp";

function storedOperation(run:string,entry:string|null):Operation|null {
  if(!run || !entry || entry.length>500)return null;
  try {
    const {run:found,item,op,ticket,version}=JSON.parse(entry);
    if(found!==run || (item!==undefined && (typeof item!=="string" || !item || item.length>100)) ||
        typeof op!=="string" || !uuid.test(op) || typeof ticket!=="string" || !uuid.test(ticket) ||
        !Number.isSafeInteger(version) || version<0)return null;
    return {run,item,body:{operationId:op,previewId:ticket,version,confirm:true}};
  } catch {return null;}
}

export function removeAcquisitionReceipt(params:URLSearchParams) { params.delete(param); }

const receiptKey=({run,item,body}:Operation)=>["upgrade","acquisition-receipt",run,item || "",body.operationId,body.previewId,body.version];
const path=(run:string)=>"/api/v1/upgrade-runs/"+encodeURIComponent(run);
const refresh=(client:ReturnType<typeof useQueryClient>,run:string)=>{
  void client.invalidateQueries({queryKey:["upgrade","detail",run]});
  void client.invalidateQueries({queryKey:["decision-inbox"]});
};

export function useUpgradeAcquisitionReceipt(run:string) {
  const [params,setParams]=useSearchParams();
  const {state}=useLocation();
  const client=useQueryClient();
  const inFlight=useRef<Operation|null>(null);
  const operation=storedOperation(run,params.get(param));
  const mutation=useMutation({
    mutationFn:(o:Operation)=>timedApi<Accepted>(path(o.run)+(o.item ?
      "/items/"+encodeURIComponent(o.item)+"/acquisition-confirm":"/acquisition-group-confirm"),
      {method:"POST",body:JSON.stringify(o.body)}),
    onSuccess:(result,o)=>{client.setQueryData(receiptKey(o),result);refresh(client,o.run);},
    onError:(_error,o)=>refresh(client,o.run),
    onSettled:()=>{inFlight.current=null;},
    retry:false,
  });
  const match=operation && mutation.variables?.body.operationId===operation.body.operationId;
  const sending=!!match && mutation.isPending;
  const rejected=!!match && mutation.error instanceof ApiError && mutation.error.status===409;
  const receipt=useQuery({
    queryKey:operation ? receiptKey(operation) : ["upgrade","acquisition-receipt","none"],
    enabled:!!operation && !sending && !rejected,retry:false,staleTime:Infinity,refetchOnWindowFocus:false,
    queryFn:async({signal})=>{
      if(!operation)throw new Error("缺少获取授权");
      const search=new URLSearchParams({previewId:operation.body.previewId,version:String(operation.body.version)});
      if(operation.item)search.set("itemId",operation.item);
      const result=await timedApi<Accepted>(path(run)+"/acquisition-operations/"+operation.body.operationId+"?"+search,{signal});
      if(result?.state!=="authorized" || typeof result.id!=="string" || !result.id)throw new Error("回执暂无法核对");
      refresh(client,run);
      return result;
    },
  });
  const clear=()=>setParams(previous=>{
    const next=new URLSearchParams(previous);removeAcquisitionReceipt(next);return next;
  },{replace:true,state});
  const blocked=Boolean(operation && (!receipt.data || sending));
  const submit=(previewId:string,version:number,item?:string)=>{
    if(!run || blocked || inFlight.current)return;
    const next:Operation={run,item,body:{operationId:createRequestId(),previewId,version,confirm:true}};
    inFlight.current=next;
    setParams(previous=>{
      const p=new URLSearchParams(previous);
      p.set(param,JSON.stringify({run,item,op:next.body.operationId,ticket:previewId,version}));
      return p;
    },{replace:true,state});
    mutation.mutate(next);
  };
  const feedback=operation && <section className="upgrade-ticket" aria-label="获取授权回执">
    <p role="status">{sending ? "正在提交获取授权…" : rejected ?
      "获取预览已失效或来源已变化，本次未获授权。" : receipt.data ?
      (operation.item ? "本次获取已授权，原版保留。" : "整批获取已授权，逐集状态会在下方更新。") :
      receipt.isFetching ? "正在核对获取授权…" : "暂未收到授权回执。找不到回执不代表未提交。"}</p>
    {!sending && !receipt.data && !rejected && <Button variant="outline" disabled={receipt.isFetching} onClick={()=>void receipt.refetch()}>
      {operation.item ? "核对本次授权" : "核对整批授权"}</Button>}
    {rejected && <Button variant="outline" onClick={clear}>返回重新核对</Button>}
    {receipt.data && <Button variant="outline" onClick={clear}>关闭回执</Button>}
  </section>;
  return {blocked,feedback,submit};
}
