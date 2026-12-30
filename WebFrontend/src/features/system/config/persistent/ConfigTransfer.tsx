import { LegacyReport } from "./LegacyReport";
import { useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api, ApiError, post } from "@/api";
import { Button } from "@/components/ui/button";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Input } from "@/components/ui/input";
import { CardSection } from "@/components/ui/card";
import { useUnsavedChanges } from "@/app/navigation/DraftContext";
import { ActionNotice } from "@/shared/ui";
import { useActionFeedback } from "@/hooks";
import { checkManifest, parseManifest, portable, portableValue, type Omission } from "./manifest";
import { endpoint, labels, queryKey, readable, type Schema, type Snapshot } from "./model";

type Preview = Schema["SettingsPreviewResult"];
function checkedPreview(p:Preview, s:Snapshot, keys:string[], expected:Record<string,string|number|boolean>) {
  if (!p || !p.previewId || p.expectedRevision!==s.revision || !Number.isFinite(Date.parse(p.expiresAt)) || !Array.isArray(p.changes) || !Array.isArray(p.changedKeys) || p.changedKeys.length!==p.changes.length ||
    p.changes.some(row => !portable(row.key,s) || !keys.includes(row.key) || !p.changedKeys.includes(row.key) || !Object.hasOwn(expected,row.key) || row.after!==expected[row.key] || !portableValue(row.key,row.after)) || new Set(p.changes.map(r=>r.key)).size!==p.changedKeys.length)
    throw new Error("预览与选中的配置不一致，请重新预览。");
  return p;
}
export function ConfigTransfer({snapshot}:{snapshot:Snapshot}) {
  const client=useQueryClient(), action=useActionFeedback();
  const input=useRef<HTMLInputElement>(null);
  const [raw,setRaw]=useState("");
  const [omissions,setOmissions]=useState<Omission[]>([]);
  const [initial,setInitial]=useState<Preview|null>(null),[confirmed,setConfirmed]=useState<Preview|null>(null);
  const [selected,setSelected]=useState<string[]>([]);
  const [unknownOutcome,setUnknownOutcome]=useState(false);
  useUnsavedChanges(!!initial && !!selected.length);
  const stale=!!initial && snapshot.revision!==initial.expectedRevision;
  function reset(){setRaw("");setOmissions([]);setInitial(null);setConfirmed(null);setSelected([]);setUnknownOutcome(false); if(input.current)input.current.value="";}
  const invalidate=()=>client.invalidateQueries({queryKey},{throwOnError:true});
  async function exportFile(){
    const contents=await api<unknown>(endpoint+"/export");
    checkManifest(contents,snapshot);
    const url=URL.createObjectURL(new Blob([JSON.stringify(contents,null,2)+"\n"],{type:"application/json"}));
    try{
      const link=document.createElement("a"); link.href=url; link.download="automedia-settings.json";
      document.body.append(link);try{link.click();}finally{link.remove();}
    } finally {setTimeout(()=>URL.revokeObjectURL(url),2000);}
  }
  async function requestPreview(text:string,keys?:string[]){
    const manifest=parseManifest(text,snapshot);
    let p:Preview;
    try{p=await post<Preview>(endpoint+"/import/preview",{manifestText:text,expectedRevision:snapshot.revision,...(keys?{selectedKeys:keys}:{})});}
    catch(err){if(err instanceof ApiError && err.status===409){setConfirmed(null);await invalidate();} throw err;}
    return checkedPreview(p,snapshot,keys??Object.keys(manifest.settings),manifest.settings);
  }
  async function load(file:File) {
    reset();
    if(!file.size || file.size>64*1024)throw new Error("请选择 64 KB 以内的 JSON 配置文件。");
    const text=await file.text();
    const p=await requestPreview(text);
    setOmissions(parseManifest(text,snapshot).omissions ?? []);
    setRaw(text);setInitial(p);setSelected(p.changes.filter(r=>r.supported).map(r=>r.key));
  }
  const toggle=(key:string)=>{setConfirmed(null);setSelected(old=>old.includes(key)?old.filter(k=>k!==key):[...old,key]);};
  async function prepare(){
    const p=await requestPreview(raw,selected);
    if(p.changedKeys.length!==selected.length || p.changes.some(r=>!r.supported)) throw new Error("可导入项已变化，请重新预览。");
    setConfirmed(p);
  }
  async function apply() {
    if(!confirmed || stale || !selected.length || !confirmed.changedKeys.every(k=>selected.includes(k)) || confirmed.changedKeys.length!==selected.length)return;
    try {
      const result=await post<{status:string;revision:number}>(endpoint+"/import/apply",{previewId:confirmed.previewId,confirm:true});
      if(result.status!=="ok" || !Number.isSafeInteger(result.revision))throw new Error("未收到导入回执，请重新读取。");
      reset();try {await invalidate();}catch{throw new ApiError(503,`已导入版本 ${result.revision}，当前设置未能重新读取。请刷新核对。`);} return result;
    }catch(err){
      if(err instanceof ApiError && [409,410].includes(err.status)){reset();await invalidate();}
      else if(!(err instanceof ApiError) || err.status>=500)setUnknownOutcome(true);
      throw err;
    }
  }
  return <CardSection><div className="panel-head"><h2>配置导入与导出</h2></div>
    <p className="form-hint">仅包含可迁移设置，不含凭据、账号、频道或订阅。未选中的设置保持不变。</p>
    <div className="button-row"><Button type="button" variant="outline" disabled={action.busy} onClick={()=>void action.run(exportFile,"已生成配置文件")}>导出 JSON</Button>
    <Button type="button" variant="outline" disabled={action.busy} onClick={()=>input.current?.click()}>选择配置文件</Button></div>
    <Input hidden type="file" accept="application/json,.json" aria-label="导入配置文件" ref={input} disabled={action.busy} onChange={e=>{const f=e.target.files?.[0];if(f)void action.run(()=>load(f));}}/>
    {initial && <section aria-label="导入预览"><h3>{confirmed?"确认导入":"选择要导入的变更"}</h3>
      {omissions.length>0 && <details className="secondary-details"><summary>未随文件导出 · {omissions.length} 项</summary>
        {omissions.map(o=><p key={o.key}>{labels[o.key]??o.key}：{{private:"需单独配置",unsupported:"本版不支持",not_portable:"仅适用于原部署",cleared:"已清除"}[o.reason]}</p>)}</details>}
      {!initial.changes.length && <p>与当前配置相同，无需导入。</p>}
      {(confirmed??initial).changes.map(row=><div key={row.key} className="config-import-row">
        <Label>{!confirmed && <NativeCheckbox aria-label={labels[row.key]??row.key} disabled={!row.supported || action.busy || stale} checked={selected.includes(row.key)} onChange={()=>toggle(row.key)} />}{labels[row.key]??row.key}</Label>
        <span>{(("beforeRedacted" in row && row.beforeRedacted===true) || (row.before!==null && !portableValue(row.key,row.before)))?"原值已隐藏":readable(row.key,row.before)} → {readable(row.key,row.after)}</span>
        {(!row.supported || row.restartRequired) && <small>{!row.supported?"本版不支持，不导入":"重启后生效"}</small>}
      </div>)}
      {stale && <p role="alert">当前配置已变更，请重新选择文件并核对差异。</p>}
      {unknownOutcome && <p role="alert">未确认导入结果。请先重新读取配置，不要再次提交。</p>}
      <div className="button-row">{unknownOutcome?<Button onClick={()=>void action.run(async()=>{await invalidate();reset();},"已重新读取，请核对当前设置")}>重新读取配置</Button>:
        confirmed?<Button disabled={stale||action.busy} onClick={()=>void action.run(apply,result=>`已导入，配置版本 v${result?.revision}`)}>确认导入 {selected.length} 项</Button>:
        <Button disabled={!selected.length || stale || action.busy} onClick={()=>void action.run(prepare)}>预览所选 {selected.length} 项</Button>}
      <Button variant="ghost" type="button" disabled={action.busy} onClick={()=>{reset();action.clearFeedback();}}>取消</Button></div>
    </section>}
    <ActionNotice feedback={action.feedback}/>
    <LegacyReport/>
  </CardSection>;
}
