import { useRef, useState, type FormEvent, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { ApiError, patch, post } from "@/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { CardSection } from "@/components/ui/card";
import { useUnsavedChanges } from "@/app/navigation/DraftContext";
import { ActionNotice, useConfirm } from "@/shared/ui";
import { markFormSaved, useActionFeedback } from "@/hooks";
import { DriveFacts } from "./DriveFacts";
import { choices, concealed, endpoint, editable, labels, queryKey, readable, readSettings, revisioned, sections, sourceLabels, titles, type Schema, type Changes, type Field, type SectionID, type Snapshot } from "./model";

type Draft = { revision:number; values: Changes };
type Receipt = Schema["SettingsSaveResult"];
type Props = { section:SectionID; snapshot:Snapshot; embedded?:boolean; onSaved?:()=>void; reading?:boolean; onRead?:()=>void };
export function SettingsEditor({section,snapshot,embedded=false,onSaved,reading=false,onRead}:Props) {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirm = useConfirm();
  const [draft,setDraft] = useState<Draft|null>(null);
  const [needsRead,setNeedsRead] = useState(false);
  const [saved,setSaved] = useState<Receipt|null>(null);
  const [params] = useSearchParams();
  const editing = section!=="115";
  const [redirectChanged,setRedirectChanged] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  const values = draft?.values ?? {};
  const dirty = Object.keys(values).length>0;
  useUnsavedChanges(dirty);
  const stale = dirty && draft!.revision!==snapshot.revision;
  const pending = saved && saved.revision>snapshot.revision ? saved : snapshot;
  const fields = sections[section];
  const canWrite = fields.some(key => editable(key,snapshot.fields[key]));
  const change = (key:string, value:Changes[string]|undefined) => {
    if (!editable(key,snapshot.fields[key])) return;
    action.clearFeedback();
    setDraft(old => {
      const next = {...old?.values};
      const field = snapshot.fields[key];
      if (value === undefined || (field && !concealed(key,field) && value === field.value) || (value===null && field?.state==="cleared")) delete next[key];
      else next[key] = value;
      return Object.keys(next).length ? {revision:old?.revision ?? snapshot.revision,values:next} : null;
    });
  };
  const refresh = async () => {
    const fresh = await client.fetchQuery({queryKey,queryFn:({signal})=>readSettings(client,signal),staleTime:0});
    if (!revisioned(fresh)) throw new Error("配置版本未能核对，请刷新。");
    return fresh;
  };
  const discard = () => {setDraft(null);markFormSaved(form.current);action.clearFeedback();};
  const save = (e:FormEvent) => {
    e.preventDefault();
    if (!draft || !dirty || stale || needsRead || action.busy || invalidValue || boundIssue) return;
    const changes = draft.values;
    void action.run(async()=>{
      let result:Receipt;
      try {
        result = await patch<Receipt>(endpoint, { expectedRevision:draft.revision, changes });
        if (!Number.isSafeInteger(result.revision) || !Array.isArray(result.restartRequiredKeys)) throw new Error("保存回执不完整，请重新读取后核对。");
      } catch(err) {
        if (!(err instanceof ApiError) || err.status===409 || err.status>=500) setNeedsRead(true);
        throw err;
      }
      setSaved(result);setDraft(null);markFormSaved(form.current);
      try {const latest=await refresh(); if(latest.revision<result.revision)throw new Error();} catch {setNeedsRead(true); throw new Error(`已保存版本 ${result.revision}，但未能重新读取，请刷新核对。`);}
      if ("redirectBaseURL" in changes) setRedirectChanged(true);
      onSaved?.();
      return result;
    },"已保存");
  };
  const reload = () => {void action.run(async()=>{
    const fresh = await refresh();
    setNeedsRead(false);
    // Never silently rebase an older edit. Review the new values first.
    if (draft && fresh.revision!==draft.revision) return;
    setSaved(null);
  });};
  const boundIssue = section==="telegram" && dirty && (!Object.hasOwn(values,"telegramAPIId") || !Object.hasOwn(values,"telegramAPIHash") || (values.telegramAPIId===null)!==(values.telegramAPIHash===null))
    ? "API ID 和 Hash 需一起填写或一起清除。" : "";
  const invalidValue=Object.values(values).some(v=>typeof v==="string" && !v.trim());
  const secret = (key:string,f:Field) => <div className="config-secret">
    <span>{values[key]===null ? "保存后清除" : f.configured?"已配置":"未配置"}</span>
    {Object.hasOwn(values,key) && values[key]!==null ? <Input aria-label={labels[key]} autoComplete="new-password" spellCheck={false} type="password" value={String(values[key])} onChange={e=>change(key,e.target.value)} /> :
      <Button type="button" variant="outline" size="sm" onClick={()=>change(key,"")} aria-label={`${f.configured?"更换":"填写"}${labels[key]}`}>{f.configured?"更换":"填写"}</Button>}
    {Object.hasOwn(values,key) && <Button variant="ghost" type="button" size="sm" onClick={()=>change(key,undefined)} aria-label={`撤销${labels[key]}修改`}>撤销</Button>}
    {f.configured && values[key]!==null && <Button variant="ghost" type="button" size="sm" aria-label={`清除${labels[key]}`} onClick={()=>confirm.ask({title:`清除${labels[key]}？`,message:"保存后，这项凭据将不再可用。",confirmLabel:"标记清除",danger:true,onConfirm:()=>change(key,null)})}>清除</Button>}
  </div>;
  const row = (key:string):ReactNode => {
    const f = snapshot.fields[key], label=labels[key], id="setting-"+key;
    const priv = !f || concealed(key,f);
    const state = !f || !f.supported ? "本版不支持" : snapshot.restartRequiredKeys.includes(key) ? "重启后生效" : f.state==="cleared" ? "已清除" : sourceLabels[f.source] ?? "";
    const current = Object.hasOwn(values,key)?values[key]:f?.value;
    const opts=choices(key);
    return <div className="config-setting" key={key}>
      <div className="config-setting-caption"><span id={id}>{label}</span>{state && <small>{state}</small>}</div>
      {!f || !editable(key,f) ? <span className="muted">{priv ? (f?.configured ? "已配置" : "未配置") : readable(key,f.value)}</span>
      : priv ? secret(key,f)
      : typeof f.value==="boolean" ? <NativeSelect aria-labelledby={id} value={String(current ?? false)} onChange={e=>change(key,e.target.value==="true")}><option value="false">关闭</option><option value="true">开启</option></NativeSelect>
      : opts ? <NativeSelect aria-labelledby={id} value={String(current??"")} onChange={e=>change(key,e.target.value)}>{!Object.hasOwn(opts,String(current)) && <option value={String(current??"")}>{readable(key,current)}</option>}{Object.entries(opts).map(([v,text])=><option key={v} value={v}>{text}</option>)}</NativeSelect>
      : <Input aria-labelledby={id} value={current===null?"":String(current??"")} type={typeof f.value==="number"?"number":"text"} min={typeof f.value==="number"?0:undefined} onChange={e=>change(key,e.target.value===""?"":typeof f.value==="number"?Number(e.target.value):e.target.value)} />}
      {f && editable(key,f) && !priv && typeof current==="string" && current==="" && values[key]==="" && <Button variant="outline" type="button" size="sm" onClick={()=>change(key,null)}>使用默认值</Button>}
      {!priv && values[key]===null && <small>保存后使用默认值</small>}
    </div>;
  };
  const probe = section==="pansou" ? {path:"pansou", label:"检查当前连接", keys:["pansouToken","pansouAPIAddress"]} : section==="network" ? {path:"tmdb", label:"检查 TMDB 连接", keys:["httpProxy","tmdbAPIBaseURL","tmdbAPIKey","tmdbUseProxy"]} : null;
  const configured = Object.hasOwn(snapshot.fields, "pan115Cookie") ? snapshot.fields.pan115Cookie?.configured : undefined;
  const content = <><div className="panel-head"><h2>{titles[section]}</h2></div>
    {section==="115" && <>{typeof configured === "boolean" ? <DriveFacts configured={configured}/> :
      <div role="alert"><p>登录凭据：未核实</p>{onRead && <Button type="button" variant="outline" disabled={reading} onClick={onRead}>重新读取配置</Button>}</div>}<p className="form-hint">此处只显示登录状态。已有凭据会保留；恢复旧账号需核对原部署的账号绑定后迁入。</p></>}
    {editing && <form className="persistent-config-form" onSubmit={save} ref={form}>
      <fieldset disabled={action.busy || needsRead}><legend className="sr-only">{titles[section]}设置</legend>
        {fields.map(row)}</fieldset>
      {section==="paths" && <p className="form-hint">这里只修改应用路径。端口和 NAS 目录挂载仍在 Docker 中设置。</p>}
      {boundIssue && <p role="status">{boundIssue}</p>}
      <p className="config-revision">已保存配置 #{pending.revision} · 运行配置 #{pending.effectiveRevision}{pending.restartRequiredKeys.length>0 && ` · ${pending.restartRequiredKeys.length} 项待重启`}</p>
      {stale && <p role="alert">配置已在其他页面修改。请放弃草稿，核对新值后再编辑。</p>}
      {needsRead && <Button type="button" variant="outline" disabled={action.busy} onClick={reload}>重新读取配置</Button>}
      {canWrite && <div className="button-row"><Button type="submit" disabled={!dirty || stale || needsRead || action.busy || invalidValue || Boolean(boundIssue)}>{action.busy?"处理中…":"保存设置"}</Button>
        {dirty && <Button variant="ghost" type="button" disabled={action.busy} onClick={discard}>放弃修改</Button>}
      </div>}
    </form>}
    <ActionNotice feedback={action.feedback}/>{confirm.element}
    {probe && <Button type="button" variant="outline" disabled={dirty || needsRead || action.busy || snapshot.restartRequiredKeys.some(k=>probe.keys.includes(k))} onClick={()=>void action.run(async()=>{
      const result=await post<{status:string;message?:string}>(endpoint+"/test/"+probe.path,{});
      if(result?.status!=="ok") throw new Error(result?.message||"连接检查未通过");
      return result.message||"服务可达";
    },message=>message)}>{probe.label}</Button>}
    {section==="paths" && redirectChanged && <p>已写入的 STRM 不会自动更新。<Link to="/system/maintenance">查看维护操作</Link></p>}
    {section==="paths" && params.get("return")==="manual-import" && <Link to="/library/import">返回人工入库</Link>}
  </>;
  return embedded?<section>{content}</section>:<CardSection>{content}</CardSection>;
}
