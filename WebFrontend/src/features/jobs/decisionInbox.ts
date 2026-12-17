import { useInfiniteQuery } from "@tanstack/react-query";
import { subscriptionUrl } from "./presentation";
import { api } from "../../api";
import type { components } from "../../generated/api";
import { useVisiblePollInterval } from "../../hooks";

export type Decision = components["schemas"]["DecisionItem"];
export type DecisionScope = "all" | "resources";
export type DecisionContext = {scope:DecisionScope;cursor:string;hasMore:boolean;originId?:string;previousCursor?:string};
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
    refetchInterval:query=>query.state.data?.pages.length===1 ? poll : false,
  });
}

export function decisionTarget(item:Decision,scope:DecisionScope){
  const p=new URLSearchParams();
  if(item.kind==="upgrade" && item.itemId){
    p.set("run",item.ownerId);p.set("item",item.itemId);p.set("from",scope==="all"?"inbox":"reviews");
    return {href:"/library/upgrades?"+p,action:item.reason==="original_request"?"核对原请求":"查看洗版项"};
  }
  if(item.kind==="import" && item.itemId){
    p.set("run",item.ownerId);p.set("group",item.itemId);p.set("status",item.reason||"attention");
    return {href:"/library/import?"+p,action:item.reason==="recycle"?"核对冲突":"选择作品"};
  }
  if(item.kind==="recycle"){
    p.set("view","recycle");p.set("entry",item.ownerId);
    return {href:"/resources?"+p,action:"核对回收文件"};
  }
  if(item.kind==="media" && item.subscriptionId && item.episode && item.itemId==null){
    const ref={subscriptionId:item.subscriptionId,domainTaskId:item.ownerId,episode:item.episode,season:item.season};
    if(item.reason==="episode_mapping") return {href:subscriptionUrl(ref,"mapping"),action:"核对编号"};
    if(item.reason==="original_file") return {href:subscriptionUrl(ref,"files"),action:"指认文件"};
  }
  const action:Record<string,string>={episode_mapping:"核对编号",original_transfer:"核对原请求",original_file:"指认文件",file_target_conflict:"核对文件身份"};
  return {href:"/jobs/"+encodeURIComponent(item.id),action:action[item.reason||""]||"查看任务"};
}
