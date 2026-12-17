import { ReviewNextLink } from "../components/ReviewNextLink";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, Navigate, useLocation, useSearchParams } from "react-router-dom";
import { api, ApiError } from "../api";
import { Empty, PageHeader, useConfirm } from "../components/UI";
import { upgradeLabels } from "../uiLabels";
import { createRequestId } from "../requestId";
import type { components } from "../generated/api";
import { RuleCheckReceipt, UpgradeHistory } from "./UpgradeHistory";
import { UpgradeBatchAcquisition } from "./UpgradeBatchAcquisition";
import { UpgradeTrackCheck } from "./UpgradeTrackCheck";
import "./upgrade.css";

type Policy = components["schemas"]["Policy"];
type Capabilities = {automaticAcquisition:boolean;automaticReplacement:boolean};
type Asset = {id:string;versionId?:string;bindingVersion?:number;hasReceipt?:boolean;path:string;identity:{kind:"movie"|"tv";tmdb_id:number;season:number|null};ownership:string};
type Row = {id:string;path?:string;state:string;version:number;reason?:string;policy?:Policy;enabled?:number;
  created_at?:string;due_at?:string;run_id?:string;size?:number;files?:number;tasks?:number;items?:number};
type FileSpecs = {resolution?:number|null; depth?:number|null; dynamic?:string|null; codec?:string|null; audio?:string|null};
type Option = {fileId:string; path:string; size:number; specs:FileSpecs; reason:string; selectable:boolean; evidence?:string};
type CurrentVersion = {path:string; specs:FileSpecs; size:number|null; ownership:string; evidence?:string};
type Acquisition = {id:string;state:"authorized"|"observe_only"|"candidate"|"review"|"blocked"|"cancelled"};
type AcquisitionTicket = components["schemas"]["AcquisitionTicket"];
type AcquisitionConsent = components["schemas"]["AcquisitionConsent"];
type CatalogOption = {title:string;source:string;specs:FileSpecs;reason:string;resourceId?:string;canCheckFile?:boolean};
type Item = {id:string;asset_id:string;path:string;candidate:string|null;file_id:string;version_id:string;reason:string;state:string;stale:number;
  deliveries?:{committedAt:string;newVersion:string;isCurrent:number;oldFileState:string|null;oldOwnership:string|null;protectedUntil:string|null}[];
  current?:CurrentVersion|null; options?:Option[]; acquisitions?:Acquisition[]; cancellablePlanVersion?:number|null};
type Selection = {id:string;fileId:string;versionId:string;confirmOwned:boolean};
type Run = {id:string;version:number;writesEnabled:boolean;acquisitionEnabled?:boolean;trackInspectionEnabled?:boolean;policy:Policy;
  rule_id:string|null;items:Item[];state:string;
  catalogReview?: {total:number;completedAt:string;needsReview:{id:string;title:string}[]} | null};

const liveAcquisition = (a:Acquisition) => a.state === "authorized" || a.state === "observe_only";
const acquisitionCopy: Record<Acquisition["state"],string> = {
  authorized:"已授权获取，等待处理。原版保留。",
  observe_only:"正在核对原请求，不会再次提交。原版保留。",
  candidate:"已核对候选，原版未替换。",
  review:"文件已接收，分集证据待核对。原版未替换。",
  blocked:"文件或核对依据已变化，未提交获取。",
  cancelled:"已取消获取。",
};
const tabs = [["upgrade-assets","手动洗版"],["upgrade-rules","长期规则"],["upgrade-runs","执行记录"]];
const legacyStorage:Record<string,string>={"cloud-files":"files","recycle-entries":"recycle",transfers:"transfers"};
const base = "/api/v1/";
const label = (value:string) => upgradeLabels[value] || "需关注";
const workKey = (a:Asset) => a.identity.kind+"-"+a.identity.tmdb_id;
const workName = (a:Asset) => a.path.split("/").filter(Boolean).slice(-3, -2)[0] || a.path;
const command = (version=0) => ({version,operationId:createRequestId()});
const describeEvidence = (source?:string) => source === "inspected_tracks" ? "已核验视频轨道"
  : source === "conflicting_tracks" ? "轨道证据冲突，需重新核对" : "来自文件名，未核验视频轨道";
const describeSize = (size:number|null) => size ? `${(size / 1024 / 1024).toFixed(0)} MB` : "大小未知";
const describeSpecs = (file: {specs:FileSpecs;size:number|null}) => {
  const spec = file.specs;
  const values = [spec.resolution ? `${spec.resolution}p` : null, spec.dynamic, spec.depth ? `${spec.depth} bit` : null, spec.codec, spec.audio].filter(Boolean);
  const size = describeSize(file.size);
  return [values.length ? values.join(" · ") : "文件名未提供规格", size].join(" · ");
};

function CatalogCandidates({ runId, itemId, version, enabled, acquisition }: {
  runId:string; itemId:string; version:number; enabled:boolean; acquisition?:Acquisition;
}) {
  const [open, setOpen] = useState(false);
  const [resource, setResource] = useState("");
  const [ticket, setTicket] = useState<AcquisitionTicket | null>(null);
  const [consent, setConsent] = useState<AcquisitionConsent | null>(null);
  const queryClient = useQueryClient();
  const prefix = base + "upgrade-runs/" + encodeURIComponent(runId) + "/items/" + encodeURIComponent(itemId);
  const runKey = ["upgrade", "detail", runId];
  const search = useQuery({
    queryKey: ["upgrade", "catalog", runId, itemId], enabled: open,
    queryFn: () => api<{items:CatalogOption[]}>(prefix + "/catalog-candidates"),
    retry: false, refetchOnWindowFocus: false,
  });
  const prepare = useMutation({
    mutationFn: (resourceId:string) => api<AcquisitionTicket>(prefix + "/acquisition-preview", {
      method:"POST", body:JSON.stringify({resourceId}),
    }),
    onSuccess: (next) => { setTicket(next); setConsent(null); },
    retry:false,
  });
  const confirm = useMutation({
    mutationFn: (body:AcquisitionConsent) => api<components["schemas"]["AcquisitionAccepted"]>(
      prefix + "/acquisition-confirm", {method:"POST", body:JSON.stringify(body)},
    ),
    onSuccess: (accepted) => {
      setTicket(null);
      setConsent(null);
      queryClient.setQueryData<Run>(runKey, (previous) => previous && {
        ...previous, items:previous.items.map(item => item.id !== itemId ? item : {
          ...item, acquisitions:[accepted, ...(item.acquisitions || []).filter(a => a.id !== accepted.id)],
        }),
      });
      void queryClient.invalidateQueries({queryKey:runKey});
      void queryClient.invalidateQueries({queryKey:["decision-inbox"]});
    },
    onError: () => { void queryClient.invalidateQueries({queryKey:runKey}); },
    retry:false,
  });
  const available = (search.data?.items || []).filter(
    (option): option is CatalogOption & {resourceId:string} => option.canCheckFile === true && !!option.resourceId,
  );
  const retryOriginal = !!consent && !!confirm.error && !(confirm.error instanceof ApiError && confirm.error.status === 409);
  const canPrepare = enabled && (!acquisition || acquisition.state === "blocked" || acquisition.state === "cancelled")
    && !confirm.isSuccess;
  const reset = () => { setTicket(null); setConsent(null); prepare.reset(); confirm.reset(); };
  const confirmTicket = () => {
    if (!ticket) return;
    // An uncertain response retries only this operation ID, never a new transfer.
    const next = consent || {...command(version), previewId:ticket.previewId, confirm:true as const};
    setConsent(next);
    confirm.mutate(next);
  };
  return <details open={open}>
    <summary onClick={event=>{event.preventDefault();setOpen(value=>!value);}}>查看资源库候选</summary>
    <p className="muted">只查已收录的来源，不下载。下面的规格是标题预估，不能用于直接替换。</p>
    {search.isPending && open && <p role="status">正在查询资源库…</p>}
    {search.error && <p role="alert">{search.error.message}</p>}
    {search.data && (search.data.items.length ? <ul>
      {search.data.items.map((option, index) => <li key={option.resourceId || option.title + index}>
        {option.title} · {option.source || "未知来源"} · {label(option.reason)}
        <p className="muted">{describeSpecs({ ...option, size: null })}</p>
      </li>)}
    </ul> : <p>未找到身份及规格可供核对的来源。</p>)}
    {canPrepare && available.length > 0 && <div className="upgrade-acquisition">
      {!ticket && <div className="button-row">
        <label>选择要核对的来源 <select value={resource} disabled={prepare.isPending} onChange={event=>{
          reset();setResource(event.target.value);
        }}>
          <option value="">请选择</option>
          {available.map(option => <option key={option.resourceId} value={option.resourceId}>{option.title} · {option.source}</option>)}
        </select></label>
        <button disabled={!resource || prepare.isPending} onClick={()=>prepare.mutate(resource)}>核对文件</button>
      </div>}
      {prepare.isPending && <p role="status">正在核对分享文件，不提交获取…</p>}
      {prepare.error && <p role="alert">{prepare.error.message}</p>}
      {ticket && <div className="upgrade-ticket">
        <p><strong>{ticket.name}</strong> · {describeSize(ticket.size)}</p>
        <p>只获取这一个文件。保留原版，获取后需重新预览才能替换。</p>
        {confirm.error && <p role="alert">{retryOriginal
          ? "暂未收到授权回执。重试只会查询或确认同一项授权。"
          : "获取预览已失效或来源有待核对，请重新核对文件。"}</p>}
        <div className="button-row">
          {(!confirm.error || retryOriginal) && <button className="primary" disabled={confirm.isPending} onClick={confirmTicket}>
            {retryOriginal ? "核对本次授权" : "获取这个文件，保留原版"}
          </button>}
          {!retryOriginal && <button disabled={confirm.isPending} onClick={reset}>{confirm.error ? "返回重新核对" : "返回"}</button>}
        </div>
        {confirm.isPending && <p role="status">正在确认授权…</p>}
      </div>}
    </div>}
  </details>;
}

export default function UpgradePage(){
  const [params] = useSearchParams();
  const storage=legacyStorage[params.get("view") || ""];
  if(storage && !params.get("run")){
    const next = new URLSearchParams({view:storage});
    const offset = params.get("offset"); if(offset && /^\d+$/.test(offset)) next.set("offset",offset);
    return <Navigate replace to={"/resources?"+next}/>;
  }
  return <UpgradeWorkspace/>;
}

function UpgradeWorkspace(){
  const confirmation=useConfirm();
  const [params,setParams] = useSearchParams();
  const {state} = useLocation();
  const reviewSearch=new URLSearchParams(typeof state?.jobSearch==="string" ? state.jobSearch : "");
  reviewSearch.set("view","reviews");
  const [work,setWork] = useState(params.get("work") || "");
  const run=params.get("run") || "";
  const item=params.get("item") || "";
  const requestedView=params.get("view");
  const tab=run ? "upgrade-runs" : tabs.find(([id])=>id===requestedView)?.[0] || "upgrade-assets";
  const rawOffset=Number(params.get("offset"));
  const offset=Number.isSafeInteger(rawOffset) && rawOffset >= 0 ? rawOffset : 0;
  const openView=(view:string, runId?:string, itemId?:string)=>setParams(previous=>{
    const next=new URLSearchParams(previous);
    next.set("view",view);
    if(view !== tab) { next.delete("offset"); for(const key of ["edge","dir","rule","check","runState"]) next.delete(key); }
    if(runId) next.set("run",runId); else next.delete("run");
    if(itemId) next.set("item",itemId); else next.delete("item");
    return next;
  });
  const history=(rule:string,check?:string)=>setParams(previous=>{
    const next=new URLSearchParams(previous);next.set("view","upgrade-runs");next.set("rule",rule);
    for(const k of ["edge","dir","run","item","runState","check"]) next.delete(k);
    if(check) next.set("check",check);
    return next;
  });
  const [season,setSeason] = useState("");
  const [ids,setIds] = useState<string[]>([]);
  const [pickEpisodes,setPickEpisodes] = useState(false);
  const [resolution,setResolution] = useState<720|1080|2160|"">(2160);
  const [hours,setHours] = useState(24);
  const [automatic,setAutomatic] = useState("review");
  const [excluded,setExcluded] = useState("");
  const [depth,setDepth] = useState("");
  const [dynamic,setDynamic] = useState<string[]>([]);
  const [ruleDraft,setRuleDraft] = useState<Row | "new" | null>(null);
  const [selection,setSelection] = useState<Selection[]>([]);
  const client = useQueryClient();
  const editingRule=tab==="upgrade-rules" && ruleDraft!==null;
  const originalRule=ruleDraft && ruleDraft!=="new" ? ruleDraft : null;
  const assets = useQuery({enabled:tab!=="upgrade-runs",queryKey:["upgrade","assets"],queryFn:()=>api<Asset[]>(base+"upgrade-assets")});
  const capabilities = useQuery({queryKey:["upgrade","capabilities"],
    queryFn:()=>api<Capabilities>(base+"upgrade-capabilities"),enabled:tab==="upgrade-assets" || tab==="upgrade-rules"});
  const canAcquire=capabilities.data?.automaticAcquisition===true;
  const canReplace=capabilities.data?.automaticReplacement===true;
  const works = new Map((assets.data || []).map(a=>[workKey(a),a]));
  const current=works.get(work);
  const members=(assets.data || []).filter(a=>workKey(a)===work);
  const matches=members.filter(a=>!season || a.identity.season===Number(season));
  const validIds=ids.filter(id=>matches.some(asset=>asset.id===id));
  const scopeMode=pickEpisodes ? "selected" : season ? "season" : "all";
  const canPreview=!!current && matches.length > 0
    && (!pickEpisodes || (validIds.length > 0 && validIds.length === ids.length));
  const list = useQuery({queryKey:["upgrade",tab,offset],enabled:tab==="upgrade-rules",
    queryFn:()=>api<Row[]>(base+tab+"?offset="+offset)});
  const preview = useQuery({queryKey:["upgrade","detail",run],enabled:!!run,
    queryFn:()=>api<Run>(base+"upgrade-runs/"+run),refetchInterval:q=>q.state.data?.state==="authorized" ||
      q.state.data?.items.some(item=>item.acquisitions?.some(liveAcquisition)) ? 5000:false});
  const action=useMutation({
    mutationFn:({url,body,method="POST"}:{url:string;body?:object;method?:string})=>
      api<{id:string;state?:string}>(base+url,{method,body:body?JSON.stringify(body):undefined}),
    onSuccess:async (response,{url,method})=>{
      setSelection([]);
      if(url==="upgrade-runs" && response.id) openView("upgrade-runs", response.id);
      if(url==="upgrade-rules" || (url.startsWith("upgrade-rules/") && method==="PATCH")) setRuleDraft(null);
      await Promise.all([client.invalidateQueries({queryKey:["upgrade"]}),client.invalidateQueries({queryKey:["decision-inbox"]})]);
    },
  });
  const send=(url:string,body?:object,method?:string)=>action.mutate({url,body,method});
  const bindHistory = (asset: Asset, ownership: "user" | "system") => {
    if (!asset.versionId || !asset.bindingVersion) return;
    const body: components["schemas"]["HistoryBinding"] = {
      ...command(asset.bindingVersion), versionId: asset.versionId, ownership, confirm: true,
    };
    const managed = ownership === "system";
    confirmation.ask({
      title: managed ? "恢复系统管理" : "登记个人文件",
      message: `将只读核对 115 文件和本地签名。${asset.path}。${managed
        ? "原始回执匹配后，此版本可由已授权的自动规则替换。换版成功后旧文件保留 7 天，满足回收条件后可自动回收。"
        : "仅登记你拥有的文件。换版、回收仍需分别确认。"} 本次不会下载、移动或删除文件。`,
      confirmLabel: "确认核对并登记",
      danger: managed,
      onConfirm: () => send("upgrade-assets/" + encodeURIComponent(asset.id) + "/bind", body),
    });
  };
  const policy=current && {kind:current.identity.kind,tmdbId:current.identity.tmdb_id,season:season?Number(season):null,
    resolution:resolution||null,depth:depth?Number(depth):null,dynamic,hours,autoAcquire:false,autoReplace:false};
  const exclusions=excluded.toUpperCase().split(/[，,\s]+/).filter(Boolean);
  const badExclusions=exclusions.some(key=>!/^S(?:0[0-9]|[1-9][0-9]{1,3})E(?:0[1-9]|[1-9][0-9]{1,4})$/.test(key));
  const automaticPolicy={
    ...originalRule?.policy, ...policy,
    autoAcquire:canAcquire && ["acquire","both"].includes(automatic),
    autoReplace:canReplace && ["replace","both"].includes(automatic),
    excludeEpisodes:current?.identity.kind==="tv" ? [...new Set(exclusions)] : [],
  };
  const startRule=(row?:Row)=>{
    const previous=row?.policy;
    setWork(previous ? previous.kind+"-"+previous.tmdbId : "");
    setSeason(previous?.season==null ? "" : String(previous.season));
    setIds([]);setPickEpisodes(false);
    setResolution(previous ? previous.resolution || "" : 2160);
    setDynamic(previous?.dynamic || []);
    setDepth(previous?.depth ? String(previous.depth) : "");
    setHours(previous?.hours ?? 24);
    setExcluded((previous?.excludeEpisodes || []).join(" "));
    setAutomatic(previous?.autoAcquire ? (previous.autoReplace ? "both" : "acquire") : previous?.autoReplace ? "replace" : "review");
    setRuleDraft(row || "new");
  };
  const blockedAutomatic=(automatic==="both" || automatic==="acquire") && !canAcquire
    || (automatic==="both" || automatic==="replace") && !canReplace;
  const saveRule=()=>{
    if(!current || badExclusions || blockedAutomatic) return;
    const enabled=originalRule ? !!originalRule.enabled : true;
    const localPolicy = automaticPolicy;
    const submit=()=>send(originalRule ? "upgrade-rules/"+encodeURIComponent(originalRule.id) : "upgrade-rules",
      {...command(originalRule?.version ?? 0), enabled, policy:localPolicy}, originalRule ? "PATCH" : "POST");
    if(enabled && (localPolicy.autoAcquire || localPolicy.autoReplace)) confirmation.ask({
      title:"启用长期自动规则",
      message:`${localPolicy.autoAcquire ? "可能自动获取符合条件的候选。" : ""}${localPolicy.autoReplace ? "实际核验后，可能切换由 AutoMedia 管理的 STRM；保留原文件。" : "不会替换现有 STRM。"}`,
      confirmLabel:"确认",onConfirm:submit,
    }); else submit();
  };
  const result=preview.data;
  const hasTarget=!!item && !!result?.items.some(row=>row.id===item);
  useEffect(()=>{
    if (!hasTarget) return;
    const target=document.getElementById("upgrade-item-"+item);
    target?.focus({preventScroll:true});
    target?.scrollIntoView({block:"nearest"});
  }, [run,item,hasTarget]);
  const busy=action.isPending;
  const isAcquiring = result?.items.some(item=>item.acquisitions?.some(liveAcquisition));
  const confirmed = selection.filter(picked => result?.items.some(i => (
    i.id === picked.id && i.version_id === picked.versionId && !i.stale &&
    i.options?.some(option => option.fileId === picked.fileId && option.selectable) &&
    (i.current?.ownership === "system" || (i.current?.ownership === "user" && picked.confirmOwned))
  )));
  const error=(action.variables?.url.endsWith("/check") ? null : action.error) || (tab!=="upgrade-runs" && assets.error) || (tab==="upgrade-rules" && list.error) || (run && preview.error);
  return <div className="upgrade-center">
    <PageHeader title="洗版中心"/>{confirmation.element}
    <div className="button-row">
      {!state?.decision && <Link to={"/jobs?"+reviewSearch.toString()}>{params.get("from") === "reviews" ? "返回资源待确认" : "查看资源待确认"}</Link>}
      <Link to="/resources?view=transfers">查看获取记录</Link>
      <ReviewNextLink/>
    </div>
    <div className="button-row work-tabs">{tabs.map(([id,name])=><button key={id} aria-pressed={id===tab}
      className={id===tab?"is-current":""} onClick={()=>{if(id!==tab || run) { openView(id); setRuleDraft(null); }
        if(id==="upgrade-assets" && tab==="upgrade-rules"){
          setWork(params.get("work") || "");setSeason("");setIds([]);setPickEpisodes(false);
          setResolution(2160);setDynamic([]);setDepth("");
        }
        setSelection([]);action.reset();}}>{name}</button>)}</div>
    {error && <p role="alert">{error.message}</p>}
    {run && action.error instanceof ApiError && action.error.status===409 && <button disabled={preview.isFetching}
      onClick={()=>{setSelection([]);action.reset();void preview.refetch();}}>核对计划最新状态</button>}
    {action.isSuccess && !action.variables.url.endsWith("/check") && <p role="status">{action.variables.url.endsWith("/bind") ? "文件归属已核验，请重新预览洗版。" : action.data.state?label(action.data.state):"操作已记录"}</p>}
    {(assets.isLoading || list.isLoading || preview.isLoading) && <p role="status">正在加载…</p>}
    {tab==="upgrade-rules" && !editingRule && <button className="primary" onClick={()=>startRule()}>新建规则</button>}
    {(tab==="upgrade-assets" || editingRule) && assets.data && <section className="panel">
      {!works.size?<Empty>暂无可核验的媒体资产</Empty>:<>
        <h2>选择已入库作品</h2>
        <div className="upgrade-fields">
          <label>作品<select value={work} disabled={!!originalRule} onChange={e=>{setWork(e.target.value);setIds([]);setPickEpisodes(false);setSeason("");setAutomatic("review");setExcluded("");}}>
            <option value="">请选择</option>{[...works].map(([k,a])=><option key={k} value={k}>{workName(a)} · {a.identity.tmdb_id}</option>)}
          </select></label>
          {current?.identity.kind==="tv" && <label>季<select value={season} disabled={!!originalRule} onChange={e=>{setSeason(e.target.value);setIds([]);}}>
            <option value="">全剧</option>{[...new Set(members.map(a=>a.identity.season))].map(n=><option key={n} value={String(n)}>第 {n} 季</option>)}</select></label>}
          <label>目标分辨率<select value={resolution} onChange={e=>setResolution(e.target.value?Number(e.target.value) as 720|1080|2160:"")}>
            <option value="">不限</option>{[720,1080,2160].map(n=><option key={n} value={n}>{n}p</option>)}</select></label>
          <label>动态范围<select value={dynamic.join(",")} onChange={e=>setDynamic(e.target.value?e.target.value.split(","):[])}>
            <option value="">不限</option>
            {dynamic.length>1 && <option value={dynamic.join(",")}>{dynamic.join("、")}</option>}
            {["SDR","HDR","DV"].map(v=><option key={v}>{v}</option>)}</select></label>
          <label>最低位深<select value={depth} onChange={e=>setDepth(e.target.value)}><option value="">不限</option>
            {[8,10,12].map(n=><option key={n} value={n}>{n} bit</option>)}</select></label>
          {editingRule && <label>检查间隔<select value={hours} onChange={e=>setHours(Number(e.target.value))}>
            {[6,12,24,72].map(n=><option key={n} value={n}>{n} 小时</option>)}</select></label>}
        </div>
        {!editingRule && current?.identity.kind==="tv" && <fieldset>
          <legend>洗版范围</legend>
          <label><input type="radio" name="upgrade-scope" checked={!pickEpisodes}
            onChange={()=>{setPickEpisodes(false);setIds([]);}}/>{season ? "本季全部" : "全剧已入库"} · {matches.length} 集</label>
          <label><input type="radio" name="upgrade-scope" checked={pickEpisodes}
            onChange={()=>setPickEpisodes(true)}/>指定集 · 已选 {validIds.length} 集</label>
          {pickEpisodes && <div>
            {matches.map(a=><label className="upgrade-choice" key={a.id}><input type="checkbox" checked={ids.includes(a.id)}
              onChange={e=>setIds(e.target.checked?[...ids,a.id]:ids.filter(id=>id!==a.id))}/>{a.path}</label>)}
            {ids.length !== validIds.length && <button type="button" onClick={()=>setIds(validIds)}>移除失效选择</button>}
          </div>}
        </fieldset>}
        {!editingRule && matches.some(a => a.versionId && a.bindingVersion) && <details>
          <summary>文件归属 · {matches.filter(a => a.ownership === "unknown").length} 项待核对</summary>
          <p className="muted">只登记你有权管理的文件。缺少原始交付回执的版本不能恢复系统管理。</p>
          {matches.map(a => <div className="upgrade-row" key={a.id}>
            <div>{a.path}</div>
            {a.ownership === "unknown" && a.versionId && a.bindingVersion ? <div className="button-row">
              <button disabled={busy} onClick={() => bindHistory(a, "user")}>登记个人文件</button>
              {a.hasReceipt && <button disabled={busy} onClick={() => bindHistory(a, "system")}>恢复系统管理</button>}
            </div> : <span>{{system:"系统管理", user:"个人文件", external:"外部管理"}[a.ownership] || "待核对"}</span>}
          </div>)}
        </details>}
        {editingRule && <fieldset><legend>{originalRule ? "编辑长期规则" : "新建长期规则"}</legend>
          <label>执行方式<select value={automatic} onChange={e=>setAutomatic(e.target.value)}>
            <option value="review">仅检查，留待确认</option>
            {((canAcquire) || automatic==="acquire") && <option value="acquire" disabled={!(canAcquire)}>自动获取候选，不替换</option>}
            {((canReplace) || automatic==="replace") && <option value="replace" disabled={!(canReplace)}>自动替换已核验候选，不获取新文件</option>}
            {((canAcquire && canReplace) || automatic==="both") && <option value="both" disabled={!(canAcquire && canReplace)}>自动获取，核验后替换</option>}
          </select></label>
          {current?.identity.kind==="tv" && <label>排除分集<input value={excluded} placeholder="S01E05, S01E08"
            aria-invalid={badExclusions} onChange={e=>setExcluded(e.target.value)}/></label>}
          {badExclusions && <p role="alert">排除分集须使用 S01E05 格式，多集用逗号分隔。</p>}
          {(!canAcquire && !canReplace) && <p className="muted">当前环境未开放自动获取和换版。</p>}
          <p className="muted">只处理已入库且由 AutoMedia 管理的版本。获取只登记为候选；替换要求核验新旧规格和文件身份。</p>
        </fieldset>}
        {!editingRule && <p className="muted">手动预览只比较已获取文件，不会使用长期规则的自动操作。</p>}
        <div className="button-row">
          {editingRule ? <>
            <button className="primary" disabled={busy||!current||badExclusions||blockedAutomatic||!(resolution || dynamic?.length || depth || originalRule?.policy?.audio || originalRule?.policy?.codec)}
              onClick={saveRule}>{originalRule ? "保存规则" : "启用长期检查"}</button>
            <button disabled={busy} onClick={()=>setRuleDraft(null)}>取消编辑</button>
          </> : <button className="primary" disabled={busy||!canPreview||!(resolution || depth || dynamic.length)} onClick={()=>send("upgrade-runs",{...command(),policy,scopeMode,assets:pickEpisodes?validIds:[]})}>预览洗版</button>}
        </div>
      </>}
    </section>}
    {run && result && <section className="panel">
      <h2>{label(result.state)} · {result.items.length} 项</h2>
      {item && !hasTarget && <p role="status">找不到原处理项，已打开所属计划。</p>}
      {result.catalogReview && <details>
        <summary>目录检索 · {result.catalogReview.total} 条结果</summary>
        <p className="muted">命中不代表已确认作品或分集，不会自动接收未核对的文件。</p>
        {result.catalogReview.needsReview.length > 0 && <ul>
          {result.catalogReview.needsReview.map(resource =>
            <li key={resource.id}><Link to={"/resources/"+encodeURIComponent(resource.id)}>
              {resource.title || "未命名候选"}
            </Link></li>)}
        </ul>}
      </details>}

      {!result.writesEnabled && <p className="muted">当前仅可核对候选，替换已暂停。</p>}
      {result.acquisitionEnabled && result.state === "preview" && !result.rule_id && result.policy?.kind === "tv" &&
       result.items.length>1 && <UpgradeBatchAcquisition key={result.id} run={result.id} version={result.version}
          disabled={busy || !!isAcquiring} />}
      {result.items.map(i => {
        const options = i.options || [];
        const selected = selection.find(v => v.id === i.id);
        const acquisition = i.acquisitions?.[0];
        const canChoose = !isAcquiring && result.writesEnabled && result.state === "preview" && !result.rule_id && !i.stale && i.state === "review";
        return <div className="upgrade-row" key={i.id} id={"upgrade-item-"+i.id} tabIndex={-1}>
          <div>{i.path}<p className="muted">{i.candidate || label(i.reason)}</p>
            {i.current && options.length > 0 && <details>
              <summary>对比当前版本和 {options.length} 个候选</summary>
              <p className="muted">规格来自文件名，尚未核验视频轨道的，仅供对比。已核验轨道会单独标注。</p>
              <p>当前版本：{describeSpecs(i.current)} · {describeEvidence(i.current.evidence)}</p>
              <ul>{options.map(option => <li key={option.fileId}>
                <span>{option.path} · {label(option.reason)}</span>
                <p className="muted">{describeSpecs(option)} · {describeEvidence(option.evidence)}</p>
              </li>)}</ul>
              {result.trackInspectionEnabled && result.state==="preview" && !i.stale &&
                <UpgradeTrackCheck key={result.id+":"+i.id} run={result.id} item={i.id} version={result.version}
                  candidate={selected?.fileId} onRepreview={result.policy && i.asset_id ? ()=>send("upgrade-runs", {
                    ...command(),policy:{...result.policy,autoAcquire:false,autoReplace:false},scopeMode:"selected",assets:[i.asset_id],
                  }) : undefined} />}
            </details>}
            {result.state === "preview" && !result.rule_id && !i.stale && ["search", "review"].includes(i.state) &&
              <CatalogCandidates key={i.id} runId={result.id} itemId={i.id} version={result.version}
                enabled={!!result.acquisitionEnabled && !busy}
                acquisition={acquisition} />}
            {acquisition && <div className="upgrade-acquisition-status">
              <p role="status">{acquisitionCopy[acquisition.state] || "获取状态待核对。"}</p>
              {acquisition.state === "candidate" && result.policy && i.asset_id && <button disabled={busy} onClick={()=>
                send("upgrade-runs", {...command(),policy:result.policy,scopeMode:"selected",assets:[i.asset_id]})
              }>重新预览这个版本</button>}
            </div>}
          </div>
          {!!i.deliveries?.length && <div>{i.deliveries.map((d,index)=><div key={d.newVersion+index}>
            <strong>{d.isCurrent ? "已交付，当前使用此版本" : "已交付，当前版本已变化"}</strong>
            <p>{d.oldOwnership==="user" ? "个人旧文件不会自动回收。" :
              d.oldFileState==="protected" && d.protectedUntil ? "系统旧文件保护至 "+new Date(d.protectedUntil).toLocaleString() :
              d.oldFileState ? "旧文件："+label(d.oldFileState) : "没有可核对的旧文件状态。"}</p>
          </div>)}</div>}
          <span>{i.stale ? "版本已变化" : label(i.reason)}</span>
          {!!i.stale && !i.deliveries?.length && result.policy && i.asset_id && <button disabled={busy} onClick={()=>
            send("upgrade-runs",{...command(),policy:{...result.policy,autoAcquire:false,autoReplace:false},
              scopeMode:"selected",assets:[i.asset_id]})}>按当前版本重新预览</button>}
          {i.cancellablePlanVersion != null && <button disabled={busy} onClick={()=>{
            confirmation.ask({title:"取消尚未执行的换版",message:"保留原版和候选文件。已经开始的操作不能取消。",
              confirmLabel:"取消换版",onConfirm:()=>send("organize-plans/"+i.id+"/cancel",
                command(i.cancellablePlanVersion || 0))});
          }}>取消换版</button>}
          {result.state === "preview" && result.rule_id && result.policy && i.asset_id && !i.stale && i.state === "review" &&
            <button disabled={busy} onClick={()=>send("upgrade-runs", {
              ...command(),policy:{...result.policy,autoAcquire:false,autoReplace:false},scopeMode:"selected",assets:[i.asset_id],
            })}>打开手动预览</button>}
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
        {!isAcquiring && result.writesEnabled && result.state === "preview" && confirmed.length > 0 && <button disabled={busy} onClick={()=>{
          confirmation.ask({title:"确认洗版",message:`替换所选 ${confirmed.length} 个版本？系统旧文件保护 7 天，你提供的旧文件不会自动回收。`,onConfirm:()=>
            send("upgrade-runs/"+run+"/confirm",{...command(result.version),items:confirmed})});
        }}>确认洗版</button>}
        {result.state==="preview" && <button disabled={busy} onClick={()=>send("upgrade-runs/"+run+"/cancel",command(result.version))}>取消计划</button>}
      </div>
    </section>}
    {tab==="upgrade-runs" && !run && <>
      {params.get("check") && params.get("rule") && <RuleCheckReceipt rule={params.get("rule")!} check={params.get("check")!}
        sending={action.isPending} onRun={id=>openView("upgrade-runs",id)}/>}
      <UpgradeHistory onRun={id=>openView("upgrade-runs",id)}/></>}
    {tab==="upgrade-rules" && !editingRule && list.data && <section className="panel">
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
            {p && tab==="upgrade-rules" && <><button disabled={busy} onClick={()=>startRule(row)}>编辑规则</button>
              <button disabled={busy || (!row.enabled && ((p.autoAcquire && !canAcquire) || (p.autoReplace && !canReplace)))} onClick={()=>{
                const submit=()=>send(url,{...command(row.version),policy:p,enabled:!row.enabled},"PATCH");
                if (!row.enabled && (p.autoAcquire || p.autoReplace)) confirmation.ask({
                  title:"恢复长期自动规则",message:"恢复后会重新按此规则自动检查；已授权的获取或替换也会重新启用。",
                  confirmLabel:"确认恢复",onConfirm:submit,
                }); else submit();
              }}>{row.enabled?"暂停":"启用"}</button>
              <button onClick={()=>{action.reset();history(row.id);}}>查看规则记录</button>
              {!!row.enabled && <button disabled={busy || (p.autoAcquire && !canAcquire) || (p.autoReplace && !canReplace)} onClick={()=>{
                const schedule=()=>{const body=command(row.version);history(row.id,body.operationId);send(url+"/check",body);};
                if(p.autoAcquire || p.autoReplace) confirmation.ask({title:"提前执行自动规则",
                  message:"检查会提前运行，并可能执行这条规则已经授权的"+(p.autoAcquire && p.autoReplace ? "获取和替换" : p.autoAcquire ? "获取" : "替换")+"。",
                  confirmLabel:"确认检查",onConfirm:schedule});
                else schedule();
              }}>立即检查</button>}
              <button disabled={busy} onClick={()=>{confirmation.ask({title:"停止规则",message:"停止此规则并保留历史？",onConfirm:()=>send(url,command(row.version),"DELETE")});}}>停止</button></>}
            {row.run_id && <button onClick={()=>{setSelection([]);openView("upgrade-runs",row.run_id||row.id);}}>查看计划</button>}

          </div>
        </div>;
      })}

    </section>}
  </div>;
}
