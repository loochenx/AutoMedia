import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../../api";
import type { components } from "../../generated/api";
import { dateTimeLabel, pipelineStageLabel, stateLabel, transferDiagnosticStageLabels, transferStateLabel } from "../../uiLabels";
import { nonemptyText, panelRecords, recordObject } from "../lib/panelRecords";
import { Empty, Loading } from "../ui";
import { PanelReadError, ReadPanelBoundary } from "./ReadPanelBoundary";

type Entry = components["schemas"]["DiagnosticEntry"];
const sources = { job: "作业", task: "任务", transfer: "转存", delivery: "交付", update: "更新" };
const orderStageLabels: Record<string, string> = {select: "选源", deliver: "交付"};
const reservation: Record<string, string> = { accepted: "已记录受理", completed: "已完成", failed: "失败", uncertain: "结果未确认" };
function validEntry(entry: unknown): entry is Entry {
  return recordObject(entry) && nonemptyText(entry.id) && nonemptyText(entry.source) && Object.hasOwn(sources, entry.source)
    && ["stage", "state", "at", "code"].every(field => entry[field] == null || typeof entry[field] === "string");
}

function EntryDetails({ entry }: { entry: Entry }) {
  const { source, stage, state, id, at, code } = entry;
  const stageText = source === "transfer" && stage && Object.hasOwn(transferDiagnosticStageLabels, stage)
    ? transferDiagnosticStageLabels[stage] : source === "task" ? (orderStageLabels[stage ?? ""] || pipelineStageLabel(stage) || stage) : stage;
  const snapshot = transferStateLabel(state);
  const stateText = source === "transfer" && stage === "transfer_snapshot"
    ? (typeof snapshot === "string" ? snapshot : "待确认")
    : source === "transfer" && stage === "reservation_outcome" && state
      ? (Object.hasOwn(reservation, state) ? reservation[state] : "待核对") : (source === "job" || source === "task") && state ? stateLabel(state) : state;
  return <li>
    <strong>{sources[source]}</strong> <code className="break-all">{id}</code>
    <p>{[stageText, stateText, code].filter(Boolean).join(" · ")}</p>
    {at && <time>{dateTimeLabel(at)}</time>}
  </li>;
}

export function DiagnosticDetails({ url, showOriginalTransfer = false }: { url: string; showOriginalTransfer?: boolean }) {
  const [open, setOpen] = useState(false);
  const report = useQuery({
    queryKey: ["diagnostics", url], enabled: open, retry: false,
    queryFn: async ({ signal }) => panelRecords(await api<unknown>(url, { signal }), "entries", validEntry, "诊断记录"),
    refetchInterval: (query) => showOriginalTransfer && open && !document.hidden && query.state.status !== "error" &&
      !query.state.data?.partial ? 10000 : false,
  });
  const retry = () => report.refetch({ cancelRefetch: false });
  return <details className="secondary-details" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{showOriginalTransfer ? "原转存核对记录" : "关联诊断"}</summary>
    {open && <ReadPanelBoundary key={url} title="诊断记录" retry={retry} busy={report.isFetching}>
      {() => report.isPending ? <Loading /> : report.isError ?
        <PanelReadError error={report.error} retry={retry} busy={report.isFetching} /> : report.data && <>
        <Button asChild variant="outline"><a href={`${url}?download=true`}>导出脱敏诊断</a></Button>
        {report.data.partial && <PanelReadError partial error={new Error("诊断记录数据不完整")} retry={retry} busy={report.isFetching} />}
        {report.data.items.length ? <ol className="timeline">
          {report.data.items.map((entry, index) => <EntryDetails key={`${entry.id}:${entry.stage}:${index}`} entry={entry} />)}
        </ol> : !report.data.partial && <Empty>暂无诊断记录</Empty>}
      </>}
    </ReadPanelBoundary>}
  </details>;
}
