import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Empty, PageHeader, useConfirm } from "../components/UI";
import { upgradeLabels } from "../uiLabels";
import { createRequestId } from "../requestId";
import type { components } from "../generated/api";
import "./upgrade.css";

type Policy = components["schemas"]["Policy"];
type Asset = {id:string;path:string;identity:{kind:"movie"|"tv";tmdb_id:number;season:number|null};ownership:string};
type Row = {id:string;path?:string;state:string;version:number;reason?:string;policy?:Policy;enabled?:number;
  created_at?:string;due_at?:string;run_id?:string;size?:number;files?:number;tasks?:number;items?:number};
type FileSpecs = {resolution?:number|null; depth?:number|null; dynamic?:string|null; codec?:string|null; audio?:string|null};
type Option = {fileId:string; path:string; size:number; specs:FileSpecs; reason:string; selectable:boolean};
type CurrentVersion = {path:string; specs:FileSpecs; size:number|null; ownership:string};
type Item = {id:string;path:string;candidate:string|null;file_id:string;version_id:string;reason:string;state:string;stale:number;
  current?:CurrentVersion|null; options?:Option[]};
type Selection = {id:string;fileId:string;versionId:string;confirmOwned:boolean};
type Run = {id:string;version:number;writesEnabled:boolean;rule_id:string|null;items:Item[];state:string};
const tabs = [["upgrade-assets","新建"],["upgrade-rules","长期规则"],["upgrade-runs","执行记录"],["transfers","获取批次"],
  ["cloud-files","云端文件"],["reviews","待确认"],["recycle-entries","待回收"]];
const base = "/api/v1/";
const label = (value:string) => upgradeLabels[value] || "需关注";
const workKey = (a:Asset) => a.identity.kind+"-"+a.identity.tmdb_id;
const workName = (a:Asset) => a.path.split("/").filter(Boolean).slice(-3, -2)[0] || a.path;
const command = (version=0) => ({version,operationId:createRequestId()});
const describeSpecs = (file: {specs:FileSpecs;size:number|null}) => {
  const spec = file.specs;
  const values = [spec.resolution ? `${spec.resolution}p` : null, spec.dynamic, spec.depth ? `${spec.depth} bit` : null, spec.codec, spec.audio].filter(Boolean);
  const size = file.size ? `${(file.size / 1024 / 1024).toFixed(0)} MB` : "大小未知";
  return [values.length ? values.join(" · ") : "文件名未提供规格", size].join(" · ");
};

function CatalogCandidates({ runId, itemId }: { runId:string; itemId:string }) {
  const [open, setOpen] = useState(false);
  const search = useQuery({
    queryKey: ["upgrade", "catalog", runId, itemId], enabled: open,
    queryFn: () => api<{items:Array<{title:string; source:string; specs:FileSpecs; reason:string}>}>(
      base + "upgrade-runs/" + encodeURIComponent(runId) + "/items/" + encodeURIComponent(itemId) + "/catalog-candidates",
    ),
    retry: false, refetchOnWindowFocus: false,
  });
  return <details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>查看资源库候选</summary>
    <p className="muted">只查已收录的来源，不下载。下面的规格是标题预估，不能用于直接替换。</p>
    {search.isPending && open && <p role="status">正在查询资源库…</p>}
    {search.error && <p role="alert">{search.error.message}</p>}
    {search.data && (search.data.items.length ? <ul>
      {search.data.items.map((option, index) => <li key={option.title + index}>
        {option.title} · {option.source || "未知来源"} · {label(option.reason)}
        <p className="muted">{describeSpecs({ ...option, size: null })}</p>
      </li>)}
    </ul> : <p>未找到身份及规格可供核对的来源。</p>)}
  </details>;
}

export default function UpgradePage(){
  const confirmation=useConfirm();
  const [params] = useSearchParams();
  const [work,setWork] = useState(params.get("work") || "");
  const [tab,setTab] = useState("upgrade-assets");
  const [offset,setOffset] = useState(0);
  const [season,setSeason] = useState("");
  const [ids,setIds] = useState<string[]>([]);
  const [resolution,setResolution] = useState<720|1080|2160>(2160);
  const [hours,setHours] = useState(24);
  const [depth,setDepth] = useState("");
  const [dynamic,setDynamic] = useState("");
  const [run,setRun] = useState("");
  const [selection,setSelection] = useState<Selection[]>([]);
  const client = useQueryClient();
  const assets = useQuery({queryKey:["upgrade","assets"],queryFn:()=>api<Asset[]>(base+"upgrade-assets")});
  const works = new Map((assets.data || []).map(a=>[workKey(a),a]));
  const current=works.get(work);
  const members=(assets.data || []).filter(a=>workKey(a)===work);
  const matches=members.filter(a=>!season || a.identity.season===Number(season));
  const list = useQuery({queryKey:["upgrade",tab,offset],enabled:tab!=="upgrade-assets",
    queryFn:()=>api<Row[]>(base+tab+"?offset="+offset)});
  const preview = useQuery({queryKey:["upgrade","detail",run],enabled:!!run,
    queryFn:()=>api<Run>(base+"upgrade-runs/"+run),refetchInterval:q=>q.state.data?.state==="authorized"?5000:false});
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
    resolution,depth:depth?Number(depth):null,dynamic:dynamic?[dynamic]:[],hours,autoAcquire:false};
  const result=preview.data;
  const busy=action.isPending;
  const confirmed = selection.filter(picked => result?.items.some(i => (
    i.id === picked.id && i.version_id === picked.versionId && !i.stale &&
    i.options?.some(option => option.fileId === picked.fileId && option.selectable) &&
    (i.current?.ownership === "system" || (i.current?.ownership === "user" && picked.confirmOwned))
  )));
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
        {matches.length>1 && <details><summary>手动指定范围 · {ids.length || matches.length} 项</summary>
          {matches.map(a=><label className="upgrade-choice" key={a.id}><input type="checkbox" checked={ids.includes(a.id)}
            onChange={e=>setIds(e.target.checked?[...ids,a.id]:ids.filter(id=>id!==a.id))}/>{a.path}</label>)}</details>}
        <p className="muted">预览只比较已获取文件。长期规则按作品或季检查，内部验证期间不自动下载或替换。</p>
        <div className="button-row">
          <button className="primary" disabled={busy||!current} onClick={()=>send("upgrade-runs",{...command(),policy,assets:ids})}>预览洗版</button>
          <button disabled={busy||!current||!!ids.length} onClick={()=>send("upgrade-rules",{...command(),enabled:true,policy})}>启用长期检查</button>
        </div>
      </>}
    </section>}
    {run && result && <section className="panel">
      <h2>{label(result.state)} · {result.items.length} 项</h2>
      {!result.writesEnabled && <p className="muted">当前仅可核对候选，替换已暂停。</p>}
      {result.items.map(i => {
        const options = i.options || [];
        const selected = selection.find(v => v.id === i.id);
        const canChoose = result.writesEnabled && result.state === "preview" && !result.rule_id && !i.stale && i.state === "review";
        return <div className="upgrade-row" key={i.id}>
          <div>{i.path}<p className="muted">{i.candidate || label(i.reason)}</p>
            {i.current && options.length > 0 && <details>
              <summary>对比当前版本和 {options.length} 个候选</summary>
              <p className="muted">规格来自文件名，尚未核验视频轨道。不确定的属性不视为降级或升级。</p>
              <p>当前版本：{describeSpecs(i.current)}</p>
              <ul>{options.map(option => <li key={option.fileId}>
                <span>{option.path} · {label(option.reason)}</span>
                <p className="muted">{describeSpecs(option)}</p>
              </li>)}</ul>
            </details>}
            {result.state === "preview" && !result.rule_id && !i.stale && ["search", "review"].includes(i.state) &&
              <CatalogCandidates key={i.id} runId={result.id} itemId={i.id} />}
          </div>
          <span>{i.stale ? "版本已变化" : label(i.reason)}</span>
          {canChoose && options.some(option => option.selectable) && <div className="upgrade-fields">
            <label>选择候选版本<select value={selected?.fileId || ""} disabled={busy} onChange={e => {
              const fileId = e.target.value;
              setSelection(previous => [
                ...previous.filter(v => v.id !== i.id),
                ...(fileId ? [{ id: i.id, versionId: i.version_id, fileId, confirmOwned: false }] : []),
              ]);
            }}>
              <option value="">不替换</option>
              {options.filter(option => option.selectable).map(option => <option value={option.fileId} key={option.fileId}>{option.path}</option>)}
            </select></label>
            {selected && i.current?.ownership === "user" && <label>
              <input type="checkbox" checked={selected.confirmOwned} disabled={busy} onChange={e => {
                const confirmOwned = e.target.checked;
                setSelection(previous => previous.map(v => v.id === i.id ? { ...v, confirmOwned } : v));
              }} /> 允许替换播放入口，保留我提供的旧文件
            </label>}
          </div>}
        </div>;
      })}
      <div className="button-row">
        {result.writesEnabled && result.state === "preview" && confirmed.length > 0 && <button disabled={busy} onClick={()=>{
          confirmation.ask({title:"确认洗版",message:`替换所选 ${confirmed.length} 个版本？系统旧文件保护 7 天，你提供的旧文件不会自动回收。`,onConfirm:()=>
            send("upgrade-runs/"+run+"/confirm",{...command(result.version),items:confirmed})});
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
