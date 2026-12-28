import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../../api";
import type { components } from "../../generated/api";
import { dateTimeLabel, transferDiagnosticStageLabels, transferStateLabel } from "../../uiLabels";
import { ErrorState, Loading } from "../ui";

type Report = components["schemas"]["DiagnosticReport"];
const sources = { job: "作业", task: "任务", transfer: "转存", delivery: "交付", update: "更新" };

export function DiagnosticDetails({ url, showOriginalTransfer = false }: { url: string; showOriginalTransfer?: boolean }) {
  const [open, setOpen] = useState(false);
  const report = useQuery({
    queryKey: ["diagnostics", url], enabled: open,
    queryFn: ({ signal }) => api<Report>(url, { signal }),
    refetchInterval: (query) => showOriginalTransfer && open && !document.hidden && query.state.status !== "error" ? 10000 : false,
  });
  return <details className="secondary-details" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{showOriginalTransfer ? "原转存核对记录" : "关联诊断"}</summary>
    {open && (report.isPending ? <Loading /> : report.error ? <ErrorState error={report.error} /> : report.data && <>
      <Button asChild variant="outline"><a href={`${url}?download=true`}>导出脱敏诊断</a></Button>
      <ol className="timeline">
        {report.data.entries.map((entry, index) => <li key={`${entry.id}:${entry.stage}:${index}`}>
          <strong>{sources[entry.source]}</strong> <code className="break-all">{entry.id}</code>
          <p>{[
            entry.source === "transfer" && entry.stage
              ? transferDiagnosticStageLabels[entry.stage] || entry.stage : entry.stage,
            entry.source === "transfer" && entry.stage === "transfer_snapshot" ? transferStateLabel(entry.state)
              : entry.source === "transfer" && entry.stage === "reservation_outcome" && entry.state
                ? ({ accepted: "已记录受理", completed: "已完成", failed: "失败", uncertain: "结果未确认" } as Record<string, string>)[entry.state] || "待核对"
                : entry.state, entry.code,
          ].filter(Boolean).join(" · ")}</p>
          {entry.at && <time>{dateTimeLabel(entry.at)}</time>}
        </li>)}
      </ol>
    </>)}
  </details>;
}
