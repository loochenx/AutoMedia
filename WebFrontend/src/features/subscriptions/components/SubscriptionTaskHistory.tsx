import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../../../api";
import type { components } from "../../../generated/api";
import { dateTimeLabel, episodeCode, episodeOutputLabel, episodeStatusLabel, episodeStatusLabels } from "../../../uiLabels";
import { Empty, Loading, OffsetPager } from "../../../shared/ui";
import { PanelReadError, ReadPanelBoundary } from "../../../shared/components/ReadPanelBoundary";
import { nonemptyText, nonnegativeInteger, panelRecords, recordObject } from "../../../shared/lib/panelRecords";

type Row = Pick<components["schemas"]["TaskResponse"], "id" | "updatedAt" | "season" | "episode" | "episodeOutput"> & { state: string };
const validRow = (row: unknown): row is Row => {
  if (!recordObject(row) || !nonemptyText(row.id) || !nonemptyText(row.state) || !nonemptyText(row.updatedAt) ||
      !nonnegativeInteger(row.season) || !nonnegativeInteger(row.episode)) return false;
  const output = row.episodeOutput;
  return output == null || (recordObject(output) && nonnegativeInteger(output.episode) &&
    nonnegativeInteger(output.season) && nonnegativeInteger(output.tmdbId) && output.tmdbId > 0);
};
const title = "任务历史";
const limit = 25;

export function SubscriptionTaskHistory({ subscriptionId, isSeries }: { subscriptionId: string; isSeries: boolean }) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const history = useQuery({
    queryKey: ["subscription-history", subscriptionId, offset], enabled: !!subscriptionId && open, retry: false,
    queryFn: async ({ signal }) => {
      const value = await api<unknown>(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/history?offset=${offset}`, { signal });
      const records = panelRecords(value, "items", validRow, title);
      const next = recordObject(value) ? value.nextOffset : undefined;
      const hasNext = next === offset + limit;
      return { ...records, hasNext, partial: records.partial || (next !== null && !hasNext) };
    },
  });
  const retry = () => history.refetch({ cancelRefetch: false });
  return <details className="secondary-details" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>{title}</summary>
    {open && <ReadPanelBoundary key={offset} title={title} retry={retry} busy={history.isFetching}>
      {() => history.isPending ? <Loading /> : <>
        {history.isError && <PanelReadError error={history.error} retry={retry} busy={history.isFetching} />}
        {history.data && <>
          {history.data.partial && !history.isError && <PanelReadError partial error={new Error("任务历史数据不完整")} retry={retry} busy={history.isFetching} />}
          {history.data.items.length > 0 ? <ul>{history.data.items.map((task, i) => <li key={task.id + ":" + i}>
            {isSeries && `${episodeCode(task.season, task.episode)} · `}
            {Object.hasOwn(episodeStatusLabels, task.state) ? episodeStatusLabel(task.state) : "未知"} · {dateTimeLabel(task.updatedAt)}
            {task.episodeOutput && <span className="muted"> · 任务整理编号 {episodeOutputLabel(task.episodeOutput)}</span>}
          </li>)}</ul> : !history.data.partial && !history.isError && <Empty>{offset ? "本页暂无任务" : "暂无任务历史"}</Empty>}
        </>}
        <OffsetPager label="任务历史分页" limit={limit} offset={offset} hasNext={!!history.data?.hasNext} onChange={setOffset} />
      </>}
    </ReadPanelBoundary>}
  </details>;
}
