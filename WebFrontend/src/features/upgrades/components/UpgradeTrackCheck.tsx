import { Button } from "@/components/ui/button";
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, ApiError } from "../../../api";
import { createRequestId } from "../../../requestId";
import { jobDetailUrl } from "../../jobs/presentation";
import { Link } from "react-router-dom";
import type { JobDetail } from "../../../types";
import type { components } from "../../../generated/api";

type Request = components["schemas"]["TrackInspection"];

export function UpgradeTrackCheck({run,item,version,candidate,onRepreview}:{
  run:string;item:string;version:number;candidate?:string;onRepreview?:()=>void;
}) {
  const [job,setJob] = useState("");
  const [frozen,setFrozen] = useState<Request|null>(null);
  const mutation = useMutation({
    mutationFn:(body:Request)=>api<components["schemas"]["TrackInspectionAccepted"]>(
      "/api/v1/upgrade-runs/"+encodeURIComponent(run)+"/items/"+encodeURIComponent(item)+"/inspect-tracks",
      {method:"POST",body:JSON.stringify(body)},
    ),
    onSuccess:(result)=>setJob(result.jobId),
    retry:false,
  });
  const status = useQuery({
    queryKey:["job",job],enabled:!!job,retry:false,
    queryFn:({signal})=>api<JobDetail>("/api/v1/jobs/"+encodeURIComponent(job),{signal}),
    refetchInterval:q=>!q.state.data || ["queued","running","waiting_retry"].includes(q.state.data.state) ? 5000:false,
  });
  const state=status.data?.state;
  const uncertain = !!frozen && !!mutation.error && !(mutation.error instanceof ApiError && mutation.error.status===409);
  return <div className="upgrade-track-observation">
    {!job && <>
      <p className="muted">只读取文件头，不下载整部视频，也不替换任何文件。</p>
      {mutation.error && <p role="alert">{uncertain ? "未收到回执，可以核对同一次请求。" : "文件或预览已变化，请重新预览。"}</p>}
      {(!mutation.error || uncertain) && <Button variant="outline" disabled={mutation.isPending} onClick={()=>{
        const body = frozen || {version,operationId:createRequestId(),candidateFileId:candidate || null};
        setFrozen(body);mutation.mutate(body);
      }}>{uncertain ? "核对本次规格请求" : candidate ? "核验当前版与所选候选" : "核验当前版规格"}</Button>}
    </>}
    {job && <>
      <p role="status">{state==="succeeded" ? "已核验轨道，重新预览可查看新证据。" :
        state==="failed" ? "未能取得可信规格，原版未修改。" :
        state==="cancelled" ? "规格核验已取消，原版未修改。" : "已安排规格核验，不会替换原版。"}</p>
      <Link to={jobDetailUrl(job)}>查看核验任务</Link>
      {state==="succeeded" && onRepreview && <Button variant="outline" onClick={onRepreview}>用新证据重新预览</Button>}
    </>}
  </div>;
}
