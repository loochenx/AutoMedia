import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useInfiniteQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, ApiError } from "../../../api";
import { Empty, ErrorState, Loading, LoadMore } from "../../../shared/ui";
import { episodeReviewAction, jobDetailUrl, resourceWaitAction } from "../../jobs/presentation";
import { useVisiblePollInterval } from "../../../hooks";
import type { components } from "../../../generated/api";
import type { CursorPage, JobSummary } from "../../../types";

type ResourceReview = components["schemas"]["ResourceReview"];
type Entry = {id:string;title:string;href:string;action:string;category:ResourceReview["category"] | "numbering" | "source" | "manual"};
const labels = {
  numbering:["核对编号","来源季集与入库编号需要对齐。"],
  source:["选择资源","从已准备好的候选中选择来源。"],
  manual:["其他待办","查看阻塞原因与可用操作。"],
  original_request:["核对原请求","先确认已有转存或下载，不重复提交。"],
  file_selection:["原转存文件","查看原转存记录与可用操作。"],
  identity_conflict:["文件身份冲突","先处理已绑定的文件或编号冲突。"],
  media_spec:["核验实际规格","来源标题不等于实际视频轨道。"],
  ownership:["确认文件归属","用户提供的原文件不会自动处理。"],
  version_choice:["决定保留哪个版本","先比较当前版和候选，再单独确认替换。"],
} as const;

function mediaEntry(job:JobSummary): Entry {
  const code = job.deliveryHoldCode || job.error?.code;
  const action = job.resourceWait?.reason === "source_numbering" ? resourceWaitAction(job) : episodeReviewAction(job);
  const base = {id:job.id,title:job.title,href:jobDetailUrl(job.id),action:"查看详情"};
  if (job.resourceWait?.reason === "source_numbering" || action?.code === "numbering") {
    return {...base, href:action?.href || base.href, action:action?.label || "核对编号", category:"numbering"};
  }
  if (code === "file_target_conflict") return {...base, category:"identity_conflict", action:"核对文件身份"};
  if (["file_not_matched","file_identity_unconfirmed"].includes(code || "")) {
    return {...base, href:action?.href || base.href, action:"查看文件处理方式", category:"file_selection"};
  }
  if (code === "provider_unconfirmed" || action?.code === "original_request") {
    return {...base, href:action?.href || base.href, action:"查看原请求", category:"original_request"};
  }
  if (job.state === "waiting_user" && job.canSelectCandidate) {
    return {...base, action:"查看候选资源", category:"source"};
  }
  return {...base, category:"manual"};
}

type ReviewItem = ResourceReview & {item_id?:string};
type ReviewPage = Omit<components["schemas"]["ReviewPage"],"items"|"total"> & { items: ReviewItem[]; total:number|null };
async function reviewPage(cursor: string, signal: AbortSignal): Promise<ReviewPage> {
  try {
    return await api<ReviewPage>("/api/v1/reviews/page?limit=50"+(cursor ? "&cursor="+encodeURIComponent(cursor) : ""),{signal});
  } catch (error) {
    if (cursor || !(error instanceof ApiError) || error.status !== 404) throw error;
    const items=await api<ResourceReview[]>("/api/v1/reviews?scope=upgrade",{signal});
    return {items,total:null,nextCursor:null,asOf:""};
  }
}

export function ResourceReviewPanel({search}: {search:string}) {
  const poll=useVisiblePollInterval(10000);
  const upgrades = useInfiniteQuery({
    queryKey:["resource-reviews","upgrade"], initialPageParam:"",
    queryFn:({pageParam,signal})=>reviewPage(pageParam,signal),
    getNextPageParam:last=>last.nextCursor || undefined,
    refetchInterval:query=>query.state.data?.pages.length===1 ? poll : false,
  });
  const media = useInfiniteQuery({
    queryKey:["resource-reviews","media"], initialPageParam:"",
    queryFn:({pageParam,signal})=>api<CursorPage<JobSummary>>(
      "/api/v1/jobs?module=media&states=waiting_user,failed&disposition=human&limit=100"
      + (pageParam ? "&cursor="+encodeURIComponent(pageParam) : ""), {signal},
    ),
    getNextPageParam:last=>last.nextCursor || undefined,
    refetchInterval: query=>query.state.data?.pages.length === 1 ? poll : false,
  });
  const entries:Entry[] = [
    ...((upgrades.data?.pages.flatMap(page=>page.items) || []).filter(review=>review.run_id).map(review=>({
      id:"upgrade:"+review.id, title:review.path || "待确认版本",
      href:"/library/upgrades?run="+encodeURIComponent(review.run_id || "")+"&from=reviews"+(review.item_id ? "&item="+encodeURIComponent(review.item_id) : ""),
      action: review.category === "original_request" ? "查看原请求" : "查看洗版计划",
      category:review.category,
    }))),
    ...((media.data?.pages.flatMap(page=>page.items) || []).filter(job=>["waiting_user","failed"].includes(job.state)).map(mediaEntry)),
  ];
  const unique = [...new Map(entries.map(entry=>[entry.id,entry])).values()];
  const order=(Object.keys(labels) as Entry["category"][]).flatMap(category=>unique.filter(entry=>entry.category===category));
  const error = upgrades.error || media.error;
  const upgradeTotal=upgrades.data?.pages[0]?.total;
  const mediaTotal=media.data?.pages[0]?.total;
  return <section className="resource-review-panel" aria-label="资源待确认">
    {!error && upgradeTotal != null && mediaTotal != null &&
      <p aria-live="polite">已显示 {unique.length} 项 · 共 {upgradeTotal+mediaTotal} 项</p>}
    {upgradeTotal === null && <p className="muted">当前服务仅返回最近的资源待办，不能确认总数。</p>}
    {error && <ErrorState error={error} />}
    {(upgrades.isLoading || media.isLoading) && <Loading />}
    {!error && upgrades.data && media.data && !unique.length && !media.hasNextPage && !upgrades.hasNextPage &&
      <Empty>暂无待处理事项</Empty>}
    {(Object.keys(labels) as Entry["category"][]).map(category=>{
      const group = unique.filter(entry=>entry.category === category);
      if (!group.length) return null;
      return <CardSection key={category} aria-label={labels[category][0]}>
        <h2>{labels[category][0]}</h2>
        <ul className="resource-review-list">{group.map(entry=>
          <li key={entry.id}><span>{entry.title}</span>
            <Button asChild variant="outline"><Link to={entry.href} state={{jobSearch:search,reviewTrail:order.slice(order.indexOf(entry)+1,order.indexOf(entry)+51).map(item=>item.href)}}>{entry.action}</Link></Button>
          </li>
        )}</ul>
      </CardSection>;
    })}
    {upgrades.hasNextPage && <div role="group" aria-label="更多洗版待办"><LoadMore
      loaded={upgrades.data?.pages.reduce((total,page)=>total+page.items.length,0) || 0}
      onMore={()=>void upgrades.fetchNextPage()} loading={upgrades.isFetchingNextPage} failed={upgrades.isFetchNextPageError} /></div>}
    {media.hasNextPage && <div role="group" aria-label="更多媒体待办"><LoadMore
      loaded={media.data?.pages.reduce((total,page)=>total+page.items.length,0) || 0}
      onMore={()=>void media.fetchNextPage()} loading={media.isFetchingNextPage} failed={media.isFetchNextPageError} /></div>}
  </section>;
}
