import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Play } from "lucide-react";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";

function displayTime(value?: string | null) {
  if (!value) return "暂无记录";
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString();
}

const automationLabels: Record<string, string> = {
  "emby.sync": "Emby 媒体库同步",
  "subscription.reconcile": "订阅缺集核对",
  "resource.refresh": "订阅资源刷新",
};

export function AutomationsPage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const plans = useQuery({
    queryKey: ["automations"],
    queryFn: () => api<any[]>("/api/v1/automations"),
  });
  const toggle = async (plan: any) => {
    await action.run(async () => {
      const result = await api(`/api/v1/automations/${plan.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !plan.enabled, cron: plan.cron }),
      });
      await client.invalidateQueries({ queryKey: ["automations"] });
      return result;
    }, plan.enabled ? "自动化计划已停用" : "自动化计划已启用");
  };
  return (
    <>
      <PageHeader
        eyebrow="SCHEDULES"
        title="自动化"
        description="这里只管理执行计划与手动运行；频道白名单归入集成管理。"
      />
      <ActionNotice feedback={action.feedback} />
      {plans.isLoading ? <Loading /> : plans.error ? <ErrorState error={plans.error} /> : !plans.data?.length ? <Empty>暂无自动化计划</Empty> : (
        <section className="media-list">
          {plans.data.map((plan) => {
            const refresh = plan.refresh;
            return (
              <article className="media-row" key={plan.id}>
                <div className="automation-icon"><Play size={18} /></div>
                <div className="media-main">
                  <div>
                    <strong>{plan.name || automationLabels[plan.id] || plan.id}</strong>
                    <p>{plan.cron} · 下次 {displayTime(plan.nextRunAt)}</p>
                    {refresh && (
                      <p className="muted">
                        最近完成 {displayTime(refresh.lastCompletedAt)} · 队列 {refresh.queueDepth || 0}
                        {refresh.rateLimitedUntil ? ` · 限流至 ${displayTime(refresh.rateLimitedUntil)}` : ""}
                      </p>
                    )}
                  </div>
                  <Status value={plan.enabled ? "ok" : "cancelled"} label={plan.enabled ? "已启用" : "已停用"} />
                  <button disabled={action.busy} onClick={() => void toggle(plan)}>{plan.enabled ? "停用" : "启用"}</button>
                  <button className="primary" disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/automations/${plan.id}/run`); await client.invalidateQueries({ queryKey: ["automations"] }); return result; }, "已创建自动化执行作业，可在右下角查看进度")}>
                    <Play size={15} />立即运行
                  </button>
                </div>
              </article>
            );
          })}
        </section>
      )}
    </>
  );
}
