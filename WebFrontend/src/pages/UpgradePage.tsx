import { createRequestId } from "../requestId";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Empty, PageHeader, useConfirm } from "../components/UI";
import { upgradeLabels } from "../uiLabels";
import type { components } from "../generated/api";
import "./upgrade.css";

type Policy = components["schemas"]["Policy"];
type Asset = {linked?:boolean;versionId:string;id:string;path:string;identity:{kind:"movie"|"tv";tmdb_id:number;season:number|null};ownership:string};
type Row = {id:string;path?:string;state:string;version:number;reason?:string;policy?:Policy;enabled?:number;
  created_at?:string;due_at?:string;run_id?:string;size?:number;files?:number;tasks?:number;items?:number};
type Item = {before?:Spec;after?:Spec;ownership?:string;source?:string;signature?:string;resource_id?:string;id:string;path:string;candidate:string|null;file_id:string;version_id:string;reason:string;state:string;stale:number};
type Spec = {resolution?:number;depth?:number;dynamic?:string;codec?:string;audio?:string};
const summary=(s?:Spec)=>[s?.resolution && s.resolution+"p",s?.dynamic,s?.depth && s.depth+" bit",s?.codec,s?.audio].filter(Boolean).join(" · ") || "规格待核验";
type Run = {acquisitionEnabled:boolean;id:string;version:number;writesEnabled:boolean;rule_id:string|null;items:Item[];state:string};
const tabs = [["upgrade-assets","新建"],["upgrade-rules","长期规则"],["upgrade-runs","执行记录"],["transfers","获取批次"],
  ["cloud-files","云端文件"],["reviews","待确认"],["recycle-entries","待回收"]];
const base = "/api/v1/";
const label = (value:string) => upgradeLabels[value] || "需关注";
const workKey = (a:Asset) => a.identity.kind+"-"+a.identity.tmdb_id;
const workName = (a:Asset) => a.path.split("/").filter(Boolean).slice(-3, -2)[0] || a.path;
const command = (version=0) => ({version,operationId:createRequestId()});

export default function UpgradePage(){
  const confirmation=useConfirm();
  const [params] = useSearchParams();
  const [work,setWork] = useState(params.get("work") || "");
  const [tab,setTab] = useState("upgrade-assets");
  const [offset,setOffset] = useState(0);
  const [season,setSeason] = useState("");
  const [ids,setIds] = useState<string[]>([]);
  const [resolution,setResolution] = useState<720|1080|2160>(2160);
  const [acquire,setAcquire] = useState(false);
  const [hours,setHours] = useState(24);
  const [depth,setDepth] = useState("");
  const [dynamic,setDynamic] = useState("");
  const [run,setRun] = useState("");
  const [selection,setSelection] = useState<Item[]>([]);
  const client = useQueryClient();
  const assets = useQuery({queryKey:["upgrade","assets"],queryFn:()=>api<Asset[]>(base+"upgrade-assets")});
  const works = new Map((assets.data || []).map(a=>[workKey(a),a]));
  const current=works.get(work);
  const members=(assets.data || []).filter(a=>workKey(a)===work);
  const matches=members.filter(a=>!season || a.identity.season===Number(season));
  const list = useQuery({queryKey:["upgrade",tab,offset],enabled:tab!=="upgrade-assets",
    queryFn:()=>api<Row[]>(base+tab+"?offset="+offset)});
  const preview = useQuery({queryKey:["upgrade","detail",run],enabled:!!run,
    queryFn:()=>api<Run>(base+"upgrade-runs/"+run),refetchInterval:q=>q.state.data?.state==="authorized" || q.state.data?.items.some(i=>i.state==="acquiring")?5000:false});
  const action=useMutation({
    mutationFn:({url,body,method="POST"}:{url:string;body?:object;method?:string})=>
      api<{id:string;state?:string}>(base+url,{method,body:body?JSON.stringify(body):undefined}),
    onSuccess:(response,{url})=>{
      setSelection([]);
      if(url==="upgrade-runs"){setTab("upgrade-runs");setRun(response.id);}
      if(url==="upgrade-rules")setTab("upgrade-rules");
      void client.invalidateQueries({queryKey:["upgrade"]});
    },
  });
  const send=(url:string,body?:object,method?:string)=>action.mutate({url,body,method});
  const policy=current && {kind:current.identity.kind,tmdbId:current.identity.tmdb_id,season:season?Number(season):null,
    resolution,depth:depth?Number(depth):null,dynamic:dynamic?[dynamic]:[],hours,autoAcquire:acquire};
  const result=preview.data;
  const busy=action.isPending;
  const error=action.error || assets.error || list.error || preview.error;
  return <div className="upgrade-center">
    <PageHeader title="洗版中心"/>{confirmation.element}
    <div className="button-row work-tabs">{tabs.map(([id,name])=><button key={id} aria-pressed={id===tab}
      className={id===tab?"is-current":""} onClick={()=>{setTab(id);setRun("");setOffset(0);setSelection([]);action.reset();}}>{name}</button>)}</div>
    {error && <p role="alert">{error.message}</p>}
    {action.isSuccess && <p role="status">{action.data.state?label(action.data.state):"操作已记录"}</p>}
    {(assets.isLoading || list.isLoading || preview.isLoading) && <p role="status">正在加载…</p>}
    {tab==="upgrade-assets" && assets.data && <section className="panel">
      {!works.size?<Empty>暂无可核验的媒体资产</Empty>:<>
        <h2>选择已入库作品</h2>
        <div className="upgrade-fields">
          <label>作品<select value={work} onChange={e=>{setWork(e.target.value);setIds([]);setSeason("");}}>
            <option value="">请选择</option>{[...works].map(([k,a])=><option key={k} value={k}>{workName(a)} · {a.identity.tmdb_id}</option>)}
          </select></label>
          {current?.identity.kind==="tv" && <label>季<select value={season} onChange={e=>{setSeason(e.target.value);setIds([]);}}>
            <option value="">全剧</option>{[...new Set(members.map(a=>a.identity.season))].map(n=><option key={n} value={String(n)}>第 {n} 季</option>)}</select></label>}
          <label>目标分辨率<select value={resolution} onChange={e=>setResolution(Number(e.target.value) as typeof resolution)}>
            {[720,1080,2160].map(n=><option key={n} value={n}>{n}p</option>)}</select></label>
          <label>动态范围<select value={dynamic} onChange={e=>setDynamic(e.target.value)}><option value="">不限</option>
            {["SDR","HDR","DV"].map(v=><option key={v}>{v}</option>)}</select></label>
          <label>最低位深<select value={depth} onChange={e=>setDepth(e.target.value)}><option value="">不限</option>
            {[8,10,12].map(n=><option key={n} value={n}>{n} bit</option>)}</select></label>
          <label>检查间隔<select value={hours} onChange={e=>setHours(Number(e.target.value))}>
            {[6,12,24,72].map(n=><option key={n} value={n}>{n} 小时</option>)}</select></label>
        </div>
        {matches.filter(a=>a.linked===false).map(a=><div className="upgrade-row" key={a.id}><div>{a.path}</div>
          <button disabled={busy} onClick={()=>send("upgrade-assets/"+a.id+"/verify?versionId="+encodeURIComponent(a.versionId))}>核验原文件</button></div>)}
        {matches.length>1 && <details><summary>手动指定范围 · {ids.length || matches.length} 项</summary>
          {matches.map(a=><label className="upgrade-choice" key={a.id}><input type="checkbox" checked={ids.includes(a.id)}
            onChange={e=>setIds(e.target.checked?[...ids,a.id]:ids.filter(id=>id!==a.id))}/>{a.path}</label>)}</details>}
        <label className="upgrade-choice"><input type="checkbox" checked={acquire} onChange={e=>setAcquire(e.target.checked)}/>允许长期规则自动获取更优资源</label>
        <p className="muted">预览不会下载。长期检查仅在服务启用相应权限后获取文件或替换系统版本。</p>
        <div className="button-row">
          <button className="primary" disabled={busy||!current} onClick={()=>send("upgrade-runs",{...command(),policy,assets:ids})}>预览洗版</button>
          <button disabled={busy||!current||!!ids.length} onClick={()=>send("upgrade-rules",{...command(),enabled:true,policy})}>启用长期检查</button>
        </div>
      </>}
    </section>}
    {run && result && <section className="panel">
      <h2>{label(result.state)} · {result.items.length} 项</h2>
      {!result.writesEnabled && <p className="muted">当前仅可核对候选，替换已暂停。</p>}
      {result.items.map(i=><div className="upgrade-row" key={i.id}>
        <div>{i.path}<p>{summary(i.before)} → {summary(i.after)}</p><p className="muted">{i.candidate || i.source || label(i.reason)}</p></div>
        <span>{i.stale?"版本已变化":label(i.state==="review"?i.reason:i.state)}</span>
        {result.acquisitionEnabled && result.state==="preview" && !result.rule_id && i.signature && i.state==="search" && !i.stale &&
          <button disabled={busy} onClick={()=>{
            const group=result.items.filter(v=>v.resource_id===i.resource_id && !v.stale && v.state==="search");
            confirmation.ask({title:"获取资源",message:`获取完整资源包「${i.source}」，供 ${group.length} 项核验。替换需要单独确认。`,confirmLabel:"获取资源",
              onConfirm:()=>send("upgrade-runs/"+run+"/acquire",{...command(result.version),items:Object.fromEntries(group.map(v=>[v.id,v.signature]))})});
          }}>获取资源</button>}
        {result.writesEnabled && result.state==="preview" && !result.rule_id && i.candidate && !i.stale && i.state==="review" &&
          <label><input type="checkbox" checked={selection.includes(i)} onChange={e=>setSelection(e.target.checked?[...selection,i]:selection.filter(v=>v.id!==i.id))}/>选择</label>}
      </div>)}
      <div className="button-row">
        {!!selection.length && <button disabled={busy} onClick={()=>{
          confirmation.ask({title:"确认洗版",message:`替换所选 ${selection.length} 个版本？其中 ${selection.filter(i=>i.ownership!=="system").length} 项属于用户或来源未知，确认后仅替换播放入口并保留原文件。系统旧文件保护 7 天。`,onConfirm:()=>
            send("upgrade-runs/"+run+"/confirm",{...command(result.version),items:selection.map(i=>({id:i.id,fileId:i.file_id,versionId:i.version_id,confirmOwned:i.ownership!=="system"}))})});
        }}>确认洗版</button>}
        {result.state==="preview" && <button disabled={busy} onClick={()=>send("upgrade-runs/"+run+"/cancel",command(result.version))}>取消计划</button>}
      </div>
    </section>}
    {tab!=="upgrade-assets" && list.data && <section className="panel">
      {!list.data.length && <Empty>暂无记录</Empty>}
      {list.data.map(row=>{
        const url=tab+"/"+row.id;
        const p=row.policy;
        const asset=p && works.get(p.kind+"-"+p.tmdbId);
        return <div className="upgrade-row" key={row.id}>
          <div>{row.path || (p?(asset?workName(asset):"TMDB "+p.tmdbId):row.created_at?new Date(row.created_at).toLocaleString():row.id)}
            <p className="muted">{p && `${p.resolution || ""}p · 每 ${p.hours} 小时`}
              {row.size!==undefined && (row.size/1024/1024).toFixed(1)+" MB"}
              {row.files!==undefined && `${row.files} 个文件 · ${row.tasks} 个任务`}
              {row.items!==undefined && `${row.items} 项`}
              {row.due_at && "保护至 "+new Date(row.due_at).toLocaleString()}</p></div>
          <span>{p?(row.enabled?"已启用":"已暂停"):label(row.reason||row.state)}</span>
          <div className="button-row">
            {p && <><button disabled={busy} onClick={()=>send(url,{...command(row.version),policy:p,enabled:!row.enabled},"PATCH")}>{row.enabled?"暂停":"启用"}</button>
              {!!row.enabled && <button disabled={busy} onClick={()=>send(url+"/check",command(row.version))}>立即检查</button>}
              <button disabled={busy} onClick={()=>{confirmation.ask({title:"停止规则",message:"停止此规则并保留历史？",onConfirm:()=>send(url,command(row.version),"DELETE")});}}>停止</button></>}
            {(tab==="upgrade-runs" || row.run_id) && <button onClick={()=>{setSelection([]);setRun(row.run_id||row.id);}}>查看计划</button>}
            {tab==="transfers" && <button disabled={busy} onClick={()=>send(url+"/recheck")}>重新核对</button>}
            {tab==="cloud-files" && <button disabled={busy} onClick={()=>send(url+"/verify")}>核验文件</button>}
            {tab==="recycle-entries" && row.state==="protected" && <>
              <button disabled={busy} onClick={()=>send(url+"/keep",command(row.version))}>保留文件</button>
              <button disabled={busy} onClick={()=>{confirmation.ask({title:"恢复旧版",message:"恢复 "+row.path+" 并暂停该作品的洗版规则？",onConfirm:()=>send(url+"/restore",command(row.version))});}}>恢复旧版</button></>}
          </div>
        </div>;
      })}
      {["transfers","cloud-files"].includes(tab) && <div className="button-row">
        <button disabled={!offset} onClick={()=>setOffset(offset-100)}>上一页</button>
        <button disabled={list.data.length<100} onClick={()=>setOffset(offset+100)}>下一页</button></div>}
    </section>}
  </div>;
}
