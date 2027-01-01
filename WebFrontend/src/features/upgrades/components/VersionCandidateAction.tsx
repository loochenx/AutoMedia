import { useState } from "react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api } from "../../../api";
import { Dialog } from "../../../shared/ui";
import { type Asset, UPGRADE_API_BASE } from "../model/upgradeModel";

type Candidate = {id:string;digest:string;state:"preview"|"registered"|"cancelled";currentAssetId:string;candidateAssetId:string;remoteId:string;remotePath:string;size:number;season:number;episode:number;grantVersion:number;cloudMoved:false};
const send=<T,>(url:string,body:object)=>api<T>(url,{method:"POST",body:JSON.stringify(body)},()=>false);
export function VersionCandidateAction({asset,disabled}:{asset:Asset;disabled:boolean}){
 const [open,setOpen]=useState(false);
 const [fid,setFID]=useState("");
 const [plan,setPlan]=useState<Candidate|null>(null);
 const [receipt,setReceipt]=useState<Candidate|null>(null);
 const [busy,setBusy]=useState(false);
 const [error,setError]=useState("");
 const base=UPGRADE_API_BASE+"upgrade-assets/"+encodeURIComponent(asset.id)+"/version-candidates/";
 const match=(p:Candidate)=>p.currentAssetId===asset.id&&p.remoteId===fid&&p.grantVersion===asset.bindingVersion&&p.cloudMoved===false&&!!p.id&&!!p.digest;
 const preview=async()=>{
  if(busy||!asset.bindingVersion||!asset.canRegisterVersion||!/^[0-9]{1,24}$/.test(fid))return;
  setBusy(true);setError("");setReceipt(null);setPlan(null);
  try{const p=await send<Candidate>(base+"preview",{fileId:fid,grantVersion:asset.bindingVersion});if(!match(p)||p.state!=="preview")throw Error("候选凭据不完整");setPlan(p);}
  catch(e){setError(e instanceof Error?e.message:"核对失败");}finally{setBusy(false);}
 };
 const register=async()=>{
  if(!plan||busy||!match(plan)||!asset.canRegisterVersion||disabled)return;
  setBusy(true);setError("");
  try{const p=await send<Candidate>(base+"register",{operationId:plan.id,digest:plan.digest,confirm:true});if(!match(p)||p.id!==plan.id||p.state!=="registered")throw Error("登记回执未核实");setReceipt(p);setPlan(null);}
  catch(e){setError(e instanceof Error?e.message:"登记结果未核实，请查询回执。");}finally{setBusy(false);}
 };
 const check=async()=>{
  if(!plan||busy)return;
  setBusy(true);setError("");
  try{const r=await api<Candidate>(base+"operations/"+encodeURIComponent(plan.id));if(!match(r)||r.id!==plan.id||r.state!=="registered")throw Error("尚未登记");setReceipt(r);setPlan(null);}
  catch(e){setError(e instanceof Error?e.message:"回执未核实");}finally{setBusy(false);}
 };
 const close=async()=>{
  if(busy)return;
  if(plan){
   setBusy(true);
   try{const r=await send<Candidate>(base+"operations/"+encodeURIComponent(plan.id)+"/cancel",{digest:plan.digest,confirm:false});if(r.state==="registered"){setReceipt(r);return;}}
   catch(e){setError(e instanceof Error?e.message:"未核实取消结果");return;}
   finally{setBusy(false);}
  }
  setOpen(false);setPlan(null);setError("");
 };
 return <>
  <Button variant="outline" disabled={disabled||!asset.canRegisterVersion||busy} onClick={()=>{setOpen(true);setError("");}}>登记保留版本</Button>
  {open&&<Dialog title="登记已有云端版本" onClose={()=>void close()}>
    {receipt?<><p role="status">已登记候选。未移动文件，也未切换播放入口。</p><Button asChild><Link to={"/resources/recycle?entry="+encodeURIComponent(receipt.candidateAssetId)}>查看保留版本</Link></Button></>:
    plan?<><dl><dt>候选文件</dt><dd>{plan.remotePath}</dd><dt>目标集数</dt><dd>{plan.episode>0?`第 ${plan.season} 季第 ${plan.episode} 集`:"电影"}</dd><dt>文件大小</dt><dd>{Math.round(plan.size/1024/1024)} MB</dd></dl><p>仅登记此已核实文件作为保留版本，不修改、移动或删除云端文件。恢复需另行确认。</p><div className="button-row"><Button disabled={busy||disabled||!match(plan)||!asset.canRegisterVersion} onClick={register}>确认登记</Button><Button variant="outline" disabled={busy} onClick={check}>查询回执</Button></div></>:
    <><Label>115 文件 ID<Input value={fid} inputMode="numeric" onChange={e=>setFID(e.target.value)} disabled={busy} /></Label><p>填写当前已绑定115账号中一个已有文件的 ID，不接受分享链接或目录。候选需与现版对应同一规范播放入口。</p><Button disabled={busy||disabled||!/^[0-9]{1,24}$/.test(fid)} onClick={preview}>核对文件</Button></>}
    {busy&&<p role="status">处理中…</p>}{error&&<p role="alert">{error}</p>}
    <Button variant="ghost" disabled={busy} onClick={()=>void close()}>关闭</Button>
  </Dialog>}
 </>;
}
