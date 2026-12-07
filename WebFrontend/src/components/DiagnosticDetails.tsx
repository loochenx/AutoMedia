import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api";
import type { components } from "../generated/api";
import { dateTimeLabel } from "../uiLabels";
import { ErrorState, Loading } from "./UI";

type Report = components["schemas"]["DiagnosticReport"];
const sources = { job: "作业", task: "任务", transfer: "转存", delivery: "交付", update: "更新" };

export function DiagnosticDetails({ url }: { url: string }) {
  const [open, setOpen] = useState(false);
  const report = useQuery({
    queryKey: ["diagnostics", url], enabled: open,
    queryFn: ({ signal }) => api<Report>(url, { signal }),
  });
  return <details className="secondary-details" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>关联诊断</summary>
    {open && (report.isPending ? <Loading /> : report.error ? <ErrorState error={report.error} /> : report.data && <>
      <a className="button-link" href={`${url}?download=true`}>导出脱敏诊断</a>
      <ol className="timeline">
        {report.data.entries.map((entry, index) => <li key={`${entry.id}:${entry.stage}:${index}`}>
          <strong>{sources[entry.source]}</strong> <code className="break-all">{entry.id}</code>
          <p>{[entry.stage, entry.state, entry.code].filter(Boolean).join(" · ")}</p>
          {entry.at && <time>{dateTimeLabel(entry.at)}</time>}
        </li>)}
      </ol>
    </>)}
  </details>;
}
