import { useEffect,useRef,useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../../../api";
import type { components } from "../../../generated/api";
import { TransferObservation } from "./TransferObservation";
import { dateTimeLabel } from "../../../uiLabels";

type Facts = components["schemas"]["EpisodeTransferFacts"];
const submission = { prepared: "已准备，未见受理回执", accepted: "115 已受理", rejected: "115 已拒绝", unknown: "未证实受理" };
const cloud = { processing: "处理中", completed: "已完成", failed: "115 已确认失败", unknown: "结果未确认" };
const file = { matched: "已匹配", excludes_episode: "原文件不含本集", conflict: "集号冲突", unknown: "归属未确认" };
const inventory = { present: "已入库", missing: "缺集", unverified: "库存未核实" };

// Outside the task detail, read on expansion only; this component never mounts
// observation controls or issues a write. Scope batch rows to the recorded id.
export function EpisodeFactsDisclosure({taskId, batchId}: {taskId:string; batchId?:string}) {
  const [open,setOpen]=useState(false);
  return <details className="secondary-details" onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>查看本集状态</summary>
    {open && <TransferFacts key={taskId} jobId={"media:"+taskId} parentUpdatedAt={0} readOnly batchId={batchId}/>}
  </details>;
}

export function TransferFacts({jobId, parentUpdatedAt, readOnly=false, batchId}: {jobId: string; parentUpdatedAt:number; readOnly?:boolean; batchId?:string}) {
  const query = useQuery({
    queryKey: batchId ? ["transfer-facts", jobId, batchId] : ["transfer-facts", jobId],
    queryFn: ({signal}) => api<Facts>(`/api/v1/jobs/${encodeURIComponent(jobId)}/transfer-facts` + (batchId ? "?batch=" + encodeURIComponent(batchId) : ""), {signal}),
    retry: false, refetchOnWindowFocus: false, staleTime: 30000, refetchOnMount:"always",
    refetchInterval:readOnly ? () => document.hidden ? false : 30000 : false,
  });
  const previous = useRef({id:jobId, time:parentUpdatedAt});
  const refetch = query.refetch;
  useEffect(() => {
    const changed = previous.current.id === jobId && previous.current.time !== parentUpdatedAt;
    previous.current = {id:jobId,time:parentUpdatedAt};
    if (changed && !document.hidden) void refetch({cancelRefetch:false});
  }, [jobId,parentUpdatedAt,refetch]);
  if (query.isError) return <p role="status">本地核实记录暂不可读</p>;
  const f = query.data;
  if (!f) return <p role="status">正在读取核实记录…</p>;
  if (batchId && f.linkedTransferId !== batchId) return <p>本集当前任务已不关联此批次。</p>;
  const cloudLabel=f.reason === "target_conflict" ? "返回目录不符，所选目录的结果未确认" : cloud[f.cloud];
  return <section aria-label="核实结果">
    <dl className="detail-grid">
      <dt>原请求</dt><dd>{f.scope === "no_linked_request" ? "本集未关联转存请求" : f.reason === "duplicate" ? "已有相同请求，未证实本次受理" : submission[f.submission]}</dd>
      <dt>115 处理结果</dt><dd>{readOnly ? <>{cloudLabel}{f.cloudObservedAt && <small> · 确认于 {dateTimeLabel(f.cloudObservedAt)}</small>}</> : <TransferObservation key={jobId} jobId={jobId} parentUpdatedAt={parentUpdatedAt} original={cloudLabel} observedAt={f.cloudObservedAt} />}</dd>
      <dt>本集文件</dt><dd>{file[f.fileIdentity]}</dd>
      <dt>NAS 库存</dt><dd>{inventory[f.inventory]}{f.inventoryCheckedAt && <small> · {dateTimeLabel(f.inventoryCheckedAt)}</small>}</dd>
    </dl>
  </section>;
}
