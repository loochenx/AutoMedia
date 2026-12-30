import { useQuery } from "@tanstack/react-query";
import { useLayoutEffect, useRef } from "react";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { useVisiblePollInterval } from "../../../hooks";
import { jobDetailUrl } from "../presentation";
import { stateLabel } from "../../../uiLabels";
import type { AsyncJobResponse, JobDetail } from "../../../types";

const unsettled = new Set(["queued", "running", "waiting_retry", "cancel_requested", "waiting_resource"]);
const validId = /^(?:job|media):[a-zA-Z0-9_-]{1,128}$/;

function receiptId(id?: string | null) {
  if (!id) return "";
  const normalized = id.includes(":") ? id : `job:${id}`;
  return validId.test(normalized) ? normalized : "";
}

export function useJobReceipt(...scopeKeys: string[]) {
  const [params,setParams]=useSearchParams();
  const { pathname, state } = useLocation();
  const scope = JSON.stringify([pathname, scopeKeys.map(key => params.getAll(key))]);
  const current = useRef({ params, setParams, state, scope });
  const mounted = useRef(false);
  useLayoutEffect(() => {
    current.current = { params, setParams, state, scope };
  }, [params, setParams, state, scope]);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const jobIds = [...new Set(params.getAll("receipt").slice(0,30).map(receiptId).filter(Boolean))];
  const jobId=jobIds[0] ?? "";
  const record=(response: Partial<AsyncJobResponse> & {jobIds?: string[] | null})=>{
    const id=receiptId(response?.jobId);
    // The in-flight action retained this render's scope. Update URL state
    // only while the user is still looking at that same operation scope.
    // Copy the latest non-scope params so the receipt can't undo navigation.
    if (id && mounted.current && current.current.scope === scope) {
      const { params, setParams, state } = current.current;
      const next = new URLSearchParams(params);
      next.delete("receipt");
      const ids = [id, ...(Array.isArray(response.jobIds) ? response.jobIds.filter((v): v is string => typeof v === "string").map(receiptId) : [])];
      for (const value of [...new Set(ids.filter(Boolean))].slice(0,30)) next.append("receipt", value);
      setParams(next, { replace: true, state });
    }
  };
  return { jobId, jobIds, record };
}

export function JobReceipt({jobId, href = jobDetailUrl(jobId), label = "查看本次结果"}: {
  jobId: string; href?: string; label?: string;
}) {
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
    <Link to={href}>{label}</Link>
  </p>;
}
