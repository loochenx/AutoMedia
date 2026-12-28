import { UpgradeWorkspace } from "../pages/UpgradePage";
import { libraryOrigin } from "../../../shared/lib/detailNav";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useId, useState, useRef } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { api, ApiError } from "../../../api";
import { DetailBackLink, Empty, ErrorState, Loading, PageHeader, Tabs } from "../../../shared/ui";
import type { LibraryDetail } from "../../../types";
import type { components } from "../../../generated/api";
import { useVisiblePollInterval } from "../../../hooks";
import { Inventory, PlanDetails, PlanFacts, RetainedDetails, SourcePicker } from "./WashFacts";
import { WashDiscovery } from "./WashDiscovery";
import { WashConfirmation } from "./WashConfirmation";
import { WashBatchHistory } from "./WashBatchHistory";
import { useWashAdmission, type Admission } from "./useWashAdmission";
import { batchIntersects, freezePreview, isActive, matchesScope, readBatch, readBatches, readPlanHash, type FrozenPreview } from "./washExecution";
import { allRetainedIneligible, emptyWashPlanLabel, originalSpecsUnavailable, readWorkspace, scopeFromLocation, scopeLabel, validSeason, washReturnParams, washTargets, type ReadRequest, type Scope, type Target, type Work, type WorkspaceFacts } from "./workspaceModel";
import "./washWorkspace.css";

type InventoryPending = components["schemas"]["LibraryInventoryPending"];
function isInventoryPending(media: LibraryDetail | InventoryPending): media is InventoryPending {
  return media.inventoryState === "previous" || media.inventoryState === "unavailable";
}

function useRead(request: ReadRequest, enabled = true) {
  return useQuery({ queryKey: ["wash-workspace", request], enabled,
    queryFn: ({ signal }) => readWorkspace(request, signal), retry: false });
}
export default function WashWorkspacePage() {
  const { mediaId = "" } = useParams();
  // A different URL identity is a new entry, not a continuation of the
  // previous canonical check (including parameter-only route changes).
  return <WashWorkspaceEntry key={mediaId} mediaId={mediaId} />;
}
function WashWorkspaceEntry({ mediaId }: { mediaId: string }) {
  const entryId = useId();
  const [params, setParams] = useSearchParams();
  const visiblePoll=useVisiblePollInterval(15000);
  // Never promote the shared detail page's cached inventory into a wash
  // read. Each entry (even a return to the same work) must get a new
  // canonical response. Keep the prefix for library invalidations.
  const media = useQuery({ queryKey: ["library-item", mediaId, "wash-entry", entryId], enabled: !!mediaId,
    queryFn: ({ signal }) => api<LibraryDetail | InventoryPending>("/api/v1/library/" + encodeURIComponent(mediaId), { signal, cache: "no-store" }),
    refetchOnMount: "always",
    refetchInterval: query => query.state.data && isInventoryPending(query.state.data) ? visiblePoll : false });
  const origin = washReturnParams(params);
  const back = <DetailBackLink to={"/library/" + encodeURIComponent(mediaId) + (origin.size ? "?" + origin : "")}>返回作品详情</DetailBackLink>;
  if (media.error) return <>{back}<ErrorState error={media.error} /></>;
  if (media.isPending || !media.isFetchedAfterMount) return <>{back}<Loading /></>;
  const m = media.data;
  // v6.3.13 may expose a previous display-only inventory shell while episode
  // backfill is pending. It is not a current work/episode authorization.
  // Preserve the deep link and wait for a current canonical detail response
  // instead of inferring an ID from the URL or opening a wash plan.
  if (m && isInventoryPending(m)) return <>{back}<PageHeader title={m.title} />
    <p role="status">{m.inventoryBlock.reason === "identity_backfill_pending" ? "正在核对剧集编号" : "正在扫描媒体目录"}</p>
    <p className="muted">核对完成后可继续洗版。</p>
  </>;
  // A previous successful canonical response cannot authorize child
  // queries while a new check is fetching (or paused offline).
  if (media.fetchStatus !== "idle") return <>{back}<Loading /></>;
  if (!m || !m.tmdbId || (m.kind !== "movie" && m.kind !== "tv")) return <>{back}<Empty>作品身份未核实</Empty></>;
  const seasons = [...new Set((m.episodes ?? []).map(e => e.season).filter(validSeason))].sort((a,b)=>a-b);
  // On a detail page with multiple seasons but no season context, never silently widen to the series.
  const raw = params.get("season");
  const current = validSeason(m.latestEpisodeSeason) && seasons.includes(m.latestEpisodeSeason) ? m.latestEpisodeSeason : seasons.length === 1 ? seasons[0] : null;
  const scope = scopeFromLocation(m.kind, raw, current);
  const select = (value: string) => setParams(prev => { const p = new URLSearchParams(prev); p.set("season", value); p.delete("run");p.delete("ep");return p; });
  const title = m.title || "洗版";
  const work: Work = { kind: m.kind, tmdbId: m.tmdbId };
  if (params.get("flow") === "manual") {
    if (m.id !== mediaId || !Number.isSafeInteger(m.tmdbId) || m.tmdbId <= 0) {
      return <>{back}<Empty>作品身份未核实</Empty></>;
    }
    // Only the title selected through fresh canonical library facts may enter the stable flow.
    // Unknown seasons never silently become series scope. No W1/W2 admission or discovery calls here.
    const bound = { work: `${m.kind}-${m.tmdbId}`, title, seasons, defaultSeason: current,
      origin: libraryOrigin(mediaId, origin).toString() };
    return <>{back}<UpgradeWorkspace key={JSON.stringify([mediaId, work, raw, current])} bound={bound} /></>;
  }
  return <div className="wash-space">{back}
    {scope ? <WorkWorkspace key={JSON.stringify([mediaId,work])} {...{ title, work, scope, seasons, select }} /> :
      <><PageHeader title={title} /><ScopeSelect value="" seasons={seasons} select={select} /></>}
  </div>;
}
function ScopeSelect({ value, seasons, select }: { value: string; seasons: number[]; select: (value: string) => void }) {
  return <Label className="wash-select"><span>洗版范围</span><NativeSelect value={value} onChange={e => select(e.target.value)}>
    {!value && <option value="">选择范围</option>}
    {seasons.map(s => <option key={s} value={s}>{scopeLabel(s)}</option>)}<option value="all">整剧</option>
  </NativeSelect></Label>;
}
function WorkWorkspace({ title, work, scope, seasons, select }: {
  title:string;work:Work;scope:Scope;seasons:number[];select:(value:string)=>void;
}) {
  const admission=useWashAdmission(work);
  const [params,setParams]=useSearchParams();
  const tab=params.get("view")==="history"?"history":"work";
  const lastReceipt=useRef<string|null>(null);
  useEffect(()=>{
    const receipt=admission.receipt;
    if(receipt&&receipt.id!==lastReceipt.current&&matchesScope({...work,...scope},receipt)){
      lastReceipt.current=receipt.id;
      setParams(prev=>{const p=new URLSearchParams(prev);p.set("run",receipt.id);p.delete("ep");return p;},{replace:true});
    }
  },[admission.receipt,setParams,work,scope]);

  const setTab=(value:"work"|"history")=>setParams(prev=>{const p=new URLSearchParams(prev);p.set("view",value);p.delete("run");p.delete("ep");return p;});
  return <ScopedWorkspace key={JSON.stringify(scope)} {...{title,work,scope,seasons,select,tab,setTab,admission}} focusBatch={params.get("run")} focusEpisode={params.get("ep")}/>;
}
function ScopedWorkspace({ title, work, scope, seasons, select, tab, setTab, admission, focusBatch, focusEpisode }: {
  title: string; work: Work; scope: Scope; seasons: number[]; select: (value: string) => void;
  tab: "work" | "history"; setTab: (val: "work" | "history") => void; admission:Admission;focusBatch:string|null;focusEpisode:string|null;
}) {
  const [goal, setGoal] = useState<"" | Target>("");
  const base = { ...work, ...scope };
  const stock = useRead({ ...base, mode: "recommended" });
  const batches = useQuery({queryKey:["wash-batches",work],queryFn:({signal})=>readBatches(work,signal),
    enabled:!!stock.data && !stock.error,retry:false,refetchInterval:q=>q.state.data?.some(isActive)?3000:false});
  const oldApi = batches.error instanceof ApiError && [404,405].includes(batches.error.status);
  const enabled = !oldApi && (batches.isSuccess || !!stock.data && !!readPlanHash(stock.data));
  const focus = useQuery({queryKey:["wash-batches","detail",work,scope,focusBatch],enabled:!!focusBatch&& /^[\w-]{1,100}$/.test(focusBatch) && !!stock.data &&
      batches.isSuccess && !batches.data?.some(b=>b.id===focusBatch),
    queryFn:async({signal})=>{
      const b=await readBatch(focusBatch!,signal);
      if(b.tmdbId!==work.tmdbId||b.kind!==work.kind||!batchIntersects(scope,b))throw new Error("未找到对应洗版记录");
      return b;
    },retry:false,refetchInterval:q=>q.state.data&&isActive(q.state.data)?3000:false});
  const receipt = admission.receipt && batchIntersects(scope,admission.receipt) ? admission.receipt : null;
  const allBatches=batches.data?batches.data.filter(b=>batchIntersects(scope,b)):undefined;
  const focusItem=focus.data&&batchIntersects(scope,focus.data)?focus.data:undefined;
  const historyBatches=allBatches&&focusItem&&!allBatches.some(b=>b.id===focusItem.id)?[focusItem,...allBatches]:allBatches;
  const historyProps={title,batches:historyBatches,receipt,loading:batches.isFetching||focus.isFetching,error:oldApi?null:batches.error||focus.error,enabled,admission,
    onRefresh:()=>{void batches.refetch();if(focus.isError)void focus.refetch();},focusBatch,focusEpisode};
  const known = [...new Set([...seasons, ...(stock.data?.seasons ?? []), ...(!stock.data && scope.scope === "season" ? [scope.season] : [])])].sort((a,b) => a-b);
  if (stock.data && scope.scope === "season" && !known.includes(scope.season)) {
    return <><PageHeader title={title} /><p>未找到本季</p><ScopeSelect value="" seasons={known} select={select} /></>;
  }
  return <>
    <PageHeader title={title} extra={scope.scope !== "movie" && <ScopeSelect value={scope.scope === "series" ? "all" : String(scope.season)}
      seasons={known} select={select} />} />
    {(admission.intent||admission.busy||admission.storageBroken||admission.message) && <div className="wash-pending" aria-live="polite">
      <p>{admission.storageBroken?"本次提交记录无法读取，暂不能换版。":admission.busy?"正在核对本次提交…":admission.message||"提交结果未确认。"}</p>
      {admission.intent&&!admission.busy&&<div className="button-row"><Button variant="outline" type="button" onClick={()=>void admission.lookup()}>核对结果</Button>{admission.canRetry&&<Button variant="outline" type="button" onClick={admission.retry}>{admission.intent.action==="cancel"?"重试本次停止":admission.intent.action==="undo"?"重试本次撤销":"重试本次提交"}</Button>}</div>}
    </div>}
    {stock.error ? <ErrorState error={stock.error} /> : stock.data ? <Inventory facts={stock.data} /> : <Loading>正在核对库存…</Loading>}
    <Tabs label="洗版工作区" items={[{key:"work",label:"洗版"},{key:"history",label:"洗版记录"}]} value={tab} onChange={setTab}>
      {tab === "history" ? <WashBatchHistory history {...historyProps}/> : <>
        <Label className="wash-select"><span>目标版本</span><NativeSelect value={goal} onChange={e => setGoal(e.target.value as Target | "")}>
          <option value="">选择版本</option>{Object.entries(washTargets).map(([id,name]) => <option key={id} value={id}>{name}</option>)}
        </NativeSelect></Label>
        {goal && stock.data && !stock.error && <Planning key={goal} title={title} request={{ ...base, goal, mode: "recommended" }} admission={admission} blockNew={!!batches.error || !enabled || batches.isPending} />}
        <WashBatchHistory history={false} {...historyProps}/>
      </>}
    </Tabs>
  </>;
}
function Planning({ request, title, admission, blockNew }: { request: ReadRequest;title:string;admission:Admission;blockNew:boolean }) {
  const [manifestBusy,setManifestBusy]=useState(false);
  const [custom, setCustom] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const detailId = useId();
  const planHeading=useRef<HTMLHeadingElement|null>(null);
  const [primary, setPrimary] = useState("");
  const [extras, setExtras] = useState<string[]>([]);
  const [preview, setPreview] = useState<{facts:WorkspaceFacts;request:ReadRequest}|null>(null);
  const [frozen,setFrozen]=useState<FrozenPreview|undefined>();
  const [freezeError,setFreezeError]=useState<unknown>();
  const [freezeBusy,setFreezeBusy]=useState(false);
  const previewVersion=useRef(0);
  const freezeAbort=useRef<AbortController|null>(null);
  useEffect(()=>()=>freezeAbort.current?.abort(),[]);
  const [reloadVersion,setReloadVersion]=useState(0);
  const close=()=>{freezeAbort.current?.abort();previewVersion.current++;setPreview(null);setFrozen(undefined);setFreezeError(undefined);setFreezeBusy(false);};
  const recommended = useRead(request);
  const picked = useRead({ ...request, mode: "custom", sourceIds: primary ? [primary, ...extras] : [] }, custom && !!primary);
  const reset = (next: boolean) => { setCustom(next); setExpanded(false); setPrimary(""); setExtras([]); close(); };
  const open=async(facts:WorkspaceFacts, req:ReadRequest)=>{
    const version=++previewVersion.current;
    setPreview({facts,request:req});setFrozen(undefined);setFreezeError(undefined);setFreezeBusy(false);setReloadVersion(v=>v+1);
    if(!readPlanHash(facts))return; // W1-only backend, no execution contract.
    freezeAbort.current?.abort();const controller=new AbortController();freezeAbort.current=controller;
    setFreezeBusy(true);
    try { const result=await freezePreview(req,facts,controller.signal); if(previewVersion.current===version)setFrozen(result); }
    catch(error){if(previewVersion.current===version)setFreezeError(error);}
    finally{if(previewVersion.current===version)setFreezeBusy(false);}
  };
  if (recommended.error) return <ErrorState error={recommended.error} />;
  if (!recommended.data) return <Loading>正在核对可换资源…</Loading>;
  const options = recommended.data;
  const noCurrentAction=allRetainedIneligible(options);
  const selecting=custom&&!noCurrentAction;
  const facts = selecting ? (primary ? picked.data : null) : options;
  const staleSelection = selecting && !!primary && [primary, ...extras].some(id => !options.sources.some(s => s.id === id));
  const selectionError = selecting && (picked.error || staleSelection);
  const count = facts?.plan.episodeKeys.length || 0;
  const unit = request.kind === "tv" ? "集" : "部";
  const verb = request.goal === "4k_hdr10_hevc" ? "升级" : "换版";
  const req:ReadRequest=selecting?{...request,mode:"custom",sourceIds:primary?[primary,...extras]:[]}:request;
  const usable = facts && !facts.plan.unavailableReason && count > 0;
  // The current read model excludes exact reserved/unknown members. Do not
  // disable an independent eligible episode just because a sibling has a batch.
  return <section className="wash-plan" aria-label={selecting ? "自选资源" : "推荐换版"}>
    <div className="wash-toolbar"><h2 tabIndex={-1} ref={planHeading}>{selecting ? "选择资源" : "推荐换版"}</h2>
      {!noCurrentAction&&<Button type="button" variant="ghost" disabled={manifestBusy} onClick={() => reset(!selecting)}>{selecting ? "返回推荐" : "自选资源"}</Button>}</div>
    {selecting && <SourcePicker facts={options} primary={primary} extras={extras} onChange={(id, additional) => {
      setPrimary(id); setExtras(additional); setExpanded(false); close();
    }}/>}
    {selectionError ? <div className="wash-toolbar"><ErrorState error={picked.error || new Error("所选资源已变化")} />
      <Button variant="outline" type="button" onClick={() => { reset(true); void recommended.refetch(); }}>重新选择</Button></div> :
      selecting && primary && picked.isPending && <Loading>正在核对所选资源…</Loading>}
    {facts && !selectionError && (usable ? <>
      <PlanFacts facts={facts} />
      {!!facts.inventory.missing && <p className="muted">缺{facts.inventory.missing}{unit}，不参与洗版。</p>}
      <div className="wash-toolbar"><Button type="button" variant="ghost" aria-expanded={expanded} aria-controls={detailId} onClick={() => setExpanded(!expanded)}>{expanded ? "收起资源" : "查看资源"}</Button>
        <Button type="button" onClick={() => void open(facts,req)} disabled={manifestBusy || admission.busy || recommended.isFetching || (selecting&&picked.isFetching)}>预览{verb}{count}{unit}</Button></div>
      <div id={detailId} hidden={!expanded}>{expanded && <PlanDetails facts={facts} />}</div>
      <RetainedDetails facts={facts}/>
    </> : <><p className="muted">{emptyWashPlanLabel(facts)}</p>{!!facts.inventory.missing&&<p className="muted">缺{facts.inventory.missing}{unit}，不参与洗版。</p>}<RetainedDetails facts={facts}/></>)}
    {readPlanHash(options)&&options.inventory.present>0&&!noCurrentAction&&!originalSpecsUnavailable(options)&&options.plan.unavailableReason!=="inventory_unavailable"&&
      <WashDiscovery request={request} primary={!usable&&!selecting} blocked={admission.blocked||blockNew||freezeBusy}
        onBusyChange={setManifestBusy} onReady={()=>{setPrimary("");setExtras([]);setExpanded(false);close();
          void recommended.refetch().then(()=>requestAnimationFrame(()=>{const h=planHeading.current;if(h?.isConnected){h.focus({preventScroll:true});h.scrollIntoView({block:"nearest"});}}));}}/>}
    {preview && <WashConfirmation key={reloadVersion} title={title} facts={preview.facts}
      preview={preview.facts===facts&&!selectionError?frozen:undefined}
      loading={freezeBusy} error={preview.facts!==facts||selectionError?new Error("换版清单已变化，请重新预览"):freezeError}
      blocked={manifestBusy||admission.blocked||blockNew||recommended.isFetching||(selecting&&picked.isFetching)}
      submitting={admission.busy} onClose={close}
      onReload={()=>{close();void recommended.refetch();if(custom&&primary)void picked.refetch();}}
      onConfirm={f=>{if(!admission.blocked&&!blockNew&&preview.facts===facts&&frozen===f){admission.submit(request,f);close();}}}/> }
  </section>;
}
