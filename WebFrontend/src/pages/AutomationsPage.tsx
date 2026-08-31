import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Play } from "lucide-react";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { dateTimeLabel, operationHint, operationName, sourceLabel, stateLabel } from "../uiLabels";

type OperationRun = {
  jobId: string;
  state: string;
  source: string;
  completedAt?: string | null;
};

type Operation = {
  id: string;
  group: string;
  schedulable: boolean;
  danger: boolean;
  cron?: string | null;
  enabled?: boolean | null;
  nextRunAt?: string | null;
  available: boolean;
  unavailableReason?: string | null;
  active?: OperationRun | null;
  lastRun?: OperationRun | null;
  detail?: { queueDepth?: number; rateLimitedUntil?: string | null } | null;
};

// 上一次跑成什么样，比「上一次几点跑的」有用：失败了要看得出来。
function lastRunSummary(operation: Operation) {
  if (operation.active) return `${stateLabel(operation.active.state)} · ${sourceLabel(operation.active.source)}触发`;
  if (!operation.lastRun) return "30 天内没跑过";
  const { state, source, completedAt } = operation.lastRun;
  return `上次 ${dateTimeLabel(completedAt)} · ${stateLabel(state)} · ${sourceLabel(source)}触发`;
}

export function AutomationsPage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const operations = useQuery({
    queryKey: ["operations"],
    queryFn: () => api<{ items: Operation[] }>("/api/v1/operations"),
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["operations"] });
  const plans = (operations.data?.items || []).filter((item) => item.schedulable);

  const toggle = (plan: Operation) => action.run(async () => {
    const result = await api(`/api/v1/operations/${plan.id}/schedule`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: !plan.enabled, cron: plan.cron }),
    });
    await refresh();
    return result;
  }, plan.enabled ? "自动化计划已停用" : "自动化计划已启用");

  const run = (plan: Operation) => action.run(async () => {
    const result = await post(`/api/v1/operations/${plan.id}/run`);
    await refresh();
    return result;
  }, "已开始");

  return (
    <>
      <PageHeader title="自动化" />
      <ActionNotice feedback={action.feedback} />
      {operations.isLoading ? <Loading /> : operations.error ? <ErrorState error={operations.error} /> : !plans.length ? <Empty hint="加一条计划后，系统会按设定的周期自动检索订阅里缺失的剧集。">暂无自动化计划</Empty> : (
        <section className="media-list">
          {plans.map((plan) => (
            <article className="media-row" key={plan.id}>
              <div className="automation-icon"><Play size={18} /></div>
              <div className="media-main">
                <div>
                  <strong>{operationName(plan.id)}</strong>
                  <p>{operationHint(plan.id)}</p>
                  <p className="muted">
                    {plan.cron} · 下次 {dateTimeLabel(plan.nextRunAt)} · {lastRunSummary(plan)}
                    {plan.detail?.queueDepth ? ` · 队列 ${plan.detail.queueDepth}` : ""}
                  </p>
                </div>
                <Status value={plan.enabled ? "ok" : "cancelled"} label={plan.enabled ? "已启用" : "已停用"} />
                <button disabled={action.busy} onClick={() => void toggle(plan)}>{plan.enabled ? "停用" : "启用"}</button>
                <button className="primary" disabled={action.busy || !!plan.active} onClick={() => void run(plan)}>
                  <Play size={15} />立即运行
                </button>
              </div>
            </article>
          ))}
        </section>
      )}
    </>
  );
}
