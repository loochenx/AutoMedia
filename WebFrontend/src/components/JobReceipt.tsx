import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { useVisiblePollInterval } from "../hooks";
import { jobDetailUrl } from "../features/jobs/presentation";
import { stateLabel } from "../uiLabels";
import type { AsyncJobResponse, JobDetail } from "../types";

const unsettled = new Set(["queued", "running", "waiting_retry", "cancel_requested", "waiting_resource"]);
const validId = /^(?:job|media):[a-zA-Z0-9_-]{1,128}$/;

export function useJobReceipt() {
  const [params,setParams]=useSearchParams();
  const supplied=params.get("receipt") || "";
  const jobId=validId.test(supplied) ? supplied : "";
  const record=(response: Partial<AsyncJobResponse>)=>{
    const id=response?.jobId;
    if (id && validId.test(id)) {
      setParams(previous=>{
        const next=new URLSearchParams(previous);
        next.set("receipt",id);
        return next;
      }, {replace:true});
    }
  };
  return { jobId, record };
}

export function JobReceipt({jobId}: {jobId:string}) {
  const interval=useVisiblePollInterval(5000);
  const receipt=useQuery({
    queryKey:["job",jobId], enabled:!!jobId, retry:false,
    queryFn:({signal})=>api<JobDetail>("/api/v1/jobs/"+encodeURIComponent(jobId),{signal}),
    refetchInterval:query=>unsettled.has(query.state.data?.state || "") ? interval : false,
  });
  if (!jobId) return null;
  const state=receipt.data?.state;
  return <p role="status" className="row-actions">
    <span>{state ? stateLabel(state) : receipt.error ? "暂未读到本次结果" : "正在读取本次进度…"}</span>
    <Link to={jobDetailUrl(jobId)}>查看本次结果</Link>
  </p>;
}
