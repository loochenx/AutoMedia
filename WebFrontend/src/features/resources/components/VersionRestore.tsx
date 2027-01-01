import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { api } from "../../../api";
import { Dialog } from "../../../shared/ui";
import type { StorageItem } from "../model/storageShared";

type VersionPlan = {
  id:string; digest:string; state:string; expiresAt:string;
  oldAssetId:string; currentAssetId:string; title:string; season:number; episode:number;
  oldPath:string; currentPath:string; assetPath:string; cloudMoved:false;
  result?:{activeAssetId:string;preservedAssetId:string;protectedBackup:true;pausedRules:string[];isCurrent?:boolean};
};
const pathFor=(id:string)=>"/api/v1/recycle-entries/"+encodeURIComponent(id)+"/";
const valid=(p:VersionPlan,old:string)=>!!p.id&&!!p.digest&&p.oldAssetId===old&&p.cloudMoved===false;
const send=<T,>(path:string,body:object)=>api<T>(path,{method:"POST",body:JSON.stringify(body)},()=>false);

export function VersionRestoreAction({item,disabled,onReceipt}:{item:StorageItem;disabled:boolean;onReceipt:(entry:string,operation:string)=>void}) {
 const choice=item.restoreChoice;
 const [plan,setPlan]=useState<VersionPlan|null>(null);
 const [pending,setPending]=useState(false);
 const [error,setError]=useState("");
 if(item.pendingVersionOperation)return <Button variant="outline" onClick={()=>onReceipt(item.id,item.pendingVersionOperation!)}>核对恢复结果</Button>;
 if(!choice) return item.restoreReason ? <span className="muted">{item.restoreReason}</span> : null;
 const run=async()=>{
  if(pending||!choice.canPreview||!item.version)return;
  setPending(true);setError("");
  try{
   const p=await send<VersionPlan>(pathFor(item.id)+"version-preview",{currentAssetId:choice.currentAssetId,version:item.version,grantVersion:choice.grantVersion});
   if(!valid(p,item.id)||p.currentAssetId!==choice.currentAssetId||p.state!=="preview")throw Error("版本核对结果不完整");
   setPlan(p);
  }catch(e){setError(e instanceof Error?e.message:"无法预演恢复");}
  finally{setPending(false);}
 };
 const cancel=async()=>{
  if(!plan||pending)return;
  setPending(true);
  try{
   const result=await send<VersionPlan>(pathFor(item.id)+"version-operations/"+encodeURIComponent(plan.id)+"/cancel",{digest:plan.digest,confirm:false});
   if(!valid(result,item.id)||result.id!==plan.id||result.state!=="cancelled")onReceipt(item.id,plan.id);
  }catch{onReceipt(item.id,plan.id);}
  finally{setPlan(null);setPending(false);}
 };
 const confirm=async()=>{
  if(!plan||pending||disabled||!choice.canPreview||plan.currentAssetId!==choice.currentAssetId)return;
  setPending(true);setError("");
  try{
   const p=await send<VersionPlan>(pathFor(item.id)+"version-restore",{operationId:plan.id,digest:plan.digest,confirm:true});
   if(!valid(p,item.id)||p.id!==plan.id)throw Error("回执未核实");
   onReceipt(item.id,plan.id);
  }catch(e){
   // The server may have committed even if the response was interrupted.
   // Show the original operation instead of sending another write.
   setError(e instanceof Error?e.message:"结果未核实");
   onReceipt(item.id,plan.id);
  }finally{setPending(false);setPlan(null);}
 };
 return <>
  {choice.canPreview?<Button variant="outline" disabled={disabled||pending} onClick={run}>核验旧版</Button>
   : <div><span className="muted">{item.restoreReason}</span>{choice.grantState!=="granted"?<Button asChild variant="ghost"><Link to={`/library/upgrades?view=upgrade-assets&work=${choice.kind}-${choice.tmdbId}&season=${choice.season}`}>授权当前文件</Link></Button>:null}</div>}
  {plan&&<Dialog title="恢复所选旧版" onClose={()=>void cancel()}>
   <p>{plan.title}{plan.episode>0?` · 第 ${plan.season} 季第 ${plan.episode} 集`:""}</p>
   <dl><dt>恢复版本</dt><dd>{plan.oldPath}</dd><dt>保留现版</dt><dd>{plan.currentPath}</dd></dl>
   <p>确认后核对两个原文件，切换本地播放入口。云端位置不变，现版和播放入口备份保留，暂停适用洗版规则。</p>
   <div className="button-row"><Button variant="outline" disabled={pending} onClick={cancel}>取消</Button>
    <Button disabled={pending||disabled} onClick={confirm}>确认恢复</Button></div>
  </Dialog>}
  {pending&&<span role="status">正在核对…</span>}
  {error&&<span role="alert">{error}</span>}
 </>;
}
export function VersionRestoreReceipt({entry,operation,onBack}:{entry:string;operation:string;onBack:()=>void}){
 const qc=useQueryClient();
 const path=pathFor(entry)+"version-operations/"+encodeURIComponent(operation);
 const q=useQuery({queryKey:["version-restore",entry,operation],queryFn:()=>api<VersionPlan>(path),retry:false});
 const [busy,setBusy]=useState(false);
 const [err,setErr]=useState("");
 const p=q.data&&valid(q.data,entry)&&q.data.id===operation?q.data:null;
 const reconcile=async(cancel=false)=>{
  if(!p||busy)return;setBusy(true);setErr("");
  try{
    const action=cancel?"cancel":"reconcile";
    const ticket=await send<{ticket:string;action:string}>(path+"/action-preview",{digest:p.digest,action});
    if(!ticket.ticket||ticket.action!==action)throw Error("新操作凭据未核实");
    await send<VersionPlan>(path+"/"+action,{digest:p.digest,confirm:!cancel,ticket:ticket.ticket});
    await qc.invalidateQueries({queryKey:["resource-storage"]});
    await qc.invalidateQueries({queryKey:["upgrade"]});
  }catch(e){setErr(e instanceof Error?e.message:"无法核对");}
  finally{setBusy(false);void q.refetch();}
 };
 const restored=p?.state==="restored"&&p.result?.activeAssetId===entry&&p.result?.preservedAssetId===p.currentAssetId&&p.result?.protectedBackup===true;
 return <section aria-label="恢复回执">
  <Button variant="ghost" onClick={onBack}>返回回收记录</Button>
  {q.isPending?<p role="status">正在读取回执…</p>:null}
  {q.isError||(!q.isPending&&!p)?<p role="alert">回执暂未核实，请刷新查看原操作。</p>:null}
  {p&&<div>
   <h2>{restored?p?.result?.isCurrent===false?"本次恢复已完成（当前版本已变化）":"旧版已恢复":p.state==="preview"?"尚未执行":p.state==="cancelled"?"已取消":p.state==="not_executed"?"未切换文件":"恢复结果待核实"}</h2>
   <dl><dt>所选旧版</dt><dd>{p.oldPath}</dd><dt>现版</dt><dd>{p.currentPath}</dd></dl>
   {restored?<p>本次已切换播放入口，未移动云端文件，被替换版本已保留。适用洗版设置已暂停，请重新盘点媒体目录；再次切换需重新核验授权。</p>:null}
   {p.state==="review"&&<Button disabled={busy} onClick={()=>void reconcile()}>核对恢复结果</Button>}
   {p.state==="preview"&&<Button variant="outline" disabled={busy} onClick={()=>void reconcile(true)}>取消此预演</Button>}
  </div>}
  <Button variant="outline" disabled={q.isFetching||busy} onClick={()=>void q.refetch()}>刷新回执</Button>
  {err&&<p role="alert">{err}</p>}
 </section>;
}
