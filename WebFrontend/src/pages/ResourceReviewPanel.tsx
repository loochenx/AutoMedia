import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../api";
import { Empty, ErrorState, Loading, LoadMore } from "../components/UI";
import { episodeReviewAction, jobDetailUrl, resourceWaitAction } from "../features/jobs/presentation";
import type { components } from "../generated/api";
import type { CursorPage, JobSummary } from "../types";

type ResourceReview = components["schemas"]["ResourceReview"];
type Entry = {id:string;title:string;href:string;action:string;category:ResourceReview["category"] | "numbering" | "source"};
const labels = {
  numbering:["核对编号","来源季集与入库编号需要对齐。"],
  source:["选择资源","从已准备好的候选中选择来源。"],
  original_request:["核对原请求","先确认已有转存或下载，不重复提交。"],
  file_selection:["指认文件","核对原批次内应使用的文件。"],
  identity_conflict:["文件身份冲突","先处理已绑定的文件或编号冲突。"],
  media_spec:["核验实际规格","来源标题不等于实际视频轨道。"],
  ownership:["确认文件归属","用户提供的原文件不会自动处理。"],
  version_choice:["决定保留哪个版本","先比较当前版和候选，再单独确认替换。"],
} as const;

function mediaEntry(job:JobSummary): Entry | null {
  const code = job.deliveryHoldCode || job.error?.code;
  const action = job.resourceWait?.reason === "source_numbering" ? resourceWaitAction(job) : episodeReviewAction(job);
  const base = {id:job.id,title:job.title,href:jobDetailUrl(job.id),action:"查看详情"};
  if (job.resourceWait?.reason === "source_numbering" || action?.label.includes("编号")) {
    return {...base, href:action?.href || base.href, action:action?.label || "核对编号", category:"numbering"};
  }
  if (code === "file_target_conflict") return {...base, category:"identity_conflict", action:"核对文件身份"};
  if (["file_not_matched","file_identity_unconfirmed"].includes(code || "")) {
    return {...base, href:action?.href || base.href, action:"指认文件", category:"file_selection"};
  }
  if (code === "provider_unconfirmed" || /原转存|历史下载/.test(action?.label || "")) {
    return {...base, href:action?.href || base.href, action:"查看原请求", category:"original_request"};
  }
  if (job.state === "waiting_user" && job.canSelectCandidate) {
    return {...base, action:"查看候选资源", category:"source"};
  }
  return null;
}

export function ResourceReviewPanel({search}: {search:string}) {
  const upgrades = useQuery({
    queryKey:["resource-reviews","upgrade"], queryFn:({signal})=>api<ResourceReview[]>("/api/v1/reviews?scope=upgrade",{signal}),
    refetchInterval: 10000,
  });
  const media = useInfiniteQuery({
    queryKey:["resource-reviews","media"], initialPageParam:"",
    queryFn:({pageParam,signal})=>api<CursorPage<JobSummary>>(
      "/api/v1/jobs?module=media&states=waiting_user,failed&disposition=human&limit=100"
      + (pageParam ? "&cursor="+encodeURIComponent(pageParam) : ""), {signal},
    ),
    getNextPageParam:last=>last.nextCursor || undefined,
    refetchInterval: query=>query.state.data?.pages.length === 1 ? 10000 : false,
  });
  const entries:Entry[] = [
    ...((upgrades.data || []).filter(review=>review.run_id).map(review=>({
      id:"upgrade:"+review.id, title:review.path || "待确认版本",
      href:"/library/upgrades?run="+encodeURIComponent(review.run_id || "")+"&from=reviews",
      action: review.category === "original_request" ? "查看原请求" : "查看洗版计划",
      category:review.category,
    }))),
    ...((media.data?.pages.flatMap(page=>page.items) || []).map(mediaEntry).filter((entry):entry is Entry=>!!entry)),
  ];
  const unique = [...new Map(entries.map(entry=>[entry.id,entry])).values()];
  const error = upgrades.error || media.error;
  return <section className="resource-review-panel" aria-label="资源待确认">
    <p className="muted">只列需要你决定的事项。网络重试和仍在处理的请求留在作业队列。</p>
    {error && <ErrorState error={error} />}
    {(upgrades.isLoading || media.isLoading) && <Loading />}
    {!error && upgrades.data && media.data && !unique.length && !media.hasNextPage &&
      <Empty hint="等待资源、自动重试和进行中的工作不计在这里。">暂无需要你确认的资源</Empty>}
    {(Object.keys(labels) as Entry["category"][]).map(category=>{
      const group = unique.filter(entry=>entry.category === category);
      if (!group.length) return null;
      return <section className="panel" key={category} aria-label={labels[category][0]}>
        <h2>{labels[category][0]} · {group.length} 项</h2>
        <p className="muted">{labels[category][1]}</p>
        <ul className="resource-review-list">{group.map(entry=>
          <li key={entry.id}><span>{entry.title}</span>
            <Link className="button-link" to={entry.href} state={{jobSearch:search}}>{entry.action}</Link>
          </li>
        )}</ul>
      </section>;
    })}
    {media.hasNextPage && <LoadMore loaded={media.data?.pages.reduce((total,page)=>total+page.items.length,0) || 0}
      onMore={()=>void media.fetchNextPage()} loading={media.isFetchingNextPage} />}
  </section>;
}
