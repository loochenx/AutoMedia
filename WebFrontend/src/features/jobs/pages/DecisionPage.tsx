import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, Navigate, useLocation, useParams, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { ReviewNextLink } from "../components/ReviewNextLink";
import { SourceNumberingReview } from "../../episodes/components/SourceNumberingReview";
import { Empty, ErrorState, Loading, PageHeader } from "../../../shared/ui";
import { decisionHref, decisionOrigin, decisionTarget, readDecision, type Decision } from "../decisionInbox";
import { episodeReviewAction,jobDetailUrl } from "../presentation";
import type { EpisodeWorkView, JobDetail, SubscriptionDetail } from "../../../types";
import { SubscriptionCandidates, TransferFileDialog, fileReviewSuccessMessage } from "../../subscriptions/components/TransferFilePicker";

function Numbering({item,done,proposalToken}:{item:Decision;done:()=>void;proposalToken:string|null}){
  const sub=useQuery({queryKey:["subscription",item.subscriptionId],queryFn:({signal})=>
    api<SubscriptionDetail>("/api/v1/subscriptions/"+encodeURIComponent(item.subscriptionId!),{signal})});
  const tmdb=sub.data?.tmdbId;
  const work=useQuery({queryKey:["episode-work",tmdb],enabled:!!tmdb,queryFn:({signal})=>
    api<EpisodeWorkView>("/api/v1/episode-identities/"+tmdb,{signal})});
  if(sub.error||work.error)return <ErrorState error={sub.error||work.error}/>;
  if(sub.isPending||(tmdb&&work.isPending))return <Loading/>;
  if(!work.data?.primaryTmdbId)return <Empty>尚未确认主条目，不能确认来源编号</Empty>;
  return <SourceNumberingReview tmdbId={work.data.primaryTmdbId} readOnly={!work.data.commandsEnabled}
    focus={{season:item.season!,episode:item.episode!,taskId:item.ownerId,updatedAt:item.updatedAt,episodeId:item.numberingEpisodeId,proposalToken}} onConfirmed={done}/>;
}

// Inspect the local task first. A bookmark or opening a list row must never
// silently make a provider verification request.
function OriginalTransfer({item,refresh,complete}:{item:Decision;refresh:()=>Promise<void>;complete:(s:string)=>void}){
  const [verify,setVerify]=useState(false);
  const job=useQuery({queryKey:["job",item.id],queryFn:({signal})=>api<JobDetail>("/api/v1/jobs/"+encodeURIComponent(item.id),{signal})});
  if(job.isPending)return <Loading/>;
  if(job.error)return <ErrorState error={job.error}/>;
  const data=job.data, action=episodeReviewAction(data);
  const record=<Link to={jobDetailUrl(item.id)}>查看原任务记录</Link>;
  if(data.domainTaskId!==item.ownerId || data.subscriptionId!==item.subscriptionId || action?.code!=="original_request")
    return <><p>这项待办已有变化。</p>{record}</>;
  if(action.record)return <><p>原请求已有记录，不会重复提交。</p>{record}</>;
  const check=new URL(action.href,"https://local.invalid").searchParams.get("action")==="check-transfer";
  if(check && !verify)return <><p>核对所选任务的原下载目录，不会重新转存。</p><button className="primary" onClick={()=>setVerify(true)}>核对原下载目录</button></>;
  return <TransferFileDialog single taskId={item.ownerId} verify={check&&verify}
    episode={item.episode && item.season!=null ? item.season+"x"+item.episode:null}
    onClose={()=>complete("已关闭文件核对。")} onDone={refresh} onConfirmed={r=>complete(fileReviewSuccessMessage(r))}/>;
}

export function DecisionPage(){
  const {decisionId=""}=useParams();
  return <DecisionContent key={decisionId} id={decisionId}/>;
}

function DecisionContent({id}:{id:string}){
  const loc=useLocation();
  const [params]=useSearchParams();
  const client=useQueryClient();
  const [receipt,setReceipt]=useState("");
  const back=decisionOrigin(loc.state?.decisionReturn) || decisionOrigin(params.get("returnTo"));
  const result=useQuery({queryKey:["current-decision",id],queryFn:({signal})=>readDecision(id,signal),
    staleTime:0,refetchOnMount:"always",retry:false});
  const refresh=async()=>{
    await Promise.all(["decision-inbox","job-summary","jobs","job","subscriptions","subscription","subscription-gaps"].map(key=>
      client.invalidateQueries({queryKey:[key]})));
  };
  const ret=<>{back && <Link className="detail-back" to={back} state={loc.state?.decisionReturnState}>返回原页面</Link>}
    {loc.state?.decision ? <ReviewNextLink/> : <Link to="/jobs/inbox">返回待办</Link>}</>;
  if(receipt)return <>{ret}<p role="status">{receipt}</p>{id.startsWith("media:")&&<Link to={jobDetailUrl(id)}>查看任务结果</Link>}</>;
  if(result.isPaused)return <Empty>网络未连接，暂时无法核对这项待办</Empty>;
  if(result.isPending || (!result.isError && !result.isFetchedAfterMount))return <>{ret}<Loading/></>;
  if(result.error)return <>{ret}<ErrorState error={result.error}/></>;
  const item=result.data.items.find(row=>row.id===id);
  if(!item)return <>{ret}<Empty>这项待办已结束或不再需要处理</Empty>
    {/^(media|job):/.test(id)&&<Link to={jobDetailUrl(id)}>查看任务记录</Link>}</>;
  const scope=loc.state?.decision?.scope==="resources"?"resources":"all";
  const target=decisionTarget(item,scope);
  if(params.get("at") && params.get("at")!==item.updatedAt)return <>{ret}<p role="status">这项待办已有变化。</p>
    <Link to={decisionHref(id,item.updatedAt,undefined,back||undefined)} replace state={loc.state}>查看最新待办</Link></>;
  const title=<PageHeader title={target.action+" · "+item.title}/>;
  if(item.kind==="media" && item.reason==="episode_mapping" && item.subscriptionId && item.season!=null && item.episode)
    return <>{ret}{title}<Numbering item={item} proposalToken={params.get("proposal")} done={()=>{setReceipt("编号已确认，未提交转存。");void refresh();}}/></>;
  if(item.kind==="media" && item.reason==="source_choice")
    return <>{ret}{title}<SubscriptionCandidates taskId={item.ownerId} expectedDecisionAt={item.updatedAt} onDone={refresh} onSelected={()=>setReceipt("已选择资源，后续结果可在任务中查看。")}/></>;
  if(item.kind==="media" && item.reason==="original_transfer")
    return <>{ret}{title}<OriginalTransfer item={item} refresh={refresh} complete={setReceipt}/></>;
  if(item.kind==="media" && item.reason==="original_file")
    return <>{ret}{title}<TransferFileDialog single taskId={item.ownerId} verify={false}
      episode={item.episode && item.season!=null ? item.season+"x"+item.episode:null}
      onClose={()=>setReceipt("已关闭文件核对。")} onDone={refresh} onConfirmed={r=>setReceipt(fileReviewSuccessMessage(r))}/></>;
  // Exact run/item/group/entry (or read-only task result), with the domain's same
  // ownership/version checks and single mutation owner. Never open a verify=true provider read.
  const destination=new URL(target.href,"https://app.invalid");
  destination.searchParams.set("pending",id);
  destination.searchParams.set("decisionAt",item.updatedAt);
  if(back)destination.searchParams.set("returnTo",back);
  return <Navigate replace to={destination.pathname+destination.search} state={{...loc.state,canonicalDecision:id}}/>;
}
