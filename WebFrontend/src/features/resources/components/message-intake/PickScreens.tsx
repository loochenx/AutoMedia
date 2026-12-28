import { Button } from "@/components/ui/button";
import { useQueries, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useCallback, useEffect } from "react";
import { useSearchParams } from "react-router-dom";
import { api } from "../../../../api";
import { useVisiblePollInterval } from "../../../../hooks";
import { Empty, Loading } from "../../../../shared/ui";
import { PackFillDialog, type Resumable } from "../../../subscriptions/components/packParts";
import { bindLegacyPackOperation, packOperation, recordedScan, setPackOperation } from "../../../subscriptions/model/packReceipts";
import { type BatchScan, encodeBatchScan, useIntakeSubscriptions } from "./intakeShared";

type WorkTabItem = {
  id: string;
  active: boolean;
  disabled?: boolean;
  label: ReactNode;
  onSelect: () => void;
};

function PickPanelShell({
  attachedTaskCount,
  tabs,
  children,
}: {
  attachedTaskCount: number;
  tabs: WorkTabItem[];
  children: ReactNode;
}) {
  return (
    <section className="pack-panel">
      {attachedTaskCount > 0 && <p className="muted">{attachedTaskCount} 项已排入 115 任务队列，进度在任务中心。</p>}
      {tabs.length > 1 && (
        <div className="work-tabs" role="group" aria-label="待挑集作品">
          {tabs.map(tab => (
            <Button variant="ghost"
              key={tab.id}
              type="button"
              className={tab.active ? "is-current" : undefined}
              aria-pressed={tab.active}
              disabled={tab.disabled}
              onClick={tab.onSelect}
            >
              {tab.label}
            </Button>
          ))}
        </div>
      )}
      {children}
    </section>
  );
}

function workStatus(scan: Resumable | null): string {
  if (!scan) return "已挑完";
  if (scan.state !== "succeeded") return "扫描中";
  return `还剩 ${scan.remainingCount} 集`;
}

export function BatchPickScreen({
  batch,
  attachedTaskCount,
  onClose,
  onDone,
}: {
  batch: BatchScan[];
  attachedTaskCount: number;
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [params, setParams] = useSearchParams();
  const current = batch.find(item => item.jobId === params.get("scan")) ?? batch[0];
  const subscriptions = useIntakeSubscriptions();
  const titleOf = (id: string) => subscriptions.data?.find(item => item.id === id)?.title || id;

  const select = (jobId: string) =>
    setParams(
      value => {
        const next = new URLSearchParams(value);
        bindLegacyPackOperation(next, current);
        next.set("scan", jobId);
        return next;
      },
      { replace: true },
    );

  const advance = () => {
    const remaining = batch.filter(item => item.jobId !== current.jobId);
    if (!remaining.length) {
      onClose();
      return;
    }
    setParams(
      value => {
        const next = new URLSearchParams(value);
        setPackOperation(next, current, null);
        next.delete("batchScan");
        remaining.forEach(item => next.append("batchScan", encodeBatchScan(item)));
        next.set("scan", remaining[0].jobId);
        return next;
      },
      { replace: true },
    );
  };

  const tabs: WorkTabItem[] = batch.map((item, index) => {
    const title = titleOf(item.subscriptionId);
    const sameTitle = batch.filter(other => titleOf(other.subscriptionId) === title).length > 1;
    const active = current.jobId === item.jobId;
    return {
      id: item.jobId,
      active,
      label: sameTitle ? `${title} · 扫描 ${index + 1}` : title,
      onSelect: () => {
        if (!active) select(item.jobId);
      },
    };
  });

  return (
    <PickPanelShell attachedTaskCount={attachedTaskCount} tabs={tabs}>
      <PackFillDialog
        key={current.jobId}
        subscriptionId={current.subscriptionId}
        scanId={current.jobId}
        onClose={advance}
        onDone={onDone}
        onRestart={{ label: batch.length > 1 ? "挑下一条" : "知道了", run: advance }}
      />
    </PickPanelShell>
  );
}

// Older bookmarks identify subscriptions and resolve their most recent scan.
export function PickScreen({
  works,
  attachedTaskCount,
  onClose,
  onDone,
}: {
  works: string[];
  attachedTaskCount: number;
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [params, setParams] = useSearchParams();
  const queryClient = useQueryClient();
  const visiblePoll = useVisiblePollInterval(3000);
  const sub = params.get("sub") || "";

  const subscriptions = useIntakeSubscriptions(works.length > 0);
  const titleOf = (id: string) => (subscriptions.data || []).find(item => item.id === id)?.title || id;

  const scans = useQueries({
    queries: works.map(id => ({
      queryKey: ["pack-resume", id],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        api<{ scan: Resumable | null }>(`/api/v1/subscriptions/${encodeURIComponent(id)}/pack/scan`, { signal }),
      refetchInterval: (query: { state: { data?: { scan: Resumable | null } } }) => {
        const state = query.state.data?.scan?.state;
        return state === "queued" || state === "running" ? visiblePoll : false;
      },
    })),
  });

  // Old bookmarks may outlive the scan preview. An unresolved command stays
  // pinned to its original scan, even if the latest resumable scan changed.
  const marked = { subscriptionId: sub, jobId: params.get("scan") || "" };
  const legacyActive = marked.jobId && packOperation(params, marked) ? marked.jobId : "";
  const entries = works.map((id, index) => {
    const recent = scans[index]?.data?.scan;
    const receiptJob = (id === sub && legacyActive) || recordedScan(params, id);
    return { id, jobId: receiptJob || recent?.jobId, label: receiptJob ? "核对原授权" : workStatus(recent || null) };
  });
  const open = entries.filter((work): work is typeof work & { jobId: string } => !!work.jobId);
  const current = open.find(work => work.id === sub) || open[0] || null;
  const loading = scans.some(item => item.isLoading);

  const scan = marked.jobId;
  const go = useCallback((next: { id: string; jobId: string } | null) =>
    setParams(
      value => {
        const query = new URLSearchParams(value);
        bindLegacyPackOperation(query, { subscriptionId: sub, jobId: scan });
        if (!next) {
          query.delete("sub");
          query.delete("scan");
          return query;
        }
        query.set("sub", next.id);
        query.set("scan", next.jobId);
        return query;
      },
      { replace: true },
    ), [setParams, sub, scan]);

  const id = current?.id;
  const jobId = current?.jobId;
  useEffect(() => {
    if (loading) return;
    if (id && jobId) {
      if (id !== sub || scan !== jobId) go({ id, jobId });
    } else if (sub || scan) {
      go(null);
    }
  }, [loading, id, jobId, sub, scan, go]);

  const advance = () => {
    const next = open.find(work => work.id !== current?.id);
    if (next) go(next);
    else onClose();
  };

  const tabs: WorkTabItem[] = entries.map(({ id, jobId, label }) => ({
    id,
    active: current?.id === id,
    disabled: !jobId,
    label: (
      <>
        {titleOf(id)}
        <span className="muted"> · {label}</span>
      </>
    ),
    onSelect: () => {
      if (jobId) go({ id, jobId });
    },
  }));

  return (
    <PickPanelShell attachedTaskCount={attachedTaskCount} tabs={tabs}>
      {current ? (
        <PackFillDialog
          key={current.id + ":" + current.jobId}
          subscriptionId={current.id}
          onClose={advance}
          onDone={async () => {
            await queryClient.invalidateQueries({ queryKey: ["pack-resume"] });
            await onDone();
          }}
          onRestart={{ label: open.length > 1 ? "挑下一部" : "知道了", run: advance }}
        />
      ) : loading ? (
        <Loading>正在看这一批还有什么可挑</Loading>
      ) : (
        <>
          {works.length > 0 && <Empty hint="剩下的都在任务中心跑，不用守着。">这一批没有要挑的集了</Empty>}
          <div className="pack-foot">
            <Button onClick={onClose}>
              知道了
            </Button>
          </div>
        </>
      )}
    </PickPanelShell>
  );
}
