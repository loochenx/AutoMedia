import { useInfiniteQuery,useQuery } from "@tanstack/react-query";
import { subscriptionUrl } from "./presentation";
import { transferReviewLabels } from "../../uiLabels";
import { api } from "../../api";
import type { components } from "../../generated/api";
import { useVisiblePollInterval } from "../../hooks";

export type Decision = components["schemas"]["DecisionItem"];
export type DecisionScope = "all" | "resources";
export type DecisionContext = {inboxPath?: "/jobs" | "/jobs/inbox";scope:DecisionScope;cursor:string;hasMore:boolean;originId?:string;pageCursor?:string;previousCursor?:string;canonical?:boolean};
type Page = components["schemas"]["DecisionPage"];

export function decisionPage(scope:DecisionScope,cursor:string,limit:number,signal?:AbortSignal) {
  const params = new URLSearchParams({scope,limit:String(limit)});
  if(cursor) params.set("cursor",cursor);
  return api<Page>("/api/v1/reviews/inbox?"+params,{signal});
}

export function useDecisionInbox(scope:DecisionScope,enabled:boolean,after=""){
  const poll=useVisiblePollInterval(10_000);
  return useInfiniteQuery({
    queryKey:["decision-inbox",scope,after],enabled,initialPageParam:after,
    queryFn:({pageParam,signal})=>decisionPage(scope,pageParam,40,signal),
    getNextPageParam:last=>last.nextCursor || undefined,
    staleTime:3_000, refetchOnMount:"always",
    // Infinite Query refreshes cursors in sequence. Scale cadence with the
    // number of loaded pages so traffic doesn't grow every time one opens.
    refetchInterval: query => poll && poll * Math.max(1, query.state.data?.pages.length ?? 1),
  });
}

// Subscribe to the app shell's already loaded capabilities; never probe an external source.
export function useDecisionLinks(needCapabilities=false){
  const result=useQuery({queryKey:["notifications"],enabled:needCapabilities,staleTime:10_000,
    queryFn:({signal})=>api<{decisionDeepLinks?:boolean|null}>("/api/v1/notifications",{signal}),
  });
  return result.data ? result.data.decisionDeepLinks===true : result.isError && needCapabilities ? true : undefined;
}

// Return locations carry filters only, never commands, arbitrary URLs or a remote target.
export function decisionOrigin(raw:unknown):string|null{
  if(typeof raw!=="string" || raw.length>1600 || !raw.startsWith("/") || raw.startsWith("//") || /[\\#]/.test(raw))return null;
  const u=new URL(raw,"https://return.invalid");
  if(u.origin!=="https://return.invalid" || !/^\/(?:subscriptions(?:\/(?:gaps|archived|[\w-]+))?|library\/(?:import|upgrades|[\w%:-]+\/wash)|resources(?:\/(?:files|transfers|recycle|[\w-]+))?|jobs(?:\/(?:inbox|queue|follow|[\w%:-]+))?)$/.test(u.pathname))return null;
  const params=new URLSearchParams();
  for(const key of ["subscriptionId","season","episode","filter","offset","receipt","ep","query","kind","state","scope","after","view","status","run","group","item","entry","function","attention"]){
    const value=u.searchParams.get(key);if(value!==null && value.length<=768)params.set(key,value);
  }
  if(/^\/library\/[\w%:-]+\/wash$/.test(u.pathname)){
    const allowed=new URLSearchParams();
    for(const key of ["query","kind","libraryId","status","season","washPreview","view","run","ep"]){
      const value=u.searchParams.get(key);if(value!==null&&value.length<=768)allowed.set(key,value);
    }
    if (u.searchParams.get("flow") === "manual") allowed.set("flow", "manual");
    return u.pathname+(allowed.size?"?"+allowed:"");
  }
  if(u.pathname==="/resources"){
    const filters={cloudType:["115"],transferType:["share","ed2k","magnet"],provider:["pansou","telegram","torznab","rss"],
      linkState:["ok","unchecked","suspected_invalid","permanent_invalid"]};
    for(const [key,choices] of Object.entries(filters)){
      const value=u.searchParams.get(key);if(value && choices.includes(value))params.set(key,value);
    }
  }
  if(u.pathname==="/subscriptions"){
    const keyword=u.searchParams.get("q");if(keyword!==null && keyword.length<=768)params.set("q",keyword);
  }
  return u.pathname+(params.size?"?"+params:"");
}

export function decisionHref(id:string, stamp?:string, proposal?:string, origin?:string, washBatch?:string){
  const base="/jobs/decisions/"+encodeURIComponent(id);
  const params=new URLSearchParams();
  if(stamp) params.set("at",stamp);
  if(proposal) params.set("proposal",proposal);
  if(id.startsWith("wash:")&&washBatch&&/^[\w-]{1,100}$/.test(washBatch))params.set("batch",washBatch);
  const back=decisionOrigin(origin);if(back)params.set("returnTo",back);
  return params.size ? base+"?"+params : base;
}

export function readDecision(id:string,signal?:AbortSignal){
  return api<Page>("/api/v1/reviews/inbox?"+new URLSearchParams({scope:"all",limit:"1",decisionId:id}),{signal});
}

// Only describe persisted evidence. Opening one of these links is read-only;
// the live recovery capability, not this list snapshot, enables any command.
export function fileDecisionLabel(item: Decision) {
  if(item.fileEvidence==="excludes_episode") return {action:"查看补集方案", reason:"原转存文件不含本集"};
  if(item.fileEvidence==="incomplete_manifest") return {action:"查看原下载清单", reason:"原下载清单不完整"};
  return {action:"查看文件处理方式", reason:"查看文件处理方式"};
}

// Domain-specific workbenches share the authoritative command handlers and versions.
// Resolving a decision is metadata-only; never auto-submit or verify a remote file here.
export function decisionTarget(item:Decision,scope:DecisionScope){
  const p=new URLSearchParams();
  if(item.kind==="wash"&&item.itemId){return {href:decisionHref(item.id,item.updatedAt,undefined,undefined,item.ownerId),action:"核对版本"};}
  if(item.kind==="upgrade" && item.itemId){
    p.set("run",item.ownerId);p.set("item",item.itemId);p.set("from",scope==="all"?"inbox":"reviews");
    return {href:"/library/upgrades?"+p,action:item.reason==="original_request"?"核对原请求":item.reason==="ownership"?"确认文件归属":item.reason==="media_spec"?"核对实际规格":"比较版本"};
  }
  if(item.kind==="import" && item.itemId){
    p.set("run",item.ownerId);p.set("group",item.itemId);p.set("status",item.reason||"attention");
    return {href:"/library/import?"+p,action:item.reason==="recycle"?"核对冲突":"选择作品"};
  }
  if(item.kind==="recycle"){
    p.set("entry",item.ownerId);
    return {href:"/resources/recycle?"+p,action:"核对回收文件"};
  }
  if(item.kind==="media" && item.subscriptionId && item.episode && item.itemId==null){
    const ref={subscriptionId:item.subscriptionId,domainTaskId:item.ownerId,episode:item.episode,season:item.season};
    if(item.reason==="episode_mapping") return {href:subscriptionUrl(ref,"mapping"),action:"核对编号"};
    if(item.reason==="source_choice") return {href:subscriptionUrl(ref,"candidates"),action:"选择资源"};
    if(item.reason==="original_file") return {href:subscriptionUrl(ref,"files"),action:fileDecisionLabel(item).action};
  }
  const action: Record<string, string> = {
    source_choice: "选择资源",
    episode_mapping: "核对编号",
    original_transfer: transferReviewLabels[item.transferReview ?? "unknown"]?.action ?? transferReviewLabels.unknown.action,
    original_file: fileDecisionLabel(item).action,
    file_target_conflict: "核对文件身份",
  };
  if(item.id.startsWith("transfer:") || (item.kind === "import" && item.itemId == null && item.reason === "original_request")){
    return {href:"/resources/transfers/"+encodeURIComponent(item.ownerId),action:item.reason === "original_request" ? "核对原转存" : "查看转存记录"};
  }
  return {href:"/jobs/"+encodeURIComponent(item.id),action:action[item.reason||""]||"查看任务"};
}
